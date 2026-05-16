"""Generate collector-specific calibration backsound assets.

The default optimized mode searches a large seed pool and writes a stable set of
collector profiles to sources/backsound_profiles.json.  The offline aligner
imports SIGNATURE_START_S, SIGNATURE_DURATION_S, DEFAULT_SEED, and
build_signature(), so keep those names stable.
"""
from __future__ import annotations

import argparse
from dataclasses import dataclass
from datetime import datetime, timezone
import json
import math
import subprocess
import tempfile
import wave
from pathlib import Path
from typing import Any


np = None
signal = None


def ensure_audio_dependencies() -> None:
    global np, signal
    if np is not None and signal is not None:
        return
    try:
        import numpy as _np
        from scipy import signal as _signal
    except ImportError as exc:
        raise RuntimeError("generate_backsound requires numpy and scipy") from exc
    np = _np
    signal = _signal


DEFAULT_DURATION_S = 3.0
DEFAULT_SAMPLE_RATE = 48000
DEFAULT_SEED = 20260428
DEFAULT_MP3_BITRATE = "320k"
DEFAULT_COLLECTOR_COUNT = 8
MAX_COLLECTOR_COUNT = 8

SIGNATURE_START_S = 0.5
SIGNATURE_DURATION_S = 2.5
SIGNATURE_DESIGN_VERSION = "collector_spread_signature_v2"

CARRIER_BAND_HZ = (4200.0, 14200.0)
MATCH_BAND_HZ = (3500.0, 14500.0)
CHIP_DURATION_S = 0.024
SYNC_HEAD_DURATION_S = 0.18
CANDIDATE_SEED_BASE = 202605060000
INITIAL_CANDIDATE_COUNT = 2048
MAX_CANDIDATE_COUNT = 8192
ACOUSTIC_AUGMENTATIONS_PER_PAIR = 8
FAST_SCREEN_SHORTLIST = 32
MEDIUM_SCREEN_SHORTLIST = 64
HIGH_SCREEN_SHORTLIST = 96

RAW_NCC_THRESHOLD = 0.075
BANDPASSED_NCC_THRESHOLD = 0.085
SPECTRAL_NCC_THRESHOLD = 0.120
MP3_NCC_THRESHOLD = 0.110
AUGMENTED_NCC_THRESHOLD = 0.160

SPECTRAL_BANDS = 20
SPECTRAL_WINDOW_SAMPLES = 1024
SPECTRAL_HOP_SAMPLES = 256
EPSILON = 1e-12


@dataclass(frozen=True)
class Candidate:
    seed: int
    signature: np.ndarray
    bandpassed: np.ndarray
    spectral: np.ndarray
    raw_fingerprint: np.ndarray
    band_fingerprint: np.ndarray
    spectral_fingerprint: np.ndarray
    auto_sidelobe: float
    band_energy_ratio: float
    high_energy_ratio: float
    rms: float


@dataclass(frozen=True)
class PairMetrics:
    rawWaveformNccPeak: float
    bandpassedNccPeak: float
    spectralFeatureNccPeak: float
    mp3RoundtripNccPeak: float = 0.0
    augmentedWorstNccPeak: float = 0.0

    def worst_basic(self) -> float:
        return max(
            self.rawWaveformNccPeak / RAW_NCC_THRESHOLD,
            self.bandpassedNccPeak / BANDPASSED_NCC_THRESHOLD,
            self.spectralFeatureNccPeak / SPECTRAL_NCC_THRESHOLD,
        )

    def worst_all(self) -> float:
        return max(
            self.worst_basic(),
            self.mp3RoundtripNccPeak / MP3_NCC_THRESHOLD if self.mp3RoundtripNccPeak else 0.0,
            self.augmentedWorstNccPeak / AUGMENTED_NCC_THRESHOLD if self.augmentedWorstNccPeak else 0.0,
        )

    def to_json(self) -> dict[str, float]:
        return {
            "rawWaveformNccPeak": float(self.rawWaveformNccPeak),
            "bandpassedNccPeak": float(self.bandpassedNccPeak),
            "spectralFeatureNccPeak": float(self.spectralFeatureNccPeak),
            "mp3RoundtripNccPeak": float(self.mp3RoundtripNccPeak),
            "augmentedWorstNccPeak": float(self.augmentedWorstNccPeak),
        }


def parse_args() -> argparse.Namespace:
    repo_root = Path(__file__).resolve().parents[1]
    parser = argparse.ArgumentParser(description="Generate collector-specific calibration backsounds.")
    parser.add_argument("--mode", choices=("optimize",), default="optimize")
    parser.add_argument("--quality", choices=("fast", "medium", "high"), default="medium")
    parser.add_argument("--count", type=int, default=DEFAULT_COLLECTOR_COUNT)
    parser.add_argument("--duration", type=float, default=DEFAULT_DURATION_S)
    parser.add_argument("--sample-rate", type=int, default=DEFAULT_SAMPLE_RATE)
    parser.add_argument("--candidate-seed-base", type=int, default=CANDIDATE_SEED_BASE)
    parser.add_argument("--initial-candidate-count", type=int, default=INITIAL_CANDIDATE_COUNT)
    parser.add_argument("--max-candidate-count", type=int, default=MAX_CANDIDATE_COUNT)
    parser.add_argument("--augmentations-per-pair", type=int, default=ACOUSTIC_AUGMENTATIONS_PER_PAIR)
    parser.add_argument("--profiles-output", default=str(repo_root / "sources" / "backsound_profiles.json"))
    parser.add_argument("--backsound-dir", default=str(repo_root / "sources" / "backsound"))
    parser.add_argument("--keep-wav", action="store_true")
    return parser.parse_args()


def time_to_index(time_s: float, sample_rate: int) -> int:
    return max(0, int(round(time_s * sample_rate)))


def normalize_peak(audio: np.ndarray, peak: float = 1.0) -> np.ndarray:
    max_abs = float(np.max(np.abs(audio))) if audio.size else 0.0
    if max_abs <= EPSILON:
        return audio.astype(np.float32, copy=False)
    return (audio * (peak / max_abs)).astype(np.float32)


def raised_cosine_envelope(length: int, sample_rate: int, attack_s: float, release_s: float) -> np.ndarray:
    envelope = np.ones(max(0, length), dtype=np.float32)
    if envelope.size == 0:
        return envelope
    attack = min(envelope.size, max(1, time_to_index(attack_s, sample_rate)))
    release = min(envelope.size, max(1, time_to_index(release_s, sample_rate)))
    if attack > 1:
        envelope[:attack] *= np.sin(np.linspace(0.0, math.pi / 2.0, attack, dtype=np.float32)) ** 2
    if release > 1:
        envelope[-release:] *= np.cos(np.linspace(0.0, math.pi / 2.0, release, dtype=np.float32)) ** 2
    return envelope


def add_signal(track: np.ndarray, sample_rate: int, start_s: float, audio: np.ndarray) -> None:
    start = time_to_index(start_s, sample_rate)
    if start >= track.size:
        return
    end = min(track.size, start + audio.size)
    if end > start:
        track[start:end] += audio[: end - start]


def _profile_value(profile: dict[str, Any] | None, key: str, default: Any) -> Any:
    if isinstance(profile, dict) and key in profile:
        return profile[key]
    return default


def _resolve_carrier_band(sample_rate: int, profile: dict[str, Any] | None = None) -> tuple[float, float]:
    raw = _profile_value(profile, "carrierBandHz", CARRIER_BAND_HZ)
    low_hz, high_hz = float(raw[0]), float(raw[1])
    high_hz = min(high_hz, sample_rate * 0.46)
    low_hz = max(200.0, min(low_hz, high_hz - 500.0))
    return low_hz, high_hz


def _bandpass(audio: np.ndarray, sample_rate: int, band_hz: tuple[float, float], order: int = 6) -> np.ndarray:
    low_hz, high_hz = band_hz
    high_hz = min(high_hz, sample_rate * 0.46)
    low_hz = max(20.0, min(low_hz, high_hz * 0.8))
    sos = signal.butter(order, [low_hz, high_hz], btype="bandpass", fs=sample_rate, output="sos")
    return signal.sosfiltfilt(sos, audio).astype(np.float32)


def _lowpass(audio: np.ndarray, sample_rate: int, cutoff_hz: float) -> np.ndarray:
    sos = signal.butter(4, min(cutoff_hz, sample_rate * 0.45), btype="lowpass", fs=sample_rate, output="sos")
    return signal.sosfiltfilt(sos, audio).astype(np.float32)


def synth_sync_head(sample_rate: int, rng: np.random.Generator, profile: dict[str, Any] | None = None) -> np.ndarray:
    low_hz, high_hz = _resolve_carrier_band(sample_rate, profile)
    length = time_to_index(SYNC_HEAD_DURATION_S, sample_rate)
    time_axis = np.arange(length, dtype=np.float32) / float(sample_rate)
    head = np.zeros(length, dtype=np.float32)

    click_len = time_to_index(float(rng.uniform(0.010, 0.018)), sample_rate)
    click_freq = float(rng.uniform(low_hz + 900.0, high_hz - 900.0))
    click_sweep = signal.chirp(
        np.arange(click_len, dtype=np.float32) / float(sample_rate),
        f0=click_freq,
        f1=float(np.clip(click_freq + rng.uniform(-1800.0, 1800.0), low_hz, high_hz)),
        t1=max(click_len / sample_rate, 1e-4),
        method="linear",
    ).astype(np.float32)
    click_sweep *= np.exp(-np.arange(click_len, dtype=np.float32) / max(1.0, rng.uniform(0.003, 0.008) * sample_rate))
    click_sweep *= raised_cosine_envelope(click_len, sample_rate, 0.0008, 0.004)
    head[:click_len] += 0.86 * click_sweep

    chirp_count = 4
    for index in range(chirp_count):
        start_s = float(rng.uniform(0.012, 0.135))
        dur_s = float(rng.uniform(0.035, 0.082))
        chirp_len = min(length - time_to_index(start_s, sample_rate), time_to_index(dur_s, sample_rate))
        if chirp_len <= 8:
            continue
        t = np.arange(chirp_len, dtype=np.float32) / float(sample_rate)
        f0 = float(rng.uniform(low_hz, high_hz - 600.0))
        f1 = float(rng.uniform(low_hz + 600.0, high_hz))
        if index % 2:
            f0, f1 = f1, f0
        phase_gate = rng.choice(np.asarray([-1.0, 1.0], dtype=np.float32), size=max(2, int(math.ceil(chirp_len / (0.006 * sample_rate)))))
        phase_gate = np.repeat(phase_gate, max(1, time_to_index(0.006, sample_rate)))[:chirp_len]
        tone = signal.chirp(t, f0=f0, f1=f1, t1=max(dur_s, 1e-4), method="quadratic").astype(np.float32)
        tone *= phase_gate
        tone *= raised_cosine_envelope(chirp_len, sample_rate, 0.0015, 0.010)
        start = time_to_index(start_s, sample_rate)
        head[start:start + chirp_len] += float(rng.uniform(0.12, 0.26)) * tone

    return normalize_peak(_bandpass(head, sample_rate, (low_hz, high_hz), order=4), 0.92)


def synth_spread_chip_bed(duration_s: float, sample_rate: int, rng: np.random.Generator, profile: dict[str, Any] | None = None) -> np.ndarray:
    low_hz, high_hz = _resolve_carrier_band(sample_rate, profile)
    length = time_to_index(duration_s, sample_rate)
    bed = np.zeros(length, dtype=np.float32)
    chip_samples = max(1, time_to_index(CHIP_DURATION_S, sample_rate))
    chip_count = int(math.ceil(length / chip_samples))

    for chip_index in range(chip_count):
        start = chip_index * chip_samples
        stop = min(length, start + chip_samples)
        chip_len = stop - start
        if chip_len <= 0:
            continue
        t = np.arange(chip_len, dtype=np.float32) / float(sample_rate)
        envelope = raised_cosine_envelope(chip_len, sample_rate, 0.0018, 0.0028)
        layer_count = int(rng.integers(1, 4))
        chip = np.zeros(chip_len, dtype=np.float32)
        for _layer in range(layer_count):
            f0 = float(rng.uniform(low_hz, high_hz))
            span = float(rng.uniform(300.0, 2800.0)) * float(rng.choice([-1.0, 1.0]))
            f1 = float(np.clip(f0 + span, low_hz, high_hz))
            phase = float(rng.uniform(0.0, 2.0 * math.pi))
            method = "linear" if bool(rng.integers(0, 2)) else "quadratic"
            tone = signal.chirp(t, f0=f0, f1=f1, t1=max(chip_len / sample_rate, 1e-4), method=method, phi=phase / math.pi * 180.0)
            tone = tone.astype(np.float32)
            polarity = float(rng.choice([-1.0, 1.0]))
            chip += polarity * float(rng.uniform(0.18, 0.42)) * tone
        if rng.random() < 0.55:
            tick_len = min(chip_len, time_to_index(float(rng.uniform(0.0025, 0.0065)), sample_rate))
            tick_start = int(rng.integers(0, max(1, chip_len - tick_len + 1)))
            tick_t = np.arange(tick_len, dtype=np.float32) / float(sample_rate)
            tick_freq = float(rng.uniform(low_hz, high_hz))
            tick = np.sin(2.0 * math.pi * tick_freq * tick_t + float(rng.uniform(0.0, 2.0 * math.pi))).astype(np.float32)
            tick *= raised_cosine_envelope(tick_len, sample_rate, 0.0004, 0.002)
            chip[tick_start:tick_start + tick_len] += float(rng.uniform(0.28, 0.60)) * tick
        bed[start:stop] += chip * envelope

    macro_count = 9
    macro_duration_s = duration_s / macro_count
    for macro_index in range(macro_count):
        dur_s = macro_duration_s * float(rng.uniform(0.45, 0.82))
        macro_len = time_to_index(dur_s, sample_rate)
        start_s = macro_index * macro_duration_s + float(rng.uniform(0.006, 0.030))
        start = time_to_index(start_s, sample_rate)
        stop = min(length, start + macro_len)
        if stop <= start:
            continue
        t = np.arange(stop - start, dtype=np.float32) / float(sample_rate)
        f0 = float(rng.uniform(low_hz, high_hz - 1000.0))
        f1 = float(rng.uniform(low_hz + 1000.0, high_hz))
        if rng.random() < 0.5:
            f0, f1 = f1, f0
        macro = signal.chirp(t, f0=f0, f1=f1, t1=max(dur_s, 1e-4), method="quadratic").astype(np.float32)
        macro *= raised_cosine_envelope(stop - start, sample_rate, 0.004, 0.014)
        bed[start:stop] += float(rng.uniform(0.035, 0.080)) * macro

    bed = _bandpass(bed, sample_rate, (low_hz, high_hz), order=6)
    bed *= raised_cosine_envelope(length, sample_rate, 0.004, 0.025)
    return normalize_peak(bed, 0.62)


def build_signature(sample_rate: int, seed: int, profile: dict[str, Any] | None = None) -> np.ndarray:
    ensure_audio_dependencies()
    rng = np.random.default_rng(int(seed))
    length = time_to_index(SIGNATURE_DURATION_S, sample_rate)
    signature = np.zeros(length, dtype=np.float32)
    sync_head = synth_sync_head(sample_rate, rng, profile)
    chip_bed = synth_spread_chip_bed(SIGNATURE_DURATION_S, sample_rate, rng, profile)
    signature[: sync_head.size] += sync_head
    signature += chip_bed
    low_hz, high_hz = _resolve_carrier_band(sample_rate, profile)
    signature = _bandpass(np.tanh(signature * 1.18).astype(np.float32), sample_rate, (low_hz, high_hz), order=6)
    return normalize_peak(signature, 0.88)


def build_track(duration_s: float, sample_rate: int, seed: int, profile: dict[str, Any] | None = None) -> np.ndarray:
    ensure_audio_dependencies()
    if duration_s < SIGNATURE_START_S + SIGNATURE_DURATION_S - 1e-6:
        raise ValueError(f"duration must be at least {SIGNATURE_START_S + SIGNATURE_DURATION_S:.3f}s")
    track = np.zeros(time_to_index(duration_s, sample_rate), dtype=np.float32)
    add_signal(track, sample_rate, SIGNATURE_START_S, build_signature(sample_rate, seed, profile))
    return normalize_peak(track, 0.88)


def write_wav(path: Path, audio: np.ndarray, sample_rate: int) -> None:
    ensure_audio_dependencies()
    pcm = np.clip(audio, -1.0, 1.0)
    pcm_i16 = np.round(pcm * 32767.0).astype(np.int16)
    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as wav_file:
        wav_file.setnchannels(1)
        wav_file.setsampwidth(2)
        wav_file.setframerate(sample_rate)
        wav_file.writeframes(pcm_i16.tobytes())


def _run_command(args: list[str], description: str) -> subprocess.CompletedProcess[bytes]:
    try:
        return subprocess.run(args, check=True, capture_output=True)
    except FileNotFoundError as exc:
        raise RuntimeError(f"{description} failed, executable not found: {args[0]}") from exc
    except subprocess.CalledProcessError as exc:
        stderr = exc.stderr.decode("utf-8", errors="replace").strip()
        stdout = exc.stdout.decode("utf-8", errors="replace").strip()
        raise RuntimeError(f"{description} failed: {stderr or stdout or exc.returncode}") from exc


def encode_mp3(wav_path: Path, mp3_path: Path) -> None:
    mp3_path.parent.mkdir(parents=True, exist_ok=True)
    _run_command([
        "ffmpeg",
        "-y",
        "-hide_banner",
        "-loglevel",
        "error",
        "-i",
        str(wav_path),
        "-ac",
        "1",
        "-ar",
        str(DEFAULT_SAMPLE_RATE),
        "-codec:a",
        "libmp3lame",
        "-b:a",
        DEFAULT_MP3_BITRATE,
        "-metadata",
        "title=Collector Calibration Signature",
        "-metadata",
        f"comment={SIGNATURE_DESIGN_VERSION}; signature_start={SIGNATURE_START_S:.3f}s",
        str(mp3_path),
    ], f"ffmpeg encode {mp3_path}")


def decode_audio_to_float32(media_path: Path, sample_rate: int) -> np.ndarray:
    result = _run_command([
        "ffmpeg",
        "-v",
        "error",
        "-i",
        str(media_path),
        "-vn",
        "-ac",
        "1",
        "-ar",
        str(sample_rate),
        "-f",
        "f32le",
        "pipe:1",
    ], f"ffmpeg decode {media_path}")
    return np.frombuffer(result.stdout, dtype=np.float32).astype(np.float32, copy=False)


def _fft_band_energy_ratio(audio: np.ndarray, sample_rate: int, band_hz: tuple[float, float]) -> tuple[float, float]:
    window = np.hanning(audio.size).astype(np.float32)
    spectrum = np.fft.rfft(audio * window)
    power = np.abs(spectrum) ** 2
    frequencies = np.fft.rfftfreq(audio.size, d=1.0 / sample_rate)
    total = float(np.sum(power)) + EPSILON
    band_mask = (frequencies >= band_hz[0]) & (frequencies <= band_hz[1])
    high_mask = frequencies > 14500.0
    return float(np.sum(power[band_mask]) / total), float(np.sum(power[high_mask]) / total)


def _normalize_for_corr(audio: np.ndarray) -> np.ndarray:
    centered = audio.astype(np.float64, copy=False) - float(np.mean(audio))
    norm = float(np.linalg.norm(centered))
    if norm <= EPSILON:
        return centered
    return centered / norm


def shifted_ncc_peak(left: np.ndarray, right: np.ndarray, min_overlap_fraction: float = 0.30) -> float:
    a = left.astype(np.float64, copy=False) - float(np.mean(left))
    b = right.astype(np.float64, copy=False) - float(np.mean(right))
    if a.size == 0 or b.size == 0:
        return 0.0
    corr = signal.correlate(a, b, mode="full", method="fft")
    a_energy = signal.correlate(a * a, np.ones_like(b), mode="full", method="fft")
    b_energy = signal.correlate(np.ones_like(a), b * b, mode="full", method="fft")
    lags = np.arange(-(b.size - 1), a.size, dtype=np.int64)
    overlap_start = np.maximum(0, lags)
    overlap_end = np.minimum(a.size, lags + b.size)
    overlap = np.maximum(0, overlap_end - overlap_start)
    min_overlap = max(1, int(round(min(a.size, b.size) * min_overlap_fraction)))
    denom = np.sqrt(np.maximum(a_energy * b_energy, EPSILON))
    scores = np.abs(corr) / denom
    scores[overlap < min_overlap] = 0.0
    return float(np.max(scores)) if scores.size else 0.0


def _fingerprint(audio: np.ndarray, size: int, seed: int) -> np.ndarray:
    values = audio.astype(np.float32, copy=False)
    if values.size > size:
        rng = np.random.default_rng(seed)
        indices = np.sort(rng.choice(values.size, size=size, replace=False))
        values = values[indices]
    centered = values.astype(np.float64, copy=False) - float(np.mean(values))
    norm = float(np.linalg.norm(centered))
    if norm <= EPSILON:
        return np.zeros_like(centered, dtype=np.float32)
    return (centered / norm).astype(np.float32)


def _fingerprint_similarity(left: np.ndarray, right: np.ndarray) -> float:
    usable = min(left.size, right.size)
    if usable <= 0:
        return 0.0
    return float(abs(np.dot(left[:usable], right[:usable])))


def autocorr_sidelobe(audio: np.ndarray, sample_rate: int) -> float:
    normalized = _normalize_for_corr(audio)
    corr = signal.correlate(normalized, normalized, mode="full", method="fft")
    center = corr.size // 2
    exclusion = time_to_index(0.18, sample_rate)
    corr[max(0, center - exclusion):min(corr.size, center + exclusion + 1)] = 0.0
    return float(np.max(np.abs(corr)))


def spectral_features(audio: np.ndarray, sample_rate: int) -> np.ndarray:
    if audio.size < SPECTRAL_WINDOW_SAMPLES:
        return np.zeros(SPECTRAL_BANDS * 2, dtype=np.float32)
    frequencies, _times, spectrogram = signal.spectrogram(
        audio,
        fs=sample_rate,
        window="hann",
        nperseg=SPECTRAL_WINDOW_SAMPLES,
        noverlap=SPECTRAL_WINDOW_SAMPLES - SPECTRAL_HOP_SAMPLES,
        nfft=2048,
        detrend=False,
        scaling="spectrum",
        mode="magnitude",
    )
    edges = np.geomspace(MATCH_BAND_HZ[0], MATCH_BAND_HZ[1], SPECTRAL_BANDS + 1)
    rows: list[np.ndarray] = []
    for low_hz, high_hz in zip(edges[:-1], edges[1:], strict=True):
        mask = (frequencies >= low_hz) & (frequencies < high_hz)
        rows.append(np.mean(spectrogram[mask, :], axis=0) if np.any(mask) else np.zeros(spectrogram.shape[1]))
    band_matrix = np.log1p(np.vstack(rows) * 32.0)
    flux = np.maximum(np.diff(band_matrix, axis=1, prepend=band_matrix[:, :1]), 0.0)
    features = np.vstack((band_matrix, flux)).astype(np.float32)
    median = np.median(features, axis=1, keepdims=True)
    scale = np.std(features, axis=1, keepdims=True)
    normalized = (features - median) / np.maximum(scale, EPSILON)
    return normalized.reshape(-1).astype(np.float32)


def make_candidate(seed: int, sample_rate: int) -> Candidate | None:
    signature = build_signature(sample_rate, seed)
    rms = float(np.sqrt(np.mean(signature * signature)))
    if rms < 0.08 or rms > 0.55:
        return None
    band_ratio, high_ratio = _fft_band_energy_ratio(signature, sample_rate, CARRIER_BAND_HZ)
    if band_ratio < 0.85 or high_ratio > 0.10:
        return None
    bandpassed = _bandpass(signature, sample_rate, MATCH_BAND_HZ, order=6)
    spectral = spectral_features(bandpassed, sample_rate)
    return Candidate(
        seed=seed,
        signature=signature,
        bandpassed=bandpassed,
        spectral=spectral,
        raw_fingerprint=_fingerprint(signature, 1024, seed=104729),
        band_fingerprint=_fingerprint(bandpassed, 1024, seed=130363),
        spectral_fingerprint=_fingerprint(spectral, 2048, seed=155921),
        auto_sidelobe=autocorr_sidelobe(bandpassed, sample_rate),
        band_energy_ratio=band_ratio,
        high_energy_ratio=high_ratio,
        rms=rms,
    )


def basic_pair_metrics(left: Candidate, right: Candidate) -> PairMetrics:
    return PairMetrics(
        rawWaveformNccPeak=shifted_ncc_peak(left.signature, right.signature),
        bandpassedNccPeak=shifted_ncc_peak(left.bandpassed, right.bandpassed),
        spectralFeatureNccPeak=shifted_ncc_peak(left.spectral, right.spectral, min_overlap_fraction=0.55),
    )


def _pair_key(left: Candidate, right: Candidate) -> tuple[int, int]:
    if left.seed <= right.seed:
        return left.seed, right.seed
    return right.seed, left.seed


def cached_basic_pair_metrics(
    left: Candidate,
    right: Candidate,
    cache: dict[tuple[int, int], PairMetrics],
) -> PairMetrics:
    key = _pair_key(left, right)
    cached = cache.get(key)
    if cached is not None:
        return cached
    metrics = basic_pair_metrics(left, right)
    cache[key] = metrics
    return metrics


def screen_pair_score(left: Candidate, right: Candidate) -> float:
    raw_score = _fingerprint_similarity(left.raw_fingerprint, right.raw_fingerprint) / RAW_NCC_THRESHOLD
    band_score = _fingerprint_similarity(left.band_fingerprint, right.band_fingerprint) / BANDPASSED_NCC_THRESHOLD
    spectral_score = _fingerprint_similarity(left.spectral_fingerprint, right.spectral_fingerprint) / SPECTRAL_NCC_THRESHOLD
    return max(raw_score, band_score, spectral_score)


def build_candidate_pool(
    sample_rate: int,
    candidate_seed_base: int,
    candidate_count: int,
) -> tuple[list[Candidate], dict[str, Any]]:
    candidates: list[Candidate] = []
    skipped = 0
    seed_stop = candidate_seed_base + candidate_count
    for offset, seed in enumerate(range(candidate_seed_base, seed_stop), start=1):
        candidate = make_candidate(seed, sample_rate)
        if candidate is None:
            skipped += 1
        else:
            candidates.append(candidate)
        if offset % 512 == 0 or offset == candidate_count:
            print(
                f"[backsound] candidate pool progress {offset}/{candidate_count} "
                f"usable={len(candidates)} skipped={skipped}"
            )
    if not candidates:
        raise RuntimeError("candidate prefilter rejected every seed")
    return candidates, {
        "candidateSeedBase": candidate_seed_base,
        "candidateCount": candidate_count,
        "evaluated": candidate_count,
        "usable": len(candidates),
        "skippedByPrefilter": skipped,
    }


def candidate_screen_score(candidate: Candidate, selected: list[Candidate]) -> float:
    if not selected:
        return candidate.auto_sidelobe / 0.16
    pair_scores = [screen_pair_score(candidate, existing) for existing in selected]
    return max(pair_scores + [candidate.auto_sidelobe / 0.16])


def exact_candidate_score(
    candidate: Candidate,
    selected: list[Candidate],
    pair_cache: dict[tuple[int, int], PairMetrics],
) -> float:
    if not selected:
        return candidate.auto_sidelobe / 0.16
    pair_scores = [
        cached_basic_pair_metrics(candidate, existing, pair_cache).worst_basic()
        for existing in selected
    ]
    return max(pair_scores + [candidate.auto_sidelobe / 0.16])


def shortlist_candidates(
    candidates: list[Candidate],
    selected: list[Candidate],
    selected_seeds: set[int],
    shortlist_limit: int,
) -> list[tuple[float, Candidate]]:
    screened: list[tuple[float, Candidate]] = []
    for candidate in candidates:
        if candidate.seed in selected_seeds:
            continue
        screened.append((candidate_screen_score(candidate, selected), candidate))
    screened.sort(key=lambda item: item[0])
    return screened[:max(1, shortlist_limit)]


def _pinkish_noise(length: int, rng: np.random.Generator) -> np.ndarray:
    white = rng.normal(0.0, 1.0, length).astype(np.float32)
    low = _lowpass(white, DEFAULT_SAMPLE_RATE, float(rng.uniform(1800.0, 4200.0)))
    high = _bandpass(white, DEFAULT_SAMPLE_RATE, (5000.0, 13500.0), order=3)
    noise = 0.70 * low + 0.30 * high
    return normalize_peak(noise, 1.0)


def augment_audio(audio: np.ndarray, sample_rate: int, rng: np.random.Generator) -> np.ndarray:
    augmented = audio.astype(np.float32, copy=True)
    cutoff = float(rng.uniform(9500.0, 14500.0))
    if cutoff < sample_rate * 0.45:
        augmented = _lowpass(augmented, sample_rate, cutoff)
    if rng.random() < 0.60:
        low_leak = _lowpass(audio, sample_rate, float(rng.uniform(2200.0, 4200.0)))
        augmented = augmented + float(rng.uniform(0.01, 0.05)) * low_leak
    for _ in range(int(rng.integers(1, 4))):
        delay_s = float(rng.uniform(0.006, 0.080)) * float(rng.choice([-1.0, 1.0]))
        delay = abs(time_to_index(delay_s, sample_rate))
        gain = float(rng.uniform(0.05, 0.22))
        if delay > 0 and delay < augmented.size:
            echo = np.zeros_like(augmented)
            if delay_s >= 0:
                echo[delay:] = augmented[:-delay]
            else:
                echo[:-delay] = augmented[delay:]
            augmented = augmented + gain * echo
    gain = 10.0 ** (float(rng.uniform(-18.0, 6.0)) / 20.0)
    augmented *= gain
    noise = _pinkish_noise(augmented.size, rng)
    noise_gain = 10.0 ** (float(rng.uniform(-34.0, -20.0)) / 20.0)
    augmented += noise_gain * noise
    return normalize_peak(augmented, 0.88)


def select_candidates(
    sample_rate: int,
    count: int,
    candidate_seed_base: int,
    candidate_count: int,
    shortlist_limit: int,
) -> tuple[list[Candidate], dict[str, Any], dict[tuple[int, int], PairMetrics]]:
    candidates, pool_report = build_candidate_pool(sample_rate, candidate_seed_base, candidate_count)
    selected: list[Candidate] = []
    pair_cache: dict[tuple[int, int], PairMetrics] = {}
    exact_evaluations = 0
    for slot in range(count):
        best_candidate: Candidate | None = None
        best_score = float("inf")
        selected_seeds = {candidate.seed for candidate in selected}
        shortlist = shortlist_candidates(candidates, selected, selected_seeds, shortlist_limit)
        for _screen_score, candidate in shortlist:
            score = exact_candidate_score(candidate, selected, pair_cache)
            exact_evaluations += max(1, len(selected))
            if score < best_score:
                best_candidate = candidate
                best_score = score
        if best_candidate is None:
            raise RuntimeError(f"no usable candidate found for collector slot {slot + 1}")
        selected.append(best_candidate)
        print(f"[backsound] selected slot={slot + 1:02d} seed={best_candidate.seed} score={best_score:.4f}")
    selected, replacement_report = improve_selected_candidates(selected, candidates, pair_cache, shortlist_limit)
    return selected, {
        **pool_report,
        "shortlistLimit": shortlist_limit,
        "exactPairEvaluations": exact_evaluations,
        "exactPairCacheSize": len(pair_cache),
        "localReplacement": replacement_report,
    }, pair_cache


def selected_worst_basic_score(
    selected: list[Candidate],
    pair_cache: dict[tuple[int, int], PairMetrics],
) -> float:
    if len(selected) <= 1:
        return max((candidate.auto_sidelobe / 0.16 for candidate in selected), default=0.0)
    worst = max(candidate.auto_sidelobe / 0.16 for candidate in selected)
    for left_index in range(len(selected)):
        for right_index in range(left_index + 1, len(selected)):
            worst = max(
                worst,
                cached_basic_pair_metrics(selected[left_index], selected[right_index], pair_cache).worst_basic(),
            )
    return worst


def improve_selected_candidates(
    selected: list[Candidate],
    candidates: list[Candidate],
    pair_cache: dict[tuple[int, int], PairMetrics],
    shortlist_limit: int,
) -> tuple[list[Candidate], dict[str, Any]]:
    improved = list(selected)
    replacements: list[dict[str, Any]] = []
    exact_evaluations = 0
    for slot_index in range(len(improved)):
        baseline_score = selected_worst_basic_score(improved, pair_cache)
        best_candidate = improved[slot_index]
        best_score = baseline_score
        fixed_candidates = [candidate for index, candidate in enumerate(improved) if index != slot_index]
        fixed_seeds = {candidate.seed for candidate in fixed_candidates}
        shortlist = shortlist_candidates(
            candidates,
            fixed_candidates,
            fixed_seeds,
            max(shortlist_limit, shortlist_limit // 2),
        )
        for _screen_score, candidate in shortlist:
            trial = fixed_candidates[:slot_index] + [candidate] + fixed_candidates[slot_index:]
            score = selected_worst_basic_score(trial, pair_cache)
            exact_evaluations += max(1, len(trial))
            if score + 1e-6 < best_score:
                best_candidate = candidate
                best_score = score
        if best_candidate.seed != improved[slot_index].seed:
            replacements.append({
                "slot": slot_index + 1,
                "oldSeed": int(improved[slot_index].seed),
                "newSeed": int(best_candidate.seed),
                "oldScore": float(baseline_score),
                "newScore": float(best_score),
            })
            improved[slot_index] = best_candidate
            print(
                f"[backsound] replaced slot={slot_index + 1:02d} "
                f"old_seed={replacements[-1]['oldSeed']} new_seed={best_candidate.seed} "
                f"score={best_score:.4f}"
            )
    return improved, {
        "replacementCount": len(replacements),
        "replacements": replacements,
        "exactPairEvaluations": exact_evaluations,
        "finalWorstBasicScore": float(selected_worst_basic_score(improved, pair_cache)),
    }


def pairwise_basic_report(
    selected: list[Candidate],
    pair_cache: dict[tuple[int, int], PairMetrics] | None = None,
) -> tuple[dict[str, Any], dict[tuple[int, int], PairMetrics]]:
    pair_cache = pair_cache if pair_cache is not None else {}
    pair_metrics: dict[tuple[int, int], PairMetrics] = {}
    worst_pair: tuple[int, int] | None = None
    worst_metrics: PairMetrics | None = None
    worst_score = -1.0
    for left_index in range(len(selected)):
        for right_index in range(left_index + 1, len(selected)):
            metrics = cached_basic_pair_metrics(selected[left_index], selected[right_index], pair_cache)
            pair_metrics[(left_index, right_index)] = metrics
            score = metrics.worst_basic()
            if score > worst_score:
                worst_score = score
                worst_pair = (left_index, right_index)
                worst_metrics = metrics
    if worst_pair is None or worst_metrics is None:
        return {"worstPair": [], "metrics": PairMetrics(0.0, 0.0, 0.0).to_json()}, pair_metrics
    return {
        "worstPair": [f"collector_{worst_pair[0] + 1:02d}", f"collector_{worst_pair[1] + 1:02d}"],
        "metrics": worst_metrics.to_json(),
    }, pair_metrics


def write_collector_manifest(path: Path, seed: int, duration_s: float, sample_rate: int, collector_id: str = "collector_01") -> None:
    manifest = {
        "generator": "scripts/generate_backsound.py",
        "designVersion": SIGNATURE_DESIGN_VERSION,
        "collectorId": collector_id,
        "seed": int(seed),
        "signatureSeed": int(seed),
        "durationSeconds": float(duration_s),
        "sampleRateHz": int(sample_rate),
        "channelCount": 1,
        "signatureStartS": SIGNATURE_START_S,
        "signatureDurationS": SIGNATURE_DURATION_S,
        "syncHeadDurationS": SYNC_HEAD_DURATION_S,
        "carrierBandHz": list(CARRIER_BAND_HZ),
        "matchBandHz": list(MATCH_BAND_HZ),
        "designSummary": {
            "silence": "0.5s leading silence",
            "syncHead": "seed-specific high-frequency sync head",
            "body": "seed-specific high-frequency spread-spectrum hop/chip signature",
            "matching": "designed for collector identity rejection with short-window NCC matching",
        },
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as file:
        json.dump(manifest, file, ensure_ascii=False, indent=2)
        file.write("\n")


def _mp3_roundtrip_pair_metrics(left: Candidate, right: Candidate, sample_rate: int) -> float:
    with tempfile.TemporaryDirectory(prefix="backsound_mp3_") as temp_dir:
        temp_path = Path(temp_dir)
        peaks: list[np.ndarray] = []
        for index, candidate in enumerate((left, right)):
            wav_path = temp_path / f"{index}.wav"
            mp3_path = temp_path / f"{index}.mp3"
            write_wav(wav_path, candidate.signature, sample_rate)
            encode_mp3(wav_path, mp3_path)
            decoded = decode_audio_to_float32(mp3_path, sample_rate)
            if decoded.size > candidate.signature.size:
                decoded = decoded[: candidate.signature.size]
            elif decoded.size < candidate.signature.size:
                decoded = np.pad(decoded, (0, candidate.signature.size - decoded.size))
            peaks.append(_bandpass(decoded, sample_rate, MATCH_BAND_HZ, order=6))
        return shifted_ncc_peak(peaks[0], peaks[1])


def _augmented_pair_peak(left: Candidate, right: Candidate, sample_rate: int, augmentations: int, seed: int) -> float:
    rng = np.random.default_rng(seed)
    worst = 0.0
    for _ in range(max(0, augmentations)):
        left_augmented = _bandpass(augment_audio(left.signature, sample_rate, rng), sample_rate, MATCH_BAND_HZ, order=6)
        right_augmented = _bandpass(augment_audio(right.signature, sample_rate, rng), sample_rate, MATCH_BAND_HZ, order=6)
        worst = max(worst, shifted_ncc_peak(left_augmented, right_augmented))
    return worst


def finalize_report(
    selected: list[Candidate],
    pair_metrics: dict[tuple[int, int], PairMetrics],
    sample_rate: int,
    augmentations: int,
) -> dict[str, Any]:
    final_pairs: dict[tuple[int, int], PairMetrics] = {}
    worst_pair: tuple[int, int] | None = None
    worst_metrics: PairMetrics | None = None
    worst_score = -1.0
    for pair, basic_metrics in pair_metrics.items():
        left, right = selected[pair[0]], selected[pair[1]]
        mp3_peak = _mp3_roundtrip_pair_metrics(left, right, sample_rate)
        augmented_peak = _augmented_pair_peak(left, right, sample_rate, augmentations, seed=left.seed ^ right.seed)
        metrics = PairMetrics(
            rawWaveformNccPeak=basic_metrics.rawWaveformNccPeak,
            bandpassedNccPeak=basic_metrics.bandpassedNccPeak,
            spectralFeatureNccPeak=basic_metrics.spectralFeatureNccPeak,
            mp3RoundtripNccPeak=mp3_peak,
            augmentedWorstNccPeak=augmented_peak,
        )
        final_pairs[pair] = metrics
        score = metrics.worst_all()
        if score > worst_score:
            worst_score = score
            worst_pair = pair
            worst_metrics = metrics
    if worst_pair is None or worst_metrics is None:
        return {"worstPair": [], "metrics": PairMetrics(0.0, 0.0, 0.0).to_json(), "pairCount": 0}
    return {
        "worstPair": [f"collector_{worst_pair[0] + 1:02d}", f"collector_{worst_pair[1] + 1:02d}"],
        "metrics": worst_metrics.to_json(),
        "pairCount": len(final_pairs),
        "thresholds": {
            "rawWaveformNccPeak": RAW_NCC_THRESHOLD,
            "bandpassedNccPeak": BANDPASSED_NCC_THRESHOLD,
            "spectralFeatureNccPeak": SPECTRAL_NCC_THRESHOLD,
            "mp3RoundtripNccPeak": MP3_NCC_THRESHOLD,
            "augmentedWorstNccPeak": AUGMENTED_NCC_THRESHOLD,
        },
    }


def report_passes(report: dict[str, Any]) -> bool:
    metrics = report.get("metrics") or {}
    return (
        float(metrics.get("rawWaveformNccPeak", 1.0)) <= RAW_NCC_THRESHOLD
        and float(metrics.get("bandpassedNccPeak", 1.0)) <= BANDPASSED_NCC_THRESHOLD
        and float(metrics.get("spectralFeatureNccPeak", 1.0)) <= SPECTRAL_NCC_THRESHOLD
        and float(metrics.get("mp3RoundtripNccPeak", 1.0)) <= MP3_NCC_THRESHOLD
        and float(metrics.get("augmentedWorstNccPeak", 1.0)) <= AUGMENTED_NCC_THRESHOLD
    )


def write_profile_outputs(
    selected: list[Candidate],
    report: dict[str, Any],
    selection_report: dict[str, Any],
    args: argparse.Namespace,
) -> None:
    backsound_dir = Path(args.backsound_dir).resolve()
    profiles_output = Path(args.profiles_output).resolve()
    repo_root = Path(__file__).resolve().parents[1]
    backsound_dir.mkdir(parents=True, exist_ok=True)

    profiles: list[dict[str, Any]] = []
    for index, candidate in enumerate(selected, start=1):
        collector_id = f"collector_{index:02d}"
        mp3_path = backsound_dir / f"{collector_id}.mp3"
        wav_path = backsound_dir / f"{collector_id}.wav"
        write_wav(wav_path, build_track(args.duration, args.sample_rate, candidate.seed), args.sample_rate)
        encode_mp3(wav_path, mp3_path)
        if not args.keep_wav:
            wav_path.unlink(missing_ok=True)
        json_path = mp3_path.with_suffix(".json")
        write_collector_manifest(json_path, candidate.seed, args.duration, args.sample_rate, collector_id=collector_id)
        profiles.append({
            "collectorId": collector_id,
            "signatureSeed": int(candidate.seed),
            "backsoundUrl": f"/sources/backsound/{collector_id}.mp3",
            "mp3Path": str(mp3_path.relative_to(repo_root)).replace("\\", "/"),
            "jsonPath": str(json_path.relative_to(repo_root)).replace("\\", "/"),
            "rms": float(candidate.rms),
            "bandEnergyRatio": float(candidate.band_energy_ratio),
            "highEnergyRatio": float(candidate.high_energy_ratio),
            "autoSidelobe": float(candidate.auto_sidelobe),
        })

    manifest = {
        "designVersion": SIGNATURE_DESIGN_VERSION,
        "generatedAtIso": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        "sampleRateHz": int(args.sample_rate),
        "durationS": float(args.duration),
        "signatureStartS": SIGNATURE_START_S,
        "signatureDurationS": SIGNATURE_DURATION_S,
        "carrierBandHz": list(CARRIER_BAND_HZ),
        "matchBandHz": list(MATCH_BAND_HZ),
        "chipDurationS": CHIP_DURATION_S,
        "syncHeadDurationS": SYNC_HEAD_DURATION_S,
        "profiles": profiles,
        "orthogonalityReport": report,
        "selectionReport": selection_report,
    }
    profiles_output.parent.mkdir(parents=True, exist_ok=True)
    with profiles_output.open("w", encoding="utf-8") as file:
        json.dump(manifest, file, ensure_ascii=False, indent=2)
        file.write("\n")


def quality_candidate_counts(args: argparse.Namespace) -> tuple[int, int, int, int]:
    if args.quality == "fast":
        return (
            min(args.initial_candidate_count, 512),
            min(args.max_candidate_count, 1024),
            min(args.augmentations_per_pair, 2),
            FAST_SCREEN_SHORTLIST,
        )
    if args.quality == "medium":
        return (
            min(args.initial_candidate_count, 1536),
            min(args.max_candidate_count, 4096),
            min(args.augmentations_per_pair, 4),
            MEDIUM_SCREEN_SHORTLIST,
        )
    return (
        min(args.initial_candidate_count, 4096),
        min(args.max_candidate_count, 8192),
        min(args.augmentations_per_pair, 8),
        HIGH_SCREEN_SHORTLIST,
    )


def run_optimize(args: argparse.Namespace) -> int:
    if int(args.count) > MAX_COLLECTOR_COUNT:
        raise RuntimeError(f"count must be <= {MAX_COLLECTOR_COUNT}, actual={args.count}")
    if int(args.count) <= 0:
        raise RuntimeError("count must be positive")
    ensure_audio_dependencies()

    initial_count, max_count, augmentations, shortlist_limit = quality_candidate_counts(args)
    candidate_count = initial_count
    last_selected: list[Candidate] | None = None
    last_basic_report: dict[str, Any] | None = None
    last_pair_metrics: dict[tuple[int, int], PairMetrics] | None = None
    last_selection_report: dict[str, Any] | None = None

    while candidate_count <= max_count:
        print(
            f"[backsound] optimizing count={args.count} candidates={candidate_count} "
            f"quality={args.quality} shortlist={shortlist_limit}"
        )
        selected, selection_report, pair_cache = select_candidates(
            args.sample_rate,
            args.count,
            args.candidate_seed_base,
            candidate_count,
            shortlist_limit,
        )
        basic_report, pair_metrics = pairwise_basic_report(selected, pair_cache)
        print(f"[backsound] basic worst: {json.dumps(basic_report, ensure_ascii=False)}")
        final_report = finalize_report(selected, pair_metrics, args.sample_rate, augmentations)
        print(f"[backsound] final worst: {json.dumps(final_report, ensure_ascii=False)}")
        if report_passes(final_report):
            write_profile_outputs(selected, final_report, selection_report, args)
            print(f"[backsound] wrote profiles: {Path(args.profiles_output).resolve()}")
            return 0
        last_selected = selected
        last_basic_report = final_report
        last_pair_metrics = pair_metrics
        last_selection_report = selection_report
        candidate_count *= 2

    print("[backsound] failed to satisfy orthogonality thresholds; formal outputs were not written")
    if last_basic_report is not None:
        print(json.dumps(last_basic_report, ensure_ascii=False, indent=2))
    if last_selected is not None and last_pair_metrics is not None and last_selection_report is not None:
        preview_path = Path(args.profiles_output).resolve().with_suffix(".preview_failed.json")
        preview = {
            "designVersion": SIGNATURE_DESIGN_VERSION,
            "status": "failed_thresholds",
            "selectedSeeds": [candidate.seed for candidate in last_selected],
            "orthogonalityReport": last_basic_report,
            "selectionReport": last_selection_report,
        }
        with preview_path.open("w", encoding="utf-8") as file:
            json.dump(preview, file, ensure_ascii=False, indent=2)
            file.write("\n")
        print(f"[backsound] wrote failed preview: {preview_path}")
    return 2


def main() -> int:
    args = parse_args()
    return run_optimize(args)


if __name__ == "__main__":
    raise SystemExit(main())
