"""离线对齐 step04：按主时间轴重采样并导出。

读取 step03 产出的主时间轴，对触觉压力、Manus 骨骼、Vive Tracker
以及 DJI 视频分别做最近邻 / 线性插值的重采样，写入最终导出目录：
  data/data_XXX/raw/tactile/{left_hand,right_hand}/*.hdf5
  data/data_XXX/raw/tracking/manus_skeleton_raw.jsonl
  data/data_XXX/raw/tracking/vive_tracker_manus.jsonl
  data/data_XXX/raw/ego_dji/ego_camera_*/dji_*.mcap
  data/data_XXX/raw/time_sync/（复制主时间轴与对齐元数据）

MCAP 由 FFmpeg 先截帧再回写时间戳实现；需可执行的 ffmpeg / ffprobe。
"""
from __future__ import annotations

import base64
import copy
import csv
import json
import math
import os
import re
import shutil
import subprocess
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable

import h5py
import numpy as np
from mcap.writer import Writer

from offline_common import (
    FRAME_TIMESTAMP_FILE_NAMES,
    HEAD_Z_NORMALIZATION_CALIBRATION,
    MANUS_HANDS,
    TACTILE_HANDS,
    VIVE_ROLES,
    is_authoritative_core_tracker_record,
    is_raw_fed_core_head_tracker,
    iter_jsonl_records as _iter_jsonl_records,
    normalize_pc_monotonic_ns as _normalize_pc_monotonic_ns,
    normalize_pc_unix_ms as _normalize_pc_unix_ms,
    normalize_tracker_role,
    parse_float as _parse_float,
    parse_int as _parse_int,
    path_to_text,
    run_command as _run_command,
)
from offline_config import require_config_value

DATA_DIR_NAME = 'data_block'
SYNC_CSV_FILE_NAME = 'sync_master_timeline_60Hz.csv'
INFO_JSONL_FILE_NAME = 'info.jsonl'
TACTILE_PRESSURE_LENGTH = 256
DJI_OUTPUT_DIR_NAMES = {
    'head': 'ego_camera_head',
    'left': 'ego_camera_left',
    'right': 'ego_camera_right',
}
DJI_OUTPUT_FILE_NAMES = {
    'head': 'dji_head.mcap',
    'left': 'dji_left.mcap',
    'right': 'dji_right.mcap',
}
EPSILON_NS = 1e-6
DIRECT_VIDEO_EXTRACT_GUARD_S = 2.0
DIRECT_VIDEO_PTS_EPSILON_S = 1e-6
JPEG_SOI = b'\xff\xd8'
JPEG_EOI = b'\xff\xd9'
FOXGLOVE_COMPRESSED_IMAGE_SCHEMA_NAME = 'foxglove.CompressedImage'
FOXGLOVE_COMPRESSED_IMAGE_SCHEMA = {
    'title': FOXGLOVE_COMPRESSED_IMAGE_SCHEMA_NAME,
    'description': 'A compressed image',
    'type': 'object',
    'properties': {
        'timestamp': {
            'type': 'object',
            'title': 'time',
            'properties': {
                'sec': {
                    'type': 'integer',
                    'minimum': 0,
                },
                'nsec': {
                    'type': 'integer',
                    'minimum': 0,
                    'maximum': 999999999,
                },
            },
            'required': ['sec', 'nsec'],
            'description': 'Timestamp of image',
        },
        'frame_id': {
            'type': 'string',
            'description': 'Frame of reference for the image.',
        },
        'data': {
            'type': 'string',
            'contentEncoding': 'base64',
            'description': 'Compressed image data',
        },
        'format': {
            'type': 'string',
            'description': 'Image format',
        },
    },
    'required': ['timestamp', 'frame_id', 'data', 'format'],
}


def _context_master_timeline_fps(context: Any) -> float:
    value = getattr(context, 'master_timeline_fps', None)
    if value is None:
        value = require_config_value('offline.master_timeline_fps')
    return float(value)


def _context_discard_tail_seconds(context: Any) -> float:
    value = getattr(context, 'discard_tail_seconds', None)
    if value is None:
        value = require_config_value('offline.discard_tail_seconds')
    seconds = float(value)
    if not math.isfinite(seconds) or seconds < 0.0:
        raise RuntimeError('offline.discard_tail_seconds must be a finite number >= 0')
    return seconds


@dataclass(frozen=True)
class TimedRecord:
    raw_index: int
    pc_monotonic_ns: float
    pc_unix_ms: float | None
    record: dict[str, Any]


@dataclass(frozen=True)
class InterpolationBounds:
    previous: TimedRecord
    following: TimedRecord
    alpha: float
    is_exact: bool


@dataclass(frozen=True)
class DjiMappedFrame:
    source_order_index: int
    frame_index: int
    master_tick_index: int
    original_pc_monotonic_ns: float | None
    original_pc_unix_ms: float | None
    snap_error_ns: float | None
    source_video_path: str | None
    source_frame_index: int | None
    source_video_pts_s: float | None
    record: dict[str, Any]


@dataclass(frozen=True)
class DjiExportSummary:
    camera_role: str
    status: str
    message: str
    output_mcap_path: str | None
    frame_count: int


@dataclass(frozen=True)
class SessionResampleStoreSummary:
    session_id: str
    status: str
    message: str
    data_index: int | None
    output_dir_path: str | None
    frame_count: int
    sync_csv_path: str | None
    info_jsonl_path: str | None
    missing_required_streams: tuple[str, ...]
    dji_exports: tuple[DjiExportSummary, ...]


@dataclass(frozen=True)
class ResampleStoreBatchSummary:
    session_count: int
    succeeded_session_count: int
    failed_session_count: int
    session_results: tuple[SessionResampleStoreSummary, ...]


def _resolve_ffmpeg_path(context: Any) -> str:
    return getattr(context, 'ffmpeg_path', None) or os.environ.get('FFMPEG_PATH') or 'ffmpeg'


def _resolve_next_data_index(data_root: Path) -> int:
    if not data_root.is_dir():
        return 0
    max_index = -1
    for child in data_root.iterdir():
        if not child.is_dir():
            continue
        match = re.fullmatch(r'data_(\d+)', child.name)
        if not match:
            continue
        max_index = max(max_index, int(match.group(1)))
    return max_index + 1


def _load_timed_records(jsonl_path: Path) -> list[TimedRecord]:
    records: list[TimedRecord] = []
    for raw_index, record in enumerate(_iter_jsonl_records(jsonl_path)):
        pc_monotonic_ns = _normalize_pc_monotonic_ns(record)
        if pc_monotonic_ns is None:
            continue
        records.append(
            TimedRecord(
                raw_index=raw_index,
                pc_monotonic_ns=float(pc_monotonic_ns),
                pc_unix_ms=_normalize_pc_unix_ms(record),
                record=record,
            )
        )
    records.sort(key=lambda item: (item.pc_monotonic_ns, item.raw_index))
    return records


def _load_records_by_field(
    jsonl_path: Path,
    field_name: str,
    accepted_values: tuple[str, ...],
) -> dict[str, list[TimedRecord]]:
    grouped: dict[str, list[TimedRecord]] = {value: [] for value in accepted_values}
    for raw_index, record in enumerate(_iter_jsonl_records(jsonl_path)):
        pc_monotonic_ns = _normalize_pc_monotonic_ns(record)
        if pc_monotonic_ns is None:
            continue
        field_value = record.get(field_name)
        if not isinstance(field_value, str):
            continue
        normalized_value = normalize_tracker_role(field_value) if field_name == 'role' else field_value.strip().lower()
        if normalized_value not in grouped:
            continue
        grouped[normalized_value].append(
            TimedRecord(
                raw_index=raw_index,
                pc_monotonic_ns=float(pc_monotonic_ns),
                pc_unix_ms=_normalize_pc_unix_ms(record),
                record=record,
            )
        )
    for value in grouped:
        grouped[value].sort(key=lambda item: (item.pc_monotonic_ns, item.raw_index))
    return grouped


def _normalize_raw_fed_core_head_tracker(role: str, record: dict[str, Any]) -> dict[str, Any]:
    if not is_raw_fed_core_head_tracker(role, record):
        return record
    if str(record.get('calibration') or '') == HEAD_Z_NORMALIZATION_CALIBRATION:
        return record

    position = record.get('position')
    if not isinstance(position, dict):
        return record
    z = _parse_float(position.get('z'))
    if z is None:
        return record

    normalized = copy.deepcopy(record)
    normalized['calibration'] = HEAD_Z_NORMALIZATION_CALIBRATION
    normalized.setdefault('derivedFrom', 'openxr_stage_head_tracker')
    normalized['position']['z'] = -z
    return normalized


def _filter_authoritative_tracker_streams(grouped: dict[str, list[TimedRecord]]) -> dict[str, list[TimedRecord]]:
    filtered: dict[str, list[TimedRecord]] = {}
    for role, records in grouped.items():
        filtered[role] = [
            TimedRecord(
                raw_index=record.raw_index,
                pc_monotonic_ns=record.pc_monotonic_ns,
                pc_unix_ms=record.pc_unix_ms,
                record=_normalize_raw_fed_core_head_tracker(role, record.record),
            )
            for record in records
            if is_authoritative_core_tracker_record(role, record.record)
        ]
    return filtered


def _locate_bounds(
    samples: list[TimedRecord],
    cursor: int,
    tick_ns: float,
) -> tuple[int, InterpolationBounds | None]:
    if not samples:
        return cursor, None
    if tick_ns < samples[0].pc_monotonic_ns - EPSILON_NS:
        return cursor, None

    while cursor + 1 < len(samples) and samples[cursor + 1].pc_monotonic_ns < tick_ns - EPSILON_NS:
        cursor += 1

    previous = samples[cursor]
    if abs(previous.pc_monotonic_ns - tick_ns) <= EPSILON_NS:
        return cursor, InterpolationBounds(previous=previous, following=previous, alpha=0.0, is_exact=True)

    if cursor + 1 >= len(samples):
        return cursor, None

    following = samples[cursor + 1]
    if abs(following.pc_monotonic_ns - tick_ns) <= EPSILON_NS:
        return cursor + 1, InterpolationBounds(previous=following, following=following, alpha=0.0, is_exact=True)

    denominator = following.pc_monotonic_ns - previous.pc_monotonic_ns
    if denominator <= EPSILON_NS:
        alpha = 0.0
    else:
        alpha = (tick_ns - previous.pc_monotonic_ns) / denominator
    alpha = min(max(alpha, 0.0), 1.0)
    return cursor, InterpolationBounds(previous=previous, following=following, alpha=alpha, is_exact=False)


def _choose_record(previous: Any, following: Any, alpha: float) -> Any:
    return previous if alpha <= 0.5 else following


def _ensure_numeric_vector(values: Any, expected_length: int, default_tail: float = 0.0) -> np.ndarray:
    if not isinstance(values, list):
        return np.zeros(expected_length, dtype=np.float64)
    numeric_values = [float(item) if isinstance(item, (int, float)) else default_tail for item in values[:expected_length]]
    if len(numeric_values) < expected_length:
        numeric_values.extend([default_tail] * (expected_length - len(numeric_values)))
    return np.asarray(numeric_values, dtype=np.float64)


def _slerp_quaternion(previous: Any, following: Any, alpha: float) -> list[float]:
    q0 = _ensure_numeric_vector(previous, 4, default_tail=0.0)
    q1 = _ensure_numeric_vector(following, 4, default_tail=0.0)
    if np.linalg.norm(q0) <= 1e-12:
        q0 = np.asarray([0.0, 0.0, 0.0, 1.0], dtype=np.float64)
    if np.linalg.norm(q1) <= 1e-12:
        q1 = np.asarray([0.0, 0.0, 0.0, 1.0], dtype=np.float64)
    q0 = q0 / np.linalg.norm(q0)
    q1 = q1 / np.linalg.norm(q1)
    dot = float(np.dot(q0, q1))
    if dot < 0.0:
        q1 = -q1
        dot = -dot
    dot = min(max(dot, -1.0), 1.0)
    if dot > 0.9995:
        blended = q0 + alpha * (q1 - q0)
        norm = np.linalg.norm(blended)
        if norm <= 1e-12:
            return [0.0, 0.0, 0.0, 1.0]
        return (blended / norm).tolist()
    theta_0 = math.acos(dot)
    sin_theta_0 = math.sin(theta_0)
    if abs(sin_theta_0) <= 1e-12:
        return q0.tolist()
    theta = theta_0 * alpha
    sin_theta = math.sin(theta)
    s0 = math.cos(theta) - dot * sin_theta / sin_theta_0
    s1 = sin_theta / sin_theta_0
    blended = s0 * q0 + s1 * q1
    norm = np.linalg.norm(blended)
    if norm <= 1e-12:
        return [0.0, 0.0, 0.0, 1.0]
    return (blended / norm).tolist()


def _lerp_vector(previous: Any, following: Any, alpha: float, expected_length: int) -> list[float]:
    p0 = _ensure_numeric_vector(previous, expected_length)
    p1 = _ensure_numeric_vector(following, expected_length)
    return (p0 + (p1 - p0) * alpha).tolist()


def _lerp_dict_vector(previous: Any, following: Any, keys: tuple[str, ...], alpha: float) -> dict[str, float]:
    prev_values = [float(previous.get(key, 0.0)) if isinstance(previous, dict) and isinstance(previous.get(key), (int, float)) else 0.0 for key in keys]
    next_values = [float(following.get(key, 0.0)) if isinstance(following, dict) and isinstance(following.get(key), (int, float)) else 0.0 for key in keys]
    blended = np.asarray(prev_values, dtype=np.float64) + (
        np.asarray(next_values, dtype=np.float64) - np.asarray(prev_values, dtype=np.float64)
    ) * alpha
    return {key: float(value) for key, value in zip(keys, blended, strict=True)}


def _interpolate_bones(previous_bones: Any, following_bones: Any, alpha: float) -> list[dict[str, Any]]:
    previous_list = previous_bones if isinstance(previous_bones, list) else []
    following_list = following_bones if isinstance(following_bones, list) else []
    previous_map = {
        bone.get('name'): bone
        for bone in previous_list
        if isinstance(bone, dict) and isinstance(bone.get('name'), str)
    }
    following_map = {
        bone.get('name'): bone
        for bone in following_list
        if isinstance(bone, dict) and isinstance(bone.get('name'), str)
    }

    ordered_names: list[str] = []
    for bone in previous_list + following_list:
        if not isinstance(bone, dict):
            continue
        name = bone.get('name')
        if isinstance(name, str) and name not in ordered_names:
            ordered_names.append(name)

    result: list[dict[str, Any]] = []
    for name in ordered_names:
        previous_bone = previous_map.get(name)
        following_bone = following_map.get(name)
        if previous_bone is None and following_bone is None:
            continue
        if previous_bone is None or following_bone is None:
            result.append(copy.deepcopy(previous_bone or following_bone))
            continue
        base_bone = copy.deepcopy(_choose_record(previous_bone, following_bone, alpha))
        base_bone['pos'] = _lerp_vector(previous_bone.get('pos'), following_bone.get('pos'), alpha, 3)
        base_bone['rot'] = _slerp_quaternion(previous_bone.get('rot'), following_bone.get('rot'), alpha)
        result.append(base_bone)
    return result


def _resample_tactile(bounds: InterpolationBounds) -> tuple[np.ndarray, dict[str, Any]]:
    previous_pressure = _ensure_numeric_vector(bounds.previous.record.get('pressureData'), TACTILE_PRESSURE_LENGTH)
    if bounds.is_exact:
        pressure = previous_pressure.astype(np.float32)
    else:
        following_pressure = _ensure_numeric_vector(bounds.following.record.get('pressureData'), TACTILE_PRESSURE_LENGTH)
        pressure = (previous_pressure + (following_pressure - previous_pressure) * bounds.alpha).astype(np.float32)
    metadata = {
        'previousRawIndex': bounds.previous.raw_index,
        'followingRawIndex': bounds.following.raw_index,
        'previousPcMonotonicNs': bounds.previous.pc_monotonic_ns,
        'followingPcMonotonicNs': bounds.following.pc_monotonic_ns,
        'interpolationAlpha': float(bounds.alpha),
        'isExact': bool(bounds.is_exact),
    }
    return pressure, metadata


def _resample_manus(bounds: InterpolationBounds, hand: str) -> dict[str, Any]:
    previous_record = bounds.previous.record
    following_record = bounds.following.record
    base_record = copy.deepcopy(_choose_record(previous_record, following_record, bounds.alpha))
    base_record['hand'] = hand
    base_record['bones'] = _interpolate_bones(previous_record.get('bones'), following_record.get('bones'), bounds.alpha)
    base_record['sourcePrevRawIndex'] = bounds.previous.raw_index
    base_record['sourceNextRawIndex'] = bounds.following.raw_index
    base_record['sourcePrevPcMonotonicNs'] = bounds.previous.pc_monotonic_ns
    base_record['sourceNextPcMonotonicNs'] = bounds.following.pc_monotonic_ns
    base_record['interpolationAlpha'] = float(bounds.alpha)
    base_record['isExact'] = bool(bounds.is_exact)
    return base_record


def _resample_vive(bounds: InterpolationBounds, role: str) -> dict[str, Any]:
    previous_record = bounds.previous.record
    following_record = bounds.following.record
    base_record = copy.deepcopy(_choose_record(previous_record, following_record, bounds.alpha))
    base_record['role'] = role
    base_record['position'] = _lerp_dict_vector(previous_record.get('position'), following_record.get('position'), ('x', 'y', 'z'), bounds.alpha)
    base_record['orientation'] = {
        key: value
        for key, value in zip(
            ('x', 'y', 'z', 'w'),
            _slerp_quaternion(
                [previous_record.get('orientation', {}).get('x', 0.0), previous_record.get('orientation', {}).get('y', 0.0), previous_record.get('orientation', {}).get('z', 0.0), previous_record.get('orientation', {}).get('w', 1.0)],
                [following_record.get('orientation', {}).get('x', 0.0), following_record.get('orientation', {}).get('y', 0.0), following_record.get('orientation', {}).get('z', 0.0), following_record.get('orientation', {}).get('w', 1.0)],
                bounds.alpha,
            ),
            strict=True,
        )
    }
    base_record['sourcePrevRawIndex'] = bounds.previous.raw_index
    base_record['sourceNextRawIndex'] = bounds.following.raw_index
    base_record['sourcePrevPcMonotonicNs'] = bounds.previous.pc_monotonic_ns
    base_record['sourceNextPcMonotonicNs'] = bounds.following.pc_monotonic_ns
    base_record['interpolationAlpha'] = float(bounds.alpha)
    base_record['isExact'] = bool(bounds.is_exact)
    return base_record


def _load_required_non_dji_streams(session_entry: dict[str, Any]) -> tuple[dict[str, list[TimedRecord]], tuple[str, ...]]:
    streams: dict[str, list[TimedRecord]] = {}
    missing: list[str] = []

    tactile_dir = session_entry['tactile_raw_dir']
    for hand in TACTILE_HANDS:
        stream_name = f'tactile:{hand}'
        records = _load_timed_records(tactile_dir / f'{hand}.jsonl')
        if not records:
            missing.append(stream_name)
            continue
        streams[stream_name] = records

    manus_grouped = _load_records_by_field(session_entry['manus_raw_dir'] / 'manus_raw.jsonl', 'hand', MANUS_HANDS)
    for hand in MANUS_HANDS:
        stream_name = f'manus:{hand}'
        records = manus_grouped.get(hand) or []
        if not records:
            missing.append(stream_name)
            continue
        streams[stream_name] = records

    core_tracker_path = session_entry.get('core_tracker_dir', session_entry['session_dir'] / 'core_tracker') / 'core_tracker.jsonl'
    vive_grouped = _filter_authoritative_tracker_streams(
        _load_records_by_field(core_tracker_path, 'role', VIVE_ROLES) if core_tracker_path.is_file() else {}
    )
    for role in VIVE_ROLES:
        stream_name = f'vive:{role}'
        records = vive_grouped.get(role) or []
        if not records:
            missing.append(stream_name)
            continue
        streams[stream_name] = records

    return streams, tuple(missing)


def _load_optional_dji_overlap_records(
    session_entry: dict[str, Any],
    active_dji_camera_rules: tuple[tuple[str, str, str], ...],
    frame_count: int,
) -> tuple[dict[str, tuple[list[DjiMappedFrame], tuple[DjiMappedFrame, ...]]], tuple[str, ...]]:
    dji_records: dict[str, tuple[list[DjiMappedFrame], tuple[DjiMappedFrame, ...]]] = {}
    missing: list[str] = []
    dji_video_dir = session_entry['dji_video_dir']
    for camera_role, _, _ in active_dji_camera_rules:
        jsonl_path = _master_timeline_jsonl_path(dji_video_dir, camera_role)
        if not jsonl_path.is_file():
            missing.append(f'dji:{camera_role}')
            continue

        try:
            all_records: list[DjiMappedFrame] = []
            overlap_by_tick: dict[int, DjiMappedFrame] = {}
            for source_order_index, record in enumerate(_iter_jsonl_records(jsonl_path)):
                frame_index = _parse_int(record.get('frameIndex'))
                master_tick_index = _parse_int(record.get('masterTickIndex'))
                mapped_frame = DjiMappedFrame(
                    source_order_index=source_order_index,
                    frame_index=frame_index if frame_index is not None else source_order_index,
                    master_tick_index=master_tick_index if master_tick_index is not None else -1,
                    original_pc_monotonic_ns=_parse_float(record.get('originalPcMonotonicNs')),
                    original_pc_unix_ms=_parse_float(record.get('originalPcUnixMs')),
                    snap_error_ns=_parse_float(record.get('snapErrorNs')),
                    source_video_path=record.get('sourceVideoPath') if isinstance(record.get('sourceVideoPath'), str) else None,
                    source_frame_index=_parse_int(record.get('sourceFrameIndex')),
                    source_video_pts_s=_parse_float(record.get('sourceVideoPtsS')),
                    record=record,
                )
                all_records.append(mapped_frame)
                if 0 <= mapped_frame.master_tick_index < frame_count:
                    if mapped_frame.master_tick_index in overlap_by_tick:
                        raise RuntimeError(
                            f'DJI {camera_role} 在 tick={mapped_frame.master_tick_index} 存在重复帧映射，无法保证一一对齐'
                        )
                    overlap_by_tick[mapped_frame.master_tick_index] = mapped_frame

            missing_ticks = [tick for tick in range(frame_count) if tick not in overlap_by_tick]
            if missing_ticks:
                preview = ', '.join(str(tick) for tick in missing_ticks[:5])
                raise RuntimeError(
                    f'DJI {camera_role} 与主时间轴不完全重合，缺少 tick={preview}'
                    + (' ...' if len(missing_ticks) > 5 else '')
                )

            dji_records[camera_role] = (all_records, tuple(overlap_by_tick[tick] for tick in range(frame_count)))
        except RuntimeError:
            missing.append(f'dji:{camera_role}')

    return dji_records, tuple(missing)


def _master_timeline_jsonl_path(dji_video_dir: Path, camera_role: str) -> Path:
    return dji_video_dir / f'{Path(FRAME_TIMESTAMP_FILE_NAMES[camera_role]).stem}_master_timeline.jsonl'


def _load_dji_overlap_records(
    session_entry: dict[str, Any],
    active_dji_camera_rules: tuple[tuple[str, str, str], ...],
    frame_count: int,
) -> dict[str, tuple[list[DjiMappedFrame], tuple[DjiMappedFrame, ...]]]:
    dji_records: dict[str, tuple[list[DjiMappedFrame], tuple[DjiMappedFrame, ...]]] = {}
    dji_video_dir = session_entry['dji_video_dir']
    for camera_role, _, _ in active_dji_camera_rules:
        jsonl_path = _master_timeline_jsonl_path(dji_video_dir, camera_role)
        if not jsonl_path.is_file():
            raise RuntimeError(f'缺少 DJI 主时间轴映射文件: {path_to_text(jsonl_path)}')
        all_records: list[DjiMappedFrame] = []
        overlap_by_tick: dict[int, DjiMappedFrame] = {}
        for source_order_index, record in enumerate(_iter_jsonl_records(jsonl_path)):
            frame_index = _parse_int(record.get('frameIndex'))
            master_tick_index = _parse_int(record.get('masterTickIndex'))
            mapped_frame = DjiMappedFrame(
                source_order_index=source_order_index,
                frame_index=frame_index if frame_index is not None else source_order_index,
                master_tick_index=master_tick_index if master_tick_index is not None else -1,
                original_pc_monotonic_ns=_parse_float(record.get('originalPcMonotonicNs')),
                original_pc_unix_ms=_parse_float(record.get('originalPcUnixMs')),
                snap_error_ns=_parse_float(record.get('snapErrorNs')),
                source_video_path=record.get('sourceVideoPath') if isinstance(record.get('sourceVideoPath'), str) else None,
                source_frame_index=_parse_int(record.get('sourceFrameIndex')),
                source_video_pts_s=_parse_float(record.get('sourceVideoPtsS')),
                record=record,
            )
            all_records.append(mapped_frame)
            if 0 <= mapped_frame.master_tick_index < frame_count:
                if mapped_frame.master_tick_index in overlap_by_tick:
                    raise RuntimeError(
                        f'DJI {camera_role} 在 tick={mapped_frame.master_tick_index} 存在重复帧映射，无法保证一一对齐'
                    )
                overlap_by_tick[mapped_frame.master_tick_index] = mapped_frame
        missing_ticks = [tick for tick in range(frame_count) if tick not in overlap_by_tick]
        if missing_ticks:
            preview = ', '.join(str(tick) for tick in missing_ticks[:5])
            raise RuntimeError(
                f'DJI {camera_role} 与主时间轴不完全重合，缺少 tick={preview}'
                + (' ...' if len(missing_ticks) > 5 else '')
            )
        dji_records[camera_role] = (all_records, tuple(overlap_by_tick[tick] for tick in range(frame_count)))
    return dji_records


def _write_placeholder_info_jsonl(
    output_path: Path,
    session_id: str,
    session_entry: dict[str, Any],
    message: str,
    missing_streams: tuple[str, ...],
) -> None:
    records = [
        {
            'type': 'source_session',
            'sourceSessionId': session_id,
            'sourceSessionDir': path_to_text(session_entry['session_dir']),
            'djiVideoDir': path_to_text(session_entry['dji_video_dir']),
            'tactileRawDir': path_to_text(session_entry['tactile_raw_dir']),
            'manusRawDir': path_to_text(session_entry['manus_raw_dir']),
            'viveRawDir': path_to_text(session_entry['vive_raw_dir']),
            'coreTrackerDir': path_to_text(session_entry.get('core_tracker_dir', session_entry['session_dir'] / 'core_tracker')),
        },
        {
            'type': 'placeholder_export',
            'status': 'failed',
            'message': message,
            'hasRealData': False,
            'missingStreams': list(missing_streams),
        },
    ]
    _write_info_jsonl(output_path, records)


def _build_sync_csv_columns() -> list[str]:
    columns = ['frameIndex', 'pcTimeNs']
    for hand in TACTILE_HANDS:
        prefix = f'tactile_{hand}'
        columns.extend([
            f'{prefix}_prev_raw_index',
            f'{prefix}_next_raw_index',
            f'{prefix}_prev_pc_monotonic_ns',
            f'{prefix}_next_pc_monotonic_ns',
            f'{prefix}_interpolation_alpha',
            f'{prefix}_is_exact',
        ])
    for hand in MANUS_HANDS:
        prefix = f'manus_{hand}'
        columns.extend([
            f'{prefix}_prev_raw_index',
            f'{prefix}_next_raw_index',
            f'{prefix}_prev_pc_monotonic_ns',
            f'{prefix}_next_pc_monotonic_ns',
            f'{prefix}_interpolation_alpha',
            f'{prefix}_is_exact',
        ])
    for role in VIVE_ROLES:
        prefix = f'vive_{role}'
        columns.extend([
            f'{prefix}_prev_raw_index',
            f'{prefix}_next_raw_index',
            f'{prefix}_prev_pc_monotonic_ns',
            f'{prefix}_next_pc_monotonic_ns',
            f'{prefix}_interpolation_alpha',
            f'{prefix}_is_exact',
        ])
    for camera_role in FRAME_TIMESTAMP_FILE_NAMES:
        prefix = f'dji_{camera_role}'
        columns.extend([
            f'{prefix}_frame_index',
            f'{prefix}_source_pc_monotonic_ns',
            f'{prefix}_snap_error_ns',
        ])
    return columns


def _write_tactile_hdf5(
    output_path: Path,
    session_id: str,
    hand: str,
    samples: list[dict[str, Any]],
    fps: float,
) -> None:
    output_path.parent.mkdir(parents=True, exist_ok=True)
    frame_count = len(samples)
    pressure_matrix = np.stack([sample['pressure'] for sample in samples], axis=0).astype(np.float32)
    with h5py.File(output_path, 'w') as file:
        file.attrs['sourceSessionId'] = session_id
        file.attrs['hand'] = hand
        file.attrs['sampleRateHz'] = float(fps)
        file.attrs['pressureDataLength'] = TACTILE_PRESSURE_LENGTH
        file.attrs['normalizedPcTimeZero'] = True
        file.attrs['interpolationMethod'] = 'linear'
        file.create_dataset('frame_index', data=np.arange(frame_count, dtype=np.int32))
        file.create_dataset('pc_time_ns', data=np.asarray([sample['pc_time_ns'] for sample in samples], dtype=np.float64))
        file.create_dataset('pressure_data', data=pressure_matrix, compression='gzip')
        file.create_dataset('source_prev_raw_index', data=np.asarray([sample['metadata']['previousRawIndex'] for sample in samples], dtype=np.int32))
        file.create_dataset('source_next_raw_index', data=np.asarray([sample['metadata']['followingRawIndex'] for sample in samples], dtype=np.int32))
        file.create_dataset('source_prev_pc_monotonic_ns', data=np.asarray([sample['metadata']['previousPcMonotonicNs'] for sample in samples], dtype=np.float64))
        file.create_dataset('source_next_pc_monotonic_ns', data=np.asarray([sample['metadata']['followingPcMonotonicNs'] for sample in samples], dtype=np.float64))
        file.create_dataset('interpolation_alpha', data=np.asarray([sample['metadata']['interpolationAlpha'] for sample in samples], dtype=np.float64))
        file.create_dataset('is_exact', data=np.asarray([1 if sample['metadata']['isExact'] else 0 for sample in samples], dtype=np.uint8))


def _write_jsonl(output_path: Path, records: Iterable[dict[str, Any]]) -> None:
    output_path.parent.mkdir(parents=True, exist_ok=True)
    with output_path.open('w', encoding='utf-8') as file:
        for record in records:
            file.write(json.dumps(record, ensure_ascii=False))
            file.write('\n')


def _write_sync_csv(output_path: Path, rows: list[dict[str, Any]]) -> None:
    output_path.parent.mkdir(parents=True, exist_ok=True)
    fieldnames = _build_sync_csv_columns()
    with output_path.open('w', encoding='utf-8', newline='') as file:
        writer = csv.DictWriter(file, fieldnames=fieldnames)
        writer.writeheader()
        for row in rows:
            writer.writerow(row)


def _write_info_jsonl(output_path: Path, records: Iterable[dict[str, Any]]) -> None:
    _write_jsonl(output_path, records)


def _drain_stream(stream: Any, chunks: list[bytes]) -> None:
    if stream is None:
        return
    chunks.append(stream.read())


def _iter_jpeg_frames_from_pipe(stream: Any) -> Iterable[bytes]:
    buffer = bytearray()
    while True:
        chunk = stream.read(1024 * 1024)
        if not chunk:
            break
        buffer.extend(chunk)
        while True:
            start_index = buffer.find(JPEG_SOI)
            if start_index < 0:
                if len(buffer) > 1:
                    del buffer[:-1]
                break
            if start_index > 0:
                del buffer[:start_index]
            end_index = buffer.find(JPEG_EOI, len(JPEG_SOI))
            if end_index < 0:
                break
            frame_end = end_index + len(JPEG_EOI)
            yield bytes(buffer[:frame_end])
            del buffer[:frame_end]

    if buffer.find(JPEG_SOI) >= 0:
        raise RuntimeError('incomplete JPEG frame at end of ffmpeg pipe')


def _iter_video_jpeg_frames(
    source_video_path: Path,
    ffmpeg_path: str,
    first_pts_s: float,
    last_pts_s: float,
) -> Iterable[bytes]:
    if last_pts_s < first_pts_s:
        raise RuntimeError(f'video extract PTS range is invalid: {first_pts_s}-{last_pts_s}')
    seek_start_s = max(0.0, first_pts_s - DIRECT_VIDEO_EXTRACT_GUARD_S)
    read_duration_s = max(
        DIRECT_VIDEO_EXTRACT_GUARD_S,
        last_pts_s - seek_start_s + DIRECT_VIDEO_EXTRACT_GUARD_S,
    )
    select_start_s = first_pts_s - DIRECT_VIDEO_PTS_EPSILON_S
    select_end_s = last_pts_s + DIRECT_VIDEO_PTS_EPSILON_S
    command = [
        ffmpeg_path,
        '-hide_banner',
        '-loglevel', 'error',
        '-nostdin',
        '-copyts',
        '-ss', f'{seek_start_s:.6f}',
        '-t', f'{read_duration_s:.6f}',
        '-i', str(source_video_path),
        '-map', '0:v:0',
        '-vf', f'select=between(t\\,{select_start_s:.9f}\\,{select_end_s:.9f})',
        '-vsync', '0',
        '-q:v', '2',
        '-f', 'image2pipe',
        '-vcodec', 'mjpeg',
        'pipe:1',
    ]
    try:
        process = subprocess.Popen(
            command,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
    except FileNotFoundError as exc:
        raise RuntimeError(f'ffmpeg pipe failed, executable not found: {ffmpeg_path}') from exc

    stderr_chunks: list[bytes] = []
    stderr_thread = threading.Thread(
        target=_drain_stream,
        args=(process.stderr, stderr_chunks),
        daemon=True,
    )
    stderr_thread.start()

    try:
        if process.stdout is None:
            raise RuntimeError('ffmpeg pipe did not expose stdout')
        yield from _iter_jpeg_frames_from_pipe(process.stdout)
        process.stdout.close()
        return_code = process.wait()
        stderr_thread.join()
        if return_code != 0:
            stderr = b''.join(stderr_chunks).decode('utf-8', errors='replace').strip()
            raise RuntimeError(
                f'ffmpeg JPEG pipe failed for {path_to_text(source_video_path)}: '
                f'{stderr or "no output"}'
            )
    except BaseException:
        if process.poll() is None:
            process.kill()
            process.wait()
        stderr_thread.join()
        raise


def _foxglove_timestamp_from_ns(timestamp_ns: int) -> dict[str, int]:
    return {
        'sec': int(timestamp_ns // 1_000_000_000),
        'nsec': int(timestamp_ns % 1_000_000_000),
    }


def _build_foxglove_compressed_image_message(
    camera_role: str,
    log_time_ns: int,
    jpeg_bytes: bytes,
) -> bytes:
    payload = {
        'timestamp': _foxglove_timestamp_from_ns(log_time_ns),
        'frame_id': f'ego_dji/{camera_role}',
        'data': base64.b64encode(jpeg_bytes).decode('ascii'),
        'format': 'jpeg',
    }
    return json.dumps(payload, ensure_ascii=False, separators=(',', ':')).encode('utf-8')


def _require_direct_frame_range(camera_role: str, records: tuple[DjiMappedFrame, ...]) -> tuple[str, int, int, float, float]:
    if not records:
        raise RuntimeError(f'DJI {camera_role} missing frame records')
    source_video_path = records[0].source_video_path
    first_source_frame_index = records[0].source_frame_index
    first_pts_s = records[0].source_video_pts_s
    last_source_frame_index = records[-1].source_frame_index
    last_pts_s = records[-1].source_video_pts_s
    if not source_video_path:
        raise RuntimeError(f'DJI {camera_role} missing sourceVideoPath')
    if first_source_frame_index is None or last_source_frame_index is None:
        raise RuntimeError(f'DJI {camera_role} missing sourceFrameIndex')
    if first_pts_s is None or last_pts_s is None:
        raise RuntimeError(f'DJI {camera_role} missing sourceVideoPtsS')
    expected_count = last_source_frame_index - first_source_frame_index + 1
    if expected_count != len(records):
        raise RuntimeError(
            f'DJI {camera_role} source frame range is not contiguous: '
            f'first={first_source_frame_index}, last={last_source_frame_index}, count={len(records)}'
        )
    for record in records:
        expected_source_frame_index = first_source_frame_index + (record.master_tick_index - records[0].master_tick_index)
        if record.source_video_path != source_video_path:
            raise RuntimeError(f'DJI {camera_role} inconsistent sourceVideoPath in direct long-video records')
        if record.source_frame_index != expected_source_frame_index:
            raise RuntimeError(
                f'DJI {camera_role} sourceFrameIndex is not contiguous: '
                f'expected={expected_source_frame_index}, actual={record.source_frame_index}'
            )
        if record.source_video_pts_s is None:
            raise RuntimeError(f'DJI {camera_role} incomplete sourceVideoPtsS')
    return source_video_path, first_source_frame_index, last_source_frame_index, float(first_pts_s), float(last_pts_s)


def _write_dji_mcap(
    output_path: Path,
    session_id: str,
    camera_role: str,
    tick_period_ns: float,
    dji_records: tuple[DjiMappedFrame, ...],
    all_records: list[DjiMappedFrame],
    ffmpeg_path: str,
) -> None:
    if not dji_records:
        return
    for mapped_frame in all_records:
        if mapped_frame.source_video_path != dji_records[0].source_video_path:
            raise RuntimeError(f'DJI {camera_role} inconsistent sourceVideoPath in direct long-video records')
    source_video_path_text, first_source_frame_index, _last_source_frame_index, first_pts_s, last_pts_s = _require_direct_frame_range(camera_role, dji_records)
    source_video_path = Path(source_video_path_text)
    if not source_video_path.is_file():
        raise RuntimeError(f'DJI {camera_role} source video does not exist: {path_to_text(source_video_path)}')

    output_path.parent.mkdir(parents=True, exist_ok=True)
    selected_by_source_frame_index = {
        mapped_frame.source_frame_index: output_index
        for output_index, mapped_frame in enumerate(dji_records)
    }
    if len(selected_by_source_frame_index) != len(dji_records):
        raise RuntimeError(f'DJI {camera_role} contains duplicate selected source frame indices')

    extracted_frame_count = 0
    exported_frame_count = 0
    previous_output_index = -1
    with output_path.open('wb') as file:
        writer = Writer(file)
        writer.start(profile='multimodel_data_collection', library='python mcap 1.3.1')
        schema_id = writer.register_schema(
            name=FOXGLOVE_COMPRESSED_IMAGE_SCHEMA_NAME,
            encoding='jsonschema',
            data=json.dumps(FOXGLOVE_COMPRESSED_IMAGE_SCHEMA, ensure_ascii=False, separators=(',', ':')).encode('utf-8'),
        )
        channel_id = writer.register_channel(
            topic=f'ego_dji/{camera_role}',
            message_encoding='json',
            schema_id=schema_id,
            metadata={
                'cameraRole': camera_role,
                'sourceSessionId': session_id,
                'sourceVideoPath': path_to_text(source_video_path),
                'normalizedPcTimeZero': 'true',
                'schemaName': FOXGLOVE_COMPRESSED_IMAGE_SCHEMA_NAME,
            },
        )
        for extracted_offset, jpeg_bytes in enumerate(
            _iter_video_jpeg_frames(source_video_path, ffmpeg_path, first_pts_s, last_pts_s)
        ):
            source_frame_index = first_source_frame_index + extracted_offset
            extracted_frame_count += 1
            output_index = selected_by_source_frame_index.get(source_frame_index)
            if output_index is None:
                continue
            if output_index <= previous_output_index:
                raise RuntimeError(f'DJI {camera_role} selected frames are not in output order')
            previous_output_index = output_index
            log_time_ns = int(round(output_index * tick_period_ns))
            writer.add_message(
                channel_id=channel_id,
                log_time=log_time_ns,
                data=_build_foxglove_compressed_image_message(camera_role, log_time_ns, jpeg_bytes),
                publish_time=log_time_ns,
                sequence=output_index,
            )
            exported_frame_count += 1
        writer.finish()

    if extracted_frame_count != len(dji_records):
        raise RuntimeError(
            f'DJI {camera_role} extracted frame count does not match master timeline range: '
            f'extracted={extracted_frame_count}, expected={len(dji_records)}'
        )
    if exported_frame_count != len(dji_records):
        raise RuntimeError(
            f'DJI {camera_role} exported frame count does not match master timeline range: '
            f'exported={exported_frame_count}, expected={len(dji_records)}'
        )


def _write_dji_mcap_export(
    output_path: Path,
    session_id: str,
    camera_role: str,
    tick_period_ns: float,
    dji_records: tuple[DjiMappedFrame, ...],
    all_records: list[DjiMappedFrame],
    ffmpeg_path: str,
) -> DjiExportSummary:
    _write_dji_mcap(
        output_path=output_path,
        session_id=session_id,
        camera_role=camera_role,
        tick_period_ns=tick_period_ns,
        dji_records=dji_records,
        all_records=all_records,
        ffmpeg_path=ffmpeg_path,
    )
    return DjiExportSummary(
        camera_role=camera_role,
        status='success',
        message='exported',
        output_mcap_path=path_to_text(output_path),
        frame_count=len(dji_records),
    )


def _build_info_records(
    session_id: str,
    session_entry: dict[str, Any],
    output_dir: Path,
    frame_count: int,
    sample_rate_hz: float,
    tick_period_ns: float,
    tick1_ns: float,
    missing_streams: tuple[str, ...],
    dji_exports: tuple[DjiExportSummary, ...],
) -> list[dict[str, Any]]:
    raw_root = output_dir / 'raw'
    records = [
        {
            'type': 'source_session',
            'sourceSessionId': session_id,
            'sourceSessionDir': path_to_text(session_entry['session_dir']),
            'djiVideoDir': path_to_text(session_entry['dji_video_dir']),
            'tactileRawDir': path_to_text(session_entry['tactile_raw_dir']),
            'manusRawDir': path_to_text(session_entry['manus_raw_dir']),
            'viveRawDir': path_to_text(session_entry['vive_raw_dir']),
            'coreTrackerDir': path_to_text(session_entry.get('core_tracker_dir', session_entry['session_dir'] / 'core_tracker')),
        },
        {
            'type': 'master_timeline',
            'sampleRateHz': float(sample_rate_hz),
            'tickPeriodNs': float(tick_period_ns),
            'tick1Ns': float(tick1_ns),
            'frameCount': int(frame_count),
            'normalizedEndPcTimeNs': float((frame_count - 1) * tick_period_ns) if frame_count > 0 else 0.0,
        },
        {
            'type': 'interpolation_policy',
            'tactile': 'linear',
            'manusPosition': 'linear',
            'manusRotation': 'slerp',
            'vivePosition': 'linear',
            'viveRotation': 'slerp',
            'dji': 'master timeline overlap only',
            'stableDji60HzAssumption': True,
        },
        {
            'type': 'output_paths',
            'outputDir': path_to_text(output_dir),
            'trackingDir': path_to_text(raw_root / 'tracking'),
            'tactileDir': path_to_text(raw_root / 'tactile'),
            'egoDjiDir': path_to_text(raw_root / 'ego_dji'),
            'timeSyncDir': path_to_text(raw_root / 'time_sync'),
        },
        {
            'type': 'stream_availability',
            'missingStreams': list(missing_streams),
            'hasAnyNonDjiData': frame_count > 0,
            'hasAnyDjiData': any(export.status == 'success' for export in dji_exports),
        },
    ]
    for export in dji_exports:
        records.append(
            {
                'type': 'dji_export',
                'cameraRole': export.camera_role,
                'status': export.status,
                'message': export.message,
                'outputMcapPath': export.output_mcap_path,
                'frameCount': export.frame_count,
            }
        )
    return records


def _build_session_resample_store(
    context: Any,
    session_result: Any,
    next_data_index: int,
    ffmpeg_path: str | None,
) -> tuple[SessionResampleStoreSummary, int]:
    session_id = session_result.session_id
    master_timeline_fps = _context_master_timeline_fps(context)
    session_entry = (getattr(context, 'session_index', {}) or {}).get(session_id)
    if not session_entry:
        return (
            SessionResampleStoreSummary(
                session_id=session_id,
                status='failed',
                message='session_index 中缺少该 session，无法导出',
                data_index=None,
                output_dir_path=None,
                frame_count=0,
                sync_csv_path=None,
                info_jsonl_path=None,
                missing_required_streams=tuple(),
                dji_exports=tuple(),
            ),
            next_data_index,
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
            next_data_index,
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
            next_data_index,
        )

    tick1_ns = getattr(session_result, 'tick1_ns', None)
    tick_period_ns = float(getattr(session_result, 'tick_period_ns', 1e9 / master_timeline_fps))
    if tick1_ns is None:
        return (
            SessionResampleStoreSummary(
                session_id=session_id,
                status='failed',
                message='master timeline 缺少 tick1_ns',
                data_index=None,
                output_dir_path=None,
                frame_count=0,
                sync_csv_path=None,
                info_jsonl_path=None,
                missing_required_streams=tuple(),
                dji_exports=tuple(),
            ),
            next_data_index,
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
            next_data_index,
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
            next_data_index,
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
                next_data_index,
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
                next_data_index,
            )

    frame_count = full_frame_count - discard_tail_frame_count

    active_dji_camera_rules = tuple(session_entry.get('active_dji_camera_rules') or ())
    dji_overlap_records, missing_dji_streams = _load_optional_dji_overlap_records(
        session_entry,
        active_dji_camera_rules,
        frame_count,
    )
    missing_streams = tuple(missing_required_streams + missing_dji_streams)

    if dji_overlap_records and not ffmpeg_path:
        return (
            SessionResampleStoreSummary(
                session_id=session_id,
                status='failed',
                message='missing ffmpeg path for dji export',
                data_index=None,
                output_dir_path=None,
                frame_count=frame_count,
                sync_csv_path=None,
                info_jsonl_path=None,
                missing_required_streams=tuple(),
                dji_exports=tuple(),
            ),
            next_data_index,
        )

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
                raise RuntimeError(f'tactile {hand} 在 frame={frame_index} 无法继续插值')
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
                raise RuntimeError(f'manus {hand} 在 frame={frame_index} 无法继续插值')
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
                raise RuntimeError(f'vive {role} 在 frame={frame_index} 无法继续插值')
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

    data_root = Path(getattr(context, 'data_block_root', None) or (context.repo_root / DATA_DIR_NAME))
    block_id = str(session_entry.get('block_id') or 'unblocked')
    data_root.mkdir(parents=True, exist_ok=True)
    output_session_id = str(session_entry.get('output_session_id') or Path(session_entry['session_dir']).name or session_id)
    output_dir = data_root / block_id / 'sessions' / output_session_id
    dji_exports: list[DjiExportSummary] = []
    try:
        raw_root = output_dir / 'raw'
        tactile_root = raw_root / 'tactile'
        tracking_root = raw_root / 'tracking'
        ego_dji_root = raw_root / 'ego_dji'
        time_sync_root = raw_root / 'time_sync'

        if 'left' in tactile_export:
            _write_tactile_hdf5(
                tactile_root / 'left_hand' / 'left_raw.hdf5',
                session_id,
                'left',
                tactile_export['left'],
                master_timeline_fps,
            )
        if 'right' in tactile_export:
            _write_tactile_hdf5(
                tactile_root / 'right_hand' / 'right_raw.hdf5',
                session_id,
                'right',
                tactile_export['right'],
                master_timeline_fps,
            )
        if any(record['hands'] for record in manus_lines):
            _write_jsonl(tracking_root / 'manus_skeleton_raw.jsonl', manus_lines)
        if any(record['roles'] for record in vive_lines):
            _write_jsonl(tracking_root / 'vive_tracker_manus.jsonl', vive_lines)
        _write_sync_csv(time_sync_root / SYNC_CSV_FILE_NAME, sync_rows)

        dji_exports_by_role: dict[str, DjiExportSummary] = {}
        dji_export_futures = {}
        with ThreadPoolExecutor(max_workers=max(1, len(active_dji_camera_rules))) as executor:
            for camera_role, _, _ in active_dji_camera_rules:
                if camera_role not in dji_overlap_records:
                    dji_exports_by_role[camera_role] = DjiExportSummary(
                        camera_role=camera_role,
                        status='failed',
                        message='missing master timeline overlap records',
                        output_mcap_path=None,
                        frame_count=0,
                    )
                    continue
                all_records, overlap_records = dji_overlap_records[camera_role]
                mcap_output_path = ego_dji_root / DJI_OUTPUT_DIR_NAMES[camera_role] / DJI_OUTPUT_FILE_NAMES[camera_role]
                future = executor.submit(
                    _write_dji_mcap_export,
                    output_path=mcap_output_path,
                    session_id=session_id,
                    camera_role=camera_role,
                    tick_period_ns=tick_period_ns,
                    dji_records=overlap_records,
                    all_records=all_records,
                    ffmpeg_path=ffmpeg_path or 'ffmpeg',
                )
                dji_export_futures[future] = camera_role

            for future in as_completed(dji_export_futures):
                export = future.result()
                dji_exports_by_role[export.camera_role] = export

        for camera_role, _, _ in active_dji_camera_rules:
            export = dji_exports_by_role.get(camera_role)
            if export is not None:
                dji_exports.append(export)

        info_records = _build_info_records(
            session_id=session_id,
            session_entry=session_entry,
            output_dir=output_dir,
            frame_count=frame_count,
            sample_rate_hz=master_timeline_fps,
            tick_period_ns=tick_period_ns,
            tick1_ns=tick1_ns,
            missing_streams=missing_streams,
            dji_exports=tuple(dji_exports),
        )
        _write_info_jsonl(time_sync_root / INFO_JSONL_FILE_NAME, info_records)

        return (
            SessionResampleStoreSummary(
                session_id=session_id,
                status='success',
                message='resampled and stored' if not missing_streams else 'resampled and stored with missing streams',
                data_index=next_data_index,
                output_dir_path=path_to_text(output_dir),
                frame_count=frame_count,
                sync_csv_path=path_to_text(time_sync_root / SYNC_CSV_FILE_NAME),
                info_jsonl_path=path_to_text(time_sync_root / INFO_JSONL_FILE_NAME),
                missing_required_streams=missing_streams,
                dji_exports=tuple(dji_exports),
            ),
            next_data_index + 1,
        )
    except Exception:
        shutil.rmtree(output_dir, ignore_errors=True)
        raise


def _prepare_data_block_metadata(context: Any) -> None:
    data_root = Path(getattr(context, 'data_block_root', None) or (context.repo_root / DATA_DIR_NAME))
    for block_id, block_entry in sorted((getattr(context, 'block_index', {}) or {}).items()):
        output_block_dir = data_root / block_id
        output_block_dir.mkdir(parents=True, exist_ok=True)
        block_meta_path = Path(block_entry.get('block_meta_path') or '')
        if block_meta_path.is_file():
            shutil.copy2(block_meta_path, output_block_dir / 'block_meta.json')


def resample_and_store(context: Any) -> ResampleStoreBatchSummary:
    master_summary = (getattr(context, 'step_summaries', {}) or {}).get('master_timeline')
    if master_summary is None:
        raise RuntimeError('缺少 master_timeline summary，无法执行 step4')

    ffmpeg_path: str | None = None
    active_any_dji = any(
        bool((getattr(context, 'session_index', {}) or {}).get(session_result.session_id, {}).get('active_dji_camera_rules'))
        for session_result in master_summary.session_results
    )
    if active_any_dji:
        ffmpeg_path = _resolve_ffmpeg_path(context)
        _run_command([ffmpeg_path, '-version'], '检测 ffmpeg')

    _prepare_data_block_metadata(context)
    next_data_index = _resolve_next_data_index(Path(getattr(context, 'data_block_root', None) or (context.repo_root / DATA_DIR_NAME)))
    session_results: list[SessionResampleStoreSummary] = []
    for session_result in master_summary.session_results:
        try:
            summary, next_data_index = _build_session_resample_store(
                context=context,
                session_result=session_result,
                next_data_index=next_data_index,
                ffmpeg_path=ffmpeg_path,
            )
        except Exception as error:
            summary = SessionResampleStoreSummary(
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
        session_results.append(summary)

    batch_summary = ResampleStoreBatchSummary(
        session_count=len(session_results),
        succeeded_session_count=sum(1 for session in session_results if session.status == 'success'),
        failed_session_count=sum(1 for session in session_results if session.status != 'success'),
        session_results=tuple(session_results),
    )
    context.step_summaries['resample_and_store'] = batch_summary
    return batch_summary
