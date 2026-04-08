from __future__ import annotations

import hashlib
import json
import subprocess
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable


def _is_hidden(path: Path) -> bool:
    return any(part.startswith(".") for part in path.parts)


def should_include_media_file(path: Path) -> bool:
    return path.is_file() and path.suffix.lower() == ".mkv" and not path.name.endswith(".ffmpeg.log") and not _is_hidden(path)


def stable_id(prefix: str, relative_path: str) -> str:
    digest = hashlib.sha1(relative_path.encode("utf-8")).hexdigest()[:16]
    return f"{prefix}:{digest}"


@dataclass(slots=True)
class MediaEntry:
    item_id: str
    absolute_path: Path
    relative_path: str
    display_name: str


@dataclass(slots=True)
class LibrarySnapshot:
    tree: dict[str, Any]
    items: dict[str, MediaEntry]
    signature: str
    generated_at: float


def build_media_tree(downloads_dir: Path) -> LibrarySnapshot:
    items: dict[str, MediaEntry] = {}

    def walk(current_dir: Path, relative_dir: Path) -> list[dict[str, Any]]:
        children: list[dict[str, Any]] = []

        entries = sorted(current_dir.iterdir(), key=lambda candidate: (not candidate.is_dir(), candidate.name.lower()))
        for entry in entries:
            if entry.name.startswith("."):
                continue

            entry_relative = (relative_dir / entry.name) if relative_dir != Path(".") else Path(entry.name)

            if entry.is_dir():
                folder_children = walk(entry, entry_relative)
                if not folder_children:
                    continue
                children.append(
                    {
                        "type": "folder",
                        "item_id": stable_id("folder", entry_relative.as_posix()),
                        "display_name": entry.name,
                        "relative_path": entry_relative.as_posix(),
                        "children": folder_children,
                    }
                )
                continue

            if not should_include_media_file(entry):
                continue

            relative_path = entry_relative.as_posix()
            item_id = stable_id("video", relative_path)
            items[item_id] = MediaEntry(
                item_id=item_id,
                absolute_path=entry.resolve(),
                relative_path=relative_path,
                display_name=entry.stem,
            )
            children.append(
                {
                    "type": "video",
                    "item_id": item_id,
                    "display_name": entry.stem,
                    "relative_path": relative_path,
                }
            )

        return children

    downloads_dir.mkdir(parents=True, exist_ok=True)
    children = walk(downloads_dir, Path("."))
    signature_source = json.dumps(
        [
            {
                "relative_path": item.relative_path,
                "size": item.absolute_path.stat().st_size,
                "mtime_ns": item.absolute_path.stat().st_mtime_ns,
            }
            for item in items.values()
        ],
        ensure_ascii=False,
        sort_keys=True,
    )
    signature = hashlib.sha1(signature_source.encode("utf-8")).hexdigest()
    return LibrarySnapshot(
        tree={
            "type": "folder",
            "item_id": "folder:root",
            "display_name": downloads_dir.name,
            "relative_path": "",
            "children": children,
        },
        items=items,
        signature=signature,
        generated_at=time.time(),
    )


class MetadataCache:
    def __init__(
        self,
        cache_path: Path,
        probe_func: Callable[[Path], dict[str, Any]] | None = None,
    ) -> None:
        self.cache_path = cache_path
        self.probe_func = probe_func or ffprobe_metadata
        self._lock = threading.Lock()
        self._cache = self._load()

    def _load(self) -> dict[str, dict[str, Any]]:
        if not self.cache_path.exists():
            return {}
        try:
            payload = json.loads(self.cache_path.read_text("utf-8"))
        except (OSError, json.JSONDecodeError):
            return {}
        return payload if isinstance(payload, dict) else {}

    def _save(self) -> None:
        self.cache_path.parent.mkdir(parents=True, exist_ok=True)
        self.cache_path.write_text(json.dumps(self._cache, ensure_ascii=False, indent=2), encoding="utf-8")

    @staticmethod
    def _signature_for(path: Path) -> str:
        stat = path.stat()
        return f"{stat.st_mtime_ns}:{stat.st_size}"

    def get(self, path: Path) -> dict[str, Any]:
        key = str(path.resolve())
        signature = self._signature_for(path)
        with self._lock:
            cached = self._cache.get(key)
            if cached and cached.get("signature") == signature:
                return cached["metadata"]

        metadata = self.probe_func(path)
        with self._lock:
            self._cache[key] = {"signature": signature, "metadata": metadata}
            self._save()
        return metadata


def ffprobe_metadata(path: Path) -> dict[str, Any]:
    result = subprocess.run(
        [
            "ffprobe",
            "-v",
            "error",
            "-show_streams",
            "-show_format",
            "-of",
            "json",
            str(path),
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    payload = json.loads(result.stdout or "{}")
    streams = payload.get("streams") or []
    format_payload = payload.get("format") or {}

    video_stream = next((stream for stream in streams if stream.get("codec_type") == "video"), {})
    audio_streams = [
        {
            "index": stream.get("index"),
            "codec": stream.get("codec_name"),
            "channels": stream.get("channels"),
            "language": (stream.get("tags") or {}).get("language"),
        }
        for stream in streams
        if stream.get("codec_type") == "audio"
    ]

    width = int(video_stream.get("width") or 0) or None
    height = int(video_stream.get("height") or 0) or None
    duration_seconds = None
    try:
        duration_seconds = float(format_payload.get("duration")) if format_payload.get("duration") else None
    except (TypeError, ValueError):
        duration_seconds = None

    return {
        "container": format_payload.get("format_name"),
        "duration_seconds": duration_seconds,
        "video_codec": video_stream.get("codec_name"),
        "video_pixel_format": video_stream.get("pix_fmt"),
        "width": width,
        "height": height,
        "resolution": f"{width}x{height}" if width and height else None,
        "audio_streams": audio_streams,
        "size_bytes": int(format_payload.get("size") or path.stat().st_size),
    }


class LibraryService:
    def __init__(self, downloads_dir: Path, metadata_cache: MetadataCache) -> None:
        self.downloads_dir = downloads_dir
        self.metadata_cache = metadata_cache
        self._lock = threading.Lock()
        self._snapshot: LibrarySnapshot | None = None

    def refresh(self, force: bool = False) -> LibrarySnapshot:
        with self._lock:
            if self._snapshot is None or force:
                self._snapshot = build_media_tree(self.downloads_dir)
            return self._snapshot

    def invalidate(self) -> None:
        with self._lock:
            self._snapshot = None

    def signature(self) -> str:
        return self.refresh().signature

    def tree_payload(self) -> dict[str, Any]:
        snapshot = self.refresh()
        return {
            "generated_at": snapshot.generated_at,
            "signature": snapshot.signature,
            "root": snapshot.tree,
        }

    def resolve_item(self, item_id: str) -> MediaEntry:
        snapshot = self.refresh()
        item = snapshot.items.get(item_id)
        if item is None:
            raise KeyError(item_id)
        return item

    def item_detail(self, item_id: str) -> dict[str, Any]:
        item = self.resolve_item(item_id)
        metadata = self.metadata_cache.get(item.absolute_path)
        stat = item.absolute_path.stat()
        return {
            "item_id": item.item_id,
            "title": item.display_name,
            "relative_path": item.relative_path,
            "file_name": item.absolute_path.name,
            "source_signature": f"{stat.st_mtime_ns}:{stat.st_size}",
            "metadata": metadata,
        }
