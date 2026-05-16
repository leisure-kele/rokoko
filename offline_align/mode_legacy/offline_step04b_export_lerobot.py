"""Offline alignment step04b: export aligned sessions as a LeRobot dataset."""
from __future__ import annotations

import json
import math
import re
import inspect
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Iterable

import numpy as np

from offline_common import (
    FRAME_TIMESTAMP_FILE_NAMES,
    MANUS_HANDS,
    TACTILE_HANDS,
    VIVE_ROLES,
    path_to_text,
    run_command as _run_command,
)
from offline_config import get_config_value, require_config_value
from offline_step04a_resample_and_store import (
    DjiExportSummary,
    DjiMappedFrame,
    EPSILON_NS,
    ResampleStoreBatchSummary,
    SessionResampleStoreSummary,
    _context_discard_tail_seconds,
    _context_master_timeline_fps,
    _iter_video_jpeg_frames,
    _load_optional_dji_overlap_records,
    _load_required_non_dji_streams,
    _locate_bounds,
    _resolve_ffmpeg_path,
    _resample_manus,
    _resample_tactile,
    _resample_vive,
)

DATA_LEROBOT_DIR_NAME = 'data_lerobot'
ROBOT_TYPE = 'x_glove'
ACTION_LOOKAHEAD_K = 2
TACTILE_PRESSURE_LENGTH = 256
VIDEO_CODEC = 'auto'
STREAMING_ENCODING = True
ENCODER_QUEUE_MAXSIZE = 180
ENCODER_THREADS = None
DEFAULT_CHUNKS_SIZE = 100
DEFAULT_DATA_FILES_SIZE_IN_MB = 256
DEFAULT_VIDEO_FILES_SIZE_IN_MB = 512
DEFAULT_METADATA_BUFFER_SIZE = 20

MANUS_BONE_NAMES = (
    'hand',
    'thumb_metacarpal',
    'thumb_proximal',
    'thumb_distal',
    'thumb_tip',
    'index_metacarpal',
    'index_proximal',
    'index_intermediate',
    'index_distal',
    'index_tip',
    'middle_metacarpal',
    'middle_proximal',
    'middle_intermediate',
    'middle_distal',
    'middle_tip',
    'ring_metacarpal',
    'ring_proximal',
    'ring_intermediate',
    'ring_distal',
    'ring_tip',
    'pinky_metacarpal',
    'pinky_proximal',
    'pinky_intermediate',
    'pinky_distal',
    'pinky_tip',
)

VALID_NAMES = (
    'has_vive_left_wrist',
    'has_vive_right_wrist',
    'has_vive_head',
    'has_manus_left',
    'has_manus_right',
    'has_tactile_left',
    'has_tactile_right',
    'has_dji_all',
)


@dataclass(frozen=True)
class ResampledSessionPayload:
    session_id: str
    session_entry: dict[str, Any]
    master_timeline_fps: float
    tick1_ns: float
    tick_period_ns: float
    frame_count: int
    missing_streams: tuple[str, ...]
    active_dji_camera_rules: tuple[tuple[str, str, str], ...]
    dji_overlap_records: dict[str, tuple[list[DjiMappedFrame], tuple[DjiMappedFrame, ...]]]
    tactile_export: dict[str, list[dict[str, Any]]]
    manus_lines: list[dict[str, Any]]
    vive_lines: list[dict[str, Any]]
    sync_rows: list[dict[str, Any]]


@dataclass(frozen=True)
class PreparedEpisode:
    payload: ResampledSessionPayload
    states: np.ndarray
    actions: np.ndarray
    absolute_actions: np.ndarray
    tactile_left: np.ndarray
    tactile_right: np.ndarray
    valid: np.ndarray
    image_shapes: dict[str, tuple[int, int, int]]


@dataclass(frozen=True)
class LeRobotStorageConfig:
    chunks_size: int
    data_files_size_in_mb: int
    video_files_size_in_mb: int
    metadata_buffer_size: int


def _resolve_task_name() -> str:
    value = require_config_value('offline.lerobot.task_name')
    text = str(value).strip()
    if not text:
        raise RuntimeError('offline.lerobot.task_name must not be empty')
    return text


def _positive_int_config(path: str, default: int) -> int:
    value = get_config_value(path)
    if value is None or value == '':
        return default
    try:
        parsed = int(value)
    except (TypeError, ValueError) as exc:
        raise RuntimeError(f'{path} must be a positive integer') from exc
    if parsed <= 0:
        raise RuntimeError(f'{path} must be a positive integer')
    return parsed


def _resolve_storage_config() -> LeRobotStorageConfig:
    return LeRobotStorageConfig(
        chunks_size=_positive_int_config('offline.lerobot.chunks_size', DEFAULT_CHUNKS_SIZE),
        data_files_size_in_mb=_positive_int_config(
            'offline.lerobot.data_files_size_in_mb',
            DEFAULT_DATA_FILES_SIZE_IN_MB,
        ),
        video_files_size_in_mb=_positive_int_config(
            'offline.lerobot.video_files_size_in_mb',
            DEFAULT_VIDEO_FILES_SIZE_IN_MB,
        ),
        metadata_buffer_size=_positive_int_config(
            'offline.lerobot.metadata_buffer_size',
            DEFAULT_METADATA_BUFFER_SIZE,
        ),
    )


def _task_dir_name(task_name: str) -> str:
    normalized = re.sub(r'[^A-Za-z0-9_.-]+', '_', task_name).strip('._-')
    return normalized or 'x_glove'


def _repo_id(task_dir_name: str) -> str:
    return f'local/{task_dir_name}'


def _active_camera_roles(payload: ResampledSessionPayload) -> tuple[str, ...]:
    return tuple(camera_role for camera_role, _, _ in payload.active_dji_camera_rules)


def _camera_key(camera_role: str) -> str:
    return f'observation.images.{camera_role}'


def _decode_jpeg_rgb(jpeg_bytes: bytes) -> np.ndarray:
    try:
        import cv2
    except ImportError as exc:
        raise RuntimeError('opencv-python is required for lerobot DJI image decoding') from exc

    encoded = np.frombuffer(jpeg_bytes, dtype=np.uint8)
    image_bgr = cv2.imdecode(encoded, cv2.IMREAD_COLOR)
    if image_bgr is None:
        raise RuntimeError('failed to decode DJI JPEG frame')
    return cv2.cvtColor(image_bgr, cv2.COLOR_BGR2RGB)


def _probe_video_shape(video_path: Path, ffmpeg_path: str) -> tuple[int, int, int] | None:
    if not video_path.is_file():
        return None
    for jpeg_bytes in _iter_video_jpeg_frames(video_path, ffmpeg_path):
        image = _decode_jpeg_rgb(jpeg_bytes)
        return tuple(int(value) for value in image.shape)
    return None


def _session_camera_video_path(payload: ResampledSessionPayload, camera_role: str) -> Path | None:
    for role, _, file_name in payload.active_dji_camera_rules:
        if role == camera_role:
            return payload.session_entry['dji_video_dir'] / file_name
    return None


def _iter_selected_camera_images(
    payload: ResampledSessionPayload,
    camera_role: str,
    ffmpeg_path: str,
) -> Iterable[np.ndarray]:
    all_records, overlap_records = payload.dji_overlap_records[camera_role]
    if not overlap_records:
        return

    source_video_path_text = overlap_records[0].source_video_path
    if not source_video_path_text:
        raise RuntimeError(f'DJI {camera_role} missing sourceVideoPath, cannot export LeRobot video')
    source_video_path = Path(source_video_path_text)
    if not source_video_path.is_file():
        raise RuntimeError(f'DJI {camera_role} source video missing: {path_to_text(source_video_path)}')

    selected_by_source_index = {
        mapped_frame.source_order_index: output_index
        for output_index, mapped_frame in enumerate(overlap_records)
    }
    if len(selected_by_source_index) != len(overlap_records):
        raise RuntimeError(f'DJI {camera_role} contains duplicate selected source frame indices')

    extracted_frame_count = 0
    exported_frame_count = 0
    previous_output_index = -1
    for source_order_index, jpeg_bytes in enumerate(_iter_video_jpeg_frames(source_video_path, ffmpeg_path)):
        extracted_frame_count += 1
        output_index = selected_by_source_index.get(source_order_index)
        if output_index is None:
            continue
        if output_index <= previous_output_index:
            raise RuntimeError(f'DJI {camera_role} selected frames are not in output order')
        if output_index != exported_frame_count:
            raise RuntimeError(
                f'DJI {camera_role} selected frames are not contiguous in output order: '
                f'next={output_index}, expected={exported_frame_count}'
            )
        previous_output_index = output_index
        exported_frame_count += 1
        yield _decode_jpeg_rgb(jpeg_bytes)

    if extracted_frame_count != len(all_records):
        raise RuntimeError(
            f'DJI {camera_role} extracted frame count differs from master timeline records: '
            f'extracted={extracted_frame_count}, expected={len(all_records)}'
        )
    if exported_frame_count != len(overlap_records):
        raise RuntimeError(
            f'DJI {camera_role} exported frame count differs from selected records: '
            f'exported={exported_frame_count}, expected={len(overlap_records)}'
        )


def _iter_black_frames(shape: tuple[int, int, int], frame_count: int) -> Iterable[np.ndarray]:
    black_frame = np.zeros(shape, dtype=np.uint8)
    for _ in range(frame_count):
        yield black_frame.copy()


def _numeric_vector(values: Any, expected_length: int) -> list[float]:
    if not isinstance(values, (list, tuple)):
        return [0.0] * expected_length
    result: list[float] = []
    for value in values[:expected_length]:
        result.append(float(value) if isinstance(value, (int, float)) else 0.0)
    if len(result) < expected_length:
        result.extend([0.0] * (expected_length - len(result)))
    return result


def _dict_xyz(record: Any) -> list[float]:
    if not isinstance(record, dict):
        return [0.0, 0.0, 0.0]
    return [
        float(record.get(key, 0.0)) if isinstance(record.get(key), (int, float)) else 0.0
        for key in ('x', 'y', 'z')
    ]


def _dict_xyzw(record: Any) -> list[float]:
    if not isinstance(record, dict):
        return [0.0, 0.0, 0.0, 0.0]
    return [
        float(record.get(key, 0.0)) if isinstance(record.get(key), (int, float)) else 0.0
        for key in ('x', 'y', 'z', 'w')
    ]


def _canonical_bone_name(hand: str, name: Any) -> str:
    text = str(name or '').strip().lower()
    prefix = 'l_' if hand == 'left' else 'r_'
    if text.startswith(prefix):
        text = text[len(prefix):]
    return text


def _state_names_and_layout() -> tuple[list[str], list[tuple[str, int]]]:
    names: list[str] = []
    layout: list[tuple[str, int]] = []

    def add_xyz(prefix: str) -> None:
        for axis in ('x', 'y', 'z'):
            layout.append(('xyz', len(names)))
            names.append(f'{prefix}.{axis}')

    def add_quat(prefix: str) -> None:
        for axis in ('qx', 'qy', 'qz', 'qw'):
            layout.append(('quat', len(names)))
            names.append(f'{prefix}.{axis}')

    for role in VIVE_ROLES:
        add_xyz(f'vive.{role}.position')
        add_quat(f'vive.{role}.orientation')
    for hand in MANUS_HANDS:
        for bone_name in MANUS_BONE_NAMES:
            add_xyz(f'manus.{hand}.{bone_name}.pos')
            add_quat(f'manus.{hand}.{bone_name}.rot')
    return names, layout


STATE_NAMES, STATE_LAYOUT = _state_names_and_layout()
STATE_VECTOR_LENGTH = len(STATE_NAMES)


def _flatten_state(manus_record: dict[str, Any], vive_record: dict[str, Any]) -> np.ndarray:
    values: list[float] = []
    roles = vive_record.get('roles') if isinstance(vive_record.get('roles'), dict) else {}
    for role in VIVE_ROLES:
        role_record = roles.get(role) if isinstance(roles, dict) else None
        if isinstance(role_record, dict):
            values.extend(_dict_xyz(role_record.get('position')))
            values.extend(_dict_xyzw(role_record.get('orientation')))
        else:
            values.extend([0.0] * 7)

    hands = manus_record.get('hands') if isinstance(manus_record.get('hands'), dict) else {}
    for hand in MANUS_HANDS:
        hand_record = hands.get(hand) if isinstance(hands, dict) else None
        bone_map: dict[str, dict[str, Any]] = {}
        if isinstance(hand_record, dict) and isinstance(hand_record.get('bones'), list):
            for bone in hand_record['bones']:
                if isinstance(bone, dict):
                    bone_map[_canonical_bone_name(hand, bone.get('name'))] = bone
        for bone_name in MANUS_BONE_NAMES:
            bone = bone_map.get(bone_name)
            if isinstance(bone, dict):
                values.extend(_numeric_vector(bone.get('pos'), 3))
                values.extend(_numeric_vector(bone.get('rot'), 4))
            else:
                values.extend([0.0] * 7)
    return np.asarray(values, dtype=np.float32)


def _normalize_quat(q: np.ndarray) -> np.ndarray | None:
    norm = float(np.linalg.norm(q))
    if norm <= 1e-12:
        return None
    return q / norm


def _quat_inverse(q: np.ndarray) -> np.ndarray:
    return np.asarray([-q[0], -q[1], -q[2], q[3]], dtype=np.float64)


def _quat_multiply(q1: np.ndarray, q2: np.ndarray) -> np.ndarray:
    x1, y1, z1, w1 = q1
    x2, y2, z2, w2 = q2
    return np.asarray(
        [
            w1 * x2 + x1 * w2 + y1 * z2 - z1 * y2,
            w1 * y2 - x1 * z2 + y1 * w2 + z1 * x2,
            w1 * z2 + x1 * y2 - y1 * x2 + z1 * w2,
            w1 * w2 - x1 * x2 - y1 * y2 - z1 * z2,
        ],
        dtype=np.float64,
    )


def _relative_action_state(current: np.ndarray, future: np.ndarray) -> np.ndarray:
    action = np.zeros_like(current, dtype=np.float32)
    index = 0
    while index < len(STATE_LAYOUT):
        kind, start = STATE_LAYOUT[index]
        if kind == 'xyz':
            action[start] = future[start] - current[start]
            index += 1
            continue
        quat_indices = [STATE_LAYOUT[index + offset][1] for offset in range(4)]
        q_current = _normalize_quat(current[quat_indices].astype(np.float64))
        q_future = _normalize_quat(future[quat_indices].astype(np.float64))
        if q_current is not None and q_future is not None:
            q_relative = _quat_multiply(q_future, _quat_inverse(q_current))
            q_relative = _normalize_quat(q_relative)
            if q_relative is not None:
                action[quat_indices] = q_relative.astype(np.float32)
        index += 4
    return action


def _build_resampled_payload(
    context: Any,
    session_result: Any,
) -> tuple[SessionResampleStoreSummary | None, ResampledSessionPayload | None]:
    session_id = session_result.session_id
    master_timeline_fps = _context_master_timeline_fps(context)
    session_entry = (getattr(context, 'session_index', {}) or {}).get(session_id)
    if not session_entry:
        return (
            SessionResampleStoreSummary(
                session_id=session_id,
                status='failed',
                message='session_index missing this session, cannot export',
                data_index=None,
                output_dir_path=None,
                frame_count=0,
                sync_csv_path=None,
                info_jsonl_path=None,
                missing_required_streams=tuple(),
                dji_exports=tuple(),
            ),
            None,
        )

    non_dji_streams, missing_required_streams = _load_required_non_dji_streams(session_entry)
    if session_result.status != 'success':
        return (
            SessionResampleStoreSummary(
                session_id=session_id,
                status='failed',
                message=f'master timeline unavailable: {session_result.message}',
                data_index=None,
                output_dir_path=None,
                frame_count=0,
                sync_csv_path=None,
                info_jsonl_path=None,
                missing_required_streams=missing_required_streams,
                dji_exports=tuple(),
            ),
            None,
        )

    if not non_dji_streams:
        return (
            SessionResampleStoreSummary(
                session_id=session_id,
                status='failed',
                message='no valid manus/vive/tactile streams',
                data_index=None,
                output_dir_path=None,
                frame_count=0,
                sync_csv_path=None,
                info_jsonl_path=None,
                missing_required_streams=missing_required_streams,
                dji_exports=tuple(),
            ),
            None,
        )

    tick1_ns = getattr(session_result, 'tick1_ns', None)
    tick_period_ns = float(getattr(session_result, 'tick_period_ns', 1e9 / master_timeline_fps))
    if tick1_ns is None:
        return (
            SessionResampleStoreSummary(
                session_id=session_id,
                status='failed',
                message='master timeline missing tick1_ns',
                data_index=None,
                output_dir_path=None,
                frame_count=0,
                sync_csv_path=None,
                info_jsonl_path=None,
                missing_required_streams=tuple(),
                dji_exports=tuple(),
            ),
            None,
        )

    non_dji_last_time_ns = min(records[-1].pc_monotonic_ns for records in non_dji_streams.values())
    if non_dji_last_time_ns < tick1_ns - EPSILON_NS:
        return (
            SessionResampleStoreSummary(
                session_id=session_id,
                status='failed',
                message='tick1 already exceeds shortest non-dji stream',
                data_index=None,
                output_dir_path=None,
                frame_count=0,
                sync_csv_path=None,
                info_jsonl_path=None,
                missing_required_streams=tuple(),
                dji_exports=tuple(),
            ),
            None,
        )

    full_frame_count = int(math.floor(((non_dji_last_time_ns - tick1_ns) / tick_period_ns) + 1e-9)) + 1
    if full_frame_count <= 0:
        return (
            SessionResampleStoreSummary(
                session_id=session_id,
                status='failed',
                message='master timeline has no valid frame after convergence',
                data_index=None,
                output_dir_path=None,
                frame_count=0,
                sync_csv_path=None,
                info_jsonl_path=None,
                missing_required_streams=tuple(),
                dji_exports=tuple(),
            ),
            None,
        )

    discard_tail_seconds = _context_discard_tail_seconds(context)
    discard_tail_frame_count = 0
    if discard_tail_seconds > 0.0:
        session_duration_s = full_frame_count / master_timeline_fps
        if discard_tail_seconds > session_duration_s:
            return (
                SessionResampleStoreSummary(
                    session_id=session_id,
                    status='failed',
                    message=(
                        'discard_tail_seconds exceeds session duration: '
                        f'discard={discard_tail_seconds:.6f}s, session={session_duration_s:.6f}s'
                    ),
                    data_index=None,
                    output_dir_path=None,
                    frame_count=full_frame_count,
                    sync_csv_path=None,
                    info_jsonl_path=None,
                    missing_required_streams=missing_required_streams,
                    dji_exports=tuple(),
                ),
                None,
            )

        discard_tail_frame_count = int(math.ceil((discard_tail_seconds * master_timeline_fps) - 1e-9))
        if discard_tail_frame_count >= full_frame_count:
            return (
                SessionResampleStoreSummary(
                    session_id=session_id,
                    status='failed',
                    message=(
                        'discard_tail_seconds removes all frames: '
                        f'discard={discard_tail_seconds:.6f}s, frames={full_frame_count}'
                    ),
                    data_index=None,
                    output_dir_path=None,
                    frame_count=full_frame_count,
                    sync_csv_path=None,
                    info_jsonl_path=None,
                    missing_required_streams=missing_required_streams,
                    dji_exports=tuple(),
                ),
                None,
            )

    frame_count = full_frame_count - discard_tail_frame_count
    active_dji_camera_rules = tuple(session_entry.get('active_dji_camera_rules') or ())
    dji_overlap_records, missing_dji_streams = _load_optional_dji_overlap_records(
        session_entry,
        active_dji_camera_rules,
        frame_count,
    )
    missing_streams = tuple(missing_required_streams + missing_dji_streams)

    tactile_export: dict[str, list[dict[str, Any]]] = {
        hand: [] for hand in TACTILE_HANDS if f'tactile:{hand}' in non_dji_streams
    }
    manus_lines: list[dict[str, Any]] = []
    vive_lines: list[dict[str, Any]] = []
    sync_rows: list[dict[str, Any]] = []
    cursors = {stream_name: 0 for stream_name in non_dji_streams}

    for frame_index in range(frame_count):
        tick_abs_ns = float(tick1_ns + frame_index * tick_period_ns)
        tick_norm_ns = float(frame_index * tick_period_ns)
        sync_row: dict[str, Any] = {
            'frameIndex': frame_index,
            'pcTimeNs': tick_norm_ns,
        }
        manus_record = {
            'frameIndex': frame_index,
            'pcTimeNs': tick_norm_ns,
            'hands': {},
        }
        vive_record = {
            'frameIndex': frame_index,
            'pcTimeNs': tick_norm_ns,
            'roles': {},
        }

        for hand in TACTILE_HANDS:
            stream_name = f'tactile:{hand}'
            if stream_name not in non_dji_streams:
                continue
            cursor, bounds = _locate_bounds(non_dji_streams[stream_name], cursors[stream_name], tick_abs_ns)
            cursors[stream_name] = cursor
            if bounds is None:
                raise RuntimeError(f'tactile {hand} cannot continue interpolation at frame={frame_index}')
            pressure, metadata = _resample_tactile(bounds)
            tactile_export[hand].append(
                {
                    'pc_time_ns': tick_norm_ns,
                    'pressure': pressure,
                    'metadata': metadata,
                }
            )
            prefix = f'tactile_{hand}'
            sync_row[f'{prefix}_prev_raw_index'] = metadata['previousRawIndex']
            sync_row[f'{prefix}_next_raw_index'] = metadata['followingRawIndex']
            sync_row[f'{prefix}_prev_pc_monotonic_ns'] = metadata['previousPcMonotonicNs']
            sync_row[f'{prefix}_next_pc_monotonic_ns'] = metadata['followingPcMonotonicNs']
            sync_row[f'{prefix}_interpolation_alpha'] = metadata['interpolationAlpha']
            sync_row[f'{prefix}_is_exact'] = int(metadata['isExact'])

        for hand in MANUS_HANDS:
            stream_name = f'manus:{hand}'
            if stream_name not in non_dji_streams:
                continue
            cursor, bounds = _locate_bounds(non_dji_streams[stream_name], cursors[stream_name], tick_abs_ns)
            cursors[stream_name] = cursor
            if bounds is None:
                raise RuntimeError(f'manus {hand} cannot continue interpolation at frame={frame_index}')
            hand_record = _resample_manus(bounds, hand)
            manus_record['hands'][hand] = hand_record
            prefix = f'manus_{hand}'
            sync_row[f'{prefix}_prev_raw_index'] = hand_record['sourcePrevRawIndex']
            sync_row[f'{prefix}_next_raw_index'] = hand_record['sourceNextRawIndex']
            sync_row[f'{prefix}_prev_pc_monotonic_ns'] = hand_record['sourcePrevPcMonotonicNs']
            sync_row[f'{prefix}_next_pc_monotonic_ns'] = hand_record['sourceNextPcMonotonicNs']
            sync_row[f'{prefix}_interpolation_alpha'] = hand_record['interpolationAlpha']
            sync_row[f'{prefix}_is_exact'] = int(hand_record['isExact'])
        manus_lines.append(manus_record)

        for role in VIVE_ROLES:
            stream_name = f'vive:{role}'
            if stream_name not in non_dji_streams:
                continue
            cursor, bounds = _locate_bounds(non_dji_streams[stream_name], cursors[stream_name], tick_abs_ns)
            cursors[stream_name] = cursor
            if bounds is None:
                raise RuntimeError(f'vive {role} cannot continue interpolation at frame={frame_index}')
            role_record = _resample_vive(bounds, role)
            vive_record['roles'][role] = role_record
            prefix = f'vive_{role}'
            sync_row[f'{prefix}_prev_raw_index'] = role_record['sourcePrevRawIndex']
            sync_row[f'{prefix}_next_raw_index'] = role_record['sourceNextRawIndex']
            sync_row[f'{prefix}_prev_pc_monotonic_ns'] = role_record['sourcePrevPcMonotonicNs']
            sync_row[f'{prefix}_next_pc_monotonic_ns'] = role_record['sourceNextPcMonotonicNs']
            sync_row[f'{prefix}_interpolation_alpha'] = role_record['interpolationAlpha']
            sync_row[f'{prefix}_is_exact'] = int(role_record['isExact'])
        vive_lines.append(vive_record)

        for camera_role in FRAME_TIMESTAMP_FILE_NAMES:
            prefix = f'dji_{camera_role}'
            if camera_role in dji_overlap_records:
                _, overlap_records = dji_overlap_records[camera_role]
                mapped_frame = overlap_records[frame_index]
                sync_row[f'{prefix}_frame_index'] = mapped_frame.frame_index
                sync_row[f'{prefix}_source_pc_monotonic_ns'] = mapped_frame.original_pc_monotonic_ns
                sync_row[f'{prefix}_snap_error_ns'] = mapped_frame.snap_error_ns
            else:
                sync_row[f'{prefix}_frame_index'] = ''
                sync_row[f'{prefix}_source_pc_monotonic_ns'] = ''
                sync_row[f'{prefix}_snap_error_ns'] = ''
        sync_rows.append(sync_row)

    return (
        None,
        ResampledSessionPayload(
            session_id=session_id,
            session_entry=session_entry,
            master_timeline_fps=master_timeline_fps,
            tick1_ns=float(tick1_ns),
            tick_period_ns=tick_period_ns,
            frame_count=frame_count,
            missing_streams=missing_streams,
            active_dji_camera_rules=active_dji_camera_rules,
            dji_overlap_records=dji_overlap_records,
            tactile_export=tactile_export,
            manus_lines=manus_lines,
            vive_lines=vive_lines,
            sync_rows=sync_rows,
        ),
    )


def _build_state_arrays(payload: ResampledSessionPayload) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
    states = np.zeros((payload.frame_count, STATE_VECTOR_LENGTH), dtype=np.float32)
    tactile_left = np.zeros((payload.frame_count, TACTILE_PRESSURE_LENGTH), dtype=np.float32)
    tactile_right = np.zeros((payload.frame_count, TACTILE_PRESSURE_LENGTH), dtype=np.float32)
    valid = np.zeros((payload.frame_count, len(VALID_NAMES)), dtype=np.float32)

    for frame_index in range(payload.frame_count):
        states[frame_index] = _flatten_state(payload.manus_lines[frame_index], payload.vive_lines[frame_index])
        if 'left' in payload.tactile_export:
            tactile_left[frame_index] = payload.tactile_export['left'][frame_index]['pressure']
        if 'right' in payload.tactile_export:
            tactile_right[frame_index] = payload.tactile_export['right'][frame_index]['pressure']

        roles = payload.vive_lines[frame_index].get('roles', {})
        hands = payload.manus_lines[frame_index].get('hands', {})
        valid[frame_index] = np.asarray(
            [
                1.0 if isinstance(roles, dict) and 'left_wrist' in roles else 0.0,
                1.0 if isinstance(roles, dict) and 'right_wrist' in roles else 0.0,
                1.0 if isinstance(roles, dict) and 'head' in roles else 0.0,
                1.0 if isinstance(hands, dict) and 'left' in hands else 0.0,
                1.0 if isinstance(hands, dict) and 'right' in hands else 0.0,
                1.0 if 'left' in payload.tactile_export else 0.0,
                1.0 if 'right' in payload.tactile_export else 0.0,
                1.0 if all(role in payload.dji_overlap_records for role in _active_camera_roles(payload)) else 0.0,
            ],
            dtype=np.float32,
        )
    return states, tactile_left, tactile_right, valid


def _build_actions(states: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    actions = np.zeros_like(states, dtype=np.float32)
    absolute_actions = np.zeros_like(states, dtype=np.float32)
    frame_count = int(states.shape[0])
    for frame_index in range(frame_count):
        target_index = min(frame_index + ACTION_LOOKAHEAD_K, frame_count - 1)
        current = states[frame_index]
        future = states[target_index]
        actions[frame_index] = _relative_action_state(current, future)
        absolute_actions[frame_index] = future
    return actions, absolute_actions


def _prepare_episode(
    payload: ResampledSessionPayload,
    ffmpeg_path: str | None,
    expected_image_shapes: dict[str, tuple[int, int, int]] | None,
) -> PreparedEpisode:
    states, tactile_left, tactile_right, valid = _build_state_arrays(payload)
    actions, absolute_actions = _build_actions(states)
    camera_roles = _active_camera_roles(payload)
    image_shapes: dict[str, tuple[int, int, int]] = {}

    if camera_roles and not ffmpeg_path:
        raise RuntimeError('missing ffmpeg path for lerobot DJI video export')

    inferred_shape: tuple[int, int, int] | None = None
    for camera_role in camera_roles:
        key = _camera_key(camera_role)
        expected_shape = (expected_image_shapes or {}).get(key)
        if expected_shape is not None:
            image_shapes[key] = expected_shape
            inferred_shape = inferred_shape or expected_shape
            continue

        video_path = _session_camera_video_path(payload, camera_role)
        probed_shape = _probe_video_shape(video_path, ffmpeg_path or 'ffmpeg') if video_path is not None else None
        if probed_shape is not None:
            image_shapes[key] = probed_shape
            inferred_shape = inferred_shape or probed_shape
            continue

        if inferred_shape is None:
            raise RuntimeError(f'DJI {camera_role} missing and no video shape could be inferred')
        image_shapes[key] = inferred_shape

    for key, expected_shape in (expected_image_shapes or {}).items():
        if key not in image_shapes:
            image_shapes[key] = expected_shape

    return PreparedEpisode(
        payload=payload,
        states=states,
        actions=actions,
        absolute_actions=absolute_actions,
        tactile_left=tactile_left,
        tactile_right=tactile_right,
        valid=valid,
        image_shapes=image_shapes,
    )


def _features_for_image_shapes(image_shapes: dict[str, tuple[int, int, int]]) -> dict[str, dict[str, Any]]:
    features: dict[str, dict[str, Any]] = {
        'observation.state': {
            'dtype': 'float32',
            'shape': (STATE_VECTOR_LENGTH,),
            'names': STATE_NAMES,
        },
        'observation.tactile.left': {
            'dtype': 'float32',
            'shape': (TACTILE_PRESSURE_LENGTH,),
            'names': [f'pressure_{index}' for index in range(TACTILE_PRESSURE_LENGTH)],
        },
        'observation.tactile.right': {
            'dtype': 'float32',
            'shape': (TACTILE_PRESSURE_LENGTH,),
            'names': [f'pressure_{index}' for index in range(TACTILE_PRESSURE_LENGTH)],
        },
        'observation.valid': {
            'dtype': 'float32',
            'shape': (len(VALID_NAMES),),
            'names': list(VALID_NAMES),
        },
        'action': {
            'dtype': 'float32',
            'shape': (STATE_VECTOR_LENGTH,),
            'names': STATE_NAMES,
        },
        'action.absolute': {
            'dtype': 'float32',
            'shape': (STATE_VECTOR_LENGTH,),
            'names': STATE_NAMES,
        },
    }
    for key, shape in sorted(image_shapes.items()):
        features[key] = {
            'dtype': 'video',
            'shape': tuple(int(value) for value in shape),
            'names': ['height', 'width', 'channel'],
        }
    return features


def _feature_shape(feature: dict[str, Any]) -> tuple[int, ...]:
    shape = feature.get('shape') if isinstance(feature, dict) else ()
    return tuple(int(value) for value in shape)


def _feature_dtype(feature: dict[str, Any]) -> str:
    return str(feature.get('dtype') if isinstance(feature, dict) else '')


def _expected_image_shapes_from_features(features: dict[str, dict[str, Any]]) -> dict[str, tuple[int, int, int]]:
    image_shapes: dict[str, tuple[int, int, int]] = {}
    for key, feature in features.items():
        if key.startswith('observation.images.') and _feature_dtype(feature) == 'video':
            shape = _feature_shape(feature)
            if len(shape) != 3:
                raise RuntimeError(f'{key} video feature shape must be HWC, actual={shape}')
            image_shapes[key] = (shape[0], shape[1], shape[2])
    return image_shapes


def _validate_existing_features(actual_features: dict[str, dict[str, Any]], expected_features: dict[str, dict[str, Any]]) -> None:
    actual_keys = set(actual_features)
    expected_keys = set(expected_features)
    missing = sorted(expected_keys - actual_keys)
    extra = sorted(
        key for key in actual_keys - expected_keys
        if key.startswith('observation.') or key.startswith('action')
    )
    if missing or extra:
        raise RuntimeError(f'LeRobot feature keys mismatch: missing={missing}, extra={extra}')
    for key, expected in expected_features.items():
        actual = actual_features[key]
        if _feature_dtype(actual) != _feature_dtype(expected):
            raise RuntimeError(f'{key} dtype mismatch: actual={_feature_dtype(actual)}, expected={_feature_dtype(expected)}')
        if _feature_shape(actual) != _feature_shape(expected):
            raise RuntimeError(f'{key} shape mismatch: actual={_feature_shape(actual)}, expected={_feature_shape(expected)}')


def _load_existing_lerobot_features(task_root: Path) -> dict[str, dict[str, Any]] | None:
    info_path = task_root / 'meta' / 'info.json'
    if not info_path.is_file():
        return None
    with info_path.open('r', encoding='utf-8') as file:
        payload = json.load(file)
    features = payload.get('features') if isinstance(payload, dict) else None
    return features if isinstance(features, dict) else None


def _load_lerobot_dataset_class() -> Any:
    try:
        from lerobot.datasets.lerobot_dataset import LeRobotDataset
    except ImportError as exc:
        raise RuntimeError('lerobot package is required for offline.export_format=lerobot') from exc
    return LeRobotDataset


def _call_with_supported_kwargs(callable_obj: Callable[..., Any], **kwargs: Any) -> Any:
    parameters = inspect.signature(callable_obj).parameters
    if any(parameter.kind == inspect.Parameter.VAR_KEYWORD for parameter in parameters.values()):
        return callable_obj(**kwargs)
    return callable_obj(**{key: value for key, value in kwargs.items() if key in parameters})


def _open_lerobot_dataset(
    dataset_class: Any,
    task_root: Path,
    task_dir_name: str,
    fps: int,
    features: dict[str, dict[str, Any]],
    storage_config: LeRobotStorageConfig,
    exists: bool,
) -> Any:
    repo_id = _repo_id(task_dir_name)
    write_kwargs = {
        'repo_id': repo_id,
        'root': task_root,
        'vcodec': VIDEO_CODEC,
        'streaming_encoding': STREAMING_ENCODING,
        'encoder_queue_maxsize': ENCODER_QUEUE_MAXSIZE,
        'encoder_threads': ENCODER_THREADS,
    }
    if exists:
        dataset = _call_with_supported_kwargs(dataset_class, **write_kwargs)
        if int(getattr(dataset, 'fps', fps)) != int(fps):
            raise RuntimeError(f'LeRobot fps mismatch: actual={getattr(dataset, "fps", None)}, expected={fps}')
        _validate_existing_features(dataset.features, features)
        meta = getattr(dataset, 'meta', None)
        if meta is not None and hasattr(meta, 'update_chunk_settings'):
            meta.update_chunk_settings(
                chunks_size=storage_config.chunks_size,
                data_files_size_in_mb=storage_config.data_files_size_in_mb,
                video_files_size_in_mb=storage_config.video_files_size_in_mb,
            )
        return dataset
    return _call_with_supported_kwargs(
        dataset_class.create,
        **write_kwargs,
        fps=fps,
        robot_type=ROBOT_TYPE,
        features=features,
        use_videos=True,
        metadata_buffer_size=storage_config.metadata_buffer_size,
        chunks_size=storage_config.chunks_size,
        data_files_size_in_mb=storage_config.data_files_size_in_mb,
        video_files_size_in_mb=storage_config.video_files_size_in_mb,
    )


def _image_iterators_for_episode(
    episode: PreparedEpisode,
    ffmpeg_path: str | None,
) -> dict[str, Iterable[np.ndarray]]:
    payload = episode.payload
    iterators: dict[str, Iterable[np.ndarray]] = {}
    for key, shape in sorted(episode.image_shapes.items()):
        camera_role = key.rsplit('.', 1)[-1]
        if camera_role in payload.dji_overlap_records:
            if not ffmpeg_path:
                raise RuntimeError('missing ffmpeg path for lerobot DJI video export')
            iterators[key] = _iter_selected_camera_images(payload, camera_role, ffmpeg_path)
        else:
            iterators[key] = _iter_black_frames(shape, payload.frame_count)
    return iterators


def _add_prepared_episode(dataset: Any, episode: PreparedEpisode, task_name: str, ffmpeg_path: str | None) -> None:
    payload = episode.payload
    image_iterators = {key: iter(iterator) for key, iterator in _image_iterators_for_episode(episode, ffmpeg_path).items()}
    print(
        f'[offline_align] lerobot_write_episode: session={payload.session_id} '
        f'frames={payload.frame_count} cameras={len(image_iterators)} streaming_video={STREAMING_ENCODING}'
    )
    for frame_index in range(payload.frame_count):
        frame: dict[str, Any] = {
            'task': task_name,
            'observation.state': episode.states[frame_index],
            'observation.tactile.left': episode.tactile_left[frame_index],
            'observation.tactile.right': episode.tactile_right[frame_index],
            'observation.valid': episode.valid[frame_index],
            'action': episode.actions[frame_index],
            'action.absolute': episode.absolute_actions[frame_index],
        }
        for key, image_iterator in image_iterators.items():
            image = next(image_iterator)
            expected_shape = episode.image_shapes[key]
            if tuple(int(value) for value in image.shape) != expected_shape:
                raise RuntimeError(
                    f'{key} image shape mismatch: actual={tuple(image.shape)}, expected={expected_shape}'
                )
            frame[key] = image
        dataset.add_frame(frame)
        if (frame_index + 1) == payload.frame_count or (frame_index + 1) % 300 == 0:
            print(
                f'[offline_align] lerobot_write_episode_progress: '
                f'session={payload.session_id} frames={frame_index + 1}/{payload.frame_count}'
            )
    for key, image_iterator in image_iterators.items():
        try:
            next(image_iterator)
        except StopIteration:
            continue
        raise RuntimeError(f'{key} produced more frames than expected')
    dataset.save_episode()


def _coerce_lerobot_fps(master_timeline_fps: float) -> int:
    rounded = int(round(float(master_timeline_fps)))
    if abs(float(master_timeline_fps) - rounded) > 1e-6:
        raise RuntimeError(f'LeRobot export requires integer fps, actual={master_timeline_fps}')
    return rounded


def export_lerobot(context: Any) -> ResampleStoreBatchSummary:
    master_summary = (getattr(context, 'step_summaries', {}) or {}).get('master_timeline')
    if master_summary is None:
        raise RuntimeError('missing master_timeline summary; cannot run step04b')

    task_name = _resolve_task_name()
    task_dir_name = _task_dir_name(task_name)
    task_root = context.repo_root / DATA_LEROBOT_DIR_NAME / task_dir_name
    storage_config = _resolve_storage_config()
    lerobot_dataset_class = _load_lerobot_dataset_class()
    existing_features = _load_existing_lerobot_features(task_root)
    existing_image_shapes = _expected_image_shapes_from_features(existing_features or {})

    ffmpeg_path: str | None = None
    active_any_dji = any(
        bool((getattr(context, 'session_index', {}) or {}).get(session_result.session_id, {}).get('active_dji_camera_rules'))
        for session_result in master_summary.session_results
    )
    if active_any_dji:
        ffmpeg_path = _resolve_ffmpeg_path(context)
        _run_command([ffmpeg_path, '-version'], 'check ffmpeg')

    dataset: Any | None = None
    dataset_features: dict[str, dict[str, Any]] | None = None
    session_results: list[SessionResampleStoreSummary] = []

    try:
        for session_result in master_summary.session_results:
            try:
                failure_summary, payload = _build_resampled_payload(context, session_result)
                if failure_summary is not None or payload is None:
                    session_results.append(failure_summary)
                    continue

                prepared = _prepare_episode(
                    payload,
                    ffmpeg_path,
                    existing_image_shapes if existing_features is not None else None,
                )
                image_shapes = existing_image_shapes if existing_features is not None else prepared.image_shapes
                expected_features = _features_for_image_shapes(image_shapes)

                if existing_features is not None:
                    _validate_existing_features(existing_features, expected_features)

                if dataset is None:
                    fps = _coerce_lerobot_fps(prepared.payload.master_timeline_fps)
                    dataset_features = expected_features
                    dataset = _open_lerobot_dataset(
                        dataset_class=lerobot_dataset_class,
                        task_root=task_root,
                        task_dir_name=task_dir_name,
                        fps=fps,
                        features=dataset_features,
                        storage_config=storage_config,
                        exists=existing_features is not None,
                    )
                elif dataset_features is not None:
                    _validate_existing_features(dataset_features, expected_features)

                episode_index = int(getattr(dataset, 'num_episodes', 0))
                _add_prepared_episode(dataset, prepared, task_name, ffmpeg_path)
                dji_exports = tuple(
                    DjiExportSummary(
                        camera_role=camera_role,
                        status='success' if camera_role in prepared.payload.dji_overlap_records else 'missing',
                        message='exported to lerobot video'
                        if camera_role in prepared.payload.dji_overlap_records
                        else 'missing master timeline overlap records',
                        output_mcap_path=None,
                        frame_count=prepared.payload.frame_count if camera_role in prepared.payload.dji_overlap_records else 0,
                    )
                    for camera_role in _active_camera_roles(prepared.payload)
                )
                session_results.append(
                    SessionResampleStoreSummary(
                        session_id=prepared.payload.session_id,
                        status='success',
                        message='exported lerobot' if not prepared.payload.missing_streams else 'exported lerobot with missing streams',
                        data_index=episode_index,
                        output_dir_path=path_to_text(task_root),
                        frame_count=prepared.payload.frame_count,
                        sync_csv_path=None,
                        info_jsonl_path=None,
                        missing_required_streams=prepared.payload.missing_streams,
                        dji_exports=dji_exports,
                    )
                )
            except Exception as error:
                if dataset is not None and hasattr(dataset, 'has_pending_frames') and dataset.has_pending_frames():
                    dataset.clear_episode_buffer()
                session_results.append(
                    SessionResampleStoreSummary(
                        session_id=session_result.session_id,
                        status='failed',
                        message=str(error),
                        data_index=None,
                        output_dir_path=None,
                        frame_count=0,
                        sync_csv_path=None,
                        info_jsonl_path=None,
                        missing_required_streams=tuple(),
                        dji_exports=tuple(),
                    )
                )
    finally:
        if dataset is not None:
            dataset.finalize()

    batch_summary = ResampleStoreBatchSummary(
        session_count=len(session_results),
        succeeded_session_count=sum(1 for session in session_results if session.status == 'success'),
        failed_session_count=sum(1 for session in session_results if session.status != 'success'),
        session_results=tuple(session_results),
    )
    context.step_summaries['resample_and_store'] = batch_summary
    return batch_summary
