#!/usr/bin/env python3

from __future__ import annotations

import argparse
import asyncio
import json
import re
import shutil
import sys
import time
import urllib.parse
import urllib.request
import zipfile
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from uuid import uuid4

import uvicorn
from fastapi import FastAPI, HTTPException, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field

from desktop_sync import AutoSyncManager
from runtime_cleanup import CleanupReport, summarize_paths


PROJECT_ROOT = Path(__file__).resolve().parent
CONFIG_DIR = PROJECT_ROOT / "config"
EXTENSION_DIR = PROJECT_ROOT / "extension"
DEFAULT_OUTPUT_DIR = PROJECT_ROOT / "downloads"
DEFAULT_RUNTIME_DIR = PROJECT_ROOT / ".runtime" / "worker"
DEFAULT_JOBS_DIR = DEFAULT_RUNTIME_DIR / "jobs"
DEFAULT_UI_RUNTIME_DIR = PROJECT_ROOT / ".runtime" / "ui"
DEFAULT_UI_JOBS_DIR = DEFAULT_UI_RUNTIME_DIR / "jobs"
DEFAULT_UI_INSPECT_DIR = DEFAULT_UI_RUNTIME_DIR / "inspect"
DEFAULT_COMET_PROFILE_DIR = PROJECT_ROOT / ".runtime" / "comet-profile"
DEFAULT_MOBILE_WORKER_RUNTIME_DIR = PROJECT_ROOT / ".runtime" / "mobile-worker"
DEFAULT_MOBILE_HLS_DIR = DEFAULT_MOBILE_WORKER_RUNTIME_DIR / "hls"
DEFAULT_MOBILE_VOD_DIR = DEFAULT_MOBILE_WORKER_RUNTIME_DIR / "vod"
DEFAULT_CONFIG_PATH = CONFIG_DIR / "worker.json"
DEFAULT_DIST_DIR = PROJECT_ROOT / "dist"

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8766
DEFAULT_TIMEOUT_MS = 180_000
DEFAULT_DOWNLOAD_ATTEMPTS = 2
DEFAULT_MAX_CONCURRENT_DOWNLOADS = 2
DEFAULT_SYNC_SERVICE_TYPE = "_kinopub-sync._tcp.local."
DEFAULT_SYNC_SETTLE_DELAY_SECONDS = 20.0
DEFAULT_SYNC_POLL_INTERVAL_SECONDS = 2.0
DEFAULT_SYNC_CONNECT_TIMEOUT_SECONDS = 5.0
DEFAULT_SYNC_RETRY_BACKOFF_SECONDS = 5.0

SAFE_REQUEST_HEADER_NAMES = {
    "accept",
    "accept-language",
    "cookie",
    "origin",
    "referer",
    "user-agent",
}
STALE_MANIFEST_FAILURE_MARKERS = (
    "HTTP error 403 Forbidden",
    "Server returned 403 Forbidden",
    "Stream map '' matches no streams.",
    "Failed to set value '0:v:0' for option 'map'",
    "Invalid data found when processing input",
)
FFMPEG_DURATION_PATTERN = re.compile(r"Duration:\s*(\d+:\d+:\d+(?:\.\d+)?)")
FFMPEG_TIME_PATTERN = re.compile(r"\btime=(\d+:\d+:\d+(?:\.\d+)?)")
FFMPEG_SPEED_PATTERN = re.compile(r"\bspeed=\s*([0-9.]+x)")
ITEM_PAGE_PATTERN = re.compile(r"/item/(?:view|play)/(\d+)", re.IGNORECASE)
ITEM_EPISODE_PATTERN = re.compile(r"/item/(?:view|play)/\d+/s(\d+)e(\d+)", re.IGNORECASE)
HLS_MEDIA_LINE_PATTERN = re.compile(r"^#EXT-X-MEDIA:(.+)$", re.IGNORECASE)
HLS_ATTRIBUTE_PATTERN = re.compile(r'([A-Z0-9-]+)=("[^"]*"|[^,]+)')


class WorkerConfig(BaseModel):
    host: str = DEFAULT_HOST
    port: int = DEFAULT_PORT
    auto_sync_enabled: bool = True
    sync_source_dir: Path = DEFAULT_OUTPUT_DIR
    sync_service_type: str = DEFAULT_SYNC_SERVICE_TYPE
    sync_settle_delay_seconds: float = DEFAULT_SYNC_SETTLE_DELAY_SECONDS
    sync_poll_interval_seconds: float = DEFAULT_SYNC_POLL_INTERVAL_SECONDS
    sync_connect_timeout_seconds: float = DEFAULT_SYNC_CONNECT_TIMEOUT_SECONDS
    sync_retry_backoff_seconds: float = DEFAULT_SYNC_RETRY_BACKOFF_SECONDS
    rsync_executable: str = "rsync"


class PreparedItemRequest(BaseModel):
    page: str
    item_id: int | None = None
    title: str
    subtitle: str | None = None
    full_title: str | None = None
    queue_label: str | None = None
    year: str | int | None = None
    duration: str | None = None
    poster: str | None = None
    kind: str = "movie"
    show_title: str | None = None
    season_number: int | None = None
    episode_number: int | None = None
    episode_title: str | None = None
    audio_tracks: list[str] = Field(default_factory=list)
    audio_label: str | None = None
    selected_audio_index: int | None = None
    manifest_url: str
    request_headers: dict[str, str] = Field(default_factory=dict)
    output: str | None = None


class CreateJobRequest(BaseModel):
    items: list[PreparedItemRequest] = Field(default_factory=list, min_length=1)
    timeout: int = DEFAULT_TIMEOUT_MS


@dataclass
class PreparedDownload:
    manifest_url: str
    request_headers: dict[str, str]
    page_url: str
    output_path: Path
    selected_audio_index: int | None
    selected_audio_label: str | None
    metadata: dict[str, Any]


@dataclass
class ProgressState:
    current_seconds: float | None = None
    duration_seconds: float | None = None
    speed: str | None = None
    last_emit_at: float = 0.0

    def apply_line(self, line: str) -> bool:
        changed = False

        duration_match = FFMPEG_DURATION_PATTERN.search(line)
        if duration_match:
            duration = parse_timestamp_to_seconds(duration_match.group(1))
            if duration is not None and duration != self.duration_seconds:
                self.duration_seconds = duration
                changed = True

        time_match = FFMPEG_TIME_PATTERN.search(line)
        if time_match:
            current = parse_timestamp_to_seconds(time_match.group(1))
            if current is not None and current != self.current_seconds:
                self.current_seconds = current
                changed = True

        speed_match = FFMPEG_SPEED_PATTERN.search(line)
        if speed_match:
            speed = speed_match.group(1)
            if speed != self.speed:
                self.speed = speed
                changed = True

        return changed

    def mark_complete(self) -> None:
        if self.duration_seconds is not None:
            self.current_seconds = self.duration_seconds

    def percent(self) -> float | None:
        if self.duration_seconds and self.duration_seconds > 0 and self.current_seconds is not None:
            return max(0.0, min(1.0, self.current_seconds / self.duration_seconds))
        return None

    def to_payload(self, label: str) -> dict[str, Any]:
        percent = self.percent()
        return {
            "label": label,
            "current_seconds": self.current_seconds,
            "duration_seconds": self.duration_seconds,
            "current_label": format_duration(self.current_seconds),
            "duration_label": format_duration(self.duration_seconds),
            "speed": self.speed,
            "percent": percent,
            "percent_label": f"{round(percent * 100)}%" if percent is not None else None,
            "determinate": percent is not None,
        }


@dataclass
class JobItemState:
    id: str
    request: PreparedItemRequest
    prepared: PreparedDownload
    output_path: Path
    status: str = "queued"
    error: str | None = None
    log_path: Path | None = None
    progress: ProgressState = field(default_factory=ProgressState)
    recent_lines: deque[str] = field(default_factory=lambda: deque(maxlen=18))
    process: asyncio.subprocess.Process | None = None
    task: asyncio.Task[Any] | None = None
    attempt: int = 0

    @property
    def display_label(self) -> str:
        return choose_display_label(self.request)


@dataclass
class JobState:
    id: str
    created_at: float
    timeout: int
    items: list[JobItemState]
    status: str = "queued"
    finished_at: float | None = None
    error: str | None = None
    stop_requested: bool = False
    session_lines: deque[str] = field(default_factory=lambda: deque(maxlen=120))


class JobStoppedError(Exception):
    pass


def load_worker_config(path: Path = DEFAULT_CONFIG_PATH) -> WorkerConfig:
    if not path.exists():
        return WorkerConfig()

    try:
        payload = json.loads(path.read_text("utf-8"))
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"Invalid worker config at {path}: {exc}") from exc

    if not isinstance(payload, dict):
        raise RuntimeError(f"Invalid worker config at {path}: expected an object.")

    return WorkerConfig(**payload)


def is_http_url(value: str) -> bool:
    return bool(re.match(r"^https?://", value, re.IGNORECASE))


def sanitize_file_name(value: str) -> str:
    cleaned = re.sub(r'[<>:"/\\|?*\x00-\x1F]', " ", value)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    return (cleaned[:180] or "video").strip()


def clean_text(value: str | int | None) -> str:
    return str(value or "").strip()


def parse_timestamp_to_seconds(value: str | None) -> float | None:
    if not value:
        return None
    parts = value.split(":")
    if len(parts) != 3:
        return None
    try:
        hours = int(parts[0])
        minutes = int(parts[1])
        seconds = float(parts[2])
    except ValueError:
        return None
    return (hours * 3600) + (minutes * 60) + seconds


def format_duration(seconds: int | float | None) -> str | None:
    if seconds is None:
        return None
    total_seconds = int(seconds)
    hours, remainder = divmod(total_seconds, 3600)
    minutes, secs = divmod(remainder, 60)
    if hours > 0:
        return f"{hours}:{minutes:02d}:{secs:02d}"
    return f"{minutes}:{secs:02d}"


def format_bytes(size: int) -> str:
    units = ["B", "KB", "MB", "GB", "TB"]
    value = float(size)
    for unit in units:
        if value < 1024 or unit == units[-1]:
            if unit == "B":
                return f"{int(value)} {unit}"
            return f"{value:.1f} {unit}"
        value /= 1024
    return f"{int(size)} B"


def derive_origin(value: str | None) -> str | None:
    if not value or not is_http_url(value):
        return None
    parsed = urllib.parse.urlparse(value)
    if not parsed.scheme or not parsed.netloc:
        return None
    return f"{parsed.scheme}://{parsed.netloc}"


def build_request_headers(page_url: str, observed_headers: dict[str, str] | None) -> dict[str, str]:
    headers: dict[str, str] = {}

    for key, value in (observed_headers or {}).items():
        normalized = str(key).strip().lower()
        header_value = str(value).strip()
        if not normalized or not header_value:
            continue
        if normalized in SAFE_REQUEST_HEADER_NAMES:
            headers[normalized.title()] = header_value

    if "Referer" not in headers and page_url:
        headers["Referer"] = page_url

    origin = headers.get("Origin") or derive_origin(page_url)
    if origin:
        headers["Origin"] = origin

    if "Accept" not in headers:
        headers["Accept"] = "*/*"

    return headers


def build_headers_block(headers: dict[str, str]) -> str:
    ordered_keys = ["User-Agent", "Referer", "Origin", "Accept", "Accept-Language", "Cookie"]
    lines: list[str] = []

    for key in ordered_keys:
        value = headers.get(key)
        if value:
            lines.append(f"{key}: {value}")

    for key, value in headers.items():
        if key in ordered_keys:
            continue
        lines.append(f"{key}: {value}")

    return "\r\n".join(lines) + "\r\n"


def normalize_audio_label(value: str | None) -> str:
    text = clean_text(value).lower()
    text = re.sub(r"\[(.*?)\]", r" \1 ", text)
    text = re.sub(r"[^0-9a-zа-яё]+", " ", text, flags=re.IGNORECASE)
    text = re.sub(r"\b(aac|ac3|eac3|mp3|opus)\b", " ", text)
    return re.sub(r"\s+", " ", text).strip()


def parse_hls_media_attributes(line: str) -> dict[str, str]:
    match = HLS_MEDIA_LINE_PATTERN.match(line.strip())
    if not match:
        return {}

    attributes: dict[str, str] = {}
    for key, value in HLS_ATTRIBUTE_PATTERN.findall(match.group(1)):
        cleaned = value[1:-1] if value.startswith('"') and value.endswith('"') else value
        attributes[key.upper()] = cleaned
    return attributes


def fetch_manifest_text(url: str, headers: dict[str, str]) -> str | None:
    request = urllib.request.Request(url, headers=headers)
    try:
        with urllib.request.urlopen(request, timeout=15) as response:
            payload = response.read()
    except Exception:
        return None
    try:
        return payload.decode("utf-8")
    except UnicodeDecodeError:
        return payload.decode("utf-8", errors="replace")


def resolve_manifest_audio_stream_index(
    manifest_url: str,
    page_url: str,
    observed_headers: dict[str, str],
    selected_audio_label: str | None,
    fallback_index: int | None,
) -> int | None:
    normalized_target = normalize_audio_label(selected_audio_label)
    if not normalized_target:
        return fallback_index

    headers = build_request_headers(page_url, observed_headers)
    manifest_text = fetch_manifest_text(manifest_url, headers)
    if not manifest_text:
        return fallback_index

    audio_entries: list[dict[str, Any]] = []
    for line in manifest_text.splitlines():
        attributes = parse_hls_media_attributes(line)
        if not attributes or attributes.get("TYPE", "").upper() != "AUDIO":
            continue
        name = clean_text(attributes.get("NAME"))
        language = clean_text(attributes.get("LANGUAGE"))
        combined = " ".join(part for part in (name, language) if part).strip()
        normalized_name = normalize_audio_label(name)
        normalized_combined = normalize_audio_label(combined)
        score = 0
        if normalized_name and normalized_name == normalized_target:
            score += 1000
        if normalized_combined and normalized_combined == normalized_target:
            score += 1000
        if normalized_name and normalized_target in normalized_name:
            score += 700
        if normalized_combined and normalized_target in normalized_combined:
            score += 700
        if normalized_name and normalized_name in normalized_target:
            score += 500
        if normalized_combined and normalized_combined in normalized_target:
            score += 500

        for token in ("original", "оригинал", "english", "eng", "англ", "англий", "russian", "рус", "украин", "ukrain"):
            if token in normalized_target and token in normalized_combined:
                score += 80

        audio_entries.append(
            {
                "index": len(audio_entries),
                "score": score,
            }
        )

    if not audio_entries:
        return fallback_index

    audio_entries.sort(key=lambda entry: entry["score"], reverse=True)
    if audio_entries[0]["score"] <= 0:
        return fallback_index
    return int(audio_entries[0]["index"])


def build_ffmpeg_args(
    manifest_url: str,
    output_path: Path,
    headers_block: str,
    selected_audio_index: int | None,
) -> list[str]:
    args = [
        "-hide_banner",
        "-loglevel",
        "info",
        "-y",
        "-headers",
        headers_block,
        "-i",
        manifest_url,
        "-map",
        "0:v:0",
    ]

    if selected_audio_index is not None:
        args.extend(["-map", f"0:a:{selected_audio_index}?"])
    else:
        args.extend(["-map", "0:a:0?"])

    args.extend(["-c", "copy", "-dn", str(output_path)])
    return args


def build_log_path(output_path: Path) -> Path:
    return output_path.with_suffix(output_path.suffix + ".ffmpeg.log")


def cleanup_partial_output(output_path: Path) -> None:
    output_path.unlink(missing_ok=True)


def cleanup_path(path: Path | None) -> None:
    if path is None:
        return
    path.unlink(missing_ok=True)


def load_log_text(path: Path | None) -> str:
    if not path or not path.exists():
        return ""
    try:
        return path.read_text("utf-8", errors="replace")
    except OSError:
        return ""


def is_stale_manifest_failure(log_text: str) -> bool:
    return any(marker in log_text for marker in STALE_MANIFEST_FAILURE_MARKERS)


def normalize_item_kind(value: str | None) -> str:
    return "episode" if clean_text(value).lower() == "episode" else "movie"


def parse_item_id_from_page(value: str) -> int | None:
    match = ITEM_PAGE_PATTERN.search(value)
    if not match:
        return None
    try:
        return int(match.group(1))
    except ValueError:
        return None


def parse_season_episode_from_page(value: str) -> tuple[int | None, int | None]:
    match = ITEM_EPISODE_PATTERN.search(value)
    if not match:
        return None, None
    try:
        return int(match.group(1)), int(match.group(2))
    except ValueError:
        return None, None


def resolve_request_media_context(
    request: PreparedItemRequest,
) -> tuple[str, int | None, int | None]:
    season_from_page, episode_from_page = parse_season_episode_from_page(request.page)
    season_number = request.season_number if request.season_number is not None else season_from_page
    episode_number = request.episode_number if request.episode_number is not None else episode_from_page

    kind = normalize_item_kind(request.kind)
    if kind != "episode" and season_number is not None and episode_number is not None:
        if season_number > 0 or episode_number > 1:
            kind = "episode"

    return kind, season_number, episode_number


def choose_display_label(request: PreparedItemRequest) -> str:
    if clean_text(request.queue_label):
        return clean_text(request.queue_label)

    kind, season_number, episode_number = resolve_request_media_context(request)
    if kind == "episode":
        show_title = clean_text(request.show_title or request.title)
        season = season_number if season_number is not None else 0
        episode = episode_number if episode_number is not None else 0
        code = f"S{season:02d}E{episode:02d}"
        episode_title = clean_text(request.episode_title)
        if episode_title:
            return f"{show_title} · {code} · {episode_title}"
        return f"{show_title} · {code}"

    title = clean_text(request.title)
    subtitle = clean_text(request.subtitle)
    year = clean_text(request.year)
    chunks = [title]
    if subtitle and subtitle.lower() != title.lower():
        chunks.append(subtitle)
    if year:
        chunks.append(year)
    return " · ".join(chunk for chunk in chunks if chunk) or request.page


def build_movie_base_name(request: PreparedItemRequest) -> str:
    title = clean_text(request.title)
    subtitle = clean_text(request.subtitle)
    if title and subtitle and subtitle.lower() != title.lower():
        return f"{title} - {subtitle}"
    return title or sanitize_file_name(request.page)


def build_movie_output_path(request: PreparedItemRequest, output_dir: Path) -> Path:
    base_name = sanitize_file_name(build_movie_base_name(request))
    year = clean_text(request.year)
    folder_name = f"{base_name} ({year})" if year else base_name
    file_name = f"{base_name} ({year})" if year else base_name
    return output_dir / sanitize_file_name(folder_name) / f"{sanitize_file_name(file_name)}.mkv"


def build_episode_output_path(request: PreparedItemRequest, output_dir: Path) -> Path:
    show_title = sanitize_file_name(clean_text(request.show_title or request.title) or "Show")
    _, resolved_season_number, resolved_episode_number = resolve_request_media_context(request)
    season_number = resolved_season_number if resolved_season_number is not None else 0
    episode_number = resolved_episode_number if resolved_episode_number is not None else 0
    episode_title = clean_text(request.episode_title)
    base_name = f"{show_title} - S{season_number:02d}E{episode_number:02d}"
    if episode_title:
        base_name = f"{base_name} - {sanitize_file_name(episode_title)}"
    season_dir = output_dir / show_title / f"Season {season_number:02d}"
    return season_dir / f"{sanitize_file_name(base_name)}.mkv"


def resolve_output_path(
    request: PreparedItemRequest,
    output_dir: Path,
    reserved_paths: set[Path],
    *,
    existing_output_path: Path | None = None,
) -> Path:
    if request.output:
        path = Path(request.output).expanduser().resolve()
        path.parent.mkdir(parents=True, exist_ok=True)
        return path

    if existing_output_path is not None:
        existing_output_path.parent.mkdir(parents=True, exist_ok=True)
        return existing_output_path

    output_dir.mkdir(parents=True, exist_ok=True)
    kind, _, _ = resolve_request_media_context(request)
    candidate = (
        build_episode_output_path(request, output_dir)
        if kind == "episode"
        else build_movie_output_path(request, output_dir)
    )
    candidate = candidate.resolve()
    candidate.parent.mkdir(parents=True, exist_ok=True)

    if candidate not in reserved_paths:
        return candidate

    stem = candidate.stem
    suffix = candidate.suffix
    index = 2
    while True:
        alternative = candidate.with_name(f"{stem} ({index}){suffix}")
        if alternative not in reserved_paths:
            return alternative
        index += 1


def build_downloads_payload() -> list[dict[str, Any]]:
    DEFAULT_OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    items: list[dict[str, Any]] = []
    for file_path in sorted(DEFAULT_OUTPUT_DIR.rglob("*.mkv"), key=lambda entry: entry.stat().st_mtime, reverse=True):
        stat = file_path.stat()
        items.append(
            {
                "name": file_path.name,
                "path": str(file_path),
                "relative_path": str(file_path.relative_to(DEFAULT_OUTPUT_DIR)),
                "size": format_bytes(stat.st_size),
                "modified_at": stat.st_mtime,
            }
        )
    return items


def unique_strings(values: list[str] | Any) -> list[str]:
    seen: set[str] = set()
    result: list[str] = []
    for value in values:
        if not value or value in seen:
            continue
        seen.add(value)
        result.append(value)
    return result


class WorkerManager:
    def __init__(self, config: WorkerConfig) -> None:
        self.config = config
        self.jobs: dict[str, JobState] = {}
        self.ui_clients: set[WebSocket] = set()
        self.started_at = time.time()
        self.queue_paused = True
        self.max_concurrent_downloads = DEFAULT_MAX_CONCURRENT_DOWNLOADS
        self.dispatch_lock = asyncio.Lock()
        DEFAULT_OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
        DEFAULT_JOBS_DIR.mkdir(parents=True, exist_ok=True)
        self.auto_sync = AutoSyncManager(
            enabled=config.auto_sync_enabled,
            source_dir=config.sync_source_dir,
            service_type=config.sync_service_type,
            settle_delay_seconds=config.sync_settle_delay_seconds,
            poll_interval_seconds=config.sync_poll_interval_seconds,
            rsync_executable=config.rsync_executable,
            ssh_connect_timeout_seconds=config.sync_connect_timeout_seconds,
            retry_backoff_seconds=config.sync_retry_backoff_seconds,
        )

    async def start(self) -> None:
        await self.auto_sync.start()

    async def stop(self) -> None:
        await self.auto_sync.stop()

    def running_item_count(self) -> int:
        return sum(
            1
            for job in self.jobs.values()
            for item in job.items
            if item.task is not None and not item.task.done()
        )

    def queued_item_count(self) -> int:
        return sum(
            1
            for job in self.jobs.values()
            for item in job.items
            if item.status == "queued" and (item.task is None or item.task.done())
        )

    def runtime_payload(self) -> dict[str, Any]:
        active_jobs = [job for job in self.jobs.values() if job.status not in {"completed", "failed", "stopped"}]
        needs_source_count = sum(
            1
            for job in self.jobs.values()
            for item in job.items
            if item.status == "needs_source_tab"
        )
        return {
            "worker": {
                "host": self.config.host,
                "port": self.config.port,
                "started_at": self.started_at,
                "downloads_dir": str(DEFAULT_OUTPUT_DIR),
            },
            "queue": {
                "paused": self.queue_paused,
                "running": self.running_item_count(),
                "queued": self.queued_item_count(),
                "max_concurrent_downloads": self.max_concurrent_downloads,
            },
            "jobs": {
                "total": len(self.jobs),
                "active": len(active_jobs),
                "needs_source_tab": needs_source_count,
            },
            "storage": summarize_paths(
                {
                    "downloads": DEFAULT_OUTPUT_DIR,
                    "runtime": PROJECT_ROOT / ".runtime",
                    "worker_jobs": DEFAULT_JOBS_DIR,
                    "ui_jobs": DEFAULT_UI_JOBS_DIR,
                    "ui_inspect": DEFAULT_UI_INSPECT_DIR,
                    "comet_profile": DEFAULT_COMET_PROFILE_DIR,
                    "mobile_hls": DEFAULT_MOBILE_HLS_DIR,
                    "mobile_vod": DEFAULT_MOBILE_VOD_DIR,
                }
            ),
            "sync": self.auto_sync.snapshot(),
        }

    def metadata_from_request(self, request: PreparedItemRequest) -> dict[str, Any]:
        item_id = request.item_id if request.item_id is not None else parse_item_id_from_page(request.page)
        kind, season_number, episode_number = resolve_request_media_context(request)
        return {
            "page": request.page,
            "item_id": item_id,
            "title": clean_text(request.title),
            "subtitle": clean_text(request.subtitle) or None,
            "full_title": clean_text(request.full_title) or None,
            "queue_label": clean_text(request.queue_label) or None,
            "year": clean_text(request.year) or None,
            "duration": clean_text(request.duration) or None,
            "poster": clean_text(request.poster) or None,
            "kind": kind,
            "show_title": clean_text(request.show_title or request.title) or None if kind == "episode" else None,
            "season_number": season_number if kind == "episode" else None,
            "episode_number": episode_number if kind == "episode" else None,
            "episode_title": clean_text(request.episode_title) or None if kind == "episode" else None,
            "audio_tracks": list(request.audio_tracks or []),
            "audio_label": clean_text(request.audio_label) or None,
        }

    def all_reserved_output_paths(self, exclude_item: JobItemState | None = None) -> set[Path]:
        reserved: set[Path] = set()
        for job in self.jobs.values():
            for item in job.items:
                if item is exclude_item or item.output_path is None:
                    continue
                reserved.add(item.output_path)
        return reserved

    def build_prepared_download(
        self,
        request: PreparedItemRequest,
        *,
        existing_output_path: Path | None = None,
        exclude_item: JobItemState | None = None,
    ) -> PreparedDownload:
        if not is_http_url(request.page):
            raise HTTPException(status_code=400, detail="Expected a full https://kino.pub/item/view/... URL.")

        manifest_url = clean_text(request.manifest_url)
        if not is_http_url(manifest_url):
            raise HTTPException(status_code=400, detail="Prepared item is missing a valid manifest_url.")

        reserved_paths = self.all_reserved_output_paths(exclude_item=exclude_item)
        output_path = resolve_output_path(
            request,
            DEFAULT_OUTPUT_DIR,
            reserved_paths,
            existing_output_path=existing_output_path,
        )
        if output_path.exists() and existing_output_path is None:
            raise HTTPException(status_code=409, detail=f"Output file already exists: {output_path}")

        request_headers = {
            str(key): str(value)
            for key, value in (request.request_headers or {}).items()
            if clean_text(key) and clean_text(value)
        }
        selected_audio_label = clean_text(request.audio_label) or None
        resolved_audio_index = resolve_manifest_audio_stream_index(
            manifest_url=manifest_url,
            page_url=request.page,
            observed_headers=request_headers,
            selected_audio_label=selected_audio_label,
            fallback_index=request.selected_audio_index,
        )

        return PreparedDownload(
            manifest_url=manifest_url,
            request_headers=request_headers,
            page_url=request.page,
            output_path=output_path,
            selected_audio_index=resolved_audio_index,
            selected_audio_label=selected_audio_label,
            metadata=self.metadata_from_request(request),
        )

    def build_job_excerpt(self, job: JobState) -> str:
        lines = list(job.session_lines)[-36:]
        for item in job.items:
            if not item.recent_lines:
                continue
            lines.append(f"[{item.display_label}]")
            lines.extend(list(item.recent_lines)[-6:])
        return "\n".join(lines[-72:]).strip()

    def build_item_payload(self, item: JobItemState) -> dict[str, Any]:
        metadata = item.prepared.metadata
        progress = item.progress.to_payload(item.display_label)
        return {
            "id": item.id,
            "page": metadata.get("page"),
            "item_id": metadata.get("item_id"),
            "label": item.display_label,
            "title": metadata.get("title"),
            "subtitle": metadata.get("subtitle"),
            "full_title": metadata.get("full_title"),
            "queue_label": metadata.get("queue_label"),
            "year": metadata.get("year"),
            "duration": metadata.get("duration"),
            "poster": metadata.get("poster"),
            "kind": metadata.get("kind"),
            "show_title": metadata.get("show_title"),
            "season_number": metadata.get("season_number"),
            "episode_number": metadata.get("episode_number"),
            "episode_title": metadata.get("episode_title"),
            "audio_tracks": list(metadata.get("audio_tracks") or []),
            "audio_label": metadata.get("audio_label"),
            "selected_audio_index": item.prepared.selected_audio_index,
            "selected_audio_label": item.prepared.selected_audio_label,
            "status": item.status,
            "error": item.error,
            "output_path": str(item.output_path) if item.output_path else None,
            "log_path": str(item.log_path) if item.log_path else None,
            "progress": progress,
            "recent_log": "\n".join(item.recent_lines),
        }

    def build_job_payload(self, job: JobState) -> dict[str, Any]:
        progress_items = [item.progress.to_payload(item.display_label) for item in job.items]
        overall_values: list[float] = []
        for item in job.items:
            if item.status == "completed":
                overall_values.append(1.0)
                continue
            percent = item.progress.percent()
            overall_values.append(percent if percent is not None else 0.0)
        overall_percent = sum(overall_values) / len(overall_values) if overall_values else None
        outputs = [str(item.output_path) for item in job.items if item.output_path]
        return {
            "id": job.id,
            "status": job.status,
            "created_at": job.created_at,
            "finished_at": job.finished_at,
            "error": job.error,
            "stop_requested": job.stop_requested,
            "items": [self.build_item_payload(item) for item in job.items],
            "outputs": outputs,
            "progress_items": progress_items,
            "overall_progress": {
                "percent": overall_percent,
                "percent_label": f"{round(overall_percent * 100)}%" if overall_percent is not None else None,
                "determinate": overall_percent is not None,
            }
            if overall_percent is not None
            else None,
            "log_excerpt": self.build_job_excerpt(job),
        }

    def snapshot_payload(self) -> dict[str, Any]:
        jobs = sorted(self.jobs.values(), key=lambda job: job.created_at, reverse=True)
        return {
            "type": "snapshot",
            "runtime": self.runtime_payload(),
            "jobs": [self.build_job_payload(job) for job in jobs],
            "downloads": build_downloads_payload(),
        }

    async def broadcast_snapshot(self) -> None:
        if not self.ui_clients:
            return
        payload = self.snapshot_payload()
        stale: list[WebSocket] = []
        for websocket in list(self.ui_clients):
            try:
                await websocket.send_json(payload)
            except RuntimeError:
                stale.append(websocket)
        for websocket in stale:
            self.ui_clients.discard(websocket)

    async def register_ui(self, websocket: WebSocket) -> None:
        await websocket.accept()
        self.ui_clients.add(websocket)
        await websocket.send_json(self.snapshot_payload())

    async def unregister_ui(self, websocket: WebSocket) -> None:
        self.ui_clients.discard(websocket)

    def log_event(self, job: JobState, message: str, *, item: JobItemState | None = None) -> None:
        timestamp = time.strftime("%H:%M:%S")
        line = f"[{timestamp}] {message}"
        job.session_lines.append(line)
        if item is not None:
            item.recent_lines.append(line)

    def refresh_job_state(self, job: JobState) -> None:
        statuses = [item.status for item in job.items]
        active = {"queued", "downloading", "retrying"}
        if any(status in active for status in statuses):
            if any(status in {"downloading", "retrying"} for status in statuses):
                job.status = "downloading"
            else:
                job.status = "queued"
            job.finished_at = None
        elif all(status == "completed" for status in statuses):
            job.status = "completed"
            job.finished_at = time.time()
        elif job.stop_requested or all(status == "stopped" for status in statuses):
            job.status = "stopped"
            job.finished_at = time.time()
        elif any(status == "needs_source_tab" for status in statuses):
            job.status = "needs_source_tab"
            job.finished_at = None
        elif any(status == "failed" for status in statuses):
            job.status = "failed"
            job.finished_at = time.time()
        else:
            job.status = "queued"
            job.finished_at = None

        errors = unique_strings(item.error for item in job.items if item.error)
        job.error = "; ".join(errors) if errors else None

    def refresh_all_job_states(self) -> None:
        for job in self.jobs.values():
            self.refresh_job_state(job)

    def schedule_item(self, job: JobState, item: JobItemState) -> None:
        if item.task is not None and not item.task.done():
            return
        item.task = asyncio.create_task(self.run_item_download(job, item), name=f"download-item-{item.id}")

    def next_queued_item(self) -> tuple[JobState, JobItemState] | None:
        ordered_jobs = sorted(self.jobs.values(), key=lambda entry: entry.created_at)
        for job in ordered_jobs:
            if job.stop_requested or job.status in {"completed", "failed", "stopped"}:
                continue
            for item in job.items:
                if item.status != "queued":
                    continue
                if item.task is not None and not item.task.done():
                    continue
                return job, item
        return None

    async def dispatch_queue(self) -> None:
        async with self.dispatch_lock:
            if self.queue_paused:
                self.refresh_all_job_states()
                return

            while self.running_item_count() < self.max_concurrent_downloads:
                next_entry = self.next_queued_item()
                if next_entry is None:
                    break
                job, item = next_entry
                self.schedule_item(job, item)
                self.log_event(job, f"Started from queue: {item.display_label}", item=item)
                self.refresh_job_state(job)

            self.refresh_all_job_states()

    async def create_job(self, request: CreateJobRequest) -> JobState:
        if request.timeout <= 0:
            raise HTTPException(status_code=400, detail="timeout must be a positive number.")

        items: list[JobItemState] = []
        for prepared_item in request.items:
            prepared = self.build_prepared_download(prepared_item)
            item = JobItemState(
                id=f"item-{uuid4().hex}",
                request=prepared_item,
                prepared=prepared,
                output_path=prepared.output_path,
            )
            items.append(item)

        job = JobState(
            id=f"job-{uuid4().hex}",
            created_at=time.time(),
            timeout=request.timeout,
            items=items,
            status="queued",
        )
        self.jobs[job.id] = job
        self.log_event(job, f"Queued {len(job.items)} item(s).")
        self.refresh_job_state(job)
        await self.dispatch_queue()
        await self.broadcast_snapshot()
        return job

    async def stop_job(self, job_id: str) -> JobState:
        job = self.jobs.get(job_id)
        if job is None:
            raise HTTPException(status_code=404, detail="Job not found.")

        if job.status in {"completed", "failed", "stopped"}:
            return job

        job.stop_requested = True
        self.log_event(job, "Stop requested.")
        for item in job.items:
            if item.status not in {"completed", "failed", "stopped"}:
                cleanup_partial_output(item.output_path)
                cleanup_path(item.log_path)
            if item.process is not None:
                item.process.terminate()
            elif item.status not in {"completed", "failed", "stopped"}:
                item.status = "stopped"
                item.error = "Stopped by user."
        self.refresh_job_state(job)
        await self.dispatch_queue()
        await self.broadcast_snapshot()
        return job

    async def pause_queue(self) -> dict[str, Any]:
        self.queue_paused = True
        self.refresh_all_job_states()
        await self.broadcast_snapshot()
        return self.runtime_payload()

    async def resume_queue(self) -> dict[str, Any]:
        self.queue_paused = False
        await self.dispatch_queue()
        await self.broadcast_snapshot()
        return self.runtime_payload()

    async def resume_item(self, job_id: str, item_id: str, payload: PreparedItemRequest) -> JobState:
        job = self.jobs.get(job_id)
        if job is None:
            raise HTTPException(status_code=404, detail="Job not found.")

        item = next((entry for entry in job.items if entry.id == item_id), None)
        if item is None:
            raise HTTPException(status_code=404, detail="Job item not found.")

        if item.status not in {"needs_source_tab", "failed"}:
            raise HTTPException(status_code=409, detail="This item is not resumable right now.")

        existing_item_id = item.prepared.metadata.get("item_id")
        new_item_id = payload.item_id if payload.item_id is not None else parse_item_id_from_page(payload.page)
        if existing_item_id is not None and new_item_id is not None and int(existing_item_id) != int(new_item_id):
            raise HTTPException(status_code=409, detail="The current page does not match the queued item.")

        prepared = self.build_prepared_download(
            payload,
            existing_output_path=item.output_path,
            exclude_item=item,
        )
        cleanup_partial_output(prepared.output_path)

        item.request = payload
        item.prepared = prepared
        item.output_path = prepared.output_path
        item.status = "queued"
        item.error = None
        item.log_path = None
        item.progress = ProgressState()
        item.recent_lines.clear()
        item.attempt = 0

        job.stop_requested = False
        job.finished_at = None
        self.log_event(job, f"Resumed {item.display_label} from the current Kino.pub page.", item=item)
        self.refresh_job_state(job)
        await self.dispatch_queue()
        await self.broadcast_snapshot()
        return job

    async def run_item_download(self, job: JobState, item: JobItemState) -> None:
        try:
            for attempt in range(1, DEFAULT_DOWNLOAD_ATTEMPTS + 1):
                if job.stop_requested:
                    raise JobStoppedError()

                item.attempt = attempt
                try:
                    await self.run_download_attempt(job, item, attempt)
                    return
                except JobStoppedError:
                    item.status = "stopped"
                    item.error = "Stopped by user."
                    raise
                except Exception as exc:
                    item.error = str(exc)
                    log_text = load_log_text(item.log_path)
                    cleanup_partial_output(item.output_path)

                    if job.stop_requested:
                        item.status = "stopped"
                        item.error = "Stopped by user."
                        raise JobStoppedError() from exc

                    if is_stale_manifest_failure(log_text):
                        item.status = "needs_source_tab"
                        item.error = (
                            "This download needs a fresh manifest from the current Kino.pub page. "
                            "Reopen the item and resume it from the extension."
                        )
                        self.log_event(job, f"{item.display_label} needs a fresh source tab.", item=item)
                        await self.broadcast_snapshot()
                        return

                    if attempt < DEFAULT_DOWNLOAD_ATTEMPTS:
                        item.status = "retrying"
                        self.log_event(
                            job,
                            f"Retrying {item.display_label} ({attempt + 1}/{DEFAULT_DOWNLOAD_ATTEMPTS}).",
                            item=item,
                        )
                        await self.broadcast_snapshot()
                        continue

                    item.status = "failed"
                    self.log_event(job, f"{item.display_label} failed: {exc}", item=item)
                    await self.broadcast_snapshot()
                    return
        except JobStoppedError:
            pass
        finally:
            item.task = None
            self.refresh_job_state(job)
            await self.dispatch_queue()
            await self.broadcast_snapshot()

    async def run_download_attempt(self, job: JobState, item: JobItemState, attempt: int) -> None:
        prepared = item.prepared
        if item.output_path is None:
            raise RuntimeError("Prepared output path is missing.")
        if job.stop_requested:
            raise JobStoppedError()

        headers = build_request_headers(prepared.page_url, prepared.request_headers)
        headers_block = build_headers_block(headers)
        ffmpeg_args = build_ffmpeg_args(
            manifest_url=prepared.manifest_url,
            output_path=prepared.output_path,
            headers_block=headers_block,
            selected_audio_index=prepared.selected_audio_index,
        )

        item.status = "downloading"
        item.progress = ProgressState()
        item.recent_lines.clear()
        item.log_path = build_log_path(prepared.output_path)
        item.log_path.parent.mkdir(parents=True, exist_ok=True)
        self.log_event(job, f"Started ffmpeg for {item.display_label}", item=item)
        await self.broadcast_snapshot()

        process = await asyncio.create_subprocess_exec(
            "ffmpeg",
            *ffmpeg_args,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
        )
        item.process = process

        try:
            with item.log_path.open("w", encoding="utf-8") as log_handle:
                while True:
                    line = await process.stdout.readline() if process.stdout is not None else b""
                    if not line:
                        break
                    text = line.decode("utf-8", errors="replace").rstrip()
                    log_handle.write(text + "\n")
                    log_handle.flush()
                    if text:
                        item.recent_lines.append(text)
                    changed = item.progress.apply_line(text)
                    should_broadcast = changed and (time.time() - item.progress.last_emit_at) >= 0.5
                    if should_broadcast:
                        item.progress.last_emit_at = time.time()
                        await self.broadcast_snapshot()

            return_code = await process.wait()
        finally:
            item.process = None

        if job.stop_requested:
            raise JobStoppedError()

        if return_code != 0:
            raise RuntimeError(f"ffmpeg exited with code {return_code}.")

        item.progress.mark_complete()
        item.status = "completed"
        item.error = None
        self.log_event(job, f"Completed {item.display_label}", item=item)
        await self.broadcast_snapshot()


CONFIG = load_worker_config()
MANAGER = WorkerManager(CONFIG)
APP = FastAPI(title="Kinopub Download Worker")
APP.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)


@APP.get("/health")
async def health() -> dict[str, Any]:
    return {
        "ok": True,
        "time": time.time(),
        "downloads_dir": str(DEFAULT_OUTPUT_DIR),
        "sync": MANAGER.auto_sync.snapshot(),
    }


@APP.get("/runtime")
async def runtime() -> dict[str, Any]:
    return MANAGER.runtime_payload()


@APP.post("/queue/pause")
async def pause_queue() -> dict[str, Any]:
    runtime_payload = await MANAGER.pause_queue()
    return {"runtime": runtime_payload}


@APP.post("/queue/resume")
async def resume_queue() -> dict[str, Any]:
    runtime_payload = await MANAGER.resume_queue()
    return {"runtime": runtime_payload}


@APP.get("/jobs")
async def jobs() -> dict[str, Any]:
    ordered_jobs = sorted(MANAGER.jobs.values(), key=lambda job: job.created_at, reverse=True)
    return {"jobs": [MANAGER.build_job_payload(job) for job in ordered_jobs]}


@APP.get("/jobs/{job_id}")
async def job_detail(job_id: str) -> dict[str, Any]:
    job = MANAGER.jobs.get(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="Job not found.")
    return MANAGER.build_job_payload(job)


@APP.post("/jobs")
async def create_job(payload: CreateJobRequest) -> dict[str, Any]:
    job = await MANAGER.create_job(payload)
    return {"job": MANAGER.build_job_payload(job)}


@APP.post("/jobs/{job_id}/stop")
async def stop_job(job_id: str) -> dict[str, Any]:
    job = await MANAGER.stop_job(job_id)
    return {"job": MANAGER.build_job_payload(job)}


@APP.post("/jobs/{job_id}/items/{item_id}/resume")
async def resume_job_item(job_id: str, item_id: str, payload: PreparedItemRequest) -> dict[str, Any]:
    job = await MANAGER.resume_item(job_id, item_id, payload)
    return {"job": MANAGER.build_job_payload(job)}


@APP.get("/downloads")
async def downloads() -> dict[str, Any]:
    return {"downloads": build_downloads_payload()}


@APP.websocket("/ws/ui")
async def ui_socket(websocket: WebSocket) -> None:
    await MANAGER.register_ui(websocket)
    try:
        while True:
            await websocket.receive_text()
    except WebSocketDisconnect:
        await MANAGER.unregister_ui(websocket)


def can_connect(host: str, port: int) -> bool:
    try:
        with socket_connection(host, port, timeout=0.4):
            return True
    except OSError:
        return False


class socket_connection:
    def __init__(self, host: str, port: int, timeout: float) -> None:
        import socket

        self.socket = socket.create_connection((host, port), timeout=timeout)

    def __enter__(self) -> Any:
        return self.socket

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.socket.close()


def build_extension(output_dir: Path) -> tuple[Path, Path]:
    if not EXTENSION_DIR.exists():
        raise RuntimeError(f"Extension directory does not exist: {EXTENSION_DIR}")

    manifest_path = EXTENSION_DIR / "manifest.json"
    if not manifest_path.exists():
        raise RuntimeError(f"Extension manifest was not found: {manifest_path}")

    output_dir.mkdir(parents=True, exist_ok=True)
    unpacked_dir = output_dir / "kinopub-downloader-extension"
    zip_path = output_dir / "kinopub-downloader-extension.zip"

    if unpacked_dir.exists():
        shutil.rmtree(unpacked_dir)
    shutil.copytree(
        EXTENSION_DIR,
        unpacked_dir,
        ignore=shutil.ignore_patterns(".DS_Store", "*.map"),
    )

    if zip_path.exists():
        zip_path.unlink()

    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for path in sorted(unpacked_dir.rglob("*")):
            if path.is_dir():
                continue
            archive.write(path, path.relative_to(unpacked_dir))

    return unpacked_dir, zip_path


def parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Kinopub download worker")
    parser.add_argument("command", nargs="?", default="serve", choices=["serve", "build-extension", "cleanup-runtime"])
    parser.add_argument("--host", default=None)
    parser.add_argument("--port", type=int, default=None)
    parser.add_argument("--output-dir", default=None)
    return parser.parse_args(argv)


def run_server(host: str, port: int) -> None:
    if can_connect(host, port):
        raise RuntimeError(f"Port {port} is already in use on {host}.")
    MANAGER.config = MANAGER.config.model_copy(update={"host": host, "port": port})
    uvicorn.run(APP, host=host, port=port, log_level="info")


def cleanup_runtime_artifacts() -> CleanupReport:
    from runtime_cleanup import cleanup_directory_children

    report = CleanupReport(scope="download-worker-runtime")
    cleanup_directory_children(DEFAULT_UI_JOBS_DIR, report=report, kind="ui-job", delete_hidden=True)
    cleanup_directory_children(DEFAULT_UI_INSPECT_DIR, report=report, kind="ui-inspect", delete_hidden=True)
    cleanup_directory_children(DEFAULT_COMET_PROFILE_DIR, report=report, kind="comet-profile", delete_hidden=True)
    cleanup_directory_children(DEFAULT_MOBILE_HLS_DIR, report=report, kind="mobile-hls", older_than_seconds=60 * 60, delete_hidden=True)
    cleanup_directory_children(
        DEFAULT_MOBILE_VOD_DIR,
        report=report,
        kind="mobile-vod",
        older_than_seconds=60 * 60 * 24,
        delete_hidden=True,
    )
    return report.finish()


@APP.on_event("startup")
async def app_startup() -> None:
    await MANAGER.start()


@APP.on_event("shutdown")
async def app_shutdown() -> None:
    await MANAGER.stop()


def main() -> None:
    args = parse_args(sys.argv[1:])
    if args.command == "build-extension":
        output_dir = Path(args.output_dir).expanduser().resolve() if args.output_dir else DEFAULT_DIST_DIR
        unpacked_dir, zip_path = build_extension(output_dir)
        print(f"Unpacked extension: {unpacked_dir}")
        print(f"Packaged extension: {zip_path}")
        return
    if args.command == "cleanup-runtime":
        print(json.dumps(cleanup_runtime_artifacts().to_payload(), ensure_ascii=False, indent=2))
        return

    host = args.host or CONFIG.host
    port = args.port or CONFIG.port
    run_server(host, port)


if __name__ == "__main__":
    main()
