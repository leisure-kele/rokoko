"""离线对齐流水线入口。

串联 step01~05 五步：
  step01  归类 data_raw 会话中的 DJI 原始视频，生成对齐元数据
  step02  基于校准提示音做 DJI 相机的音频对齐，产出各帧时间戳
  step03  合并触觉 / Manus / Vive / DJI 时间戳，构建主时间轴（默认 60Hz）
  step04  按主时间轴对各路数据重采样并导出到 data/data_XXX/raw/
  step05  可选：把导出的 DJI MCAP 转成同目录 MP4，便于人工查看

输入：offline_align/data_raw/data_raw_*/、offline_align/dji_raw/
输出：data/data_XXX/raw/ 及其 tactile/tracking/time_sync/ego_dji 子目录
"""
from __future__ import annotations

import argparse
from dataclasses import dataclass, field
from datetime import datetime, timezone
import importlib
import json
from pathlib import Path
import re
import shutil
import sys
import time
from typing import Any

from offline_common import DJI_CAMERA_RULES, path_to_text
from offline_config import require_config_value

RECORDING_SESSION_META_FILE_NAME = 'recording_session_meta.json'
OPERATION_FAIL_REASON_CODES = {'operation_failed', 'manual_failed'}
OFFLINE_ALIGN_ROOT = Path(__file__).resolve().parent
STEP_MODULE_NAMES = (
    'offline_step01_classify_inputs',
    'offline_step02_audio_alignment',
    'offline_step03_build_master_timeline',
    'offline_step04a_resample_and_store',
    'offline_step04b_export_lerobot',
    'offline_step05a_export_mcap_to_mp4',
)
_ACTIVE_STEP_MODE_DIR: Path | None = None

@dataclass
class OfflineContext:
    repo_root: Path
    data_raw_root: Path
    dji_raw_root: Path
    session_dji_dir_name: str = 'dji_video'
    dji_cnt: tuple[str, ...] = field(default_factory=tuple)
    ffmpeg_path: str | None = None
    ffprobe_path: str | None = None
    dry_run: bool = False
    audio_alignment_max_workers: int | None = None
    master_timeline_fps: float | None = None
    export_format: str = 'raw'
    export_mcap_to_mp4_enabled: bool = False
    direct_calibration_prompt_mode: bool = False
    blockset_root: Path | None = None
    blockdji_root: Path | None = None
    data_block_root: Path | None = None
    continuous_dji_video_paths: dict[str, Path] = field(default_factory=dict)
    block_index: dict[str, dict[str, Any]] = field(default_factory=dict)
    session_dirs: list[Path] = field(default_factory=list)
    skipped_aligned_session_dirs: list[Path] = field(default_factory=list)
    active_dji_camera_rules: tuple[tuple[str, str, str], ...] = field(default_factory=tuple)
    session_index: dict[str, dict[str, Any]] = field(default_factory=dict)
    step_summaries: dict[str, Any] = field(default_factory=dict)


def _resolve_repo_root(repo_root_arg: str) -> Path:
    if repo_root_arg:
        return Path(repo_root_arg).resolve()
    return Path(__file__).resolve().parent.parent


def _load_step_modules(direct_calibration_prompt_mode: bool) -> None:
    global _ACTIVE_STEP_MODE_DIR
    mode_dir_name = 'mode_direct' if direct_calibration_prompt_mode else 'mode_legacy'
    mode_dir = OFFLINE_ALIGN_ROOT / mode_dir_name
    if not mode_dir.is_dir():
        raise RuntimeError(f'offline step mode directory missing: {path_to_text(mode_dir)}')

    mode_dir_text = str(mode_dir)
    for candidate_dir in (OFFLINE_ALIGN_ROOT / 'mode_direct', OFFLINE_ALIGN_ROOT / 'mode_legacy'):
        candidate_text = str(candidate_dir)
        while candidate_text in sys.path:
            sys.path.remove(candidate_text)
    sys.path.insert(0, mode_dir_text)

    for module_name in STEP_MODULE_NAMES:
        if module_name in sys.modules:
            del sys.modules[module_name]

    _ACTIVE_STEP_MODE_DIR = mode_dir

    step01 = importlib.import_module('offline_step01_classify_inputs')
    globals()['classify_inputs'] = step01.classify_inputs
    globals()['write_offline_align_meta'] = step01.write_offline_align_meta

    print(f'[offline_align] step_mode={mode_dir_name}')


def _load_step_function(module_name: str, function_name: str) -> Any:
    if _ACTIVE_STEP_MODE_DIR is None:
        raise RuntimeError('offline step mode has not been loaded')
    module = importlib.import_module(module_name)
    return getattr(module, function_name)


def build_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description='多设备离线帧对齐总入口')
    parser.add_argument('--repo-root', default='', help='仓库根目录，默认自动推断')
    parser.add_argument('--data-raw-root', default='', help='data_raw 根目录，默认 <repo-root>/offline_align/data_raw')
    parser.add_argument('--dji-raw-root', default='', help='dji_raw 根目录，默认 <repo-root>/offline_align/dji_raw')
    parser.add_argument('--ffmpeg-path', default='', help='ffmpeg 可执行文件路径，默认读取 FFMPEG_PATH 或 PATH 中的 ffmpeg')
    parser.add_argument('--ffprobe-path', default='', help='ffprobe 可执行文件路径，默认读取 FFPROBE_PATH 或 PATH 中的 ffprobe')
    parser.add_argument('--dry-run', action='store_true', help='只打印分类结果，不实际移动文件')
    parser.add_argument('--dji-roles', default=None, help='optional comma-separated DJI roles: head,left,right; use none to disable DJI')
    return parser.parse_args()


def _coerce_bool(value: Any, path: str) -> bool:
    if path == 'collection_mode':
        normalized = str(value or '').strip().lower()
        if normalized == 'direct':
            return True
        if normalized == 'legacy':
            return False
        raise RuntimeError('collection_mode must be direct or legacy')
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        normalized = value.strip().lower()
        if normalized in {'1', 'true', 'yes', 'on'}:
            return True
        if normalized in {'0', 'false', 'no', 'off'}:
            return False
    raise RuntimeError(f'{path} 必须是布尔值')


def _normalize_export_format(value: Any) -> str:
    normalized = str(value or 'raw').strip().lower()
    if normalized not in {'raw', 'lerobot'}:
        raise RuntimeError('offline.export_format must be raw or lerobot')
    return normalized


def _normalize_dji_roles(value: Any) -> tuple[str, ...]:
    if isinstance(value, str):
        if value.strip().lower() in {'none', 'off', '0'}:
            return tuple()
        raw_roles = value.split(',')
    elif isinstance(value, (list, tuple)):
        raw_roles = value
    else:
        raise RuntimeError('offline.dji_roles 必须是列表或逗号分隔字符串')
    return tuple(dict.fromkeys(str(role).strip().lower() for role in raw_roles if str(role).strip()))


def build_context(args: argparse.Namespace) -> OfflineContext:
    repo_root = _resolve_repo_root(args.repo_root)
    offline_align_root = repo_root / 'offline_align'
    direct_calibration_prompt_mode = _coerce_bool(
        require_config_value('collection_mode'),
        'collection_mode',
    )
    data_raw_root = Path(args.data_raw_root).resolve() if args.data_raw_root else (
        offline_align_root / 'blockset'
        if direct_calibration_prompt_mode
        else offline_align_root / 'data_raw'
    )
    dji_raw_root = Path(args.dji_raw_root).resolve() if args.dji_raw_root else (
        offline_align_root / 'blockdji'
        if direct_calibration_prompt_mode
        else offline_align_root / 'dji_raw'
    )
    valid_roles = {camera_role for camera_role, _, _ in DJI_CAMERA_RULES}
    dji_cnt = _normalize_dji_roles(
        args.dji_roles if args.dji_roles is not None else require_config_value('offline.dji_roles')
    )
    invalid_roles = [role for role in dji_cnt if role not in valid_roles]
    if invalid_roles:
        raise RuntimeError(f'offline.dji_roles 包含无效字段: {invalid_roles}，允许值为 head/left/right')
    if not data_raw_root.is_dir():
        raise RuntimeError(f'data_raw 根目录不存在: {path_to_text(data_raw_root)}')
    if dji_cnt and not dji_raw_root.is_dir():
        raise RuntimeError(f'dji_raw 根目录不存在: {path_to_text(dji_raw_root)}')

    ffmpeg_path = args.ffmpeg_path.strip() or None
    ffprobe_path = args.ffprobe_path.strip() or None

    return OfflineContext(
        repo_root=repo_root,
        data_raw_root=data_raw_root,
        dji_raw_root=dji_raw_root,
        dji_cnt=dji_cnt,
        ffmpeg_path=ffmpeg_path,
        ffprobe_path=ffprobe_path,
        dry_run=bool(args.dry_run),
        master_timeline_fps=float(require_config_value('offline.master_timeline_fps')),
        export_format='raw' if direct_calibration_prompt_mode else _normalize_export_format(require_config_value('offline.export_format')),
        export_mcap_to_mp4_enabled=_coerce_bool(
            require_config_value('offline.raw.export_mcap_to_mp4_enabled'),
            'offline.raw.export_mcap_to_mp4_enabled',
        ),
        direct_calibration_prompt_mode=direct_calibration_prompt_mode,
        blockset_root=data_raw_root if direct_calibration_prompt_mode else None,
        blockdji_root=dji_raw_root if direct_calibration_prompt_mode else None,
        data_block_root=(repo_root / 'data_block') if direct_calibration_prompt_mode else None,
    )


def print_classify_inputs_summary(summary: Any, dry_run: bool) -> None:
    mode_text = 'DRY-RUN' if dry_run else 'EXECUTED'
    suffix = ' [already-classified]' if getattr(summary, 'already_classified', False) else ''
    print(
        f'[offline_align] classify_inputs {mode_text}: '
        f'sessions={summary.session_count}, moves={summary.planned_move_count}{suffix}'
    )
    skipped_count = getattr(summary, 'skipped_aligned_session_count', 0)
    if skipped_count:
        skipped_preview = ', '.join(getattr(summary, 'skipped_aligned_sessions', ())[:5])
        print(
            f'[offline_align] skipped aligned sessions: count={skipped_count}'
            + (f' | preview={skipped_preview}' if skipped_preview else '')
        )
    for move in summary.moved_files:
        print(
            f'  camera={move.camera_role} | '
            f'{path_to_text(move.source_path)} -> {path_to_text(move.target_path)}'
        )


def print_audio_alignment_summary(summary: Any) -> None:
    degraded_session_count = sum(1 for session in summary.session_results if session.status == 'degraded')
    print(
        f'[offline_align] audio_alignment: sessions={summary.session_count}, '
        f'success={summary.succeeded_session_count}, failed={summary.failed_session_count}'
        + (f', degraded={degraded_session_count}' if degraded_session_count else '')
    )

    for session in summary.session_results:
        session_line = f'  session={session.session_id} | status={session.status} | message={session.message}'
        if session.summary_path:
            session_line += f' | summary={session.summary_path}'
        print(session_line)

        for camera_result in session.camera_results:
            camera_line = (
                f'    camera={camera_result.camera_role} | status={camera_result.status} | '
                f'method={camera_result.coarse_method or "-"}'
            )
            if camera_result.fit_offset_s is not None:
                camera_line += f' | fit_offset_s={camera_result.fit_offset_s:.6f}'
            if camera_result.residual_p95_ms is not None:
                camera_line += f' | residual_p95_ms={camera_result.residual_p95_ms:.3f}'
            if camera_result.message:
                camera_line += f' | message={camera_result.message}'
            print(camera_line)


def _safe_fail_slug(value: str, default: str = 'failed') -> str:
    normalized = re.sub(r'[^a-z0-9]+', '_', str(value or '').strip().lower()).strip('_')
    return (normalized or default)[:80].strip('_') or default


def _is_operation_fail_reason_code(value: Any) -> bool:
    return _safe_fail_slug(str(value or 'manual_failed')) in OPERATION_FAIL_REASON_CODES


def _keep_direct_session_in_data_block(failure_records: list[dict[str, Any]]) -> bool:
    return not failure_records or all(
        _is_operation_fail_reason_code(record.get('failReasonCode'))
        for record in failure_records
        if isinstance(record, dict)
    )


def _read_json_file(file_path: Path) -> dict[str, Any] | None:
    if not file_path.is_file():
        return None
    try:
        with file_path.open('r', encoding='utf-8') as file:
            payload = json.load(file)
    except Exception as exc:
        print(f'[offline_align] failed to read json: path={path_to_text(file_path)} | error={exc}')
        return None
    return payload if isinstance(payload, dict) else None


def _unique_failed_session_dir(session_dir: Path, fail_reason_code: str) -> Path:
    reason_slug = _safe_fail_slug(fail_reason_code)
    base_name = f'{session_dir.name}_failed_{reason_slug}'
    target_dir = session_dir.with_name(base_name)
    suffix = 2
    while target_dir.exists():
        target_dir = session_dir.with_name(f'{base_name}_{suffix}')
        suffix += 1
    return target_dir


def _remove_session_from_context(context: OfflineContext, session_id: str, original_session_dir: Path) -> None:
    context.session_dirs = [
        session_dir
        for session_dir in context.session_dirs
        if session_dir.name != session_id and session_dir != original_session_dir
    ]
    context.session_index = {
        current_session_id: session_entry
        for current_session_id, session_entry in context.session_index.items()
        if current_session_id != session_id
    }


def _direct_update_session_entry_paths(session_entry: dict[str, Any], session_dir: Path) -> None:
    session_entry['session_dir'] = session_dir
    session_entry['manus_raw_dir'] = session_dir / 'manus_raw'
    session_entry['vive_raw_dir'] = session_dir / 'vive_raw'
    session_entry['core_tracker_dir'] = session_dir / 'core_tracker'
    session_entry['tactile_raw_dir'] = session_dir / 'tactile_raw'
    session_entry['sound_capture_dir'] = session_dir / 'sound_capture'
    session_entry['dji_video_dir'] = session_dir / 'dji_video'


def _direct_replace_session_dir(context: OfflineContext, original_session_dir: Path, target_session_dir: Path) -> None:
    context.session_dirs = [
        target_session_dir if session_dir == original_session_dir else session_dir
        for session_dir in context.session_dirs
    ]
    for block_entry in (context.block_index or {}).values():
        session_dirs = tuple(
            target_session_dir if Path(session_dir) == original_session_dir else Path(session_dir)
            for session_dir in block_entry.get('session_dirs', ())
        )
        block_entry['session_dirs'] = session_dirs


def _direct_mark_session_failed_in_place(
    context: OfflineContext,
    session_id: str,
    session_entry: dict[str, Any],
    *,
    fail_stage: str,
    fail_reason_code: str,
    fail_reason: str,
    failure_details: dict[str, Any] | None = None,
) -> Path | None:
    original_session_dir = Path(session_entry['session_dir'])
    already_failed = bool(session_entry.get('failure_records'))
    target_session_dir = original_session_dir if already_failed else _unique_failed_session_dir(
        original_session_dir,
        fail_reason_code,
    )
    original_text = path_to_text(original_session_dir)
    target_text = path_to_text(target_session_dir)
    failure_record = {
        'status': 'failed',
        'fail': True,
        'failed': True,
        'failStage': fail_stage,
        'failReasonCode': _safe_fail_slug(fail_reason_code),
        'failReason': fail_reason,
        'originalSessionId': session_id,
        'renamedFrom': original_text,
        'renamedTo': target_text,
        'failureDetails': failure_details or {},
    }

    if not context.dry_run:
        if not already_failed and target_session_dir != original_session_dir:
            max_retries = 3
            retry_delay = 0.5
            for attempt in range(max_retries):
                try:
                    shutil.move(str(original_session_dir), str(target_session_dir))
                    break
                except (PermissionError, OSError) as exc:
                    if attempt < max_retries - 1:
                        print(f'[offline_align] rename attempt {attempt + 1} failed, retrying in {retry_delay}s...')
                        time.sleep(retry_delay)
                        continue
                    raise exc
            _direct_replace_session_dir(context, original_session_dir, target_session_dir)
            _direct_update_session_entry_paths(session_entry, target_session_dir)
            session_entry['output_session_id'] = target_session_dir.name

        failure_records = list(session_entry.get('failure_records') or [])
        failure_records.append(failure_record)
        session_entry['failure_records'] = failure_records
        session_entry['failed'] = True
        session_entry['fail_stage'] = fail_stage
        session_entry['fail_reason_code'] = _safe_fail_slug(fail_reason_code)
        session_entry['fail_reason'] = fail_reason
        meta_path = write_offline_align_meta(
            Path(session_entry['session_dir']),
            {
                **failure_record,
                'sessionId': Path(session_entry['session_dir']).name,
                'failureRecords': failure_records,
            },
        )
        session_entry['offline_align_meta_path'] = meta_path
    else:
        failure_records = list(session_entry.get('failure_records') or [])
        failure_records.append(failure_record)
        session_entry['failure_records'] = failure_records
        session_entry['failed'] = True
        session_entry['output_session_id'] = target_session_dir.name

    print(
        f'[offline_align] marked failed session (kept active): original={session_id} | '
        f'stage={fail_stage} | reason={fail_reason_code} | dir={target_text}'
    )
    return target_session_dir


def mark_session_failed(
    context: OfflineContext,
    session_id: str,
    *,
    fail_stage: str,
    fail_reason_code: str,
    fail_reason: str,
    failure_details: dict[str, Any] | None = None,
) -> Path | None:
    session_entry = (context.session_index or {}).get(session_id)
    if not session_entry:
        return None

    if context.direct_calibration_prompt_mode:
        return _direct_mark_session_failed_in_place(
            context,
            session_id,
            session_entry,
            fail_stage=fail_stage,
            fail_reason_code=fail_reason_code,
            fail_reason=fail_reason,
            failure_details=failure_details,
        )

    original_session_dir = Path(session_entry['session_dir'])
    target_session_dir = _unique_failed_session_dir(original_session_dir, fail_reason_code)
    original_text = path_to_text(original_session_dir)
    target_text = path_to_text(target_session_dir)

    if not context.dry_run:
        # Use shutil.move() with retry to handle Windows file locking issues
        max_retries = 3
        retry_delay = 0.5  # seconds
        for attempt in range(max_retries):
            try:
                shutil.move(str(original_session_dir), str(target_session_dir))
                break
            except (PermissionError, OSError) as e:
                if attempt < max_retries - 1:
                    print(f'[offline_align] rename attempt {attempt + 1} failed, retrying in {retry_delay}s...')
                    time.sleep(retry_delay)
                else:
                    raise e
        meta_path = write_offline_align_meta(
            target_session_dir,
            {
                'status': 'failed',
                'fail': True,
                'failed': True,
                'failStage': fail_stage,
                'failReasonCode': _safe_fail_slug(fail_reason_code),
                'failReason': fail_reason,
                'originalSessionId': session_id,
                'sessionId': target_session_dir.name,
                'renamedFrom': original_text,
                'renamedTo': target_text,
                'failureDetails': failure_details or {},
            },
        )
    else:
        meta_path = None

    _remove_session_from_context(context, session_id, original_session_dir)
    print(
        f'[offline_align] marked failed session: original={session_id} | '
        f'stage={fail_stage} | reason={fail_reason_code} | dir={target_text}'
    )
    return target_session_dir


def mark_capture_failed_sessions(context: OfflineContext) -> tuple[str, ...]:
    failed_session_ids: list[str] = []
    for session_id, session_entry in list(sorted((context.session_index or {}).items())):
        session_dir = Path(session_entry['session_dir'])
        recording_meta_path = session_dir / RECORDING_SESSION_META_FILE_NAME
        recording_meta = _read_json_file(recording_meta_path)
        if not recording_meta or not bool(recording_meta.get('fail') or recording_meta.get('failed')):
            continue

        fail_reason_code = str(recording_meta.get('failReasonCode') or 'operation_failed')
        fail_reason = str(recording_meta.get('failReason') or 'operator clicked 操作fail')
        mark_session_failed(
            context,
            session_id,
            fail_stage='capture',
            fail_reason_code=fail_reason_code,
            fail_reason=fail_reason,
            failure_details={
                'recordingSessionMetaPath': path_to_text(recording_meta_path),
                'recordingSessionMeta': recording_meta,
            },
        )
        failed_session_ids.append(session_id)
    return tuple(failed_session_ids)


def _audio_failure_reason_code(session_result: Any | None, failed_camera_details: list[dict[str, Any]]) -> str:
    messages = [str(getattr(session_result, 'message', '') or '')]
    messages.extend(str(detail.get('message') or '') for detail in failed_camera_details)
    joined = ' '.join(messages).lower()
    if 'best other backsound is stronger' in joined:
        return 'audio_identity_mismatch'
    if 'ambiguous backsound identity' in joined:
        return 'audio_identity_ambiguous'
    if 'failed to locate own backsound' in joined:
        return 'audio_backsound_not_found'
    if any(detail.get('status') == 'poor' for detail in failed_camera_details):
        return 'audio_alignment_poor'
    return 'audio_alignment_failed'


def mark_sessions_with_poor_or_failed_audio_alignment(context: OfflineContext, summary: Any) -> tuple[str, ...]:
    failed_session_ids: list[str] = []
    audio_results_by_session = {
        session.session_id: session
        for session in getattr(summary, 'session_results', ())
    }

    for session_id, session_entry in sorted((context.session_index or {}).items()):
        active_roles = tuple(
            camera_role
            for camera_role, _input_dir_name, _target_file_name
            in session_entry.get('active_dji_camera_rules', ())
        )
        if not active_roles:
            continue

        session_result = audio_results_by_session.get(session_id)
        camera_results = {
            camera_result.camera_role: camera_result
            for camera_result in getattr(session_result, 'camera_results', ())
        } if session_result is not None else {}

        failed_camera_details: list[dict[str, Any]] = []
        for camera_role in active_roles:
            camera_result = camera_results.get(camera_role)
            if camera_result is None:
                failed_camera_details.append({
                    'cameraRole': camera_role,
                    'status': 'missing',
                    'message': 'missing audio alignment result',
                })
                continue
            if camera_result.status in {'failed', 'poor'}:
                failed_camera_details.append({
                    'cameraRole': camera_role,
                    'status': camera_result.status,
                    'message': camera_result.message,
                    'coarseMethod': camera_result.coarse_method,
                    'fitOffsetS': camera_result.fit_offset_s,
                    'residualP95Ms': camera_result.residual_p95_ms,
                    'diagnostics': camera_result.diagnostics,
                })

        if not failed_camera_details:
            continue

        failed_session_ids.append(session_id)
        details = ', '.join(
            f"{detail['cameraRole']}:{detail['status']}"
            for detail in failed_camera_details
        )
        fail_reason_code = _audio_failure_reason_code(session_result, failed_camera_details)
        fail_reason = getattr(session_result, 'message', None) or f'audio alignment failed gate: {details}'
        print(
            f'[offline_align] session failed before step03: session={session_id} | '
            f'audio_alignment_blocking={details}'
        )
        mark_session_failed(
            context,
            session_id,
            fail_stage='audio_alignment',
            fail_reason_code=fail_reason_code,
            fail_reason=str(fail_reason),
            failure_details={
                'audioAlignmentStatus': getattr(session_result, 'status', 'missing') if session_result else 'missing',
                'audioAlignmentMessage': getattr(session_result, 'message', 'missing audio alignment summary') if session_result else 'missing audio alignment summary',
                'audioAlignmentSummaryPath': getattr(session_result, 'summary_path', None) if session_result else None,
                'failedCameras': failed_camera_details,
            },
        )

    return tuple(failed_session_ids)


def print_master_timeline_summary(summary: Any) -> None:
    print(
        f'[offline_align] master_timeline: sessions={summary.session_count}, '
        f'success={summary.succeeded_session_count}, failed={summary.failed_session_count}'
    )
    for session in summary.session_results:
        session_line = f'  session={session.session_id} | status={session.status} | message={session.message}'
        if session.tick0_ns is not None:
            session_line += f' | tick0_ns={session.tick0_ns:.3f}'
        if session.tick1_ns is not None:
            session_line += f' | tick1_ns={session.tick1_ns:.3f}'
        if session.summary_path:
            session_line += f' | summary={session.summary_path}'
        print(session_line)
        if session.missing_streams:
            print(f'    missing={", ".join(session.missing_streams)}')
        for dji_result in session.dji_results:
            dji_line = f'    camera={dji_result.camera_role} | status={dji_result.status}'
            if dji_result.dji_shift_ns is not None:
                dji_line += f' | dji_shift_ns={dji_result.dji_shift_ns:.3f}'
            if dji_result.first_frame_tick_index is not None:
                dji_line += f' | first_tick={dji_result.first_frame_tick_index}'
            if dji_result.max_snap_error_ns is not None:
                dji_line += f' | max_snap_error_ns={dji_result.max_snap_error_ns:.3f}'
            if dji_result.output_jsonl_path:
                dji_line += f' | output={dji_result.output_jsonl_path}'
            print(dji_line)


def print_resample_and_store_summary(summary: Any) -> None:
    print(
        f'[offline_align] resample_and_store: sessions={summary.session_count}, '
        f'success={summary.succeeded_session_count}, failed={summary.failed_session_count}'
    )
    for session in summary.session_results:
        session_line = f'  session={session.session_id} | status={session.status} | message={session.message}'
        if session.data_index is not None:
            session_line += f' | data_index={session.data_index:03d}'
        if session.frame_count:
            session_line += f' | frames={session.frame_count}'
        if session.output_dir_path:
            session_line += f' | output={session.output_dir_path}'
        print(session_line)
        if session.missing_required_streams:
            print(f'    missing_streams={", ".join(session.missing_required_streams)}')
        for dji_export in session.dji_exports:
            dji_line = f'    camera={dji_export.camera_role} | status={dji_export.status} | frames={dji_export.frame_count}'
            if dji_export.output_mcap_path:
                dji_line += f' | output={dji_export.output_mcap_path}'
            print(dji_line)


def print_mcap_to_mp4_summary(summary: Any) -> None:
    print(
        f'[offline_align] mcap_to_mp4: sessions={summary.session_count}, '
        f'tasks={summary.task_count}, success={summary.succeeded_task_count}, failed={summary.failed_task_count}'
    )
    for export in summary.exports:
        line = (
            f'    session={export.session_name} | stream={export.stream_name} | '
            f'status={export.status} | frames={export.exported_frame_count}'
        )
        if export.output_path:
            line += f' | output={export.output_path}'
        if export.message:
            line += f' | message={export.message}'
        print(line)


def filter_batch_summary_to_active_context(summary: Any, context: OfflineContext) -> Any:
    active_ids = set((context.session_index or {}).keys())
    session_results = tuple(
        session
        for session in getattr(summary, 'session_results', ())
        if getattr(session, 'session_id', None) in active_ids
    )
    return type(summary)(
        session_count=len(session_results),
        succeeded_session_count=sum(1 for session in session_results if getattr(session, 'status', None) == 'success'),
        failed_session_count=sum(1 for session in session_results if getattr(session, 'status', None) != 'success'),
        session_results=session_results,
    )


def mark_non_success_master_timeline_sessions(context: OfflineContext, summary: Any) -> tuple[str, ...]:
    failed_session_ids: list[str] = []
    for session_result in getattr(summary, 'session_results', ()):
        if getattr(session_result, 'status', None) == 'success':
            continue
        session_id = session_result.session_id
        if session_id not in (context.session_index or {}):
            continue
        mark_session_failed(
            context,
            session_id,
            fail_stage='master_timeline',
            fail_reason_code='master_timeline_failed',
            fail_reason=str(getattr(session_result, 'message', '') or 'master timeline failed'),
            failure_details={
                'masterTimelineStatus': getattr(session_result, 'status', None),
                'masterTimelineMessage': getattr(session_result, 'message', None),
                'summaryPath': getattr(session_result, 'summary_path', None),
                'missingStreams': list(getattr(session_result, 'missing_streams', ()) or ()),
                'validStreams': [
                    {
                        'streamName': stream.stream_name,
                        'streamType': stream.stream_type,
                        'inputPath': stream.input_path,
                        'frameCount': stream.frame_count,
                    }
                    for stream in getattr(session_result, 'valid_streams', ()) or ()
                ],
                'djiResults': [
                    {
                        'cameraRole': result.camera_role,
                        'status': result.status,
                        'message': result.message,
                        'inputJsonlPath': result.input_jsonl_path,
                        'outputJsonlPath': result.output_jsonl_path,
                        'frameCount': result.frame_count,
                    }
                    for result in getattr(session_result, 'dji_results', ()) or ()
                ],
            },
        )
        failed_session_ids.append(session_id)
    return tuple(failed_session_ids)


def mark_non_success_resample_sessions(context: OfflineContext, summary: Any) -> tuple[str, ...]:
    failed_session_ids: list[str] = []
    for session_result in getattr(summary, 'session_results', ()):
        if getattr(session_result, 'status', None) == 'success':
            continue
        session_id = session_result.session_id
        if session_id not in (context.session_index or {}):
            continue
        mark_session_failed(
            context,
            session_id,
            fail_stage='resample_store',
            fail_reason_code='resample_store_failed',
            fail_reason=str(getattr(session_result, 'message', '') or 'resample and store failed'),
            failure_details={
                'resampleStoreStatus': getattr(session_result, 'status', None),
                'resampleStoreMessage': getattr(session_result, 'message', None),
                'dataIndex': getattr(session_result, 'data_index', None),
                'outputDirPath': getattr(session_result, 'output_dir_path', None),
                'frameCount': getattr(session_result, 'frame_count', 0),
                'syncCsvPath': getattr(session_result, 'sync_csv_path', None),
                'infoJsonlPath': getattr(session_result, 'info_jsonl_path', None),
                'missingRequiredStreams': list(getattr(session_result, 'missing_required_streams', ()) or ()),
                'djiExports': [
                    {
                        'cameraRole': export.camera_role,
                        'status': export.status,
                        'message': export.message,
                        'outputMcapPath': export.output_mcap_path,
                        'frameCount': export.frame_count,
                    }
                    for export in getattr(session_result, 'dji_exports', ()) or ()
                ],
            },
        )
        failed_session_ids.append(session_id)
    return tuple(failed_session_ids)


def write_successful_offline_align_meta(context: OfflineContext, resample_summary: Any, mcap_summary: Any | None) -> None:
    mcap_exports_by_session: dict[str, list[dict[str, Any]]] = {}
    if mcap_summary is not None:
        for export in getattr(mcap_summary, 'exports', ()):
            mcap_exports_by_session.setdefault(export.session_name, []).append({
                'streamName': export.stream_name,
                'status': export.status,
                'outputPath': export.output_path,
                'exportedFrameCount': export.exported_frame_count,
                'message': export.message,
            })

    if context.direct_calibration_prompt_mode:
        resample_by_session = {
            session.session_id: session
            for session in getattr(resample_summary, 'session_results', ())
        }
        for block_id, block_entry in sorted((context.block_index or {}).items()):
            session_ids = list(block_entry.get('session_ids') or [])
            if not session_ids:
                continue

            block_dir = Path(block_entry['block_dir'])
            output_block_dir = (
                Path(context.data_block_root) / block_id
                if context.data_block_root is not None
                else context.repo_root / 'data_block' / block_id
            )
            session_records: list[dict[str, Any]] = []
            for session_id in session_ids:
                session_entry = context.session_index.get(session_id) or {}
                result = resample_by_session.get(session_id)
                output_session_id = str(
                    session_entry.get('output_session_id')
                    or Path(session_entry.get('session_dir', session_id)).name
                    or session_id
                )
                output_session_dir = output_block_dir / 'sessions' / output_session_id
                output_dir_path = getattr(result, 'output_dir_path', None) if result else None
                if not output_dir_path:
                    output_dir_path = path_to_text(output_session_dir)
                failure_records = list(session_entry.get('failure_records') or [])
                if result is None:
                    failure_records.append({
                        'status': 'failed',
                        'fail': True,
                        'failed': True,
                        'failStage': 'resample_store',
                        'failReasonCode': 'missing_resample_result',
                        'failReason': 'missing resample result',
                        'originalSessionId': session_id,
                        'failureDetails': {},
                    })
                elif getattr(result, 'status', None) != 'success' and not any(
                    record.get('failStage') == 'resample_store'
                    for record in failure_records
                    if isinstance(record, dict)
                ):
                    failure_records.append({
                        'status': 'failed',
                        'fail': True,
                        'failed': True,
                        'failStage': 'resample_store',
                        'failReasonCode': 'resample_store_failed',
                        'failReason': str(getattr(result, 'message', '') or 'resample and store failed'),
                        'originalSessionId': session_id,
                        'failureDetails': {
                            'resampleStoreStatus': getattr(result, 'status', None),
                            'resampleStoreMessage': getattr(result, 'message', None),
                        },
                    })

                if not _keep_direct_session_in_data_block(failure_records):
                    if not context.dry_run:
                        shutil.rmtree(output_session_dir, ignore_errors=True)
                    continue

                session_record = {
                    'sessionId': session_id,
                    'outputSessionId': output_session_id,
                    'status': getattr(result, 'status', 'missing') if result else 'missing',
                    'message': getattr(result, 'message', 'missing resample result') if result else 'missing resample result',
                    'manualFail': bool(session_entry.get('manual_fail')),
                    'recordingSessionMeta': session_entry.get('recording_session_meta'),
                    'failureRecords': failure_records,
                    'sourceSessionDir': path_to_text(session_entry['session_dir']) if session_entry.get('session_dir') else None,
                    'outputDirPath': output_dir_path,
                    'frameCount': getattr(result, 'frame_count', 0) if result else 0,
                    'syncCsvPath': getattr(result, 'sync_csv_path', None) if result else None,
                    'infoJsonlPath': getattr(result, 'info_jsonl_path', None) if result else None,
                    'missingRequiredStreams': list(getattr(result, 'missing_required_streams', ()) or ()) if result else [],
                    'djiExports': [
                        {
                            'cameraRole': export.camera_role,
                            'status': export.status,
                            'outputMcapPath': export.output_mcap_path,
                            'frameCount': export.frame_count,
                            'message': export.message,
                        }
                        for export in getattr(result, 'dji_exports', ()) or ()
                    ] if result else [],
                    'mcapToMp4Exports': mcap_exports_by_session.get(output_session_id, []),
                }
                session_records.append(session_record)

                if not context.dry_run and failure_records:
                    output_session_dir.mkdir(parents=True, exist_ok=True)

            payload = {
                'offlineAligned': True,
                'alignedAtIso': datetime.now(timezone.utc).isoformat().replace('+00:00', 'Z'),
                'mode': 'direct_calibration_prompt',
                'blockId': block_id,
                'blockMetaPath': path_to_text(block_entry.get('block_meta_path')),
                'outputBlockDirPath': path_to_text(output_block_dir),
                'sessions': session_records,
            }
            meta_path = block_dir / 'block_offline_align_meta.json'
            if not context.dry_run:
                output_block_dir.mkdir(parents=True, exist_ok=True)
                with (output_block_dir / 'align_meta.json').open('w', encoding='utf-8') as file:
                    json.dump(payload, file, ensure_ascii=False, indent=2)
                    file.write('\n')
                with meta_path.open('w', encoding='utf-8') as file:
                    json.dump(payload, file, ensure_ascii=False, indent=2)
                    file.write('\n')
            print(f'[offline_align] marked offline aligned block: block={block_id} | meta={path_to_text(meta_path)}')
        return

    for session_result in getattr(resample_summary, 'session_results', ()):
        if getattr(session_result, 'status', None) != 'success':
            continue
        session_entry = context.session_index.get(session_result.session_id)
        if not session_entry:
            continue
        meta_path = write_offline_align_meta(
            session_entry['session_dir'],
            {
                'sessionId': session_result.session_id,
                'exportFormat': context.export_format,
                'lerobotTaskName': (
                    str(require_config_value('offline.lerobot.task_name'))
                    if context.export_format == 'lerobot'
                    else None
                ),
                'dataIndex': session_result.data_index,
                'outputDirPath': session_result.output_dir_path,
                'frameCount': session_result.frame_count,
                'syncCsvPath': session_result.sync_csv_path,
                'infoJsonlPath': session_result.info_jsonl_path,
                'missingRequiredStreams': list(session_result.missing_required_streams),
                'djiExports': [
                    {
                        'cameraRole': export.camera_role,
                        'status': export.status,
                        'outputMcapPath': export.output_mcap_path,
                        'frameCount': export.frame_count,
                        'message': export.message,
                    }
                    for export in session_result.dji_exports
                ],
                'mcapToMp4Exports': mcap_exports_by_session.get(Path(session_result.output_dir_path or '').name, []),
            },
        )
        print(f'[offline_align] marked offline aligned: session={session_result.session_id} | meta={path_to_text(meta_path)}')


def main() -> None:
    run_start = time.perf_counter()
    context: OfflineContext | None = None
    try:
        args = build_args()
        context = build_context(args)
        _load_step_modules(context.direct_calibration_prompt_mode)
        classify_summary = classify_inputs(context)
        print_classify_inputs_summary(classify_summary, context.dry_run)

        if not context.session_index:
            print('[offline_align] no unaligned sessions to process')
            return

        if context.dry_run:
            skip_reason = 'dry-run'
            print(f'[offline_align] audio_alignment skipped ({skip_reason})')
            print(f'[offline_align] master_timeline skipped ({skip_reason})')
            print(f'[offline_align] resample_and_store skipped ({skip_reason})')
            print(f'[offline_align] mcap_to_mp4 skipped ({skip_reason})')
        else:
            capture_failed_sessions = mark_capture_failed_sessions(context)
            if not context.direct_calibration_prompt_mode and capture_failed_sessions and not context.session_index:
                print('[offline_align] all sessions marked failed at capture gate; step02/step03/step04 skipped')
                return

            if context.dji_cnt:
                audio_alignment = _load_step_function('offline_step02_audio_alignment', 'audio_alignment')
                audio_start = time.perf_counter()
                audio_summary = audio_alignment(context)
                audio_wall = time.perf_counter() - audio_start
                print_audio_alignment_summary(audio_summary)
                print(f'[offline_align] audio_alignment_total_s={audio_wall:.3f}')
                failed_audio_sessions = mark_sessions_with_poor_or_failed_audio_alignment(context, audio_summary)
                if failed_audio_sessions and not context.session_index:
                    print('[offline_align] all sessions failed audio_alignment gate; step03/step04 skipped')
                    return
            else:
                print('[offline_align] audio_alignment skipped (offline.dji_roles empty)')

            build_master_timeline = _load_step_function('offline_step03_build_master_timeline', 'build_master_timeline')
            master_timeline_summary = build_master_timeline(context)
            print_master_timeline_summary(master_timeline_summary)
            failed_master_timeline_sessions = mark_non_success_master_timeline_sessions(context, master_timeline_summary)
            if failed_master_timeline_sessions:
                master_timeline_summary = filter_batch_summary_to_active_context(master_timeline_summary, context)
                context.step_summaries['master_timeline'] = master_timeline_summary
                if not context.session_index:
                    print('[offline_align] all sessions failed master_timeline gate; step04 skipped')
                    return

            if not context.direct_calibration_prompt_mode and context.export_format == 'lerobot':
                export_lerobot = _load_step_function('offline_step04b_export_lerobot', 'export_lerobot')
                resample_store_summary = export_lerobot(context)
            else:
                resample_and_store = _load_step_function('offline_step04a_resample_and_store', 'resample_and_store')
                resample_store_summary = resample_and_store(context)
            print_resample_and_store_summary(resample_store_summary)
            failed_resample_sessions = mark_non_success_resample_sessions(context, resample_store_summary)
            if not context.direct_calibration_prompt_mode and failed_resample_sessions and not any(
                getattr(session_result, 'status', None) == 'success'
                for session_result in getattr(resample_store_summary, 'session_results', ())
            ):
                print('[offline_align] all sessions failed resample_store gate; mcap_to_mp4 skipped')
                return

            mcap_to_mp4_summary = None
            if not context.direct_calibration_prompt_mode and context.export_format == 'lerobot':
                print('[offline_align] mcap_to_mp4 skipped (offline.export_format=lerobot)')
            elif context.export_mcap_to_mp4_enabled:
                export_mcap_to_mp4 = _load_step_function('offline_step05a_export_mcap_to_mp4', 'export_mcap_to_mp4')
                mcap_to_mp4_summary = export_mcap_to_mp4(context)
                print_mcap_to_mp4_summary(mcap_to_mp4_summary)
            else:
                print('[offline_align] mcap_to_mp4 skipped (offline.raw.export_mcap_to_mp4_enabled=false)')

            write_successful_offline_align_meta(context, resample_store_summary, mcap_to_mp4_summary)
    finally:
        if context is not None:
            total_wall_s = time.perf_counter() - run_start
            total_effective_data_s = 0.0
            resample_summary = context.step_summaries.get('resample_and_store')
            if resample_summary is not None and context.master_timeline_fps:
                total_frames = sum(
                    session.frame_count
                    for session in resample_summary.session_results
                    if session.status == 'success'
                )
                total_effective_data_s = total_frames / context.master_timeline_fps
            print(
                f'[offline_align] run_summary: '
                f'total_wall_s={total_wall_s:.3f} | '
                f'total_effective_data_s={total_effective_data_s:.3f}'
            )


if __name__ == '__main__':
    main()
