"""离线对齐 step05（可选）：把 DJI MCAP 导出成 MP4。

遍历 data/data_XXX/raw/ego_dji/ego_camera_*/ 下的 *.mcap，
按目标分辨率 / 帧率重新编码成同目录的 MP4，便于人工快速预览
对齐后的视频。不改动原 MCAP。
"""
from __future__ import annotations

import base64
from concurrent.futures import ThreadPoolExecutor, as_completed
import json
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable

from mcap.reader import make_reader

from offline_config import require_config_value
from offline_common import path_to_text, run_command as _run_command

OFFLINE_ALIGN_ROOT = Path(__file__).resolve().parent.parent
REPO_ROOT = OFFLINE_ALIGN_ROOT.parent

FFMPEG_PATH = "ffmpeg"
OVERWRITE_OUTPUT = True
VIDEO_CODEC = "libx264"
VIDEO_CRF = 30
VIDEO_PRESET = "veryfast"
MAX_EXPORT_WORKERS = 3
JPEG_SOF_MARKERS = {
    0xC0,
    0xC1,
    0xC2,
    0xC3,
    0xC5,
    0xC6,
    0xC7,
    0xC9,
    0xCA,
    0xCB,
    0xCD,
    0xCE,
    0xCF,
}


@dataclass(frozen=True)
class McapToMp4Config:
    repo_root: Path
    target_width: int
    target_height: int
    target_fps: int
    master_timeline_fps: float
    ffmpeg_path: str
    overwrite_output: bool
    video_codec: str
    video_crf: int
    video_preset: str
    max_export_workers: int


@dataclass(frozen=True)
class StreamExportTask:
    session_name: str
    source_session_id: str
    stream_name: str
    source_path: Path
    output_path: Path
    topic: str
    source_fps: int
    source_frame_count: int


@dataclass(frozen=True)
class StreamProperties:
    width: int
    height: int
    frame_count: int


@dataclass(frozen=True)
class McapToMp4ExportSummary:
    session_name: str
    stream_name: str
    source_path: str
    output_path: str | None
    status: str
    message: str
    source_width: int | None = None
    source_height: int | None = None
    target_width: int | None = None
    target_height: int | None = None
    source_fps: int | None = None
    output_fps: int | None = None
    exported_frame_count: int = 0


@dataclass(frozen=True)
class McapToMp4BatchSummary:
    session_count: int
    task_count: int
    succeeded_task_count: int
    failed_task_count: int
    exports: tuple[McapToMp4ExportSummary, ...]


def _normalize_supported_fps(value: float | int, field_name: str) -> int:
    numeric_value = float(value)
    if abs(numeric_value - 30.0) <= 0.5:
        return 30
    if abs(numeric_value - 60.0) <= 0.5:
        return 60
    raise RuntimeError(f"{field_name} only supports 30 or 60 FPS, actual={numeric_value}")


def _build_config(
    repo_root: Path | None = None,
    ffmpeg_path: str | None = None,
) -> McapToMp4Config:
    resolved_repo_root = (repo_root or REPO_ROOT).resolve()
    if not resolved_repo_root.is_dir():
        raise RuntimeError(f"repo root does not exist: {path_to_text(resolved_repo_root)}")
    target_width = int(require_config_value("offline.raw.target_width"))
    target_height = int(require_config_value("offline.raw.target_height"))
    if target_width <= 0 or target_height <= 0:
        raise RuntimeError("offline.raw.target_width and target_height must be positive")

    return McapToMp4Config(
        repo_root=resolved_repo_root,
        target_width=target_width,
        target_height=target_height,
        target_fps=_normalize_supported_fps(
            require_config_value("offline.raw.target_fps"),
            "offline.raw.target_fps",
        ),
        master_timeline_fps=float(require_config_value("offline.master_timeline_fps")),
        ffmpeg_path=(ffmpeg_path or FFMPEG_PATH).strip() or "ffmpeg",
        overwrite_output=bool(OVERWRITE_OUTPUT),
        video_codec=VIDEO_CODEC,
        video_crf=int(VIDEO_CRF),
        video_preset=VIDEO_PRESET,
        max_export_workers=max(1, int(MAX_EXPORT_WORKERS)),
    )


def _load_jsonl_records(file_path: Path) -> list[dict[str, Any]]:
    if not file_path.is_file():
        raise FileNotFoundError(f"JSONL file does not exist: {path_to_text(file_path)}")

    records: list[dict[str, Any]] = []
    with file_path.open("r", encoding="utf-8") as file:
        for line in file:
            line = line.strip()
            if line:
                records.append(json.loads(line))
    return records


def _probe_jpeg_size(data: bytes) -> tuple[int, int]:
    if not data.startswith(b"\xff\xd8"):
        raise RuntimeError("JPEG payload is missing SOI marker")

    index = 2
    data_length = len(data)
    while index < data_length - 1:
        while index < data_length and data[index] != 0xFF:
            index += 1
        while index < data_length and data[index] == 0xFF:
            index += 1
        if index >= data_length:
            break

        marker = data[index]
        index += 1
        if marker in {0x01, 0xD8, 0xD9} or 0xD0 <= marker <= 0xD7:
            continue
        if index + 2 > data_length:
            break

        segment_length = int.from_bytes(data[index:index + 2], "big")
        if segment_length < 2 or index + segment_length > data_length:
            break
        if marker in JPEG_SOF_MARKERS:
            if segment_length < 7:
                break
            height = int.from_bytes(data[index + 3:index + 5], "big")
            width = int.from_bytes(data[index + 5:index + 7], "big")
            if width <= 0 or height <= 0:
                break
            return width, height
        index += segment_length

    raise RuntimeError("JPEG size probe failed")


def _extract_jpeg_payload(data: bytes) -> bytes:
    stripped = data.lstrip()
    if not stripped.startswith(b"{"):
        return data

    payload = json.loads(stripped.decode("utf-8"))
    encoded_data = payload.get("data")
    image_format = payload.get("format")
    if not isinstance(encoded_data, str) or not isinstance(image_format, str):
        raise RuntimeError("Foxglove CompressedImage message missing data/format")
    if image_format.lower() not in {"jpeg", "jpg"}:
        raise RuntimeError(f"only JPEG compressed images are supported, actual={image_format}")
    return base64.b64decode(encoded_data)


def _iter_mcap_messages(mcap_path: Path, topic: str):
    with mcap_path.open("rb") as file:
        reader = make_reader(file)
        for _schema, _channel, message in reader.iter_messages(topics=[topic]):
            yield _extract_jpeg_payload(message.data)


def _discover_chained_session_dirs(context: Any) -> tuple[Path, ...]:
    resample_summary = (getattr(context, "step_summaries", {}) or {}).get("resample_and_store")
    if resample_summary is None:
        raise RuntimeError("missing resample_and_store summary; cannot run step05")

    session_dirs: list[Path] = []
    for session_result in getattr(resample_summary, "session_results", ()):
        if getattr(session_result, "status", None) != "success":
            continue
        output_dir_path = getattr(session_result, "output_dir_path", None)
        if not output_dir_path:
            continue
        session_dir = Path(output_dir_path)
        if not session_dir.is_absolute():
            session_dir = Path(context.repo_root) / session_dir
        if session_dir.is_dir():
            session_dirs.append(session_dir.resolve())
    return tuple(session_dirs)


def _discover_dji_tasks(session_dir: Path, config: McapToMp4Config) -> tuple[StreamExportTask, ...]:
    info_path = session_dir / "raw" / "time_sync" / "info.jsonl"
    records = _load_jsonl_records(info_path)

    timeline_record = next((record for record in records if record.get("type") == "master_timeline"), None)
    if timeline_record is None:
        raise RuntimeError(f"{session_dir.name} missing master_timeline record")
    source_fps = _normalize_supported_fps(
        timeline_record.get("sampleRateHz") or config.master_timeline_fps,
        "master_timeline.sampleRateHz",
    )

    source_session_record = next((record for record in records if record.get("type") == "source_session"), None)
    source_session_id = str(source_session_record.get("sourceSessionId") or session_dir.name) if source_session_record else session_dir.name

    tasks: list[StreamExportTask] = []
    for record in records:
        if record.get("type") != "dji_export" or record.get("status") != "success":
            continue

        camera_role = record.get("cameraRole")
        mcap_path_text = record.get("outputMcapPath")
        frame_count = int(record.get("frameCount") or 0)
        if not isinstance(camera_role, str) or not isinstance(mcap_path_text, str):
            continue

        mcap_path = Path(mcap_path_text)
        if not mcap_path.is_absolute():
            mcap_path = (config.repo_root / mcap_path).resolve()
        if not mcap_path.is_file():
            raise FileNotFoundError(f"DJI MCAP does not exist: {path_to_text(mcap_path)}")

        tasks.append(
            StreamExportTask(
                session_name=session_dir.name,
                source_session_id=source_session_id,
                stream_name=camera_role,
                source_path=mcap_path,
                output_path=mcap_path.with_suffix(".mp4"),
                topic=f"ego_dji/{camera_role}",
                source_fps=source_fps,
                source_frame_count=frame_count,
            )
        )

    tasks.sort(key=lambda item: (item.session_name, item.stream_name))
    return tuple(tasks)


def _discover_export_tasks(session_dirs: Iterable[Path], config: McapToMp4Config) -> tuple[StreamExportTask, ...]:
    tasks: list[StreamExportTask] = []
    for session_dir in session_dirs:
        tasks.extend(_discover_dji_tasks(session_dir, config))
    return tuple(tasks)


def _probe_stream_properties(task: StreamExportTask) -> StreamProperties:
    iterator = _iter_mcap_messages(task.source_path, task.topic)
    try:
        first_message_data = next(iterator)
    except StopIteration as exc:
        raise RuntimeError(f"no messages found in MCAP topic: {path_to_text(task.source_path)}") from exc

    width, height = _probe_jpeg_size(first_message_data)
    return StreamProperties(
        width=int(width),
        height=int(height),
        frame_count=max(1, int(task.source_frame_count)),
    )


def _resolve_target_size(config: McapToMp4Config, source_width: int, source_height: int) -> tuple[int, int]:
    if config.target_width > source_width or config.target_height > source_height:
        raise RuntimeError(
            "export resolution exceeds source frame size: "
            f"target={config.target_width}x{config.target_height}, source={source_width}x{source_height}"
        )
    return config.target_width, config.target_height


def _frame_stride_for_export(source_fps: int, target_fps: int) -> int:
    if target_fps > source_fps:
        raise RuntimeError(f"target FPS cannot be higher than source FPS: target={target_fps}, source={source_fps}")
    if source_fps % target_fps != 0:
        raise RuntimeError(f"only integer FPS downsampling is supported: target={target_fps}, source={source_fps}")
    return source_fps // target_fps


def _build_ffmpeg_encode_command(
    config: McapToMp4Config,
    source_width: int,
    source_height: int,
    target_width: int,
    target_height: int,
    output_path: Path,
) -> list[str]:
    command = [
        config.ffmpeg_path,
        "-hide_banner",
        "-loglevel",
        "error",
    ]
    command.append("-y" if config.overwrite_output else "-n")
    command.extend([
        "-f",
        "image2pipe",
        "-vcodec",
        "mjpeg",
        "-framerate",
        str(config.target_fps),
        "-i",
        "pipe:0",
        "-an",
    ])
    if source_width != target_width or source_height != target_height:
        command.extend(["-vf", f"scale={target_width}:{target_height}"])
    command.extend([
        "-c:v",
        config.video_codec,
        "-preset",
        config.video_preset,
        "-crf",
        str(config.video_crf),
        "-pix_fmt",
        "yuv420p",
        "-movflags",
        "+faststart",
        str(output_path),
    ])
    return command


def _write_task_to_mp4(task: StreamExportTask, config: McapToMp4Config) -> McapToMp4ExportSummary:
    stream_properties = _probe_stream_properties(task)
    target_width, target_height = _resolve_target_size(config, stream_properties.width, stream_properties.height)
    frame_stride = _frame_stride_for_export(task.source_fps, config.target_fps)

    ffmpeg_command = _build_ffmpeg_encode_command(
        config,
        stream_properties.width,
        stream_properties.height,
        target_width,
        target_height,
        task.output_path,
    )
    process = subprocess.Popen(
        ffmpeg_command,
        stdin=subprocess.PIPE,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
    )

    exported_frame_count = 0
    stderr = b""
    try:
        for source_index, jpeg_bytes in enumerate(_iter_mcap_messages(task.source_path, task.topic)):
            if source_index % frame_stride != 0:
                continue

            assert process.stdin is not None
            process.stdin.write(jpeg_bytes)
            exported_frame_count += 1

        assert process.stdin is not None
        process.stdin.close()
        process.stdin = None
        _stdout, stderr = process.communicate()
    except Exception:
        if process.poll() is None:
            process.kill()
            process.wait()
        raise

    if process.returncode != 0:
        stderr_text = stderr.decode("utf-8", errors="replace").strip()
        details = stderr_text or "no output"
        raise RuntimeError(f"MP4 export failed: {details}")

    return McapToMp4ExportSummary(
        session_name=task.session_name,
        stream_name=task.stream_name,
        source_path=path_to_text(task.source_path),
        output_path=path_to_text(task.output_path),
        status="success",
        message="exported",
        source_width=stream_properties.width,
        source_height=stream_properties.height,
        target_width=target_width,
        target_height=target_height,
        source_fps=task.source_fps,
        output_fps=config.target_fps,
        exported_frame_count=exported_frame_count,
    )


def _export_tasks(tasks: Iterable[StreamExportTask], config: McapToMp4Config) -> tuple[McapToMp4ExportSummary, ...]:
    task_list = tuple(tasks)
    summaries: list[McapToMp4ExportSummary | None] = [None] * len(task_list)

    def run_task(task_index: int, task: StreamExportTask) -> tuple[int, McapToMp4ExportSummary]:
        try:
            return task_index, _write_task_to_mp4(task, config)
        except Exception as exc:
            return (
                task_index,
                McapToMp4ExportSummary(
                    session_name=task.session_name,
                    stream_name=task.stream_name,
                    source_path=path_to_text(task.source_path),
                    output_path=path_to_text(task.output_path),
                    status="failed",
                    message=str(exc),
                ),
            )

    max_workers = min(config.max_export_workers, max(1, len(task_list)))
    with ThreadPoolExecutor(max_workers=max_workers) as executor:
        futures = [
            executor.submit(run_task, task_index, task)
            for task_index, task in enumerate(task_list)
        ]
        for future in as_completed(futures):
            task_index, summary = future.result()
            summaries[task_index] = summary

    return tuple(summary for summary in summaries if summary is not None)


def _build_batch_summary(session_dirs: tuple[Path, ...], exports: tuple[McapToMp4ExportSummary, ...]) -> McapToMp4BatchSummary:
    return McapToMp4BatchSummary(
        session_count=len(session_dirs),
        task_count=len(exports),
        succeeded_task_count=sum(1 for export in exports if export.status == "success"),
        failed_task_count=sum(1 for export in exports if export.status != "success"),
        exports=exports,
    )


def export_mcap_to_mp4(context: Any) -> McapToMp4BatchSummary:
    config = _build_config(
        repo_root=Path(context.repo_root),
        ffmpeg_path=getattr(context, "ffmpeg_path", None) or None,
    )
    _run_command([config.ffmpeg_path, "-version"], "check ffmpeg")
    session_dirs = _discover_chained_session_dirs(context)
    tasks = _discover_export_tasks(session_dirs, config)
    exports = _export_tasks(tasks, config)
    summary = _build_batch_summary(session_dirs, exports)
    context.step_summaries["mcap_to_mp4"] = summary
    return summary
