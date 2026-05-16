"""DJI MCAP 会话可视化（个人调试脚本）。

读取某个 data_XXX/raw/ego_dji/ 会话中的 MCAP 文件，按时间戳同步回放
头 / 左 / 右三路视频，便于快速检查离线对齐结果。脚本内的
`SESSION_DIR` 等常量为硬编码的本机路径，使用前请按自己的路径修改。
"""
from __future__ import annotations

import base64
import json
import math
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable

import cv2
import numpy as np
from mcap.reader import make_reader


# ---------------------------------------------------------------------------
# User configuration
# ---------------------------------------------------------------------------
# Point this to one processed session under data/, for example data/data_000.
SESSION_DIR = (Path(__file__).resolve().parent / "../data/data_006").resolve()

# Playback tuning.
LOOP_PLAYBACK = True
TARGET_DISPLAY_WIDTH = 1600
WINDOW_NAME = "DJI MCAP Session Viewer"
REVERSE_PLAYBACK = False

@dataclass(frozen=True)
class DjiStreamInfo:
    camera_role: str
    mcap_path: Path
    topic: str
    frame_count: int


@dataclass
class StreamPlaybackState:
    info: DjiStreamInfo
    iterator: Iterable
    next_frame_index: int
    frame_index: int = -1
    current_frame: np.ndarray | None = None
    finished: bool = False


def _repo_root() -> Path:
    return Path(__file__).resolve().parent.parent


def _resolve_session_dir() -> Path:
    session_dir = SESSION_DIR
    if not session_dir.is_absolute():
        session_dir = (_repo_root() / session_dir).resolve()
    return session_dir


def _load_info_records(session_dir: Path) -> list[dict]:
    info_path = session_dir / 'raw' / 'time_sync' / 'info.jsonl'
    if not info_path.is_file():
        raise FileNotFoundError(f'info.jsonl 不存在: {info_path}')

    records: list[dict] = []
    with info_path.open('r', encoding='utf-8') as file:
        for line in file:
            line = line.strip()
            if line:
                records.append(json.loads(line))
    return records


def _discover_streams(session_dir: Path) -> tuple[list[DjiStreamInfo], float]:
    info_records = _load_info_records(session_dir)
    timeline_record = next((record for record in info_records if record.get('type') == 'master_timeline'), None)
    if timeline_record is None:
        raise RuntimeError('info.jsonl 缺少 master_timeline 记录')

    tick_period_ns = float(timeline_record.get('tickPeriodNs') or (1e9 / 60.0))

    streams: list[DjiStreamInfo] = []
    for record in info_records:
        if record.get('type') != 'dji_export':
            continue
        if record.get('status') != 'success':
            continue

        mcap_path_text = record.get('outputMcapPath')
        camera_role = record.get('cameraRole')
        frame_count = int(record.get('frameCount') or 0)
        if not isinstance(mcap_path_text, str) or not isinstance(camera_role, str):
            continue

        mcap_path = Path(mcap_path_text)
        if not mcap_path.is_absolute():
            mcap_path = (_repo_root() / mcap_path).resolve()
        if not mcap_path.is_file():
            raise FileNotFoundError(f'DJI MCAP 不存在: {mcap_path}')

        streams.append(
            DjiStreamInfo(
                camera_role=camera_role,
                mcap_path=mcap_path,
                topic=f'ego_dji/{camera_role}',
                frame_count=frame_count,
            )
        )

    if not streams:
        raise RuntimeError(f'{session_dir} 下没有可播放的 DJI MCAP 导出结果')

    streams.sort(key=lambda item: item.camera_role)
    return streams, tick_period_ns


def _decode_jpeg_frame(data: bytes) -> np.ndarray:
    array = np.frombuffer(data, dtype=np.uint8)
    frame = cv2.imdecode(array, cv2.IMREAD_COLOR)
    if frame is None:
        raise RuntimeError('JPEG 解码失败')
    return frame


def _extract_jpeg_payload(data: bytes) -> bytes:
    stripped = data.lstrip()
    if not stripped.startswith(b'{'):
        return data

    payload = json.loads(stripped.decode('utf-8'))
    encoded_data = payload.get('data')
    image_format = payload.get('format')
    if not isinstance(encoded_data, str) or not isinstance(image_format, str):
        raise RuntimeError('Foxglove CompressedImage 消息缺少 data/format 字段')
    if image_format.lower() not in {'jpeg', 'jpg'}:
        raise RuntimeError(f'当前仅支持 JPEG 压缩图像，实际为: {image_format}')
    return base64.b64decode(encoded_data)


def _iter_decoded_frames(stream_info: DjiStreamInfo):
    with stream_info.mcap_path.open('rb') as file:
        reader = make_reader(file)
        for _schema, channel, message in reader.iter_messages(topics=[stream_info.topic], reverse=REVERSE_PLAYBACK):
            yield channel, message, _decode_jpeg_frame(_extract_jpeg_payload(message.data))


def _advance_stream(state: StreamPlaybackState) -> None:
    if state.finished:
        return
    try:
        _channel, message, frame = next(state.iterator)
    except StopIteration:
        state.finished = True
        return

    state.frame_index = state.next_frame_index
    state.next_frame_index = state.next_frame_index - 1 if REVERSE_PLAYBACK else state.next_frame_index + 1
    state.current_frame = frame


def _overlay_text(frame: np.ndarray, lines: list[str]) -> np.ndarray:
    canvas = frame.copy()
    line_height = 26
    box_height = 16 + line_height * len(lines)
    cv2.rectangle(canvas, (8, 8), (min(canvas.shape[1] - 8, 640), 8 + box_height), (0, 0, 0), -1)
    cv2.rectangle(canvas, (8, 8), (min(canvas.shape[1] - 8, 640), 8 + box_height), (0, 255, 255), 1)
    for idx, line in enumerate(lines):
        cv2.putText(
            canvas,
            line,
            (18, 34 + idx * line_height),
            cv2.FONT_HERSHEY_SIMPLEX,
            0.65,
            (255, 255, 255),
            2,
            cv2.LINE_AA,
        )
    return canvas


def _build_placeholder(label: str, size: tuple[int, int]) -> np.ndarray:
    width, height = size
    frame = np.zeros((height, width, 3), dtype=np.uint8)
    cv2.putText(frame, label, (24, height // 2), cv2.FONT_HERSHEY_SIMPLEX, 0.9, (0, 180, 255), 2, cv2.LINE_AA)
    return frame


def _tile_frames(frames: list[np.ndarray], labels: list[str]) -> np.ndarray:
    if not frames:
        raise RuntimeError('没有可显示的帧')

    cell_height = max(frame.shape[0] for frame in frames)
    cell_width = max(frame.shape[1] for frame in frames)
    cols = math.ceil(math.sqrt(len(frames)))
    rows = math.ceil(len(frames) / cols)

    cells: list[np.ndarray] = []
    for frame, label in zip(frames, labels, strict=True):
        if frame.shape[0] != cell_height or frame.shape[1] != cell_width:
            fitted = cv2.resize(frame, (cell_width, cell_height), interpolation=cv2.INTER_AREA)
        else:
            fitted = frame
        cells.append(_overlay_text(fitted, [label]))

    blank = _build_placeholder('NO SIGNAL', (cell_width, cell_height))
    while len(cells) < rows * cols:
        cells.append(blank.copy())

    row_images = []
    for row_idx in range(rows):
        start = row_idx * cols
        row_images.append(np.hstack(cells[start:start + cols]))
    mosaic = np.vstack(row_images)

    if mosaic.shape[1] > TARGET_DISPLAY_WIDTH:
        scale = TARGET_DISPLAY_WIDTH / mosaic.shape[1]
        target_size = (int(round(mosaic.shape[1] * scale)), int(round(mosaic.shape[0] * scale)))
        mosaic = cv2.resize(mosaic, target_size, interpolation=cv2.INTER_AREA)
    return mosaic


def _reset_states(streams: list[DjiStreamInfo]) -> list[StreamPlaybackState]:
    states: list[StreamPlaybackState] = []
    for stream in streams:
        initial_frame_index = max(stream.frame_count - 1, 0) if REVERSE_PLAYBACK else 0
        state = StreamPlaybackState(
            info=stream,
            iterator=iter(_iter_decoded_frames(stream)),
            next_frame_index=initial_frame_index,
        )
        _advance_stream(state)
        states.append(state)
    return states


def play_session() -> None:
    session_dir = _resolve_session_dir()
    streams, tick_period_ns = _discover_streams(session_dir)
    frame_interval_s = tick_period_ns / 1e9

    states = _reset_states(streams)
    paused = False

    cv2.namedWindow(WINDOW_NAME, cv2.WINDOW_NORMAL)
    cv2.resizeWindow(WINDOW_NAME, min(TARGET_DISPLAY_WIDTH, 1600), 900)

    while True:
        if not paused:
            if all(state.finished for state in states):
                if LOOP_PLAYBACK:
                    states = _reset_states(streams)
                else:
                    break

            frames: list[np.ndarray] = []
            labels: list[str] = []
            for state in states:
                if state.current_frame is None:
                    frames.append(_build_placeholder(f'{state.info.camera_role}: finished', (960, 540)))
                else:
                    frames.append(state.current_frame)
                labels.append(
                    f'{state.info.camera_role} | frame {max(state.frame_index, 0):05d}/{max(state.info.frame_count - 1, 0):05d}'
                )

            canvas = _tile_frames(frames, labels)
            status_text = [
                f'session: {session_dir.name}',
                f'streams: {", ".join(stream.camera_role for stream in streams)}',
                f'playback: {"reverse" if REVERSE_PLAYBACK else "forward"}',
                f'fps: {1.0 / frame_interval_s:.2f} | controls: q quit, space pause/resume, r restart',
            ]
            canvas = _overlay_text(canvas, status_text)
            cv2.imshow(WINDOW_NAME, canvas)

            key = cv2.waitKey(max(1, int(round(frame_interval_s * 1000)))) & 0xFF
            if key == ord('q'):
                break
            if key == ord(' '):
                paused = True
                continue
            if key == ord('r'):
                states = _reset_states(streams)
                continue

            for state in states:
                _advance_stream(state)
        else:
            key = cv2.waitKey(30) & 0xFF
            if key == ord('q'):
                break
            if key == ord(' '):
                paused = False
                continue
            if key == ord('r'):
                states = _reset_states(streams)
                paused = False

    cv2.destroyAllWindows()


if __name__ == '__main__':
    start = time.perf_counter()
    play_session()
    elapsed = time.perf_counter() - start
    print(f'[visualize_dji_mcap_session] finished in {elapsed:.3f}s')
