"""Direct-mode step01: match block-level long DJI videos to blockset."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import json
from pathlib import Path
import shutil
from typing import Any

from offline_common import DJI_CAMERA_RULES, path_to_text

OFFLINE_ALIGN_META_FILE_NAME = 'offline_align_meta.json'
BLOCK_META_FILE_NAME = 'block_meta.json'
BLOCK_OFFLINE_ALIGN_META_FILE_NAME = 'block_offline_align_meta.json'
BLOCK_DJI_DIR_NAME = 'block_dji'
SESSIONS_DIR_NAME = 'sessions'
RECORDING_SESSION_META_FILE_NAME = 'recording_session_meta.json'


def get_active_dji_camera_rules(active_roles: tuple[str, ...] | None) -> tuple[tuple[str, str, str], ...]:
    available_roles = {camera_role for camera_role, _, _ in DJI_CAMERA_RULES}
    if active_roles is None:
        return DJI_CAMERA_RULES

    normalized_roles = tuple(dict.fromkeys(role.strip().lower() for role in active_roles if role and role.strip()))
    invalid_roles = [role for role in normalized_roles if role not in available_roles]
    if invalid_roles:
        raise RuntimeError(f'offline.dji_roles contains invalid roles: {invalid_roles}; expected head/left/right')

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


def offline_align_meta_path(session_dir: Path) -> Path:
    return session_dir / OFFLINE_ALIGN_META_FILE_NAME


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


def _read_json_file(file_path: Path) -> dict[str, Any] | None:
    if not file_path.is_file():
        return None
    with file_path.open('r', encoding='utf-8') as file:
        payload = json.load(file)
    return payload if isinstance(payload, dict) else None


def _list_sorted_mp4_files(camera_root: Path) -> list[Path]:
    if not camera_root.is_dir():
        raise RuntimeError(f'missing DJI input directory: {path_to_text(camera_root)}')
    mp4_files = [
        path
        for path in camera_root.iterdir()
        if path.is_file() and path.suffix.lower() == '.mp4'
    ]
    return sorted(mp4_files, key=lambda path: path.name)


def _list_sorted_block_dirs(blockset_root: Path) -> list[Path]:
    return sorted(
        (
            path
            for path in blockset_root.iterdir()
            if path.is_dir() and (path / BLOCK_META_FILE_NAME).is_file()
        ),
        key=lambda path: path.name,
    )


def _list_sorted_session_dirs(block_dir: Path) -> list[Path]:
    sessions_root = block_dir / SESSIONS_DIR_NAME
    if not sessions_root.is_dir():
        return []
    session_dirs: list[Path] = []
    for path in sorted((path for path in sessions_root.iterdir() if path.is_dir()), key=lambda path: path.name):
        failed_marker_index = path.name.find('_failed_')
        if failed_marker_index >= 0:
            target_path = path.with_name(path.name[:failed_marker_index])
            if target_path.exists():
                raise RuntimeError(
                    f'cannot remove failed label because target session already exists: '
                    f'{path_to_text(path)} -> {path_to_text(target_path)}'
                )
            shutil.move(str(path), str(target_path))
            path = target_path
        session_dirs.append(path)
    return sorted(session_dirs, key=lambda path: path.name)


def _is_block_offline_aligned(block_dir: Path) -> bool:
    return (block_dir / BLOCK_OFFLINE_ALIGN_META_FILE_NAME).is_file()


def _block_dji_video_paths(
    block_dir: Path,
    active_camera_rules: tuple[tuple[str, str, str], ...],
) -> dict[str, Path]:
    block_dji_dir = block_dir / BLOCK_DJI_DIR_NAME
    return {
        camera_role: block_dji_dir / target_file_name
        for camera_role, _input_dir_name, target_file_name in active_camera_rules
    }


def _block_has_expected_dji(
    block_dir: Path,
    active_camera_rules: tuple[tuple[str, str, str], ...],
) -> bool:
    return all(path.is_file() for path in _block_dji_video_paths(block_dir, active_camera_rules).values())


def _build_move_plan(
    block_dirs: list[Path],
    blockdji_root: Path,
    active_camera_rules: tuple[tuple[str, str, str], ...],
) -> list[PlannedMove]:
    if not active_camera_rules:
        return []

    pending_blocks = [
        block_dir
        for block_dir in block_dirs
        if not _block_has_expected_dji(block_dir, active_camera_rules)
    ]
    expected_count = len(pending_blocks)
    planned_moves: list[PlannedMove] = []

    for camera_role, input_dir_name, target_file_name in active_camera_rules:
        camera_root = blockdji_root / input_dir_name
        mp4_files = _list_sorted_mp4_files(camera_root)
        if len(mp4_files) != expected_count:
            raise RuntimeError(
                f'DJI MP4 count mismatch for {path_to_text(camera_root)}: '
                f'files={len(mp4_files)}, pending_blocks={expected_count}'
            )

        for block_dir, source_path in zip(pending_blocks, mp4_files, strict=True):
            target_path = block_dir / BLOCK_DJI_DIR_NAME / target_file_name
            if target_path.exists():
                raise RuntimeError(f'target DJI video already exists, refusing overwrite: {path_to_text(target_path)}')
            planned_moves.append(
                PlannedMove(
                    camera_role=camera_role,
                    source_path=source_path,
                    target_path=target_path,
                )
            )

    return planned_moves


def _execute_move_plan(planned_moves: list[PlannedMove], dry_run: bool) -> tuple[PlannedMove, ...]:
    if dry_run:
        return tuple(planned_moves)

    target_dirs = {move.target_path.parent for move in planned_moves}
    for target_dir in sorted(target_dirs, key=lambda path: path.as_posix()):
        target_dir.mkdir(parents=True, exist_ok=True)

    for move in planned_moves:
        shutil.move(str(move.source_path), str(move.target_path))

    return tuple(planned_moves)


def _session_entry(
    block_id: str,
    block_dir: Path,
    block_meta: dict[str, Any],
    session_dir: Path,
    active_camera_rules: tuple[tuple[str, str, str], ...],
) -> dict[str, Any]:
    recording_meta = _read_json_file(session_dir / RECORDING_SESSION_META_FILE_NAME)
    manual_fail = bool(recording_meta and (recording_meta.get('fail') or recording_meta.get('failed')))
    return {
        'session_dir': session_dir,
        'output_session_id': session_dir.name,
        'block_id': block_id,
        'block_dir': block_dir,
        'block_meta': block_meta,
        'block_dji_dir': block_dir / BLOCK_DJI_DIR_NAME,
        'block_dji_video_paths': _block_dji_video_paths(block_dir, active_camera_rules),
        'recording_session_meta': recording_meta,
        'manual_fail': manual_fail,
        'manus_raw_dir': session_dir / 'manus_raw',
        'vive_raw_dir': session_dir / 'vive_raw',
        'core_tracker_dir': session_dir / 'core_tracker',
        'tactile_raw_dir': session_dir / 'tactile_raw',
        'sound_capture_dir': session_dir / 'sound_capture',
        'dji_video_dir': session_dir / 'dji_video',
        'active_dji_camera_rules': active_camera_rules,
    }


def classify_inputs(context) -> ClassifyInputsSummary:
    blockset_root = Path(getattr(context, 'blockset_root', None) or context.data_raw_root)
    blockdji_root = Path(getattr(context, 'blockdji_root', None) or context.dji_raw_root)
    active_camera_rules = get_active_dji_camera_rules(getattr(context, 'dji_cnt', None))

    all_block_dirs = _list_sorted_block_dirs(blockset_root)
    skipped_block_dirs = [block_dir for block_dir in all_block_dirs if _is_block_offline_aligned(block_dir)]
    block_dirs = [block_dir for block_dir in all_block_dirs if not _is_block_offline_aligned(block_dir)]
    planned_moves = _build_move_plan(block_dirs, blockdji_root, active_camera_rules)
    moved_files = _execute_move_plan(planned_moves, bool(context.dry_run))

    block_index: dict[str, dict[str, Any]] = {}
    session_index: dict[str, dict[str, Any]] = {}
    session_dirs: list[Path] = []
    duplicate_session_ids: set[str] = set()

    for block_dir in block_dirs:
        block_meta_path = block_dir / BLOCK_META_FILE_NAME
        block_meta = _read_json_file(block_meta_path) or {}
        block_id = str(block_meta.get('blockId') or block_dir.name)
        block_session_dirs = _list_sorted_session_dirs(block_dir)
        session_ids: list[str] = []

        for session_dir in block_session_dirs:
            session_id = session_dir.name
            if session_id in session_index:
                duplicate_session_ids.add(session_id)
                continue
            session_ids.append(session_id)
            session_dirs.append(session_dir)
            session_index[session_id] = _session_entry(
                block_id=block_id,
                block_dir=block_dir,
                block_meta=block_meta,
                session_dir=session_dir,
                active_camera_rules=active_camera_rules,
            )

        block_index[block_id] = {
            'block_id': block_id,
            'block_dir': block_dir,
            'block_meta_path': block_meta_path,
            'block_meta': block_meta,
            'sessions_dir': block_dir / SESSIONS_DIR_NAME,
            'session_ids': tuple(session_ids),
            'session_dirs': tuple(block_session_dirs),
            'block_dji_dir': block_dir / BLOCK_DJI_DIR_NAME,
            'block_dji_video_paths': _block_dji_video_paths(block_dir, active_camera_rules),
        }

    if duplicate_session_ids:
        raise RuntimeError(f'duplicate session ids across blocks: {sorted(duplicate_session_ids)}')

    if active_camera_rules and not context.dry_run:
        for session_entry in session_index.values():
            Path(session_entry['dji_video_dir']).mkdir(parents=True, exist_ok=True)

    context.block_index = block_index
    context.session_dirs = session_dirs
    context.skipped_aligned_session_dirs = skipped_block_dirs
    context.active_dji_camera_rules = active_camera_rules
    context.continuous_dji_video_paths = {}
    context.session_index = session_index

    summary = ClassifyInputsSummary(
        session_count=len(session_dirs),
        planned_move_count=len(planned_moves),
        moved_files=moved_files,
        already_classified=bool(block_dirs) and not planned_moves,
        skipped_aligned_session_count=len(skipped_block_dirs),
        skipped_aligned_sessions=tuple(block_dir.name for block_dir in skipped_block_dirs),
    )
    context.step_summaries['classify_inputs'] = summary
    return summary
