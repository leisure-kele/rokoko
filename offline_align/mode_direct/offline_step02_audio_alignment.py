"""离线对齐 step02：基于校准提示音做 DJI 相机音频对齐。

用 FFmpeg 从每段 DJI 视频抽音频（WAV/PCM），与后端 sound_capture/
记录的麦克风音频互相关，定位提示音（chirp）位置，估算出 DJI 相机
相对主时间基准的偏移，再把该偏移应用到每一帧的原始时间戳上，
写成 dji_*_frame_timestamps.jsonl 供 step03 使用。

依赖：FFmpeg / FFprobe（可通过 --ffmpeg-path / --ffprobe-path 覆盖）。
"""
from __future__ import annotations

from fractions import Fraction
import json
import math
import os
import sys
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Iterable

import numpy as np
from scipy import signal


STEP_ROOT = Path(__file__).resolve().parent
OFFLINE_ALIGN_ROOT = STEP_ROOT.parent
REPO_ROOT = OFFLINE_ALIGN_ROOT.parent
for import_root in (str(STEP_ROOT), str(OFFLINE_ALIGN_ROOT), str(REPO_ROOT)):
    if import_root not in sys.path:
        sys.path.insert(0, import_root)

from offline_common import (
    FRAME_TIMESTAMP_FILE_NAMES,
    parse_float as _parse_float,
    parse_int as _parse_int,
    path_to_text,
    run_command as _run_command,
    unix_ms_to_iso,
)
from offline_step01_classify_inputs import get_active_dji_camera_rules
from scripts.generate_backsound import (  # noqa: E402
    DEFAULT_SEED as DEFAULT_SIGNATURE_SEED,
    SIGNATURE_DESIGN_VERSION,
    SIGNATURE_DURATION_S,
    SIGNATURE_START_S,
    build_signature,
)


TARGET_SAMPLE_RATE_HZ = 48000
VIDEO_AUDIO_REQUIRED_SAMPLE_RATE_HZ = 48000
PC_SIGNATURE_HEAD_MIN_S = 0.20
PC_SIGNATURE_HEAD_MAX_S = 1.80
VIDEO_SIGNATURE_SEARCH_MIN_S = 0.25
VIDEO_SIGNATURE_SEARCH_MAX_S = 3.85
VIDEO_SIGNATURE_VALID_MIN_S = 0.15
VIDEO_SIGNATURE_VALID_MAX_S = 4.20
DIRECT_PC_SEARCH_RADIUS_S = 2.0
DIRECT_DETECTION_BLOCK_S = 60.0
DIRECT_DETECTION_OVERLAP_EXTRA_S = 2.0
DIRECT_PEAK_MERGE_RADIUS_S = 2.0
DIRECT_LOCAL_REFINE_RADIUS_S = 1.5
DIRECT_SEGMENT_END_PAD_S = 0.25
DIRECT_MIN_VIDEO_CUE_SPECTRAL_SCORE = 0.25
DIRECT_CFR_ALLOWED_DRIFT_SECONDS_PER_FRAME = 180.0
DIRECT_CFR_MAX_FPS_DELTA = 1.0 / DIRECT_CFR_ALLOWED_DRIFT_SECONDS_PER_FRAME

MATCH_BAND_LOW_HZ = 3500.0
MATCH_BAND_HIGH_HZ = 14500.0
IDENTITY_CONFIDENCE_RATIO = 1.35
IDENTITY_WAVEFORM_RATIO = 1.20
LOCAL_REFINEMENT_RADIUS_S = 0.09
PEAK_EXCLUSION_RADIUS_S = 0.18
SPECTRAL_HOP_SAMPLES = 128
SPECTRAL_WINDOW_SAMPLES = 1024
SPECTRAL_NFFT = 2048
SPECTRAL_BAND_COUNT = 18

SUCCESS_MIN_WAVEFORM_SCORE = 0.115
SUCCESS_MIN_PEAK_RATIO = 1.08
SUCCESS_MAX_METHOD_SPREAD_MS = 25.0
DEGRADED_MAX_METHOD_SPREAD_MS = 50.0
FAILED_MAX_WAVEFORM_SCORE = 0.032
FAILED_MAX_SPECTRAL_SCORE = 0.11
FAILED_MAX_METHOD_SPREAD_MS = 90.0
EPSILON = 1e-12

BACKSOUND_PROFILES_PATH = REPO_ROOT / 'sources' / 'backsound_profiles.json'


@dataclass(frozen=True)
class MediaProbe:
    path: str
    media_type: str
    has_audio: bool
    audio_codec: str | None
    sample_rate_hz: int | None
    channel_count: int | None
    duration_s: float | None
    has_video: bool = False
    frame_rate: str | None = None


@dataclass(frozen=True)
class VideoTimingProbe:
    stream_index: int
    start_time_s: float
    duration_s: float | None
    frame_count: int | None
    avg_frame_rate: str | None
    r_frame_rate: str | None
    fps: float | None
    has_b_frames: int


@dataclass(frozen=True)
class SignatureMatchResult:
    label: str
    status: str
    start_sample: float
    start_s: float
    waveform_score: float
    spectral_score: float
    envelope_score: float
    confidence: float
    peak_ratio: float
    method_spread_ms: float
    diagnostics: dict[str, Any]


@dataclass(frozen=True)
class CameraAlignmentResult:
    camera_role: str
    source_video_path: str
    output_jsonl_path: str | None
    status: str
    message: str
    coarse_delay_s: float | None
    coarse_method: str | None
    fit_scale: float | None
    fit_offset_s: float | None
    point_count: int
    inlier_point_count: int
    residual_median_ms: float | None
    residual_p95_ms: float | None
    video_audio_probe: MediaProbe | None
    reference_audio_probe: MediaProbe | None
    diagnostics: dict[str, Any] | None = None


@dataclass(frozen=True)
class SessionAudioAlignmentSummary:
    session_id: str
    status: str
    message: str
    summary_path: str | None
    reference_audio_path: str | None
    reference_audio_probe: MediaProbe | None
    camera_results: tuple[CameraAlignmentResult, ...]
    diagnostics: dict[str, Any] | None = None


@dataclass(frozen=True)
class AudioAlignmentBatchSummary:
    session_count: int
    succeeded_session_count: int
    failed_session_count: int
    session_results: tuple[SessionAudioAlignmentSummary, ...]


@dataclass(frozen=True)
class DirectSessionCue:
    session_id: str
    session_entry: dict[str, Any]
    capture_metadata: dict[str, Any]
    session_profile: dict[str, Any]
    reference_audio_path: Path
    reference_probe: MediaProbe
    pc_match: SignatureMatchResult
    pc_acoustic_template: np.ndarray
    capture_duration_s: float


@dataclass(frozen=True)
class DirectVideoCueMatch:
    start_s: float
    session_profile: dict[str, Any]
    match: SignatureMatchResult


def _parse_frame_rate(value: Any) -> float | None:
    if isinstance(value, str):
        text = value.strip()
        if not text or text == '0/0':
            return None
        try:
            parsed = Fraction(text)
        except (ValueError, ZeroDivisionError):
            return _parse_float(text)
        if parsed.denominator == 0 or parsed <= 0:
            return None
        return float(parsed)
    parsed = _parse_float(value)
    if parsed is None or parsed <= 0.0:
        return None
    return parsed


def _select_primary_video_stream(streams: Iterable[dict[str, Any]]) -> dict[str, Any] | None:
    video_streams = [stream for stream in streams if stream.get('codec_type') == 'video']
    if not video_streams:
        return None
    return next(
        (
            stream for stream in video_streams
            if not bool((stream.get('disposition') or {}).get('attached_pic'))
        ),
        video_streams[0],
    )


def _resolve_reference_audio_path(sound_capture_dir: Path) -> Path:
    matches = sorted(sound_capture_dir.glob('microphone_capture.*'))
    matches = [path for path in matches if path.is_file()]
    if not matches:
        raise RuntimeError(f'microphone_capture audio not found: {path_to_text(sound_capture_dir)}')
    visible_matches = [path for path in matches if CACHE_MARKER not in path.parts]
    if visible_matches:
        matches = visible_matches
    if len(matches) > 1:
        raise RuntimeError(f'multiple microphone_capture files found: {path_to_text(sound_capture_dir)}')
    return matches[0]


CACHE_MARKER = '.audio_alignment_cache'


def _load_capture_metadata(sound_capture_dir: Path) -> dict[str, Any]:
    metadata_path = sound_capture_dir / 'capture_meta.json'
    if not metadata_path.is_file():
        raise RuntimeError(f'capture_meta.json missing: {path_to_text(metadata_path)}')
    with metadata_path.open('r', encoding='utf-8') as file:
        metadata = json.load(file)

    timing_model = metadata.get('timingModel') or {}
    if timing_model.get('model') != 'sample_clock_v1':
        raise RuntimeError(f'capture_meta.json must use timingModel.model=sample_clock_v1: {path_to_text(metadata_path)}')
    required_fields = (
        'firstSamplePcArrivalMonotonicNs',
        'firstSamplePcArrivalUnixMs',
        'sampleRateHz',
        'sampleCount',
    )
    missing = [field for field in required_fields if field not in timing_model]
    if missing:
        raise RuntimeError(f'capture_meta.json missing timingModel fields {missing}: {path_to_text(metadata_path)}')

    sample_rate_hz = _parse_float(timing_model.get('sampleRateHz'), 0.0)
    sample_count = _parse_float(timing_model.get('sampleCount'), 0.0)
    duration_ms = _parse_float(timing_model.get('durationMs'), 0.0)
    if sample_rate_hz is None or sample_rate_hz <= 0.0:
        raise RuntimeError(f'invalid timingModel.sampleRateHz: {path_to_text(metadata_path)}')
    if sample_count is None or sample_count <= 0.0:
        raise RuntimeError(f'invalid timingModel.sampleCount: {path_to_text(metadata_path)}')
    expected_duration_ms = sample_count / sample_rate_hz * 1000.0
    if duration_ms is not None and abs(duration_ms - expected_duration_ms) > 1.0:
        raise RuntimeError(
            'timingModel.durationMs does not match sampleCount/sampleRateHz: '
            f'durationMs={duration_ms:.3f}, expected={expected_duration_ms:.3f}'
        )
    return metadata


def _capture_duration_s(capture_metadata: dict[str, Any], fallback_duration_s: float) -> float:
    timing_model = capture_metadata.get('timingModel') or {}
    duration_ms = _parse_float(timing_model.get('durationMs'))
    if duration_ms is not None and duration_ms > 0.0:
        return float(duration_ms / 1000.0)
    return float(max(0.0, fallback_duration_s))


def _estimated_backsound_start_s(capture_metadata: dict[str, Any]) -> float | None:
    capture_start_unix_ms = _parse_float((capture_metadata.get('captureStart') or {}).get('pcArrivalUnixMs'))
    profile = capture_metadata.get('backsoundProfile') if isinstance(capture_metadata.get('backsoundProfile'), dict) else {}
    play_resolved_unix_ms = _parse_float(profile.get('playResolvedUnixMs'))
    if capture_start_unix_ms is None or play_resolved_unix_ms is None:
        return None
    estimated = (play_resolved_unix_ms - capture_start_unix_ms) / 1000.0
    return estimated if math.isfinite(estimated) and estimated >= 0.0 else None


def _pc_signature_search_window_s(
    capture_metadata: dict[str, Any],
    audio_duration_s: float,
    template_duration_s: float,
) -> tuple[float, float]:
    max_start_s = max(0.0, float(audio_duration_s) - float(template_duration_s))
    estimated_start_s = _estimated_backsound_start_s(capture_metadata)
    if estimated_start_s is not None:
        start_s = max(0.0, estimated_start_s - DIRECT_PC_SEARCH_RADIUS_S)
        end_s = min(max_start_s, estimated_start_s + DIRECT_PC_SEARCH_RADIUS_S)
        if end_s >= start_s:
            return start_s, end_s
    return PC_SIGNATURE_HEAD_MIN_S, min(PC_SIGNATURE_HEAD_MAX_S, max_start_s)


def _validate_collector_id(collector_id: Any) -> str:
    if not isinstance(collector_id, str):
        raise RuntimeError('backsoundProfile.collectorId missing')
    normalized = collector_id.strip().lower()
    if not normalized.startswith('collector_') or len(normalized) != len('collector_01'):
        raise RuntimeError(f'invalid backsound collectorId: {collector_id}')
    index = _parse_int(normalized[len('collector_'):])
    if index is None or index < 1 or index > 8 or normalized != f'collector_{index:02d}':
        raise RuntimeError(f'invalid backsound collectorId: {collector_id}')
    return normalized


def _normalize_backsound_profile(raw_profile: Any) -> dict[str, Any]:
    if not isinstance(raw_profile, dict):
        raise RuntimeError('capture_meta.json missing backsoundProfile v2')

    collector_id = _validate_collector_id(raw_profile.get('collectorId'))
    signature_seed = _parse_int(raw_profile.get('signatureSeed'))
    backsound_url = raw_profile.get('backsoundUrl')
    design_version = raw_profile.get('designVersion')
    signature_start_s = _parse_float(raw_profile.get('signatureStartS'))
    signature_duration_s = _parse_float(raw_profile.get('signatureDurationS'))
    match_band_hz = raw_profile.get('matchBandHz')

    if signature_seed is None:
        raise RuntimeError('backsoundProfile.signatureSeed missing or invalid')
    if backsound_url != f'/sources/backsound/{collector_id}.mp3':
        raise RuntimeError(f'invalid backsoundProfile.backsoundUrl for {collector_id}')
    if design_version != SIGNATURE_DESIGN_VERSION:
        raise RuntimeError(f'invalid backsoundProfile.designVersion: {design_version}')
    if signature_start_s is None or signature_start_s < 0:
        raise RuntimeError('backsoundProfile.signatureStartS missing or invalid')
    if signature_duration_s is None or signature_duration_s <= 0:
        raise RuntimeError('backsoundProfile.signatureDurationS missing or invalid')
    if not isinstance(match_band_hz, list) or len(match_band_hz) < 2:
        raise RuntimeError('backsoundProfile.matchBandHz missing')

    match_band_low_hz = _parse_float(match_band_hz[0])
    match_band_high_hz = _parse_float(match_band_hz[1])
    if (
        match_band_low_hz is None
        or match_band_high_hz is None
        or match_band_low_hz <= 0
        or match_band_high_hz <= match_band_low_hz
    ):
        raise RuntimeError('backsoundProfile.matchBandHz invalid')

    return {
        'collectorId': collector_id,
        'signatureSeed': int(signature_seed),
        'backsoundUrl': backsound_url,
        'designVersion': design_version,
        'signatureStartS': float(signature_start_s),
        'signatureDurationS': float(signature_duration_s),
        'matchBandHz': [float(match_band_low_hz), float(match_band_high_hz)],
        'playRequestUnixMs': _parse_float(raw_profile.get('playRequestUnixMs')),
        'playResolvedUnixMs': _parse_float(raw_profile.get('playResolvedUnixMs')),
    }


def _resolve_session_backsound_profile(capture_metadata: dict[str, Any]) -> dict[str, Any]:
    return _normalize_backsound_profile(capture_metadata.get('backsoundProfile'))


def _load_backsound_profiles(session_profile: dict[str, Any]) -> tuple[dict[str, Any], ...]:
    profiles: list[dict[str, Any]] = []
    if not BACKSOUND_PROFILES_PATH.is_file():
        raise RuntimeError(f'backsound profile manifest missing: {path_to_text(BACKSOUND_PROFILES_PATH)}')

    with BACKSOUND_PROFILES_PATH.open('r', encoding='utf-8') as file:
        manifest = json.load(file)
    manifest_defaults = {
        'designVersion': manifest.get('designVersion'),
        'signatureStartS': manifest.get('signatureStartS'),
        'signatureDurationS': manifest.get('signatureDurationS'),
        'matchBandHz': manifest.get('matchBandHz'),
    }
    for raw_profile in manifest.get('profiles') or []:
        if not isinstance(raw_profile, dict):
            continue
        merged = {**manifest_defaults, **raw_profile}
        profiles.append(_normalize_backsound_profile(merged))

    if not profiles:
        raise RuntimeError(f'backsound profile manifest has no valid profiles: {path_to_text(BACKSOUND_PROFILES_PATH)}')

    session_seed = int(session_profile.get('signatureSeed') or DEFAULT_SIGNATURE_SEED)
    if not any(int(profile.get('signatureSeed') or -1) == session_seed for profile in profiles):
        raise RuntimeError(f'session backsound profile is not in manifest: {session_profile.get("collectorId")}')
    return tuple(profiles)


def _profile_match_band(profile: dict[str, Any]) -> tuple[float, float]:
    match_band_hz = profile.get('matchBandHz')
    if not isinstance(match_band_hz, list) or len(match_band_hz) < 2:
        return MATCH_BAND_LOW_HZ, MATCH_BAND_HIGH_HZ
    return (
        float(_parse_float(match_band_hz[0], MATCH_BAND_LOW_HZ) or MATCH_BAND_LOW_HZ),
        float(_parse_float(match_band_hz[1], MATCH_BAND_HIGH_HZ) or MATCH_BAND_HIGH_HZ),
    )


def _serialize_match(match: SignatureMatchResult | None) -> dict[str, Any] | None:
    return asdict(match) if match is not None else None


def _best_other_profile_match(
    label: str,
    audio: np.ndarray,
    sample_rate_hz: int,
    session_profile: dict[str, Any],
    all_profiles: tuple[dict[str, Any], ...],
    candidate_start_min_s: float,
    candidate_start_max_s: float,
    match_band_low_hz: float,
    match_band_high_hz: float,
) -> tuple[SignatureMatchResult | None, dict[str, Any] | None]:
    own_seed = int(session_profile.get('signatureSeed') or DEFAULT_SIGNATURE_SEED)
    own_collector_id = str(session_profile.get('collectorId') or '')
    best_match: SignatureMatchResult | None = None
    best_profile: dict[str, Any] | None = None
    for profile in all_profiles:
        seed = int(profile.get('signatureSeed') or DEFAULT_SIGNATURE_SEED)
        collector_id = str(profile.get('collectorId') or '')
        if seed == own_seed or (collector_id and collector_id == own_collector_id):
            continue
        try:
            template = build_signature(sample_rate_hz, seed).astype(np.float64, copy=False)
            match = _match_template_in_audio(
                label=f'{label}:{collector_id or seed}',
                template_audio=template,
                audio=audio,
                sample_rate_hz=sample_rate_hz,
                candidate_start_min_s=candidate_start_min_s,
                candidate_start_max_s=candidate_start_max_s,
                match_band_low_hz=match_band_low_hz,
                match_band_high_hz=match_band_high_hz,
            )
        except Exception:
            continue
        if best_match is None or (match.confidence, match.waveform_score) > (best_match.confidence, best_match.waveform_score):
            best_match = match
            best_profile = profile
    return best_match, best_profile


def _identity_margin(own_match: SignatureMatchResult, other_match: SignatureMatchResult | None) -> dict[str, Any]:
    other_confidence = float(other_match.confidence) if other_match is not None else 0.0
    other_waveform = float(other_match.waveform_score) if other_match is not None else 0.0
    return {
        'confidenceRatio': float(own_match.confidence / max(other_confidence, EPSILON)),
        'waveformRatio': float(own_match.waveform_score / max(other_waveform, EPSILON)),
        'confidenceDelta': float(own_match.confidence - other_confidence),
        'waveformDelta': float(own_match.waveform_score - other_waveform),
    }


def _identity_check_passes(own_match: SignatureMatchResult, other_match: SignatureMatchResult | None) -> bool:
    if own_match.status in {'failed', 'poor'}:
        return False
    if other_match is None or other_match.status in {'failed', 'poor'}:
        return True
    return (
        own_match.confidence >= IDENTITY_CONFIDENCE_RATIO * max(other_match.confidence, EPSILON)
        and own_match.waveform_score >= IDENTITY_WAVEFORM_RATIO * max(other_match.waveform_score, EPSILON)
    )


def _identity_failure_message(own_match: SignatureMatchResult, other_match: SignatureMatchResult | None) -> str:
    if own_match.status in {'failed', 'poor'}:
        return 'failed to locate own backsound'
    if other_match is not None and other_match.confidence > own_match.confidence:
        return 'best other backsound is stronger'
    return 'ambiguous backsound identity'


def _probe_media(media_path: Path, ffprobe_path: str) -> MediaProbe:
    result = _run_command([
        ffprobe_path,
        '-v',
        'error',
        '-show_streams',
        '-show_format',
        '-print_format',
        'json',
        str(media_path),
    ], f'ffprobe {path_to_text(media_path)}')
    payload = json.loads(result.stdout.decode('utf-8'))
    streams = payload.get('streams') or []
    audio_stream = next((stream for stream in streams if stream.get('codec_type') == 'audio'), None)
    video_stream = _select_primary_video_stream(streams)
    format_info = payload.get('format') or {}
    return MediaProbe(
        path=path_to_text(media_path),
        media_type='video' if video_stream else 'audio',
        has_audio=audio_stream is not None,
        audio_codec=audio_stream.get('codec_name') if audio_stream else None,
        sample_rate_hz=_parse_int(audio_stream.get('sample_rate')) if audio_stream else None,
        channel_count=_parse_int(audio_stream.get('channels')) if audio_stream else None,
        duration_s=_parse_float(format_info.get('duration')),
        has_video=video_stream is not None,
        frame_rate=video_stream.get('avg_frame_rate') if video_stream else None,
    )


def _decode_audio_to_float32(media_path: Path, ffmpeg_path: str, sample_rate_hz: int) -> np.ndarray:
    result = _run_command([
        ffmpeg_path,
        '-v',
        'error',
        '-i',
        str(media_path),
        '-vn',
        '-ac',
        '1',
        '-ar',
        str(sample_rate_hz),
        '-f',
        'f32le',
        'pipe:1',
    ], f'ffmpeg decode {path_to_text(media_path)}')
    audio = np.frombuffer(result.stdout, dtype=np.float32)
    if audio.size == 0:
        raise RuntimeError(f'decoded audio is empty: {path_to_text(media_path)}')
    return audio.astype(np.float64, copy=False)


def _resample_to_target(audio: np.ndarray, source_rate_hz: int, target_rate_hz: int) -> np.ndarray:
    if source_rate_hz == target_rate_hz:
        return audio.astype(np.float64, copy=False)
    gcd = math.gcd(int(source_rate_hz), int(target_rate_hz))
    up = target_rate_hz // gcd
    down = source_rate_hz // gcd
    return signal.resample_poly(audio, up, down).astype(np.float64, copy=False)


def _probe_video_timing(media_path: Path, ffprobe_path: str) -> VideoTimingProbe:
    result = _run_command([
        ffprobe_path,
        '-v',
        'error',
        '-show_streams',
        '-show_format',
        '-print_format',
        'json',
        str(media_path),
    ], f'ffprobe video timing {path_to_text(media_path)}')
    payload = json.loads(result.stdout.decode('utf-8'))
    streams = payload.get('streams') or []
    video_stream = _select_primary_video_stream(streams)
    if video_stream is None:
        raise RuntimeError(f'no video stream found: {path_to_text(media_path)}')

    format_info = payload.get('format') or {}
    avg_frame_rate = video_stream.get('avg_frame_rate')
    r_frame_rate = video_stream.get('r_frame_rate')
    avg_fps = _parse_frame_rate(avg_frame_rate)
    r_fps = _parse_frame_rate(r_frame_rate)
    fps = avg_fps or r_fps

    frame_count = _parse_int(video_stream.get('nb_frames'))
    if frame_count is not None and frame_count <= 0:
        frame_count = None

    start_time_s = _parse_float(video_stream.get('start_time'))
    if start_time_s is None:
        start_time_s = _parse_float(format_info.get('start_time'))
    if start_time_s is None:
        start_time_s = 0.0
    duration_s = _parse_float(video_stream.get('duration'))
    if duration_s is None:
        duration_s = _parse_float(format_info.get('duration'))

    stream_index = _parse_int(video_stream.get('index'), 0) or 0
    return VideoTimingProbe(
        stream_index=stream_index,
        start_time_s=start_time_s,
        duration_s=duration_s,
        frame_count=frame_count,
        avg_frame_rate=avg_frame_rate if isinstance(avg_frame_rate, str) else None,
        r_frame_rate=r_frame_rate if isinstance(r_frame_rate, str) else None,
        fps=fps,
        has_b_frames=_parse_int(video_stream.get('has_b_frames'), 0) or 0,
    )


def _generate_cfr_frame_pts(timing: VideoTimingProbe) -> np.ndarray | None:
    if timing.frame_count is None or timing.frame_count <= 0:
        return None
    if timing.fps is None or timing.fps <= 0.0:
        return None

    avg_fps = _parse_frame_rate(timing.avg_frame_rate)
    r_fps = _parse_frame_rate(timing.r_frame_rate)
    if avg_fps is not None and r_fps is not None and abs(avg_fps - r_fps) > DIRECT_CFR_MAX_FPS_DELTA:
        return None

    if timing.duration_s is not None and timing.duration_s > 0.0:
        expected_duration_s = timing.frame_count / timing.fps
        duration_error_frames = abs(timing.duration_s - expected_duration_s) * timing.fps
        allowed_duration_error_frames = max(timing.duration_s, expected_duration_s) / DIRECT_CFR_ALLOWED_DRIFT_SECONDS_PER_FRAME
        if duration_error_frames > allowed_duration_error_frames:
            return None

    frame_indices = np.arange(timing.frame_count, dtype=np.float64)
    return timing.start_time_s + frame_indices / timing.fps


def _extract_video_packet_pts(
    media_path: Path,
    ffprobe_path: str,
    timing: VideoTimingProbe,
) -> np.ndarray:
    result = _run_command([
        ffprobe_path,
        '-v',
        'error',
        '-select_streams',
        str(timing.stream_index),
        '-show_packets',
        '-show_entries',
        'packet=pts_time,dts_time,duration_time,flags',
        '-print_format',
        'json',
        str(media_path),
    ], f'ffprobe packet pts {path_to_text(media_path)}')
    payload = json.loads(result.stdout.decode('utf-8'))
    packet_pts: list[float] = []
    for packet in payload.get('packets') or []:
        timestamp = _parse_float(packet.get('pts_time'))
        if timestamp is None:
            timestamp = _parse_float(packet.get('dts_time'))
        if timestamp is not None:
            packet_pts.append(timestamp)

    if not packet_pts:
        raise RuntimeError(f'no video packet timestamps found: {path_to_text(media_path)}')
    if timing.frame_count is not None and len(packet_pts) != timing.frame_count:
        raise RuntimeError(
            'video packet timestamp count does not match stream frame count: '
            f'packets={len(packet_pts)}, frames={timing.frame_count}, path={path_to_text(media_path)}'
        )

    frame_pts = np.asarray(packet_pts, dtype=np.float64)
    if frame_pts.size > 1 and bool(np.any(np.diff(frame_pts) < 0.0)):
        frame_pts = np.sort(frame_pts)
    return frame_pts


def _extract_video_frame_pts_with_show_frames(media_path: Path, ffprobe_path: str) -> np.ndarray:
    result = _run_command([
        ffprobe_path,
        '-v',
        'error',
        '-select_streams',
        'v:0',
        '-show_frames',
        '-show_entries',
        'frame=best_effort_timestamp_time,pkt_pts_time,pkt_dts_time',
        '-print_format',
        'json',
        str(media_path),
    ], f'ffprobe frame pts {path_to_text(media_path)}')
    payload = json.loads(result.stdout.decode('utf-8'))
    frame_pts: list[float] = []
    for frame in payload.get('frames') or []:
        timestamp_value = (
            frame.get('best_effort_timestamp_time')
            or frame.get('pkt_pts_time')
            or frame.get('pkt_dts_time')
        )
        timestamp = _parse_float(timestamp_value)
        if timestamp is not None:
            frame_pts.append(timestamp)
    if not frame_pts:
        raise RuntimeError(f'no video frame timestamps found: {path_to_text(media_path)}')
    return np.asarray(frame_pts, dtype=np.float64)


def _extract_video_frame_pts(media_path: Path, ffprobe_path: str) -> np.ndarray:
    try:
        timing = _probe_video_timing(media_path, ffprobe_path)
        cfr_frame_pts = _generate_cfr_frame_pts(timing)
        if cfr_frame_pts is not None:
            return cfr_frame_pts
        return _extract_video_packet_pts(media_path, ffprobe_path, timing)
    except Exception as fast_exc:
        try:
            return _extract_video_frame_pts_with_show_frames(media_path, ffprobe_path)
        except Exception as fallback_exc:
            raise RuntimeError(
                'failed to extract video frame timestamps with CFR/packet fast paths '
                f'({fast_exc}) and show_frames fallback ({fallback_exc})'
            ) from fallback_exc


def _probe_stream_start_time_s(media_path: Path, ffprobe_path: str, stream_selector: str) -> float:
    result = _run_command([
        ffprobe_path,
        '-v', 'error',
        '-select_streams', stream_selector,
        '-show_entries', 'stream=start_time',
        '-print_format', 'json',
        str(media_path),
    ], f'ffprobe stream start {path_to_text(media_path)}')
    payload = json.loads(result.stdout.decode('utf-8'))
    streams = payload.get('streams') or []
    if not streams:
        return 0.0
    return _parse_float(streams[0].get('start_time'), 0.0) or 0.0


def _extract_direct_video_frame_pts(media_path: Path, ffprobe_path: str) -> tuple[np.ndarray, np.ndarray]:
    try:
        timing = _probe_video_timing(media_path, ffprobe_path)
        frame_pts_s = _generate_cfr_frame_pts(timing)
    except Exception:
        frame_pts_s = None
    if frame_pts_s is None:
        frame_pts_s = _extract_video_frame_pts_with_show_frames(media_path, ffprobe_path)
    source_frame_indices = np.arange(frame_pts_s.size, dtype=np.int64)
    return source_frame_indices, frame_pts_s


def _normalize_signal(audio: np.ndarray) -> np.ndarray:
    centered = audio.astype(np.float64, copy=False) - float(np.mean(audio))
    standard_deviation = float(np.std(centered))
    if standard_deviation <= EPSILON:
        return centered
    return centered / standard_deviation


def _prepare_match_signal(
    audio: np.ndarray,
    sample_rate_hz: int,
    band_low_hz: float = MATCH_BAND_LOW_HZ,
    band_high_hz: float = MATCH_BAND_HIGH_HZ,
) -> np.ndarray:
    if audio.size < max(16, sample_rate_hz // 40):
        return _normalize_signal(audio)
    nyquist_hz = sample_rate_hz / 2.0
    high_hz = min(float(band_high_hz), nyquist_hz * 0.92)
    low_hz = min(float(band_low_hz), high_hz * 0.80)
    try:
        sos = signal.butter(6, [low_hz, high_hz], btype='bandpass', fs=sample_rate_hz, output='sos')
        filtered = signal.sosfiltfilt(sos, audio).astype(np.float64, copy=False)
    except ValueError:
        filtered = audio.astype(np.float64, copy=False)
    return _normalize_signal(filtered)


def _ncc_scores(template: np.ndarray, target: np.ndarray) -> np.ndarray:
    if template.size == 0 or target.size == 0:
        raise RuntimeError('empty NCC input')
    if template.size > target.size:
        raise RuntimeError('template is longer than target')

    reference = _normalize_signal(template)
    search = _normalize_signal(target)
    correlation = signal.correlate(search, reference, mode='valid', method='fft')
    reference_energy = float(np.dot(reference, reference))
    cumulative_energy = np.concatenate((
        np.zeros(1, dtype=np.float64),
        np.cumsum(search * search, dtype=np.float64),
    ))
    window_energy = cumulative_energy[reference.size:] - cumulative_energy[:-reference.size]
    return correlation / np.sqrt(np.maximum(reference_energy * window_energy, EPSILON))


def _top_peak_indices(scores: np.ndarray, count: int, exclusion_radius: int) -> list[int]:
    if scores.size == 0 or count <= 0:
        return []
    working = scores.astype(np.float64, copy=True)
    peaks: list[int] = []
    for _ in range(min(count, scores.size)):
        index = int(np.argmax(working))
        if not math.isfinite(float(working[index])):
            break
        peaks.append(index)
        left = max(0, index - exclusion_radius)
        right = min(working.size, index + exclusion_radius + 1)
        working[left:right] = -np.inf
    return peaks


def _peak_ratio(scores: np.ndarray, peak_index: int, exclusion_radius: int) -> float:
    peak_value = float(scores[peak_index]) if 0 <= peak_index < scores.size else 0.0
    if scores.size <= 1:
        return float('inf') if peak_value > 0.0 else 0.0
    mask = np.ones(scores.size, dtype=bool)
    left = max(0, peak_index - exclusion_radius)
    right = min(scores.size, peak_index + exclusion_radius + 1)
    mask[left:right] = False
    if not mask.any():
        return float('inf') if peak_value > 0.0 else 0.0
    second_peak = float(np.max(scores[mask]))
    return peak_value / max(second_peak, EPSILON)


def _parabolic_peak_offset(scores: np.ndarray, index: int) -> float:
    if index <= 0 or index >= scores.size - 1:
        return 0.0
    left = float(scores[index - 1])
    center = float(scores[index])
    right = float(scores[index + 1])
    denominator = left - 2.0 * center + right
    if abs(denominator) <= EPSILON:
        return 0.0
    return float(np.clip(0.5 * (left - right) / denominator, -1.0, 1.0))


def _spectral_features(
    audio: np.ndarray,
    sample_rate_hz: int,
    band_low_hz: float = MATCH_BAND_LOW_HZ,
    band_high_hz: float = MATCH_BAND_HIGH_HZ,
) -> np.ndarray:
    if audio.size < SPECTRAL_WINDOW_SAMPLES:
        return np.zeros((SPECTRAL_BAND_COUNT * 2, 1), dtype=np.float64)
    frequencies, _times, spectrogram = signal.spectrogram(
        audio,
        fs=sample_rate_hz,
        window='hann',
        nperseg=SPECTRAL_WINDOW_SAMPLES,
        noverlap=SPECTRAL_WINDOW_SAMPLES - SPECTRAL_HOP_SAMPLES,
        nfft=SPECTRAL_NFFT,
        detrend=False,
        scaling='spectrum',
        mode='magnitude',
    )
    band_edges = np.geomspace(float(band_low_hz), min(float(band_high_hz), sample_rate_hz * 0.45), SPECTRAL_BAND_COUNT + 1)
    band_features: list[np.ndarray] = []
    for low_hz, high_hz in zip(band_edges[:-1], band_edges[1:], strict=True):
        mask = (frequencies >= low_hz) & (frequencies < high_hz)
        if not np.any(mask):
            band_features.append(np.zeros(spectrogram.shape[1], dtype=np.float64))
            continue
        band_features.append(np.mean(spectrogram[mask, :], axis=0))
    band_matrix = np.log1p(np.vstack(band_features) * 32.0)
    flux = np.maximum(np.diff(band_matrix, axis=1, prepend=band_matrix[:, :1]), 0.0)
    features = np.vstack((band_matrix, flux)).astype(np.float64, copy=False)
    median = np.median(features, axis=1, keepdims=True)
    scale = np.std(features, axis=1, keepdims=True)
    return (features - median) / np.maximum(scale, EPSILON)


def _spectral_match_candidates(
    template: np.ndarray,
    target: np.ndarray,
    sample_rate_hz: int,
    count: int,
    band_low_hz: float = MATCH_BAND_LOW_HZ,
    band_high_hz: float = MATCH_BAND_HIGH_HZ,
) -> list[tuple[int, float]]:
    template_features = _spectral_features(template, sample_rate_hz, band_low_hz, band_high_hz)
    target_features = _spectral_features(target, sample_rate_hz, band_low_hz, band_high_hz)
    template_frames = template_features.shape[1]
    target_frames = target_features.shape[1]
    if template_frames <= 0 or target_frames < template_frames:
        return []

    reference = template_features.reshape(-1)
    reference = reference - float(np.mean(reference))
    reference_norm = float(np.linalg.norm(reference))
    if reference_norm <= EPSILON:
        return []

    scores = np.zeros(target_frames - template_frames + 1, dtype=np.float64)
    for frame_start in range(scores.size):
        window = target_features[:, frame_start:frame_start + template_frames].reshape(-1)
        window = window - float(np.mean(window))
        window_norm = float(np.linalg.norm(window))
        if window_norm <= EPSILON:
            continue
        scores[frame_start] = float(np.dot(reference, window) / (reference_norm * window_norm))

    exclusion_frames = max(1, int(round(PEAK_EXCLUSION_RADIUS_S * sample_rate_hz / SPECTRAL_HOP_SAMPLES)))
    peaks = _top_peak_indices(scores, count, exclusion_frames)
    return [(int(peak * SPECTRAL_HOP_SAMPLES), float(scores[peak])) for peak in peaks]


def _envelope_onset_near(
    audio: np.ndarray,
    sample_rate_hz: int,
    sample_index: int,
    band_low_hz: float = MATCH_BAND_LOW_HZ,
    band_high_hz: float = MATCH_BAND_HIGH_HZ,
) -> tuple[float, float]:
    prepared = _prepare_match_signal(audio, sample_rate_hz, band_low_hz, band_high_hz)
    power_window = max(3, int(round(0.004 * sample_rate_hz)))
    kernel = np.ones(power_window, dtype=np.float64) / float(power_window)
    energy = np.convolve(prepared * prepared, kernel, mode='same')
    onset = np.maximum(np.diff(energy, prepend=energy[0]), 0.0)
    radius = max(1, int(round(0.035 * sample_rate_hz)))
    left = max(0, int(round(sample_index)) - radius)
    right = min(onset.size, int(round(sample_index)) + radius + 1)
    if right <= left:
        return float(sample_index), 0.0
    local = onset[left:right]
    local_index = int(np.argmax(local))
    score = float(local[local_index] / max(float(np.percentile(onset, 95)), EPSILON))
    return float(left + local_index), score


def _phase_slope_residual_samples(
    template: np.ndarray,
    target: np.ndarray,
    sample_rate_hz: int,
    band_low_hz: float = MATCH_BAND_LOW_HZ,
    band_high_hz: float = MATCH_BAND_HIGH_HZ,
) -> float:
    length = min(template.size, target.size)
    if length < sample_rate_hz // 8:
        return 0.0
    window = np.hanning(length).astype(np.float64)
    reference_fft = np.fft.rfft(template[:length] * window)
    target_fft = np.fft.rfft(target[:length] * window)
    frequencies = np.fft.rfftfreq(length, d=1.0 / sample_rate_hz)
    cross = target_fft * np.conj(reference_fft)
    magnitude = np.abs(cross)
    mask = (
        (frequencies >= float(band_low_hz))
        & (frequencies <= min(float(band_high_hz), sample_rate_hz * 0.45))
        & (magnitude >= np.percentile(magnitude, 72.0))
    )
    if np.count_nonzero(mask) < 16:
        return 0.0
    omega = 2.0 * math.pi * frequencies[mask]
    phase = np.unwrap(np.angle(cross[mask]))
    weights = np.sqrt(np.maximum(magnitude[mask], EPSILON))
    try:
        slope, _intercept = np.polyfit(omega, phase, 1, w=weights)
    except (ValueError, np.linalg.LinAlgError):
        return 0.0
    residual_samples = -float(slope) * float(sample_rate_hz)
    return float(np.clip(residual_samples, -0.75, 0.75))


def _local_refine_candidate(
    template_prepared: np.ndarray,
    search_prepared: np.ndarray,
    raw_template: np.ndarray,
    raw_search: np.ndarray,
    sample_rate_hz: int,
    candidate_index: int,
    band_low_hz: float = MATCH_BAND_LOW_HZ,
    band_high_hz: float = MATCH_BAND_HIGH_HZ,
) -> tuple[float, float, float]:
    max_start = search_prepared.size - template_prepared.size
    radius = int(round(LOCAL_REFINEMENT_RADIUS_S * sample_rate_hz))
    local_start = max(0, int(candidate_index) - radius)
    local_end = min(max_start, int(candidate_index) + radius)
    target = search_prepared[local_start:local_end + template_prepared.size + 1]
    if target.size < template_prepared.size:
        return float(candidate_index), 0.0, 0.0

    scores = np.abs(_ncc_scores(template_prepared, target))
    best = int(np.argmax(scores))
    parabola_offset = _parabolic_peak_offset(scores, best)
    integer_start = local_start + best
    raw_slice_start = max(0, min(raw_search.size - raw_template.size, integer_start))
    phase_offset = _phase_slope_residual_samples(
        _prepare_match_signal(raw_template, sample_rate_hz, band_low_hz, band_high_hz),
        _prepare_match_signal(raw_search[raw_slice_start:raw_slice_start + raw_template.size], sample_rate_hz, band_low_hz, band_high_hz),
        sample_rate_hz,
        band_low_hz,
        band_high_hz,
    )
    refined = float(integer_start) + parabola_offset + 0.35 * phase_offset
    return refined, float(scores[best]), float(phase_offset)


def _classify_match(waveform_score: float, spectral_score: float, peak_ratio: float, method_spread_ms: float) -> str:
    if (
        waveform_score >= SUCCESS_MIN_WAVEFORM_SCORE
        and peak_ratio >= SUCCESS_MIN_PEAK_RATIO
        and method_spread_ms <= SUCCESS_MAX_METHOD_SPREAD_MS
    ):
        return 'success'
    if (
        (waveform_score <= FAILED_MAX_WAVEFORM_SCORE and spectral_score <= FAILED_MAX_SPECTRAL_SCORE)
        or method_spread_ms > FAILED_MAX_METHOD_SPREAD_MS
    ):
        return 'failed'
    if method_spread_ms <= DEGRADED_MAX_METHOD_SPREAD_MS:
        return 'degraded'
    return 'poor'


def _worst_match_status(statuses: tuple[str, ...]) -> str:
    order = {
        'success': 0,
        'degraded': 1,
        'poor': 2,
        'failed': 3,
    }
    return max(statuses, key=lambda status: order.get(status, order['failed']))


def _match_template_in_audio(
    label: str,
    template_audio: np.ndarray,
    audio: np.ndarray,
    sample_rate_hz: int,
    candidate_start_min_s: float,
    candidate_start_max_s: float,
    match_band_low_hz: float = MATCH_BAND_LOW_HZ,
    match_band_high_hz: float = MATCH_BAND_HIGH_HZ,
) -> SignatureMatchResult:
    if template_audio.size <= 0:
        raise RuntimeError(f'{label}: empty template')
    if audio.size < template_audio.size:
        raise RuntimeError(f'{label}: audio shorter than signature template')

    absolute_min = max(0, int(round(candidate_start_min_s * sample_rate_hz)))
    absolute_max = min(audio.size - template_audio.size, int(round(candidate_start_max_s * sample_rate_hz)))
    if absolute_max < absolute_min:
        raise RuntimeError(
            f'{label}: invalid search range {candidate_start_min_s:.3f}s-{candidate_start_max_s:.3f}s '
            f'for audio duration {audio.size / sample_rate_hz:.3f}s'
        )

    search_audio = audio[absolute_min:absolute_max + template_audio.size]
    template_prepared = _prepare_match_signal(template_audio, sample_rate_hz, match_band_low_hz, match_band_high_hz)
    search_prepared = _prepare_match_signal(search_audio, sample_rate_hz, match_band_low_hz, match_band_high_hz)
    waveform_scores = np.abs(_ncc_scores(template_prepared, search_prepared))
    exclusion_samples = max(1, int(round(PEAK_EXCLUSION_RADIUS_S * sample_rate_hz)))
    waveform_peaks = _top_peak_indices(waveform_scores, 12, exclusion_samples)

    spectral_candidates = _spectral_match_candidates(
        template_prepared,
        search_prepared,
        sample_rate_hz,
        10,
        match_band_low_hz,
        match_band_high_hz,
    )
    spectral_by_index = {int(index): float(score) for index, score in spectral_candidates}
    candidate_indices = set(waveform_peaks)
    candidate_indices.update(index for index, _score in spectral_candidates)
    if not candidate_indices:
        raise RuntimeError(f'{label}: no signature match candidates')

    refined_candidates: list[dict[str, float]] = []
    for candidate_index in sorted(candidate_indices):
        candidate_index = max(0, min(search_prepared.size - template_prepared.size, int(candidate_index)))
        refined_index, local_waveform_score, phase_offset = _local_refine_candidate(
            template_prepared,
            search_prepared,
            template_audio,
            search_audio,
            sample_rate_hz,
            candidate_index,
            match_band_low_hz,
            match_band_high_hz,
        )
        nearest_spectral_index = min(
            spectral_by_index,
            key=lambda index: abs(index - candidate_index),
            default=candidate_index,
        )
        spectral_score = spectral_by_index.get(nearest_spectral_index, 0.0)
        combined_score = local_waveform_score + 0.16 * max(spectral_score, 0.0)
        refined_candidates.append({
            'refinedIndex': float(refined_index),
            'candidateIndex': float(candidate_index),
            'waveformScore': float(local_waveform_score),
            'spectralScore': float(spectral_score),
            'phaseOffsetSamples': float(phase_offset),
            'combinedScore': float(combined_score),
        })

    refined_candidates.sort(key=lambda item: (item['combinedScore'], item['waveformScore']), reverse=True)
    best_candidate = refined_candidates[0]
    best_local_index = float(best_candidate['refinedIndex'])
    best_integer_index = int(round(np.clip(best_local_index, 0.0, float(waveform_scores.size - 1))))
    ratio = _peak_ratio(waveform_scores, best_integer_index, exclusion_samples)
    onset_index, envelope_score = _envelope_onset_near(
        search_audio,
        sample_rate_hz,
        best_integer_index,
        match_band_low_hz,
        match_band_high_hz,
    )

    method_positions = [best_local_index, float(best_integer_index), onset_index]
    if waveform_peaks:
        method_positions.append(float(waveform_peaks[0]))
    if spectral_candidates:
        method_positions.append(float(spectral_candidates[0][0]))
    spread_samples = max(method_positions) - min(method_positions) if method_positions else 0.0
    method_spread_ms = spread_samples / float(sample_rate_hz) * 1000.0

    waveform_score = float(best_candidate['waveformScore'])
    spectral_score = float(best_candidate['spectralScore'])
    confidence = float(max(0.0, waveform_score) * min(max(ratio, 0.0), 10.0))
    status = _classify_match(waveform_score, spectral_score, ratio, method_spread_ms)
    absolute_start_sample = float(absolute_min) + best_local_index

    return SignatureMatchResult(
        label=label,
        status=status,
        start_sample=absolute_start_sample,
        start_s=absolute_start_sample / float(sample_rate_hz),
        waveform_score=waveform_score,
        spectral_score=spectral_score,
        envelope_score=float(envelope_score),
        confidence=confidence,
        peak_ratio=float(ratio),
        method_spread_ms=float(method_spread_ms),
        diagnostics={
            'searchStartS': float(candidate_start_min_s),
            'searchEndS': float(candidate_start_max_s),
            'matchBandHz': [float(match_band_low_hz), float(match_band_high_hz)],
            'absoluteSearchStartSample': int(absolute_min),
            'absoluteSearchEndSample': int(absolute_max),
            'waveformPeakCount': len(waveform_peaks),
            'spectralCandidateCount': len(spectral_candidates),
            'topCandidates': refined_candidates[:6],
        },
    )


def _extract_pc_signature_template(pc_audio_48khz: np.ndarray, pc_match: SignatureMatchResult, template_size: int) -> np.ndarray:
    start = int(round(pc_match.start_sample))
    end = start + template_size
    if start < 0 or start >= pc_audio_48khz.size:
        raise RuntimeError('PC signature start is outside captured audio')
    extracted = pc_audio_48khz[start:min(end, pc_audio_48khz.size)]
    if extracted.size < template_size:
        extracted = np.pad(extracted, (0, template_size - extracted.size), mode='constant')
    return extracted.astype(np.float64, copy=False)


def _build_pc_timestamps(capture_metadata: dict[str, Any], aligned_audio_time_s: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    timing_model = capture_metadata.get('timingModel') or {}
    first_sample_monotonic_ns = _parse_float(timing_model.get('firstSamplePcArrivalMonotonicNs'), 0.0) or 0.0
    first_sample_unix_ms = _parse_float(timing_model.get('firstSamplePcArrivalUnixMs'), 0.0) or 0.0
    monotonic_ns = first_sample_monotonic_ns + aligned_audio_time_s * 1e9
    unix_ms = first_sample_unix_ms + aligned_audio_time_s * 1e3
    return monotonic_ns, unix_ms


def _write_frame_timestamp_jsonl(
    session_id: str,
    camera_role: str,
    video_path: Path,
    output_path: Path,
    frame_pts_s: np.ndarray,
    aligned_audio_time_s: np.ndarray,
    monotonic_ns: np.ndarray,
    unix_ms: np.ndarray,
    fit_scale: float,
    fit_offset_s: float,
    capture_metadata: dict[str, Any],
    diagnostics: dict[str, Any],
    source_frame_indices: np.ndarray | None = None,
    source_video_pts_s: np.ndarray | None = None,
) -> None:
    capture_start_unix_ms = _parse_float((capture_metadata.get('captureStart') or {}).get('pcArrivalUnixMs'), 0.0) or 0.0
    capture_stop_unix_ms = _parse_float((capture_metadata.get('captureStop') or {}).get('pcArrivalUnixMs'), capture_start_unix_ms)
    if capture_stop_unix_ms is None:
        capture_stop_unix_ms = capture_start_unix_ms

    output_path.parent.mkdir(parents=True, exist_ok=True)
    with output_path.open('w', encoding='utf-8') as file:
        for frame_index, (video_pts, aligned_time_s, monotonic_value, unix_value) in enumerate(
            zip(frame_pts_s, aligned_audio_time_s, monotonic_ns, unix_ms, strict=True)
        ):
            record = {
                'sessionId': session_id,
                'cameraRole': camera_role,
                'sourceVideoPath': path_to_text(video_path),
                'frameIndex': frame_index,
                'videoPtsS': float(video_pts),
                'alignedAudioTimeS': float(aligned_time_s),
                'pcMonotonicNs': float(monotonic_value),
                'pcUnixMs': float(unix_value),
                'pcIso': unix_ms_to_iso(float(unix_value)),
                'fitScale': float(fit_scale),
                'fitOffsetS': float(fit_offset_s),
                'insideCapturedAudioRange': capture_start_unix_ms - 100.0 <= float(unix_value) <= capture_stop_unix_ms + 100.0,
                'alignmentMethod': diagnostics['alignmentMethod'],
                'pcAudioZeroVideoTimeS': diagnostics['pcAudioZeroVideoTimeS'],
                'pcAudioHeadVideoTimeS': diagnostics['pcAudioHeadVideoTimeS'],
                'signatureOnsetPcS': diagnostics['signatureOnsetPcS'],
                'signatureOnsetVideoS': diagnostics['signatureOnsetVideoS'],
                'matchConfidence': diagnostics['matchConfidence'],
                'peakRatio': diagnostics['peakRatio'],
            }
            if source_frame_indices is not None:
                record['sourceFrameIndex'] = int(source_frame_indices[frame_index])
            if source_video_pts_s is not None:
                record['sourceVideoPtsS'] = float(source_video_pts_s[frame_index])
            file.write(json.dumps(record, ensure_ascii=False))
            file.write('\n')


def _serialize_probe(probe: MediaProbe | None) -> dict[str, Any] | None:
    return asdict(probe) if probe else None


def _serialize_camera_result(result: CameraAlignmentResult) -> dict[str, Any]:
    payload = asdict(result)
    payload['video_audio_probe'] = _serialize_probe(result.video_audio_probe)
    payload['reference_audio_probe'] = _serialize_probe(result.reference_audio_probe)
    return payload


def _write_session_summary(dji_video_dir: Path, summary: SessionAudioAlignmentSummary) -> Path:
    output_path = dji_video_dir / 'audio_alignment_summary.json'
    payload = {
        'sessionId': summary.session_id,
        'status': summary.status,
        'message': summary.message,
        'referenceAudioPath': summary.reference_audio_path,
        'referenceAudioProbe': _serialize_probe(summary.reference_audio_probe),
        'cameraResults': [_serialize_camera_result(result) for result in summary.camera_results],
        'diagnostics': summary.diagnostics,
    }
    output_path.parent.mkdir(parents=True, exist_ok=True)
    with output_path.open('w', encoding='utf-8') as file:
        json.dump(payload, file, ensure_ascii=False, indent=2)
    return output_path


def _load_reference_audio_48khz(reference_audio_path: Path, reference_probe: MediaProbe, ffmpeg_path: str) -> np.ndarray:
    source_rate_hz = reference_probe.sample_rate_hz
    if source_rate_hz is None or source_rate_hz <= 0:
        raise RuntimeError(f'cannot determine PC audio sample rate: {path_to_text(reference_audio_path)}')
    decoded = _decode_audio_to_float32(reference_audio_path, ffmpeg_path, int(source_rate_hz))
    return _resample_to_target(decoded, int(source_rate_hz), TARGET_SAMPLE_RATE_HZ)


def _load_video_audio_48khz(video_path: Path, video_probe: MediaProbe, ffmpeg_path: str) -> np.ndarray:
    if video_probe.sample_rate_hz != VIDEO_AUDIO_REQUIRED_SAMPLE_RATE_HZ:
        raise RuntimeError(
            f'video audio sample rate must be {VIDEO_AUDIO_REQUIRED_SAMPLE_RATE_HZ}Hz, '
            f'actual={video_probe.sample_rate_hz}: {path_to_text(video_path)}'
        )
    return _decode_audio_to_float32(video_path, ffmpeg_path, TARGET_SAMPLE_RATE_HZ)


def _build_signature_template(session_profile: dict[str, Any]) -> np.ndarray:
    signature_seed = int(session_profile.get('signatureSeed') or DEFAULT_SIGNATURE_SEED)
    return build_signature(TARGET_SAMPLE_RATE_HZ, signature_seed).astype(np.float64, copy=False)


def _match_direct_session_pc_cue(
    session_id: str,
    session_entry: dict[str, Any],
    ffmpeg_path: str,
    ffprobe_path: str,
) -> DirectSessionCue:
    sound_capture_dir = session_entry['sound_capture_dir']
    reference_audio_path = _resolve_reference_audio_path(sound_capture_dir)
    capture_metadata = _load_capture_metadata(sound_capture_dir)
    session_profile = _resolve_session_backsound_profile(capture_metadata)
    all_profiles = _load_backsound_profiles(session_profile)
    match_band_low_hz, match_band_high_hz = _profile_match_band(session_profile)
    reference_probe = _probe_media(reference_audio_path, ffprobe_path)
    if not reference_probe.has_audio:
        raise RuntimeError(f'{session_id}: PC reference audio has no audio stream')

    reference_audio_48khz = _load_reference_audio_48khz(reference_audio_path, reference_probe, ffmpeg_path)
    signature_template = _build_signature_template(session_profile)
    audio_duration_s = reference_audio_48khz.size / TARGET_SAMPLE_RATE_HZ
    pc_search_start_s, pc_search_end_s = _pc_signature_search_window_s(
        capture_metadata,
        audio_duration_s,
        signature_template.size / TARGET_SAMPLE_RATE_HZ,
    )
    pc_match = _match_template_in_audio(
        label=f'pc-direct:{session_id}',
        template_audio=signature_template,
        audio=reference_audio_48khz,
        sample_rate_hz=TARGET_SAMPLE_RATE_HZ,
        candidate_start_min_s=pc_search_start_s,
        candidate_start_max_s=pc_search_end_s,
        match_band_low_hz=match_band_low_hz,
        match_band_high_hz=match_band_high_hz,
    )
    best_other_pc_match, _best_other_pc_profile = _best_other_profile_match(
        label=f'pc-direct-other:{session_id}',
        audio=reference_audio_48khz,
        sample_rate_hz=TARGET_SAMPLE_RATE_HZ,
        session_profile=session_profile,
        all_profiles=all_profiles,
        candidate_start_min_s=pc_search_start_s,
        candidate_start_max_s=pc_search_end_s,
        match_band_low_hz=match_band_low_hz,
        match_band_high_hz=match_band_high_hz,
    )
    if not _identity_check_passes(pc_match, best_other_pc_match):
        raise RuntimeError(f'{session_id}: {_identity_failure_message(pc_match, best_other_pc_match)}')
    pc_acoustic_template = _extract_pc_signature_template(reference_audio_48khz, pc_match, signature_template.size)

    return DirectSessionCue(
        session_id=session_id,
        session_entry=session_entry,
        capture_metadata=capture_metadata,
        session_profile=session_profile,
        reference_audio_path=reference_audio_path,
        reference_probe=reference_probe,
        pc_match=pc_match,
        pc_acoustic_template=pc_acoustic_template,
        capture_duration_s=_capture_duration_s(capture_metadata, audio_duration_s),
    )


def _unique_session_profiles(cues: tuple[DirectSessionCue, ...]) -> tuple[dict[str, Any], ...]:
    profiles_by_seed: dict[int, dict[str, Any]] = {}
    for cue in cues:
        seed = int(cue.session_profile.get('signatureSeed') or DEFAULT_SIGNATURE_SEED)
        profiles_by_seed.setdefault(seed, cue.session_profile)
    return tuple(profiles_by_seed[seed] for seed in sorted(profiles_by_seed))


def _rough_continuous_candidates(
    video_audio: np.ndarray,
    profiles: tuple[dict[str, Any], ...],
) -> list[dict[str, Any]]:
    block_samples = max(1, int(round(DIRECT_DETECTION_BLOCK_S * TARGET_SAMPLE_RATE_HZ)))
    max_template_samples = max(_build_signature_template(profile).size for profile in profiles)
    overlap_samples = max_template_samples + int(round(DIRECT_DETECTION_OVERLAP_EXTRA_S * TARGET_SAMPLE_RATE_HZ))
    step_samples = max(TARGET_SAMPLE_RATE_HZ, block_samples - overlap_samples)
    candidates: list[dict[str, Any]] = []

    for block_start in range(0, video_audio.size, step_samples):
        block_end = min(video_audio.size, block_start + block_samples)
        block_audio = video_audio[block_start:block_end]
        if block_audio.size < max_template_samples:
            continue

        for profile in profiles:
            template = _build_signature_template(profile)
            if block_audio.size < template.size:
                continue
            match_band_low_hz, match_band_high_hz = _profile_match_band(profile)
            try:
                template_prepared = _prepare_match_signal(template, TARGET_SAMPLE_RATE_HZ, match_band_low_hz, match_band_high_hz)
                block_prepared = _prepare_match_signal(block_audio, TARGET_SAMPLE_RATE_HZ, match_band_low_hz, match_band_high_hz)
                scores = np.abs(_ncc_scores(template_prepared, block_prepared))
            except Exception:
                continue

            exclusion_samples = max(1, int(round(DIRECT_PEAK_MERGE_RADIUS_S * TARGET_SAMPLE_RATE_HZ)))
            peak_indices = _top_peak_indices(scores, 12, exclusion_samples)
            for peak_index in peak_indices:
                waveform_score = float(scores[peak_index])
                if waveform_score < FAILED_MAX_WAVEFORM_SCORE:
                    continue
                candidates.append({
                    'startS': (block_start + float(peak_index)) / TARGET_SAMPLE_RATE_HZ,
                    'score': waveform_score,
                    'waveformScore': float(waveform_score),
                    'profile': profile,
                })
    return candidates


def _merge_candidates_by_time(candidates: list[Any], radius_s: float) -> list[Any]:
    sorted_candidates = sorted(
        candidates,
        key=lambda item: (
            getattr(getattr(item, 'match', None), 'confidence', None)
            if hasattr(item, 'match')
            else item.get('score', 0.0)
        ),
        reverse=True,
    )
    selected: list[Any] = []
    for candidate in sorted_candidates:
        start_s = candidate.start_s if isinstance(candidate, DirectVideoCueMatch) else float(candidate['startS'])
        if any(abs(start_s - (existing.start_s if isinstance(existing, DirectVideoCueMatch) else float(existing['startS']))) <= radius_s for existing in selected):
            continue
        selected.append(candidate)
    return sorted(
        selected,
        key=lambda item: item.start_s if isinstance(item, DirectVideoCueMatch) else float(item['startS']),
    )


def _refine_continuous_match(
    video_audio: np.ndarray,
    session_profile: dict[str, Any],
    center_s: float,
    label: str,
) -> SignatureMatchResult:
    template = _build_signature_template(session_profile)
    match_band_low_hz, match_band_high_hz = _profile_match_band(session_profile)
    max_start_s = max(0.0, (video_audio.size - template.size) / TARGET_SAMPLE_RATE_HZ)
    search_start_s = max(0.0, float(center_s) - DIRECT_LOCAL_REFINE_RADIUS_S)
    search_end_s = min(max_start_s, float(center_s) + DIRECT_LOCAL_REFINE_RADIUS_S)
    return _match_template_in_audio(
        label=label,
        template_audio=template,
        audio=video_audio,
        sample_rate_hz=TARGET_SAMPLE_RATE_HZ,
        candidate_start_min_s=search_start_s,
        candidate_start_max_s=search_end_s,
        match_band_low_hz=match_band_low_hz,
        match_band_high_hz=match_band_high_hz,
    )


def _refine_continuous_pc_template_match(
    video_audio: np.ndarray,
    cue: DirectSessionCue,
    center_s: float,
    label: str,
) -> SignatureMatchResult:
    match_band_low_hz, match_band_high_hz = _profile_match_band(cue.session_profile)
    max_start_s = max(0.0, (video_audio.size - cue.pc_acoustic_template.size) / TARGET_SAMPLE_RATE_HZ)
    search_start_s = max(0.0, float(center_s) - DIRECT_LOCAL_REFINE_RADIUS_S)
    search_end_s = min(max_start_s, float(center_s) + DIRECT_LOCAL_REFINE_RADIUS_S)
    return _match_template_in_audio(
        label=label,
        template_audio=cue.pc_acoustic_template,
        audio=video_audio,
        sample_rate_hz=TARGET_SAMPLE_RATE_HZ,
        candidate_start_min_s=search_start_s,
        candidate_start_max_s=search_end_s,
        match_band_low_hz=match_band_low_hz,
        match_band_high_hz=match_band_high_hz,
    )


def _identity_check_continuous_match(
    video_audio: np.ndarray,
    session_profile: dict[str, Any],
    all_profiles: tuple[dict[str, Any], ...],
    match: SignatureMatchResult,
) -> None:
    template = _build_signature_template(session_profile)
    match_band_low_hz, match_band_high_hz = _profile_match_band(session_profile)
    max_start_s = max(0.0, (video_audio.size - template.size) / TARGET_SAMPLE_RATE_HZ)
    search_start_s = max(0.0, match.start_s - DIRECT_LOCAL_REFINE_RADIUS_S)
    search_end_s = min(max_start_s, match.start_s + DIRECT_LOCAL_REFINE_RADIUS_S)
    best_other_match, _best_other_profile = _best_other_profile_match(
        label=f'continuous-other:{session_profile.get("collectorId") or session_profile.get("signatureSeed")}',
        audio=video_audio,
        sample_rate_hz=TARGET_SAMPLE_RATE_HZ,
        session_profile=session_profile,
        all_profiles=all_profiles,
        candidate_start_min_s=search_start_s,
        candidate_start_max_s=search_end_s,
        match_band_low_hz=match_band_low_hz,
        match_band_high_hz=match_band_high_hz,
    )
    if not _identity_check_passes(match, best_other_match):
        raise RuntimeError(_identity_failure_message(match, best_other_match))


def _detect_continuous_video_cues(
    camera_role: str,
    video_audio: np.ndarray,
    cues: tuple[DirectSessionCue, ...],
    all_profiles: tuple[dict[str, Any], ...],
) -> tuple[DirectVideoCueMatch, ...]:
    profiles = _unique_session_profiles(cues)
    rough_candidates = _rough_continuous_candidates(video_audio, profiles)
    rough_candidates = _merge_candidates_by_time(rough_candidates, DIRECT_PEAK_MERGE_RADIUS_S)
    if not rough_candidates:
        raise RuntimeError(f'DJI {camera_role} continuous video contains no backsound candidates')

    refined_candidates: list[DirectVideoCueMatch] = []
    for rough in rough_candidates:
        try:
            match = _refine_continuous_match(
                video_audio,
                rough['profile'],
                float(rough['startS']),
                f'continuous-refine:{camera_role}',
            )
        except Exception:
            continue
        if (
            match.status not in {'success', 'degraded'}
            or match.waveform_score < FAILED_MAX_WAVEFORM_SCORE
            or match.spectral_score < DIRECT_MIN_VIDEO_CUE_SPECTRAL_SCORE
        ):
            continue
        refined_candidates.append(
            DirectVideoCueMatch(
                start_s=float(match.start_s),
                session_profile=rough['profile'],
                match=match,
            )
        )

    refined_candidates = _merge_candidates_by_time(refined_candidates, DIRECT_PEAK_MERGE_RADIUS_S)
    if len(refined_candidates) != len(cues):
        preview = ', '.join(f'{candidate.start_s:.3f}s/{candidate.match.status}' for candidate in refined_candidates[:12])
        raise RuntimeError(
            f'DJI {camera_role} detected {len(refined_candidates)} valid backsound cues, '
            f'expected {len(cues)}; candidates={preview}'
        )

    mapped: list[DirectVideoCueMatch] = []
    for cue, rough_match in zip(cues, refined_candidates, strict=True):
        expected_match = _refine_continuous_match(
            video_audio,
            cue.session_profile,
            rough_match.start_s,
            f'continuous-session:{camera_role}:{cue.session_id}',
        )
        if expected_match.status not in {'success', 'degraded'}:
            raise RuntimeError(
                f'DJI {camera_role} session {cue.session_id} backsound match quality is {expected_match.status}'
            )
        if abs(expected_match.start_s - rough_match.start_s) > DIRECT_LOCAL_REFINE_RADIUS_S:
            raise RuntimeError(
                f'DJI {camera_role} session {cue.session_id} collector check drifted too far: '
                f'rough={rough_match.start_s:.3f}s expected={expected_match.start_s:.3f}s'
            )
        _identity_check_continuous_match(video_audio, cue.session_profile, all_profiles, expected_match)
        mapped.append(
            DirectVideoCueMatch(
                start_s=float(expected_match.start_s),
                session_profile=cue.session_profile,
                match=expected_match,
            )
        )
    return tuple(mapped)


def _failed_direct_camera_result(
    cue: DirectSessionCue,
    camera_role: str,
    source_video_path: Path,
    message: str,
    video_probe: MediaProbe | None = None,
    diagnostics: dict[str, Any] | None = None,
) -> CameraAlignmentResult:
    return CameraAlignmentResult(
        camera_role=camera_role,
        source_video_path=path_to_text(source_video_path),
        output_jsonl_path=None,
        status='failed',
        message=message,
        coarse_delay_s=None,
        coarse_method=None,
        fit_scale=None,
        fit_offset_s=None,
        point_count=0,
        inlier_point_count=0,
        residual_median_ms=None,
        residual_p95_ms=None,
        video_audio_probe=video_probe,
        reference_audio_probe=cue.reference_probe,
        diagnostics=diagnostics,
    )


def _cue_frame_offset_for_video_pts(video_frame_pts_s: np.ndarray, cue_video_pts_s: float) -> int:
    if video_frame_pts_s.size == 0:
        raise RuntimeError('DJI long video contains no video frames')
    if cue_video_pts_s < float(video_frame_pts_s[0]):
        return 0
    if cue_video_pts_s > float(video_frame_pts_s[-1]):
        raise RuntimeError(
            f'DJI cue is after last video frame: cue={cue_video_pts_s:.6f}s last={float(video_frame_pts_s[-1]):.6f}s'
        )
    return int(np.searchsorted(video_frame_pts_s, cue_video_pts_s, side='right') - 1)


def _frame_end_offset_for_video_pts(video_frame_pts_s: np.ndarray, end_video_pts_s: float) -> int:
    return int(np.searchsorted(video_frame_pts_s, end_video_pts_s, side='left'))


def _write_direct_long_video_camera_timestamps(
    camera_role: str,
    source_video_path: Path,
    video_probe: MediaProbe,
    video_audio: np.ndarray,
    video_frame_indices: np.ndarray,
    video_frame_pts_s: np.ndarray,
    video_audio_start_s: float,
    cues: tuple[DirectSessionCue, ...],
    rough_video_cues: tuple[DirectVideoCueMatch, ...],
    all_profiles: tuple[dict[str, Any], ...],
) -> dict[str, CameraAlignmentResult]:
    results: dict[str, CameraAlignmentResult] = {}
    refined_items: list[dict[str, Any] | None] = []
    max_start_s = max(0.0, video_audio.size / TARGET_SAMPLE_RATE_HZ)

    for cue, rough_match in zip(cues, rough_video_cues, strict=True):
        failure_diagnostics: dict[str, Any] | None = None
        try:
            video_match = _refine_continuous_pc_template_match(
                video_audio,
                cue,
                rough_match.start_s,
                f'continuous-pc-template:{camera_role}:{cue.session_id}',
            )
            match_band_low_hz, match_band_high_hz = _profile_match_band(cue.session_profile)
            search_start_s = max(0.0, video_match.start_s - DIRECT_LOCAL_REFINE_RADIUS_S)
            search_end_s = min(max_start_s, video_match.start_s + DIRECT_LOCAL_REFINE_RADIUS_S)
            best_other_match, best_other_profile = _best_other_profile_match(
                label=f'continuous-pc-template-other:{camera_role}:{cue.session_id}',
                audio=video_audio,
                sample_rate_hz=TARGET_SAMPLE_RATE_HZ,
                session_profile=cue.session_profile,
                all_profiles=all_profiles,
                candidate_start_min_s=search_start_s,
                candidate_start_max_s=search_end_s,
                match_band_low_hz=match_band_low_hz,
                match_band_high_hz=match_band_high_hz,
            )
            identity_margin = _identity_margin(video_match, best_other_match)
            failure_diagnostics = {
                'alignmentMethod': 'signature_direct_long_video',
                'backsoundProfile': cue.session_profile,
                'videoSearchWindowS': [float(search_start_s), float(search_end_s)],
                'bestOtherProfile': best_other_profile,
                'bestOtherMatch': _serialize_match(best_other_match),
                'identityMargin': identity_margin,
                'pcMatch': asdict(cue.pc_match),
                'videoMatch': asdict(video_match),
            }
            if not _identity_check_passes(video_match, best_other_match):
                raise RuntimeError(_identity_failure_message(video_match, best_other_match))
            if abs(video_match.start_s - rough_match.start_s) > DIRECT_LOCAL_REFINE_RADIUS_S:
                raise RuntimeError(
                    f'DJI {camera_role} session {cue.session_id} long-video match drifted too far: '
                    f'rough={rough_match.start_s:.3f}s refined={video_match.start_s:.3f}s'
                )
            refined_items.append({
                'cue': cue,
                'video_match': video_match,
                'best_other_match': best_other_match,
                'best_other_profile': best_other_profile,
                'identity_margin': identity_margin,
            })
        except Exception as exc:
            refined_items.append(None)
            results[cue.session_id] = _failed_direct_camera_result(
                cue=cue,
                camera_role=camera_role,
                source_video_path=source_video_path,
                message=str(exc),
                video_probe=video_probe,
                diagnostics=failure_diagnostics,
            )

    cue_frame_offsets: list[int] = []
    for _cue, rough_match, refined_item in zip(cues, rough_video_cues, refined_items, strict=True):
        match_start_s = (
            float(refined_item['video_match'].start_s)
            if refined_item is not None
            else float(rough_match.start_s)
        )
        cue_frame_offsets.append(
            _cue_frame_offset_for_video_pts(video_frame_pts_s, video_audio_start_s + match_start_s)
        )

    for index, refined_item in enumerate(refined_items):
        if refined_item is None:
            continue
        cue = refined_item['cue']
        video_match = refined_item['video_match']
        best_other_match = refined_item['best_other_match']
        best_other_profile = refined_item['best_other_profile']
        identity_margin = refined_item['identity_margin']
        try:
            start_offset = cue_frame_offsets[index]
            segment_end_audio_s = float(video_match.start_s) + max(0.0, cue.capture_duration_s - cue.pc_match.start_s) + DIRECT_SEGMENT_END_PAD_S
            end_offset = _frame_end_offset_for_video_pts(video_frame_pts_s, video_audio_start_s + segment_end_audio_s)
            if index + 1 < len(cue_frame_offsets):
                end_offset = min(end_offset, cue_frame_offsets[index + 1])
            end_offset = min(end_offset, video_frame_pts_s.size)
            selected_indices = video_frame_indices[start_offset:end_offset]
            selected_pts_s = video_frame_pts_s[start_offset:end_offset]
            if selected_pts_s.size == 0:
                raise RuntimeError(
                    f'DJI {camera_role} direct long-video cue frame range contains no video frames: '
                    f'startOffset={start_offset}, endOffset={end_offset}'
                )

            frame_audio_time_s = selected_pts_s - video_audio_start_s
            pc_audio_zero_video_time_s = float(video_match.start_s - cue.pc_match.start_s)
            fit_scale = 1.0
            fit_offset_s = -pc_audio_zero_video_time_s
            aligned_audio_time_s = frame_audio_time_s - pc_audio_zero_video_time_s
            monotonic_ns, unix_ms = _build_pc_timestamps(cue.capture_metadata, aligned_audio_time_s)
            diagnostics = {
                'alignmentMethod': 'signature_direct_long_video',
                'backsoundProfile': cue.session_profile,
                'videoSearchWindowS': [
                    float(video_match.start_s - DIRECT_LOCAL_REFINE_RADIUS_S),
                    float(video_match.start_s + DIRECT_LOCAL_REFINE_RADIUS_S),
                ],
                'bestOtherProfile': best_other_profile,
                'bestOtherMatch': _serialize_match(best_other_match),
                'identityMargin': identity_margin,
                'pcAudioZeroVideoTimeS': float(pc_audio_zero_video_time_s),
                'pcAudioHeadVideoTimeS': float(pc_audio_zero_video_time_s),
                'signatureOnsetPcS': float(cue.pc_match.start_s),
                'signatureOnsetVideoS': float(video_match.start_s),
                'matchConfidence': float(min(cue.pc_match.confidence, video_match.confidence)),
                'peakRatio': float(min(cue.pc_match.peak_ratio, video_match.peak_ratio)),
                'pcMatch': asdict(cue.pc_match),
                'videoMatch': asdict(video_match),
                'sourceVideoAudioStartS': float(video_audio_start_s),
                'cueVideoPtsS': float(video_audio_start_s + video_match.start_s),
                'cueSourceFrameIndex': int(selected_indices[0]),
            }

            output_path = cue.session_entry['dji_video_dir'] / FRAME_TIMESTAMP_FILE_NAMES[camera_role]
            _write_frame_timestamp_jsonl(
                session_id=cue.session_id,
                camera_role=camera_role,
                video_path=source_video_path,
                output_path=output_path,
                frame_pts_s=frame_audio_time_s,
                aligned_audio_time_s=aligned_audio_time_s,
                monotonic_ns=monotonic_ns,
                unix_ms=unix_ms,
                fit_scale=fit_scale,
                fit_offset_s=fit_offset_s,
                capture_metadata=cue.capture_metadata,
                diagnostics=diagnostics,
                source_frame_indices=selected_indices,
                source_video_pts_s=selected_pts_s,
            )

            status = _worst_match_status((cue.pc_match.status, video_match.status))
            residual_ms = max(cue.pc_match.method_spread_ms, video_match.method_spread_ms)
            if status == 'success':
                message = 'direct long-video alignment completed'
            elif status == 'degraded':
                message = 'direct long-video alignment completed with degraded match quality'
            else:
                message = 'direct long-video alignment completed with poor match quality'
            results[cue.session_id] = CameraAlignmentResult(
                camera_role=camera_role,
                source_video_path=path_to_text(source_video_path),
                output_jsonl_path=path_to_text(output_path),
                status=status,
                message=message,
                coarse_delay_s=float(pc_audio_zero_video_time_s),
                coarse_method='signature_direct_long_video',
                fit_scale=fit_scale,
                fit_offset_s=float(fit_offset_s),
                point_count=1,
                inlier_point_count=1,
                residual_median_ms=float(residual_ms),
                residual_p95_ms=float(residual_ms),
                video_audio_probe=video_probe,
                reference_audio_probe=cue.reference_probe,
                diagnostics=diagnostics,
            )
        except Exception as exc:
            results[cue.session_id] = _failed_direct_camera_result(
                cue=cue,
                camera_role=camera_role,
                source_video_path=source_video_path,
                message=str(exc),
                video_probe=video_probe,
            )

    return results


def _align_direct_continuous_for_items(
    session_items: list[tuple[str, dict[str, Any]]],
    active_camera_rules: tuple[tuple[str, str, str], ...],
    continuous_video_paths: dict[str, Path],
    ffmpeg_path: str,
    ffprobe_path: str,
) -> tuple[SessionAudioAlignmentSummary, ...]:
    if not session_items:
        return tuple()
    if not active_camera_rules:
        return tuple()
    missing_roles = [camera_role for camera_role, _, _ in active_camera_rules if camera_role not in continuous_video_paths]
    if missing_roles:
        raise RuntimeError(f'missing continuous DJI video path for roles: {missing_roles}')

    print(f'[offline_align] direct_pc_cues: sessions={len(session_items)} start', flush=True)
    cues = tuple(
        _match_direct_session_pc_cue(session_id, session_entry, ffmpeg_path, ffprobe_path)
        for session_id, session_entry in session_items
    )
    print(f'[offline_align] direct_pc_cues: sessions={len(cues)} done', flush=True)
    all_profiles = _load_backsound_profiles(cues[0].session_profile)
    camera_results_by_session: dict[str, list[CameraAlignmentResult]] = {
        cue.session_id: []
        for cue in cues
    }

    for camera_role, _input_dir_name, _target_file_name in active_camera_rules:
        source_video_path = Path(continuous_video_paths[camera_role])
        try:
            print(f'[offline_align] direct_camera: {camera_role} probe/decode start', flush=True)
            video_probe = _probe_media(source_video_path, ffprobe_path)
            if not video_probe.has_audio:
                raise RuntimeError(f'DJI {camera_role} continuous video has no audio stream: {path_to_text(source_video_path)}')
            video_audio = _load_video_audio_48khz(source_video_path, video_probe, ffmpeg_path)
            video_audio_start_s = _probe_stream_start_time_s(source_video_path, ffprobe_path, 'a:0')
            print(f'[offline_align] direct_camera: {camera_role} cue detection start', flush=True)
            video_cues = _detect_continuous_video_cues(camera_role, video_audio, cues, all_profiles)
            print(f'[offline_align] direct_camera: {camera_role} cue detection done cues={len(video_cues)}', flush=True)
            print(f'[offline_align] direct_camera: {camera_role} frame pts start', flush=True)
            video_frame_indices, video_frame_pts_s = _extract_direct_video_frame_pts(source_video_path, ffprobe_path)
            print(f'[offline_align] direct_camera: {camera_role} frame pts done frames={len(video_frame_pts_s)}', flush=True)
            camera_results = _write_direct_long_video_camera_timestamps(
                camera_role=camera_role,
                source_video_path=source_video_path,
                video_probe=video_probe,
                video_audio=video_audio,
                video_frame_indices=video_frame_indices,
                video_frame_pts_s=video_frame_pts_s,
                video_audio_start_s=video_audio_start_s,
                cues=cues,
                rough_video_cues=video_cues,
                all_profiles=all_profiles,
            )
            print(f'[offline_align] direct_camera: {camera_role} timestamps done', flush=True)
        except Exception as exc:
            camera_results = {
                cue.session_id: _failed_direct_camera_result(
                    cue=cue,
                    camera_role=camera_role,
                    source_video_path=source_video_path,
                    message=str(exc),
                )
                for cue in cues
            }
        for cue in cues:
            camera_results_by_session[cue.session_id].append(camera_results[cue.session_id])

    session_summaries: list[SessionAudioAlignmentSummary] = []
    for cue in cues:
        camera_results = tuple(camera_results_by_session[cue.session_id])
        blocking_cameras = [result for result in camera_results if result.status in {'failed', 'poor'}]
        degraded_cameras = [result for result in camera_results if result.status == 'degraded']
        successful_cameras = sum(1 for result in camera_results if result.status == 'success')
        if blocking_cameras:
            status = 'failed'
            details = ', '.join(f'{result.camera_role}:{result.status}' for result in blocking_cameras)
            message = f'DJI direct long-video alignment failed gate: {details}'
        elif degraded_cameras:
            status = 'degraded'
            details = ', '.join(f'{result.camera_role}:{result.status}' for result in degraded_cameras)
            message = f'DJI direct long-video alignments completed with degraded quality: {details}'
        else:
            status = 'success'
            message = f'{successful_cameras} DJI direct long-video alignments completed'
        summary = SessionAudioAlignmentSummary(
            session_id=cue.session_id,
            status=status,
            message=message,
            summary_path=None,
            reference_audio_path=path_to_text(cue.reference_audio_path),
            reference_audio_probe=cue.reference_probe,
            camera_results=camera_results,
            diagnostics={
                'alignmentMethod': 'signature_direct_long_video',
                'signatureStartS': SIGNATURE_START_S,
                'signatureDurationS': SIGNATURE_DURATION_S,
                'targetSampleRateHz': TARGET_SAMPLE_RATE_HZ,
                'backsoundProfile': cue.session_profile,
                'pcMatch': asdict(cue.pc_match),
            },
        )
        summary_path = _write_session_summary(cue.session_entry['dji_video_dir'], summary)
        session_summaries.append(
            SessionAudioAlignmentSummary(
                session_id=summary.session_id,
                status=summary.status,
                message=summary.message,
                summary_path=path_to_text(summary_path),
                reference_audio_path=summary.reference_audio_path,
                reference_audio_probe=summary.reference_audio_probe,
                camera_results=summary.camera_results,
                diagnostics=summary.diagnostics,
            )
        )
    return tuple(session_summaries)


def _align_direct_continuous(
    context: Any,
    session_items: list[tuple[str, dict[str, Any]]],
    ffmpeg_path: str,
    ffprobe_path: str,
) -> tuple[SessionAudioAlignmentSummary, ...]:
    active_camera_rules = getattr(context, 'active_dji_camera_rules', ()) or get_active_dji_camera_rules(getattr(context, 'dji_cnt', None))
    block_index = getattr(context, 'block_index', {}) or {}
    if block_index:
        session_index = getattr(context, 'session_index', {}) or {}
        session_results: list[SessionAudioAlignmentSummary] = []
        for block_id, block_entry in sorted(block_index.items()):
            block_session_items = [
                (session_id, session_index[session_id])
                for session_id in block_entry.get('session_ids', ())
                if session_id in session_index
            ]
            continuous_video_paths = {
                camera_role: Path(video_path)
                for camera_role, video_path in (block_entry.get('block_dji_video_paths') or {}).items()
            }
            print(f'[offline_align] direct_align_block: block={block_id}, sessions={len(block_session_items)}')
            session_results.extend(_align_direct_continuous_for_items(
                session_items=block_session_items,
                active_camera_rules=active_camera_rules,
                continuous_video_paths=continuous_video_paths,
                ffmpeg_path=ffmpeg_path,
                ffprobe_path=ffprobe_path,
            ))
        return tuple(session_results)

    continuous_video_paths = getattr(context, 'continuous_dji_video_paths', {}) or {}
    return _align_direct_continuous_for_items(
        session_items=session_items,
        active_camera_rules=active_camera_rules,
        continuous_video_paths={camera_role: Path(video_path) for camera_role, video_path in continuous_video_paths.items()},
        ffmpeg_path=ffmpeg_path,
        ffprobe_path=ffprobe_path,
    )


def audio_alignment(context) -> AudioAlignmentBatchSummary:
    if not getattr(context, 'dji_cnt', ()):
        summary = AudioAlignmentBatchSummary(
            session_count=len(context.session_index),
            succeeded_session_count=0,
            failed_session_count=0,
            session_results=(),
        )
        context.step_summaries['audio_alignment'] = summary
        return summary

    ffmpeg_path = getattr(context, 'ffmpeg_path', None) or os.environ.get('FFMPEG_PATH') or 'ffmpeg'
    ffprobe_path = getattr(context, 'ffprobe_path', None) or os.environ.get('FFPROBE_PATH') or 'ffprobe'
    _run_command([ffmpeg_path, '-version'], 'check ffmpeg')
    _run_command([ffprobe_path, '-version'], 'check ffprobe')

    session_items = sorted(context.session_index.items())
    session_results = _align_direct_continuous(context, session_items, ffmpeg_path, ffprobe_path)

    succeeded_session_count = sum(1 for session in session_results if session.status == 'success')
    failed_session_count = sum(1 for session in session_results if session.status == 'failed')
    summary = AudioAlignmentBatchSummary(
        session_count=len(session_results),
        succeeded_session_count=succeeded_session_count,
        failed_session_count=failed_session_count,
        session_results=session_results,
    )
    context.step_summaries['audio_alignment'] = summary
    return summary
