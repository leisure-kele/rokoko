from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path
import subprocess
from typing import Any, Iterable


DJI_CAMERA_RULES = (
    ('head', 'h_raw', 'dji_head_raw.MP4'),
    ('left', 'l_raw', 'dji_left_raw.MP4'),
    ('right', 'r_raw', 'dji_right_raw.MP4'),
)

FRAME_TIMESTAMP_FILE_NAMES = {
    'head': 'dji_head_frame_timestamps.jsonl',
    'left': 'dji_left_frame_timestamps.jsonl',
    'right': 'dji_right_frame_timestamps.jsonl',
}

TACTILE_HANDS = ('left', 'right')
MANUS_HANDS = ('left', 'right')
VIVE_ROLES = ('left_wrist', 'right_wrist', 'head')
HEAD_Z_NORMALIZATION_CALIBRATION = 'openxr_head_z_flipped_to_core_world'


def path_to_text(path: Path) -> str:
    return str(path).replace('\\', '/')


def unix_ms_to_iso(unix_ms: float) -> str:
    timestamp = datetime.fromtimestamp(unix_ms / 1000.0, tz=timezone.utc)
    return timestamp.isoformat().replace('+00:00', 'Z')


def parse_float(value: Any, default: float | None = None) -> float | None:
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str) and value.strip():
        try:
            return float(value)
        except ValueError:
            return default
    return default


def parse_int(value: Any, default: int | None = None) -> int | None:
    parsed = parse_float(value, None)
    if parsed is None:
        return default
    return int(round(parsed))


def normalize_pc_monotonic_ns(record: dict[str, Any]) -> float | None:
    return parse_float(
        record.get('pcMonotonicNs')
        if 'pcMonotonicNs' in record
        else record.get('pcArrivalMonotonicNs')
    )


def normalize_pc_unix_ms(record: dict[str, Any]) -> float | None:
    return parse_float(
        record.get('pcUnixMs')
        if 'pcUnixMs' in record
        else record.get('pcArrivalUnixMs')
    )


def normalize_frame_index(record: dict[str, Any], fallback_index: int) -> int:
    parsed = parse_float(record.get('frameIndex'))
    if parsed is None:
        return fallback_index
    return int(round(parsed))


def iter_jsonl_records(jsonl_path: Path) -> Iterable[dict[str, Any]]:
    if not jsonl_path.is_file():
        return
    with jsonl_path.open('r', encoding='utf-8') as file:
        for line in file:
            text = line.strip()
            if text:
                yield json.loads(text)


def read_json_file(file_path: Path) -> dict[str, Any] | None:
    if not file_path.is_file():
        return None
    with file_path.open('r', encoding='utf-8') as file:
        payload = json.load(file)
    return payload if isinstance(payload, dict) else None


def run_command(args: list[str], description: str) -> subprocess.CompletedProcess[bytes]:
    try:
        return subprocess.run(args, check=True, capture_output=True)
    except FileNotFoundError as exc:
        raise RuntimeError(f'{description} failed, executable not found: {args[0]}') from exc
    except subprocess.CalledProcessError as exc:
        stderr = exc.stderr.decode('utf-8', errors='replace').strip()
        stdout = exc.stdout.decode('utf-8', errors='replace').strip()
        details = stderr or stdout or 'no output'
        raise RuntimeError(f'{description} failed: {details}') from exc


def normalize_tracker_role(role: Any) -> str:
    if not isinstance(role, str):
        return ''
    normalized = role.strip().lower()
    return 'head' if normalized == 'chest' else normalized


def is_manus_tracker_stream_record(record: dict[str, Any]) -> bool:
    source = str(record.get('source') or '').strip().lower()
    pipeline = str(record.get('pipeline') or '').strip().lower()
    return source == 'manus_core_tracker_stream' or pipeline == 'manus_tracker_stream'


def is_raw_fed_core_head_tracker(role: str, record: dict[str, Any]) -> bool:
    tracker_id = str(record.get('trackerId') or '').strip().lower()
    user_id = parse_float(record.get('userId'))
    return (
        normalize_tracker_role(role) == 'head'
        and tracker_id.startswith('vive_')
        and (user_id is None or user_id == 0.0)
    )


def is_authoritative_core_tracker_record(role: str, record: dict[str, Any]) -> bool:
    if not is_manus_tracker_stream_record(record):
        return False

    normalized_role = normalize_tracker_role(role)
    if normalized_role not in {'left_wrist', 'right_wrist'}:
        return True

    tracker_id = str(record.get('trackerId') or '').strip().lower()
    user_id = parse_float(record.get('userId'))
    return bool(tracker_id) and not tracker_id.startswith('vive_') and user_id is not None and user_id > 0.0
