"""Standalone DJI MCAP -> MP4 exporter for processed data sessions."""
from __future__ import annotations

import argparse
from pathlib import Path
import sys
from typing import Iterable


REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "offline_align"))

# Processed sessions under data/ to export.
DATA_SESSIONS_TO_EXPORT = (
    "data_000",
)

from offline_common import path_to_text, run_command as _run_command
from offline_step05_export_mcap_to_mp4 import (
    _build_batch_summary,
    _build_config,
    _discover_export_tasks,
    _export_tasks,
)


def _normalize_session_names(names: Iterable[str]) -> tuple[str, ...]:
    normalized: list[str] = []
    seen: set[str] = set()
    for name in names:
        stripped = name.strip()
        if not stripped or stripped in seen:
            continue
        seen.add(stripped)
        normalized.append(stripped)
    return tuple(normalized)


def _discover_session_dirs(repo_root: Path, session_names: Iterable[str]) -> tuple[Path, ...]:
    selected_sessions = _normalize_session_names(session_names)
    if not selected_sessions:
        raise RuntimeError("至少指定一个 data session，例如 data_037")

    data_root = repo_root / "data"
    if not data_root.is_dir():
        raise RuntimeError(f"data directory does not exist: {path_to_text(data_root)}")

    session_dirs: list[Path] = []
    for session_name in selected_sessions:
        session_dir = data_root / session_name
        if not session_dir.is_dir():
            raise RuntimeError(f"processed session does not exist: {path_to_text(session_dir)}")
        session_dirs.append(session_dir.resolve())
    return tuple(session_dirs)


def _print_summary(summary) -> None:
    print(
        "[mcap_to_mp4] completed | "
        f"sessions={summary.session_count} | tasks={summary.task_count} | "
        f"success={summary.succeeded_task_count} | failed={summary.failed_task_count}"
    )
    for export in summary.exports:
        line = (
            f"  session={export.session_name} | stream={export.stream_name} | "
            f"status={export.status} | frames={export.exported_frame_count}"
        )
        if export.output_path:
            line += f" | output={export.output_path}"
        if export.message:
            line += f" | message={export.message}"
        print(line)


def build_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Export DJI MCAP files from processed data sessions to MP4")
    parser.add_argument("--repo-root", default="", help="repository root, defaults to this checkout")
    parser.add_argument("--ffmpeg-path", default="", help="ffmpeg executable path")
    return parser.parse_args()


def main() -> None:
    args = build_args()
    repo_root = Path(args.repo_root).resolve() if args.repo_root else REPO_ROOT
    config = _build_config(
        repo_root=repo_root,
        ffmpeg_path=args.ffmpeg_path.strip() or None,
    )
    _run_command([config.ffmpeg_path, "-version"], "check ffmpeg")
    session_dirs = _discover_session_dirs(config.repo_root, DATA_SESSIONS_TO_EXPORT)
    tasks = _discover_export_tasks(session_dirs, config)
    exports = _export_tasks(tasks, config)
    summary = _build_batch_summary(session_dirs, exports)
    _print_summary(summary)
    if summary.failed_task_count:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
