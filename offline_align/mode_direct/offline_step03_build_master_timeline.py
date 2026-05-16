"""离线对齐 step03：构建主时间轴。

把触觉 / Manus 骨骼 / Vive Tracker / 各路 DJI 视频的时间戳合到一起，
生成统一的主时间轴（默认 60 Hz），并写成 sync_master_timeline_60Hz.csv
与 info.jsonl，作为 step04 重采样各路数据的基准。

输入：各模态 jsonl 时间戳 + step02 产出的 dji_*_frame_timestamps.jsonl
输出：会话的 time_sync/ 目录
"""
from __future__ import annotations

import json
import math
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from offline_common import (
    FRAME_TIMESTAMP_FILE_NAMES,
    MANUS_HANDS,
    TACTILE_HANDS,
    VIVE_ROLES,
    is_manus_tracker_stream_record,
    iter_jsonl_records as _iter_jsonl_records,
    normalize_frame_index as _normalize_frame_index,
    normalize_pc_monotonic_ns as _normalize_pc_monotonic_ns,
    normalize_pc_unix_ms as _normalize_pc_unix_ms,
    normalize_tracker_role,
    parse_float as _parse_float,
    path_to_text,
    unix_ms_to_iso,
)
from offline_config import require_config_value

MASTER_TIMELINE_SUMMARY_FILE_NAME = 'master_timeline_summary.json'


@dataclass(frozen=True)
class StreamSnapshot:
    stream_name: str
    stream_type: str
    input_path: str
    first_frame_pc_monotonic_ns: float
    first_frame_pc_unix_ms: float | None
    frame_count: int


@dataclass(frozen=True)
class DjiMasterTimelineResult:
    camera_role: str
    status: str
    message: str
    input_jsonl_path: str | None
    output_jsonl_path: str | None
    frame_count: int
    dji_shift_ns: float | None
    first_frame_tick_index: int | None
    max_snap_error_ns: float | None


@dataclass(frozen=True)
class SessionMasterTimelineSummary:
    session_id: str
    status: str
    message: str
    summary_path: str | None
    tick_period_ns: float
    tick0_ns: float | None
    tick1_ns: float | None
    valid_streams: tuple[StreamSnapshot, ...]
    missing_streams: tuple[str, ...]
    dji_results: tuple[DjiMasterTimelineResult, ...]


@dataclass(frozen=True)
class MasterTimelineBatchSummary:
    session_count: int
    succeeded_session_count: int
    failed_session_count: int
    session_results: tuple[SessionMasterTimelineSummary, ...]


@dataclass(frozen=True)
class DjiStreamInput:
    camera_role: str
    input_jsonl_path: Path
    output_jsonl_path: Path
    records: tuple[dict[str, Any], ...]
    source_video_path: str | None
    first_frame_pc_monotonic_ns: float
    first_frame_pc_unix_ms: float | None
    first_frame_index: int


def _load_dji_stream(camera_role: str, jsonl_path: Path) -> DjiStreamInput | None:
    records: list[dict[str, Any]] = []
    for order_index, record in enumerate(_iter_jsonl_records(jsonl_path)):
        pc_monotonic_ns = _normalize_pc_monotonic_ns(record)
        if pc_monotonic_ns is None:
            continue
        normalized_record = dict(record)
        normalized_record['_normalizedFrameIndex'] = _normalize_frame_index(record, order_index)
        normalized_record['_normalizedPcMonotonicNs'] = float(pc_monotonic_ns)
        normalized_record['_normalizedPcUnixMs'] = _normalize_pc_unix_ms(record)
        records.append(normalized_record)

    if not records:
        return None

    records.sort(key=lambda item: (item['_normalizedFrameIndex'], item['_normalizedPcMonotonicNs']))
    first_record = records[0]
    output_jsonl_path = jsonl_path.with_name(f'{jsonl_path.stem}_master_timeline.jsonl')
    return DjiStreamInput(
        camera_role=camera_role,
        input_jsonl_path=jsonl_path,
        output_jsonl_path=output_jsonl_path,
        records=tuple(records),
        source_video_path=first_record.get('sourceVideoPath') if isinstance(first_record.get('sourceVideoPath'), str) else None,
        first_frame_pc_monotonic_ns=float(first_record['_normalizedPcMonotonicNs']),
        first_frame_pc_unix_ms=(
            float(first_record['_normalizedPcUnixMs'])
            if first_record['_normalizedPcUnixMs'] is not None
            else None
        ),
        first_frame_index=int(first_record['_normalizedFrameIndex']),
    )


def _load_first_record(jsonl_path: Path) -> dict[str, Any] | None:
    for record in _iter_jsonl_records(jsonl_path):
        if _normalize_pc_monotonic_ns(record) is None:
            continue
        return record
    return None


def _load_first_records_by_field(
    jsonl_path: Path,
    field_name: str,
    accepted_values: tuple[str, ...],
) -> dict[str, dict[str, Any]]:
    first_records: dict[str, dict[str, Any]] = {}
    remaining = set(accepted_values)
    if not jsonl_path.is_file():
        return first_records

    for record in _iter_jsonl_records(jsonl_path):
        if not remaining:
            break
        if _normalize_pc_monotonic_ns(record) is None:
            continue
        field_value = record.get(field_name)
        if not isinstance(field_value, str):
            continue
        raw_normalized_value = field_value.strip().lower()
        normalized_value = normalize_tracker_role(field_value) if field_name == 'role' else raw_normalized_value
        if normalized_value in remaining:
            first_records[normalized_value] = record
            remaining.remove(normalized_value)
        elif raw_normalized_value in remaining:
            first_records[raw_normalized_value] = record
            remaining.remove(raw_normalized_value)
    return first_records


def _load_preferred_tracker_first_records(
    jsonl_path: Path,
    accepted_values: tuple[str, ...],
) -> dict[str, dict[str, Any]]:
    fallback_records: dict[str, dict[str, Any]] = {}
    preferred_records: dict[str, dict[str, Any]] = {}
    accepted = set(accepted_values)
    if not jsonl_path.is_file():
        return fallback_records

    for record in _iter_jsonl_records(jsonl_path):
        if _normalize_pc_monotonic_ns(record) is None:
            continue
        normalized_role = normalize_tracker_role(record.get('role'))
        if normalized_role not in accepted:
            continue
        fallback_records.setdefault(normalized_role, record)
        if is_manus_tracker_stream_record(record):
            preferred_records.setdefault(normalized_role, record)
        if len(preferred_records) == len(accepted):
            break

    return {**fallback_records, **preferred_records}


def _build_stream_snapshot(
    stream_name: str,
    stream_type: str,
    input_path: Path,
    record: dict[str, Any],
    frame_count: int = 1,
) -> StreamSnapshot:
    first_frame_pc_monotonic_ns = _normalize_pc_monotonic_ns(record)
    if first_frame_pc_monotonic_ns is None:
        raise RuntimeError(f'流 {stream_name} 缺少 pcMonotonicNs/pcArrivalMonotonicNs')
    return StreamSnapshot(
        stream_name=stream_name,
        stream_type=stream_type,
        input_path=path_to_text(input_path),
        first_frame_pc_monotonic_ns=float(first_frame_pc_monotonic_ns),
        first_frame_pc_unix_ms=_normalize_pc_unix_ms(record),
        frame_count=frame_count,
    )


def _collect_tactile_streams(session_entry: dict[str, Any]) -> tuple[list[StreamSnapshot], list[str]]:
    tactile_dir = session_entry['tactile_raw_dir']
    snapshots: list[StreamSnapshot] = []
    missing: list[str] = []
    for hand in TACTILE_HANDS:
        input_path = tactile_dir / f'{hand}.jsonl'
        record = _load_first_record(input_path)
        stream_name = f'tactile:{hand}'
        if record is None:
            missing.append(stream_name)
            continue
        snapshots.append(_build_stream_snapshot(stream_name, 'tactile', input_path, record))
    return snapshots, missing


def _collect_manus_streams(session_entry: dict[str, Any]) -> tuple[list[StreamSnapshot], list[str]]:
    manus_path = session_entry['manus_raw_dir'] / 'manus_raw.jsonl'
    first_records = _load_first_records_by_field(manus_path, 'hand', MANUS_HANDS)
    snapshots: list[StreamSnapshot] = []
    missing: list[str] = []
    for hand in MANUS_HANDS:
        stream_name = f'manus:{hand}'
        record = first_records.get(hand)
        if record is None:
            missing.append(stream_name)
            continue
        snapshots.append(_build_stream_snapshot(stream_name, 'manus', manus_path, record))
    return snapshots, missing


def _collect_vive_streams(session_entry: dict[str, Any]) -> tuple[list[StreamSnapshot], list[str]]:
    core_tracker_path = session_entry.get('core_tracker_dir', session_entry['session_dir'] / 'core_tracker') / 'core_tracker.jsonl'
    vive_path = core_tracker_path if core_tracker_path.is_file() else session_entry['vive_raw_dir'] / 'vive_raw.jsonl'
    first_records = (
        _load_preferred_tracker_first_records(vive_path, VIVE_ROLES)
        if core_tracker_path.is_file()
        else _load_first_records_by_field(vive_path, 'role', VIVE_ROLES)
    )
    if 'head' not in first_records:
        legacy_chest = _load_first_records_by_field(vive_path, 'role', ('chest',)).get('chest')
        if legacy_chest is not None:
            first_records['head'] = {
                **legacy_chest,
                'role': 'head',
                'originalRole': legacy_chest.get('role', 'chest'),
            }
    snapshots: list[StreamSnapshot] = []
    missing: list[str] = []
    for role in VIVE_ROLES:
        stream_name = f'vive:{role}'
        record = first_records.get(role)
        if record is None:
            missing.append(stream_name)
            continue
        snapshots.append(_build_stream_snapshot(stream_name, 'vive', vive_path, record))
    return snapshots, missing


def _collect_dji_streams(
    session_entry: dict[str, Any],
    active_dji_camera_rules: tuple[tuple[str, str, str], ...],
) -> tuple[list[DjiStreamInput], list[StreamSnapshot], list[str]]:
    dji_video_dir = session_entry['dji_video_dir']
    dji_inputs: list[DjiStreamInput] = []
    snapshots: list[StreamSnapshot] = []
    missing: list[str] = []
    for camera_role, _, _ in active_dji_camera_rules:
        input_path = dji_video_dir / FRAME_TIMESTAMP_FILE_NAMES[camera_role]
        dji_stream = _load_dji_stream(camera_role, input_path)
        stream_name = f'dji:{camera_role}'
        if dji_stream is None:
            missing.append(stream_name)
            continue
        dji_inputs.append(dji_stream)
        first_record = dji_stream.records[0]
        snapshots.append(
            StreamSnapshot(
                stream_name=stream_name,
                stream_type='dji',
                input_path=path_to_text(input_path),
                first_frame_pc_monotonic_ns=float(dji_stream.first_frame_pc_monotonic_ns),
                first_frame_pc_unix_ms=dji_stream.first_frame_pc_unix_ms,
                frame_count=len(dji_stream.records),
            )
        )
    return dji_inputs, snapshots, missing


def _nearest_integer(value: float) -> int:
    if value >= 0.0:
        return int(math.floor(value + 0.5))
    return int(math.ceil(value - 0.5))


def _positive_mod(value: float, period: float) -> float:
    wrapped = math.fmod(value, period)
    if wrapped < 0.0:
        wrapped += period
    return wrapped


def _nearest_lattice_shift_ns(first_frame_ns: float, tick1_ns: float, tick_period_ns: float) -> float:
    diff = tick1_ns - first_frame_ns
    nearest_multiple = _nearest_integer(diff / tick_period_ns)
    return diff - nearest_multiple * tick_period_ns


def _evaluate_tick1_candidate(
    candidate_tick1_ns: float,
    first_frame_ns_values: tuple[float, ...],
    tick_period_ns: float,
) -> tuple[float, float, tuple[float, ...]]:
    shifts = tuple(
        _nearest_lattice_shift_ns(first_frame_ns, candidate_tick1_ns, tick_period_ns)
        for first_frame_ns in first_frame_ns_values
    )
    objective = sum(shift * shift for shift in shifts)
    max_abs_shift = max(abs(shift) for shift in shifts) if shifts else 0.0
    return objective, max_abs_shift, shifts


def _solve_tick1(first_frame_ns_values: tuple[float, ...], tick0_ns: float, tick_period_ns: float) -> tuple[float, tuple[float, ...]]:
    if not first_frame_ns_values:
        return tick0_ns, tuple()

    half_period_ns = tick_period_ns / 2.0
    phases = tuple(_positive_mod(first_frame_ns - tick0_ns, tick_period_ns) for first_frame_ns in first_frame_ns_values)
    boundaries = {0.0, tick_period_ns}
    for phase in phases:
        boundaries.add(_positive_mod(phase - half_period_ns, tick_period_ns))
        boundaries.add(_positive_mod(phase + half_period_ns, tick_period_ns))

    sorted_boundaries = sorted(boundaries)
    best_tick1_ns = tick0_ns
    best_shifts: tuple[float, ...] = tuple()
    best_objective = math.inf
    best_max_abs_shift = math.inf

    for index, low in enumerate(sorted_boundaries[:-1]):
        high = sorted_boundaries[index + 1]
        if high - low <= 1e-9:
            continue
        probe_offset = (low + high) / 2.0
        adjusted_phases = []
        for phase in phases:
            nearest_period = _nearest_integer((probe_offset - phase) / tick_period_ns)
            adjusted_phases.append(phase + nearest_period * tick_period_ns)
        unclamped_offset = sum(adjusted_phases) / len(adjusted_phases)
        candidate_offset = min(max(unclamped_offset, low), high)
        if candidate_offset >= tick_period_ns:
            candidate_offset -= tick_period_ns
        candidate_tick1_ns = tick0_ns + candidate_offset
        objective, max_abs_shift, shifts = _evaluate_tick1_candidate(
            candidate_tick1_ns,
            first_frame_ns_values,
            tick_period_ns,
        )
        if objective < best_objective - 1e-6:
            best_tick1_ns = candidate_tick1_ns
            best_shifts = shifts
            best_objective = objective
            best_max_abs_shift = max_abs_shift
            continue
        if abs(objective - best_objective) <= 1e-6 and max_abs_shift < best_max_abs_shift - 1e-6:
            best_tick1_ns = candidate_tick1_ns
            best_shifts = shifts
            best_objective = objective
            best_max_abs_shift = max_abs_shift
            continue
        if (
            abs(objective - best_objective) <= 1e-6
            and abs(max_abs_shift - best_max_abs_shift) <= 1e-6
            and candidate_tick1_ns < best_tick1_ns
        ):
            best_tick1_ns = candidate_tick1_ns
            best_shifts = shifts

    return best_tick1_ns, best_shifts


def _build_dji_master_timeline(
    dji_stream: DjiStreamInput,
    tick0_ns: float,
    tick1_ns: float,
    tick_period_ns: float,
    dji_shift_ns: float,
) -> DjiMasterTimelineResult:
    first_frame_aligned_ns = dji_stream.first_frame_pc_monotonic_ns + dji_shift_ns
    first_frame_tick_index = _nearest_integer((first_frame_aligned_ns - tick1_ns) / tick_period_ns)
    max_snap_error_ns = 0.0

    with dji_stream.output_jsonl_path.open('w', encoding='utf-8') as file:
        for record_offset, original_record in enumerate(dji_stream.records):
            frame_index = int(original_record['_normalizedFrameIndex'])
            relative_index = frame_index - dji_stream.first_frame_index
            master_tick_index = first_frame_tick_index + relative_index
            master_pc_monotonic_ns = tick1_ns + master_tick_index * tick_period_ns
            original_pc_monotonic_ns = float(original_record['_normalizedPcMonotonicNs'])
            shifted_pc_monotonic_ns = original_pc_monotonic_ns + dji_shift_ns
            snap_error_ns = master_pc_monotonic_ns - shifted_pc_monotonic_ns
            max_snap_error_ns = max(max_snap_error_ns, abs(snap_error_ns))

            original_pc_unix_ms = original_record['_normalizedPcUnixMs']
            if original_pc_unix_ms is not None:
                total_adjustment_ns = dji_shift_ns + snap_error_ns
                master_pc_unix_ms = float(original_pc_unix_ms) + total_adjustment_ns / 1e6
                master_pc_iso = unix_ms_to_iso(master_pc_unix_ms)
            else:
                master_pc_unix_ms = None
                master_pc_iso = ''

            output_record = {
                key: value
                for key, value in original_record.items()
                if not key.startswith('_')
            }
            output_record['originalPcMonotonicNs'] = original_pc_monotonic_ns
            output_record['originalPcUnixMs'] = (
                float(original_pc_unix_ms)
                if original_pc_unix_ms is not None
                else None
            )
            output_record['pcMonotonicNs'] = float(master_pc_monotonic_ns)
            output_record['pcUnixMs'] = master_pc_unix_ms
            output_record['pcIso'] = master_pc_iso
            output_record['tick0Ns'] = float(tick0_ns)
            output_record['tick1Ns'] = float(tick1_ns)
            output_record['tickPeriodNs'] = float(tick_period_ns)
            output_record['djiShiftNs'] = float(dji_shift_ns)
            output_record['masterTickIndex'] = int(master_tick_index)
            output_record['snapErrorNs'] = float(snap_error_ns)
            output_record['stable60HzAssumption'] = True
            file.write(json.dumps(output_record, ensure_ascii=False))
            file.write('\n')

    return DjiMasterTimelineResult(
        camera_role=dji_stream.camera_role,
        status='success',
        message='stable-60hz remap completed',
        input_jsonl_path=path_to_text(dji_stream.input_jsonl_path),
        output_jsonl_path=path_to_text(dji_stream.output_jsonl_path),
        frame_count=len(dji_stream.records),
        dji_shift_ns=float(dji_shift_ns),
        first_frame_tick_index=int(first_frame_tick_index),
        max_snap_error_ns=float(max_snap_error_ns),
    )


def _write_session_summary(
    session_id: str,
    summary_dir: Path,
    session_summary: dict[str, Any],
) -> str:
    summary_dir.mkdir(parents=True, exist_ok=True)
    summary_path = summary_dir / MASTER_TIMELINE_SUMMARY_FILE_NAME
    with summary_path.open('w', encoding='utf-8') as file:
        json.dump(session_summary, file, ensure_ascii=False, indent=2)
    return path_to_text(summary_path)


def _build_session_master_timeline(
    session_id: str,
    session_entry: dict[str, Any],
    tick_period_ns: float,
) -> SessionMasterTimelineSummary:
    active_dji_camera_rules = tuple(session_entry.get('active_dji_camera_rules') or ())
    dji_inputs, dji_snapshots, missing_dji_streams = _collect_dji_streams(session_entry, active_dji_camera_rules)
    tactile_snapshots, missing_tactile_streams = _collect_tactile_streams(session_entry)
    manus_snapshots, missing_manus_streams = _collect_manus_streams(session_entry)
    vive_snapshots, missing_vive_streams = _collect_vive_streams(session_entry)

    valid_streams = tuple(dji_snapshots + tactile_snapshots + manus_snapshots + vive_snapshots)
    missing_streams = tuple(missing_dji_streams + missing_tactile_streams + missing_manus_streams + missing_vive_streams)

    if not valid_streams:
        return SessionMasterTimelineSummary(
            session_id=session_id,
            status='failed',
            message='no valid streams found in session',
            summary_path=None,
            tick_period_ns=float(tick_period_ns),
            tick0_ns=None,
            tick1_ns=None,
            valid_streams=tuple(),
            missing_streams=missing_streams,
            dji_results=tuple(),
        )

    tick0_ns = max(stream.first_frame_pc_monotonic_ns for stream in valid_streams)
    valid_dji_inputs = tuple(dji_inputs)

    if valid_dji_inputs:
        first_frame_ns_values = tuple(stream.first_frame_pc_monotonic_ns for stream in valid_dji_inputs)
        tick1_ns, dji_shifts = _solve_tick1(first_frame_ns_values, tick0_ns, tick_period_ns)
    else:
        tick1_ns = tick0_ns
        dji_shifts = tuple()

    dji_results: list[DjiMasterTimelineResult] = []
    for dji_stream, dji_shift_ns in zip(valid_dji_inputs, dji_shifts, strict=True):
        dji_results.append(
            _build_dji_master_timeline(
                dji_stream=dji_stream,
                tick0_ns=tick0_ns,
                tick1_ns=tick1_ns,
                tick_period_ns=tick_period_ns,
                dji_shift_ns=dji_shift_ns,
            )
        )

    summary_dir = session_entry['dji_video_dir'] if Path(session_entry['dji_video_dir']).exists() else session_entry['session_dir']
    summary_payload = {
        'sessionId': session_id,
        'status': 'success',
        'message': 'master timeline built' if valid_dji_inputs else 'master timeline built without dji streams',
        'tickPeriodNs': float(tick_period_ns),
        'tick0Ns': float(tick0_ns),
        'tick1Ns': float(tick1_ns),
        'validStreams': [
            {
                'streamName': stream.stream_name,
                'streamType': stream.stream_type,
                'inputPath': stream.input_path,
                'firstFramePcMonotonicNs': float(stream.first_frame_pc_monotonic_ns),
                'firstFramePcUnixMs': stream.first_frame_pc_unix_ms,
                'frameCount': stream.frame_count,
            }
            for stream in valid_streams
        ],
        'missingStreams': list(missing_streams),
        'djiResults': [
            {
                'cameraRole': result.camera_role,
                'status': result.status,
                'message': result.message,
                'inputJsonlPath': result.input_jsonl_path,
                'outputJsonlPath': result.output_jsonl_path,
                'frameCount': result.frame_count,
                'djiShiftNs': result.dji_shift_ns,
                'firstFrameTickIndex': result.first_frame_tick_index,
                'maxSnapErrorNs': result.max_snap_error_ns,
            }
            for result in dji_results
        ],
    }
    summary_path = _write_session_summary(session_id, Path(summary_dir), summary_payload)
    return SessionMasterTimelineSummary(
        session_id=session_id,
        status='success',
        message=summary_payload['message'],
        summary_path=summary_path,
        tick_period_ns=float(tick_period_ns),
        tick0_ns=float(tick0_ns),
        tick1_ns=float(tick1_ns),
        valid_streams=valid_streams,
        missing_streams=missing_streams,
        dji_results=tuple(dji_results),
    )


def build_master_timeline(context: Any) -> MasterTimelineBatchSummary:
    master_timeline_fps = getattr(context, 'master_timeline_fps', None)
    if master_timeline_fps is None:
        master_timeline_fps = require_config_value('offline.master_timeline_fps')
    tick_period_ns = 1e9 / float(master_timeline_fps)
    session_results = tuple(
        _build_session_master_timeline(session_id, session_entry, tick_period_ns)
        for session_id, session_entry in sorted((getattr(context, 'session_index', {}) or {}).items())
    )
    summary = MasterTimelineBatchSummary(
        session_count=len(session_results),
        succeeded_session_count=sum(1 for session in session_results if session.status == 'success'),
        failed_session_count=sum(1 for session in session_results if session.status != 'success'),
        session_results=session_results,
    )
    context.step_summaries['master_timeline'] = summary
    return summary
