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


PROJECT_ROOT = Path(__file__).resolve().parent
CONFIG_DIR = PROJECT_ROOT / "config"
EXTENSION_DIR = PROJECT_ROOT / "extension"
DEFAULT_OUTPUT_DIR = PROJECT_ROOT / "downloads"
DEFAULT_RUNTIME_DIR = PROJECT_ROOT / ".runtime" / "worker"
DEFAULT_JOBS_DIR = DEFAULT_RUNTIME_DIR / "jobs"
DEFAULT_CONFIG_PATH = CONFIG_DIR / "worker.json"
DEFAULT_DIST_DIR = PROJECT_ROOT / "dist"

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8766
DEFAULT_TIMEOUT_MS = 180_000
DEFAULT_DOWNLOAD_ATTEMPTS = 2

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


class WorkerConfig(BaseModel):
    host: str = DEFAULT_HOST
    port: int = DEFAULT_PORT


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


def split_hls_attribute_list(value: str) -> list[str]:
    parts: list[str] = []
    current: list[str] = []
    quoted = False

    for char in value:
        if char == '"':
            quoted = not quoted
            current.append(char)
            continue
        if char == "," and not quoted:
            part = "".join(current).strip()
            if part:
                parts.append(part)
            current = []
            continue
        current.append(char)

    part = "".join(current).strip()
    if part:
        parts.append(part)
    return parts


def parse_hls_attribute_list(value: str) -> tuple[dict[str, str], list[str]]:
    attrs: dict[str, str] = {}
    order: list[str] = []
    for part in split_hls_attribute_list(value):
        if "=" not in part:
            continue
        key, raw_value = part.split("=", 1)
        key = key.strip().upper()
        if not key:
            continue
        parsed_value = raw_value.strip()
        if len(parsed_value) >= 2 and parsed_value[0] == '"' and parsed_value[-1] == '"':
            parsed_value = parsed_value[1:-1]
        attrs[key] = parsed_value
        order.append(key)
    return attrs, order


def quote_hls_attribute(value: str) -> str:
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


def format_hls_attribute_list(attrs: dict[str, str], order: list[str]) -> str:
    keys = list(dict.fromkeys([*order, *attrs.keys()]))
    parts: list[str] = []
    for key in keys:
        if key not in attrs:
            continue
        value = attrs[key]
        if key in {"DEFAULT", "AUTOSELECT", "FORCED"} or re.fullmatch(r"\d+(?:\.\d+)?", value):
            parts.append(f"{key}={value}")
        else:
            parts.append(f"{key}={quote_hls_attribute(value)}")
    return ",".join(parts)


def normalize_audio_match_text(value: str | None) -> str:
    text = clean_text(value).lower()
    replacements = {
        "english": "en",
        "eng": "en",
        "английский": "en",
        "английская": "en",
        "англ": "en",
        "russian": "ru",
        "rus": "ru",
        "русский": "ru",
        "русская": "ru",
        "рус": "ru",
        "original": "orig",
        "оригинал": "orig",
    }
    for source, replacement in replacements.items():
        text = re.sub(rf"\b{re.escape(source)}\b", replacement, text)
    text = re.sub(r"[\[\](){},;:/\\|._-]+", " ", text)
    text = re.sub(r"\s+", " ", text).strip()
    return text


def audio_menu_number(value: str | None) -> int | None:
    match = re.match(r"^\s*0*(\d+)[.)]\s+", clean_text(value))
    return int(match.group(1)) if match else None


def strip_audio_menu_number(value: str | None) -> str:
    return re.sub(r"^\s*0*\d+[.)]\s+", "", clean_text(value)).strip()


def audio_match_candidates(attrs: dict[str, str]) -> list[str]:
    name = clean_text(attrs.get("NAME"))
    language = clean_text(attrs.get("LANGUAGE"))
    group_id = clean_text(attrs.get("GROUP-ID"))
    candidates = [
        name,
        language,
        group_id,
        " ".join(part for part in [name, language] if part),
        f"{name} [{language}]" if name and language else "",
        f"{name} ({language})" if name and language else "",
    ]
    return unique_strings(candidates)


def audio_rendition_score(attrs: dict[str, str], selected_audio_label: str) -> int:
    requested = normalize_audio_match_text(selected_audio_label)
    requested_without_number = normalize_audio_match_text(strip_audio_menu_number(selected_audio_label))
    if not requested:
        return 0

    normalized_candidates = [normalize_audio_match_text(candidate) for candidate in audio_match_candidates(attrs)]
    if requested in normalized_candidates:
        return 120

    normalized_candidates_without_numbers = [
        normalize_audio_match_text(strip_audio_menu_number(candidate))
        for candidate in audio_match_candidates(attrs)
    ]
    if requested_without_number and requested_without_number in normalized_candidates_without_numbers:
        return 90

    combined = normalize_audio_match_text(" ".join(audio_match_candidates(attrs)))
    combined_without_numbers = normalize_audio_match_text(strip_audio_menu_number(combined))
    requested_tokens = [token for token in requested_without_number.split(" ") if token]
    if requested_tokens and all(token in combined.split(" ") for token in requested_tokens):
        return 80
    if requested_tokens and all(token in combined_without_numbers.split(" ") for token in requested_tokens):
        return 70

    if combined and (requested in combined or combined in requested):
        return 60
    if requested_without_number and combined_without_numbers and (
        requested_without_number in combined_without_numbers or combined_without_numbers in requested_without_number
    ):
        return 50

    return 0


def hls_tag_name(line: str) -> str:
    return line.split(":", 1)[0].strip().upper()


def absolutize_hls_uri(master_url: str, uri: str) -> str:
    return urllib.parse.urljoin(master_url, uri)


def absolutize_tag_uri(line: str, master_url: str) -> str:
    if ":" not in line or "URI=" not in line:
        return line
    tag, raw_attrs = line.split(":", 1)
    attrs, order = parse_hls_attribute_list(raw_attrs)
    if "URI" not in attrs:
        return line
    attrs["URI"] = absolutize_hls_uri(master_url, attrs["URI"])
    return f"{tag}:{format_hls_attribute_list(attrs, order)}"


def fetch_text_url(url: str, headers: dict[str, str]) -> str:
    request = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(request, timeout=20) as response:
        data = response.read()
    return data.decode("utf-8", errors="replace")


def rewrite_hls_manifest_for_audio(
    manifest_url: str,
    headers: dict[str, str],
    selected_audio_label: str | None,
    selected_audio_index: int | None,
    work_dir: Path,
) -> tuple[str, int | None, str | None]:
    label = clean_text(selected_audio_label)
    if not label:
        return manifest_url, selected_audio_index, None
    if not manifest_url.lower().split("?", 1)[0].endswith(".m3u8"):
        if selected_audio_index is None:
            raise RuntimeError(f"Selected audio '{label}' cannot be mapped without an HLS manifest.")
        return manifest_url, selected_audio_index, None

    text = fetch_text_url(manifest_url, headers)
    lines = text.splitlines()
    audio_entries: list[tuple[int, dict[str, str], list[str], int]] = []

    for line_number, line in enumerate(lines):
        if hls_tag_name(line) != "#EXT-X-MEDIA" or ":" not in line:
            continue
        _tag, raw_attrs = line.split(":", 1)
        attrs, order = parse_hls_attribute_list(raw_attrs)
        if clean_text(attrs.get("TYPE")).upper() != "AUDIO":
            continue
        score = audio_rendition_score(attrs, label)
        audio_entries.append((line_number, attrs, order, score))

    if not audio_entries:
        if selected_audio_index is None:
            raise RuntimeError(f"Selected audio '{label}' cannot be mapped because the HLS manifest has no audio renditions.")
        return manifest_url, selected_audio_index, None

    scored_entries = [entry for entry in audio_entries if entry[3] > 0]
    if not scored_entries:
        available = ", ".join(
            candidate
            for _line_number, attrs, _order, _score in audio_entries
            for candidate in [clean_text(attrs.get("NAME")) or clean_text(attrs.get("LANGUAGE"))]
            if candidate
        )
        raise RuntimeError(
            f"Selected audio '{label}' was not found in the HLS manifest"
            + (f". Available manifest audio: {available}" if available else ".")
        )

    best_score = max(entry[3] for entry in scored_entries)
    best_entries = [entry for entry in scored_entries if entry[3] == best_score]
    selected_entry = best_entries[0]
    if len(best_entries) > 1:
        ordinal = audio_menu_number(label)
        if ordinal is not None and 1 <= ordinal <= len(audio_entries):
            ordinal_entry = audio_entries[ordinal - 1]
            if ordinal_entry[3] > 0:
                selected_entry = ordinal_entry
            else:
                raise RuntimeError(f"Selected audio '{label}' did not match manifest audio entry {ordinal}.")
        else:
            available = ", ".join(
                candidate
                for _line_number, attrs, _order, _score in audio_entries
                for candidate in [clean_text(attrs.get("NAME")) or clean_text(attrs.get("LANGUAGE"))]
                if candidate
            )
            raise RuntimeError(
                f"Selected audio '{label}' matched multiple HLS audio renditions"
                + (f": {available}" if available else ".")
            )

    selected_line_number, selected_attrs, selected_order, _score = selected_entry
    selected_group_id = clean_text(selected_attrs.get("GROUP-ID"))
    rewritten_lines: list[str] = []
    skip_next_uri = False

    for line_number, line in enumerate(lines):
        if not line.strip():
            rewritten_lines.append(line)
            continue

        if line.startswith("#"):
            if hls_tag_name(line) == "#EXT-X-I-FRAME-STREAM-INF":
                continue

            if hls_tag_name(line) == "#EXT-X-MEDIA" and ":" in line:
                tag, raw_attrs = line.split(":", 1)
                attrs, order = parse_hls_attribute_list(raw_attrs)
                media_type = clean_text(attrs.get("TYPE")).upper()
                if media_type == "SUBTITLES":
                    continue
                if media_type == "AUDIO":
                    if line_number != selected_line_number:
                        continue
                    attrs["DEFAULT"] = "YES"
                    attrs["AUTOSELECT"] = "YES"
                    if "URI" in attrs:
                        attrs["URI"] = absolutize_hls_uri(manifest_url, attrs["URI"])
                    rewritten_lines.append(f"{tag}:{format_hls_attribute_list(attrs, order)}")
                    continue

            if hls_tag_name(line) == "#EXT-X-STREAM-INF" and ":" in line:
                tag, raw_attrs = line.split(":", 1)
                attrs, order = parse_hls_attribute_list(raw_attrs)
                variant_audio_group = clean_text(attrs.get("AUDIO"))
                if selected_group_id and variant_audio_group and variant_audio_group != selected_group_id:
                    skip_next_uri = True
                    continue
                attrs.pop("SUBTITLES", None)
                rewritten_lines.append(f"{tag}:{format_hls_attribute_list(attrs, order)}")
                continue

            rewritten_lines.append(absolutize_tag_uri(line, manifest_url))
            continue

        if skip_next_uri:
            skip_next_uri = False
            continue

        rewritten_lines.append(absolutize_hls_uri(manifest_url, line.strip()))

    if selected_group_id:
        normalized_group = normalize_audio_match_text(selected_group_id)
        has_selected_group_variant = any(
            hls_tag_name(line) == "#EXT-X-STREAM-INF"
            and ":" in line
            and normalize_audio_match_text(parse_hls_attribute_list(line.split(":", 1)[1])[0].get("AUDIO")) == normalized_group
            for line in rewritten_lines
        )
        if not has_selected_group_variant:
            if selected_audio_index is None:
                raise RuntimeError(f"Selected audio '{label}' cannot be mapped to a playable HLS variant.")
            return manifest_url, selected_audio_index, None

    work_dir.mkdir(parents=True, exist_ok=True)
    rewritten_path = work_dir / f"selected-audio-{uuid4().hex}.m3u8"
    rewritten_path.write_text("\n".join(rewritten_lines) + "\n", encoding="utf-8")
    return str(rewritten_path), 0, f"Using HLS audio rendition: {label}"


def build_ffmpeg_args(
    manifest_url: str,
    output_path: Path,
    headers_block: str,
    selected_audio_index: int | None,
) -> list[str]:
    local_manifest = not is_http_url(manifest_url)
    args = [
        "-hide_banner",
        "-loglevel",
        "info",
        "-y",
    ]

    if local_manifest:
        args.extend([
            "-protocol_whitelist",
            "file,http,https,tcp,tls,crypto,data",
        ])
    else:
        args.extend(["-headers", headers_block])

    args.extend([
        "-i",
        manifest_url,
        "-map",
        "0:v:0",
    ])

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
        DEFAULT_OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
        DEFAULT_JOBS_DIR.mkdir(parents=True, exist_ok=True)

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
            "jobs": {
                "total": len(self.jobs),
                "active": len(active_jobs),
                "needs_source_tab": needs_source_count,
            },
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

        return PreparedDownload(
            manifest_url=manifest_url,
            request_headers=request_headers,
            page_url=request.page,
            output_path=output_path,
            selected_audio_index=request.selected_audio_index,
            selected_audio_label=clean_text(request.audio_label) or None,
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

    def schedule_item(self, job: JobState, item: JobItemState) -> None:
        if item.task is not None and not item.task.done():
            return
        item.task = asyncio.create_task(self.run_item_download(job, item), name=f"download-item-{item.id}")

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
        for item in job.items:
            self.schedule_item(job, item)
        self.refresh_job_state(job)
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
            if item.process is not None:
                item.process.terminate()
            elif item.status not in {"completed", "failed", "stopped"}:
                item.status = "stopped"
                item.error = "Stopped by user."
        self.refresh_job_state(job)
        await self.broadcast_snapshot()
        return job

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
        self.schedule_item(job, item)
        self.refresh_job_state(job)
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
            await self.broadcast_snapshot()

    async def run_download_attempt(self, job: JobState, item: JobItemState, attempt: int) -> None:
        prepared = item.prepared
        if item.output_path is None:
            raise RuntimeError("Prepared output path is missing.")
        if job.stop_requested:
            raise JobStoppedError()

        headers = build_request_headers(prepared.page_url, prepared.request_headers)
        headers_block = build_headers_block(headers)
        manifest_url, selected_audio_index, audio_note = rewrite_hls_manifest_for_audio(
            manifest_url=prepared.manifest_url,
            headers=headers,
            selected_audio_label=prepared.selected_audio_label,
            selected_audio_index=prepared.selected_audio_index,
            work_dir=DEFAULT_JOBS_DIR / job.id / item.id,
        )
        ffmpeg_args = build_ffmpeg_args(
            manifest_url=manifest_url,
            output_path=prepared.output_path,
            headers_block=headers_block,
            selected_audio_index=selected_audio_index,
        )

        item.status = "downloading"
        item.progress = ProgressState()
        item.recent_lines.clear()
        item.log_path = build_log_path(prepared.output_path)
        item.log_path.parent.mkdir(parents=True, exist_ok=True)
        if audio_note:
            self.log_event(job, audio_note, item=item)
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
    }


@APP.get("/runtime")
async def runtime() -> dict[str, Any]:
    return MANAGER.runtime_payload()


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
    parser.add_argument("command", nargs="?", default="serve", choices=["serve", "build-extension"])
    parser.add_argument("--host", default=None)
    parser.add_argument("--port", type=int, default=None)
    parser.add_argument("--output-dir", default=None)
    return parser.parse_args(argv)


def run_server(host: str, port: int) -> None:
    if can_connect(host, port):
        raise RuntimeError(f"Port {port} is already in use on {host}.")
    MANAGER.config = WorkerConfig(host=host, port=port)
    uvicorn.run(APP, host=host, port=port, log_level="info")


def main() -> None:
    args = parse_args(sys.argv[1:])
    if args.command == "build-extension":
        output_dir = Path(args.output_dir).expanduser().resolve() if args.output_dir else DEFAULT_DIST_DIR
        unpacked_dir, zip_path = build_extension(output_dir)
        print(f"Unpacked extension: {unpacked_dir}")
        print(f"Packaged extension: {zip_path}")
        return

    host = args.host or CONFIG.host
    port = args.port or CONFIG.port
    run_server(host, port)


if __name__ == "__main__":
    main()
