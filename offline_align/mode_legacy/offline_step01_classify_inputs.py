"""离线对齐 step01：归类原始输入。

扫描 offline_align/data_raw/data_raw_* 会话目录，
依据 dji_raw/{h_raw,l_raw,r_raw}/ 下的视频把 DJI 素材按头 / 左 / 右角色
拷贝或链接到各自会话的 dji_video/ 子目录，并写入 offline_align_meta.json
供后续步骤使用。

输入：offline_align/data_raw/data_raw_*/ 与 offline_align/dji_raw/
输出：每个会话的 dji_video/ + offline_align_meta.json
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import json
from pathlib import Path
import shutil

from offline_common import DJI_CAMERA_RULES, path_to_text

OFFLINE_ALIGN_META_FILE_NAME = 'offline_align_meta.json'


def get_active_dji_camera_rules(active_roles: tuple[str, ...] | None) -> tuple[tuple[str, str, str], ...]:
    available_roles = {camera_role for camera_role, _, _ in DJI_CAMERA_RULES}
    if active_roles is None:
        return DJI_CAMERA_RULES

    normalized_roles = tuple(dict.fromkeys(role.strip().lower() for role in active_roles if role and role.strip()))
    invalid_roles = [role for role in normalized_roles if role not in available_roles]
    if invalid_roles:
        raise RuntimeError(f'offline.dji_roles 包含无效字段: {invalid_roles}，允许值为 head/left/right')

    return tuple(rule for rule in DJI_CAMERA_RULES if rule[0] in normalized_roles)


@dataclass(frozen=True)
class PlannedMove:
    camera_role: str
    source_path: Path
    target_path: Path


@dataclass(frozen=True)
class ClassifyInputsSummary:
    session_count: int
    planned_move_count: int
    moved_files: tuple[PlannedMove, ...]
    already_classified: bool = False
    skipped_aligned_session_count: int = 0
    skipped_aligned_sessions: tuple[str, ...] = tuple()


def _list_sorted_session_dirs(data_raw_root: Path) -> list[Path]:
    session_dirs = [path for path in data_raw_root.iterdir() if path.is_dir()]
    return sorted(session_dirs, key=lambda path: path.name)


def offline_align_meta_path(session_dir: Path) -> Path:
    return session_dir / OFFLINE_ALIGN_META_FILE_NAME


def is_session_offline_aligned(session_dir: Path) -> bool:
    return offline_align_meta_path(session_dir).is_file()


def write_offline_align_meta(session_dir: Path, payload: dict) -> Path:
    meta_path = offline_align_meta_path(session_dir)
    record = {
        'offlineAligned': True,
        'alignedAtIso': datetime.now(timezone.utc).isoformat().replace('+00:00', 'Z'),
        **payload,
    }
    with meta_path.open('w', encoding='utf-8') as file:
        json.dump(record, file, ensure_ascii=False, indent=2)
        file.write('\n')
    return meta_path


def _list_sorted_mp4_files(camera_root: Path) -> list[Path]:
    mp4_files = [
        path
        for path in camera_root.iterdir()
        if path.is_file() and path.suffix.lower() == '.mp4'
    ]
    return sorted(mp4_files, key=lambda path: path.name)


def _ensure_session_targets_exist(session_dirs: list[Path], target_dir_name: str) -> None:
    for session_dir in session_dirs:
        (session_dir / target_dir_name).mkdir(parents=True, exist_ok=True)


def _session_has_expected_targets(
    session_dir: Path,
    target_dir_name: str,
    active_camera_rules: tuple[tuple[str, str, str], ...],
) -> bool:
    target_dir = session_dir / target_dir_name
    return all((target_dir / target_file_name).is_file() for _, _, target_file_name in active_camera_rules)


def _build_move_plan(
    session_dirs: list[Path],
    dji_raw_root: Path,
    target_dir_name: str,
    active_camera_rules: tuple[tuple[str, str, str], ...],
) -> tuple[list[PlannedMove], bool]:
    if not session_dirs:
        return [], True

    if not active_camera_rules:
        return [], True

    expected_count = len(session_dirs)
    planned_moves: list[PlannedMove] = []
    camera_mp4_files: dict[str, list[Path]] = {}

    for camera_role, input_dir_name, _target_file_name in active_camera_rules:
        camera_root = dji_raw_root / input_dir_name
        if not camera_root.is_dir():
            raise RuntimeError(f'缺少 DJI 输入目录: {path_to_text(camera_root)}')

        sorted_mp4_files = _list_sorted_mp4_files(camera_root)
        camera_mp4_files[camera_role] = sorted_mp4_files

    if all(len(sorted_mp4_files) == 0 for sorted_mp4_files in camera_mp4_files.values()):
        already_classified = all(
            _session_has_expected_targets(session_dir, target_dir_name, active_camera_rules)
            for session_dir in session_dirs
        )
        if already_classified:
            return [], True

        raise RuntimeError('未检测到可搬运的 DJI MP4，且现有 session 中的 dji_video 内容不完整。')

    for camera_role, input_dir_name, target_file_name in active_camera_rules:
        camera_root = dji_raw_root / input_dir_name
        sorted_mp4_files = camera_mp4_files[camera_role]
        if len(sorted_mp4_files) != expected_count:
            raise RuntimeError(
                f'DJI 目录 {path_to_text(camera_root)} 中的 MP4 数量为 {len(sorted_mp4_files)}，'
                f'与 data_raw session 数量 {expected_count} 不一致。'
            )

        for session_dir, source_path in zip(session_dirs, sorted_mp4_files, strict=True):
            target_path = session_dir / target_dir_name / target_file_name
            if target_path.exists():
                raise RuntimeError(f'目标文件已存在，拒绝覆盖: {path_to_text(target_path)}')

            planned_moves.append(
                PlannedMove(
                    camera_role=camera_role,
                    source_path=source_path,
                    target_path=target_path,
                )
            )

    return planned_moves, False


def _execute_move_plan(planned_moves: list[PlannedMove], dry_run: bool) -> tuple[PlannedMove, ...]:
    executed_moves: list[PlannedMove] = []

    if not dry_run:
        target_dirs = {move.target_path.parent for move in planned_moves}
        for target_dir in sorted(target_dirs, key=lambda path: path.as_posix()):
            target_dir.mkdir(parents=True, exist_ok=True)

    for move in planned_moves:
        if not dry_run:
            move.source_path.rename(move.target_path)
        executed_moves.append(move)

    return tuple(executed_moves)


def _clear_directory_contents(directory_path: Path) -> None:
    if not directory_path.is_dir():
        return
    for child_path in directory_path.iterdir():
        if child_path.is_dir():
            shutil.rmtree(child_path)
            continue
        child_path.unlink(missing_ok=True)


def _cleanup_dji_input_dirs(
    dji_raw_root: Path,
    active_camera_rules: tuple[tuple[str, str, str], ...],
    dry_run: bool,
) -> None:
    if dry_run:
        return
    for _camera_role, input_dir_name, _target_file_name in active_camera_rules:
        _clear_directory_contents(dji_raw_root / input_dir_name)


def classify_inputs(context) -> ClassifyInputsSummary:
    all_session_dirs = _list_sorted_session_dirs(context.data_raw_root)
    skipped_session_dirs = [session_dir for session_dir in all_session_dirs if is_session_offline_aligned(session_dir)]
    session_dirs = [session_dir for session_dir in all_session_dirs if not is_session_offline_aligned(session_dir)]
    active_camera_rules = get_active_dji_camera_rules(getattr(context, 'dji_cnt', None))

    planned_moves, already_classified = _build_move_plan(
        session_dirs=session_dirs,
        dji_raw_root=context.dji_raw_root,
        target_dir_name=context.session_dji_dir_name,
        active_camera_rules=active_camera_rules,
    )
    executed_moves = _execute_move_plan(planned_moves, dry_run=context.dry_run)
    if session_dirs:
        _cleanup_dji_input_dirs(
            dji_raw_root=context.dji_raw_root,
            active_camera_rules=active_camera_rules,
            dry_run=context.dry_run,
        )

    context.session_dirs = session_dirs
    context.skipped_aligned_session_dirs = skipped_session_dirs
    context.active_dji_camera_rules = active_camera_rules
    context.session_index = {
        session_dir.name: {
            'session_dir': session_dir,
            'manus_raw_dir': session_dir / 'manus_raw',
            'vive_raw_dir': session_dir / 'vive_raw',
            'core_tracker_dir': session_dir / 'core_tracker',
            'tactile_raw_dir': session_dir / 'tactile_raw',
            'sound_capture_dir': session_dir / 'sound_capture',
            'dji_video_dir': session_dir / context.session_dji_dir_name,
            'active_dji_camera_rules': active_camera_rules,
        }
        for session_dir in session_dirs
    }

    summary = ClassifyInputsSummary(
        session_count=len(session_dirs),
        planned_move_count=len(executed_moves),
        moved_files=executed_moves,
        already_classified=already_classified,
        skipped_aligned_session_count=len(skipped_session_dirs),
        skipped_aligned_sessions=tuple(session_dir.name for session_dir in skipped_session_dirs),
    )
    context.step_summaries['classify_inputs'] = summary
    return summary
