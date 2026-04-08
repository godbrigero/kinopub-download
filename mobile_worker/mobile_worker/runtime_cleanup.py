from __future__ import annotations

import os
import shutil
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable


DEFAULT_UI_ARTIFACT_TTL_SECONDS = 60 * 30
DEFAULT_VOD_ASSET_TTL_SECONDS = 60 * 60 * 24
DEFAULT_VOD_ASSET_MAX_BYTES = 8 * 1024 * 1024 * 1024
DEFAULT_UI_LOG_MAX_BYTES = 1 * 1024 * 1024
DEFAULT_UI_LOG_KEEP_BYTES = 256 * 1024


@dataclass(slots=True)
class CleanupEntry:
    path: str
    action: str
    kind: str
    bytes_before: int = 0
    reason: str | None = None


@dataclass(slots=True)
class CleanupReport:
    scope: str
    started_at: float = field(default_factory=time.time)
    finished_at: float | None = None
    reclaimed_bytes: int = 0
    deleted_paths: list[str] = field(default_factory=list)
    skipped_paths: list[str] = field(default_factory=list)
    entries: list[CleanupEntry] = field(default_factory=list)

    def finish(self) -> "CleanupReport":
        if self.finished_at is None:
            self.finished_at = time.time()
        return self

    def add_deleted(self, path: Path, *, kind: str, bytes_before: int) -> None:
        self.reclaimed_bytes += max(0, bytes_before)
        self.deleted_paths.append(str(path))
        self.entries.append(
            CleanupEntry(
                path=str(path),
                action="deleted",
                kind=kind,
                bytes_before=max(0, bytes_before),
            )
        )

    def add_skipped(self, path: Path, *, kind: str, reason: str, bytes_before: int = 0) -> None:
        self.skipped_paths.append(str(path))
        self.entries.append(
            CleanupEntry(
                path=str(path),
                action="skipped",
                kind=kind,
                bytes_before=max(0, bytes_before),
                reason=reason,
            )
        )

    def merge(self, other: "CleanupReport") -> None:
        self.reclaimed_bytes += other.reclaimed_bytes
        self.deleted_paths.extend(other.deleted_paths)
        self.skipped_paths.extend(other.skipped_paths)
        self.entries.extend(other.entries)

    def to_payload(self) -> dict[str, object]:
        return {
            "scope": self.scope,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "reclaimed_bytes": self.reclaimed_bytes,
            "deleted_paths": list(self.deleted_paths),
            "skipped_paths": list(self.skipped_paths),
            "entries": [
                {
                    "path": entry.path,
                    "action": entry.action,
                    "kind": entry.kind,
                    "bytes_before": entry.bytes_before,
                    "reason": entry.reason,
                }
                for entry in self.entries
            ],
        }


def path_size_bytes(path: Path) -> int:
    if not path.exists():
        return 0
    if path.is_file() or path.is_symlink():
        try:
            return path.stat().st_size
        except OSError:
            return 0

    total = 0
    for root, _, files in os.walk(path, onerror=lambda _: None):
        for name in files:
            file_path = Path(root) / name
            try:
                total += file_path.stat().st_size
            except OSError:
                continue
    return total


def directory_entry_count(path: Path) -> int:
    if not path.exists() or not path.is_dir():
        return 0
    try:
        return sum(1 for _ in path.iterdir())
    except OSError:
        return 0


def summarize_paths(paths: dict[str, Path]) -> dict[str, dict[str, object]]:
    summary: dict[str, dict[str, object]] = {}
    for key, path in paths.items():
        summary[key] = {
            "path": str(path),
            "exists": path.exists(),
            "bytes": path_size_bytes(path),
            "entries": directory_entry_count(path),
        }
    return summary


def path_age_seconds(path: Path, now: float | None = None) -> float:
    moment = time.time() if now is None else now
    try:
        return max(0.0, moment - path.stat().st_mtime)
    except OSError:
        return 0.0


def _path_is_active(path: Path, active_paths: Iterable[Path]) -> bool:
    resolved = path.resolve()
    for active_path in active_paths:
        active_resolved = active_path.resolve()
        if resolved == active_resolved or active_resolved in resolved.parents or resolved in active_resolved.parents:
            return True
    return False


def path_in_use(path: Path) -> bool:
    lsof_path = shutil.which("lsof")
    if not lsof_path or not path.exists():
        return False

    command = [lsof_path, str(path)]
    if path.is_dir():
        command = [lsof_path, "+D", str(path)]

    result = subprocess.run(
        command,
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        return False

    lines = [line for line in result.stdout.splitlines() if line.strip()]
    return len(lines) > 1


def delete_path(path: Path, *, report: CleanupReport, kind: str, reason: str | None = None) -> None:
    bytes_before = path_size_bytes(path)
    try:
        if path.is_dir() and not path.is_symlink():
            shutil.rmtree(path, ignore_errors=False)
        else:
            path.unlink(missing_ok=True)
    except FileNotFoundError:
        return
    except OSError as exc:
        report.add_skipped(path, kind=kind, reason=reason or str(exc), bytes_before=bytes_before)
        return
    report.add_deleted(path, kind=kind, bytes_before=bytes_before)


def cleanup_directory_children(
    directory: Path,
    *,
    report: CleanupReport,
    kind: str,
    older_than_seconds: float | None = None,
    active_paths: Iterable[Path] = (),
    delete_hidden: bool = False,
) -> None:
    if not directory.exists():
        return

    now = time.time()
    for child in sorted(directory.iterdir(), key=lambda entry: entry.name):
        if not delete_hidden and child.name.startswith("."):
            continue

        bytes_before = path_size_bytes(child)
        if _path_is_active(child, active_paths):
            report.add_skipped(child, kind=kind, reason="active", bytes_before=bytes_before)
            continue
        if path_in_use(child):
            report.add_skipped(child, kind=kind, reason="in_use", bytes_before=bytes_before)
            continue
        if older_than_seconds is not None and path_age_seconds(child, now) < older_than_seconds:
            report.add_skipped(child, kind=kind, reason="recent", bytes_before=bytes_before)
            continue
        delete_path(child, report=report, kind=kind)


def prune_log_file(path: Path, *, max_bytes: int, keep_bytes: int) -> int:
    if not path.exists():
        return 0
    try:
        size = path.stat().st_size
    except OSError:
        return 0
    if size <= max_bytes:
        return 0

    keep = max(0, min(size, keep_bytes))
    try:
        with path.open("rb") as handle:
            if keep:
                handle.seek(-keep, os.SEEK_END)
            tail = handle.read(keep)
        with path.open("wb") as handle:
            handle.write(tail)
    except OSError:
        return 0
    return max(0, size - keep)
