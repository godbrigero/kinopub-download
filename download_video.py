#!/usr/bin/env python3
"""Local download worker for the Kinopub Downloader extension."""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import os
import re
import shlex
import shutil
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from collections import deque
from concurrent.futures import FIRST_EXCEPTION, ThreadPoolExecutor, wait
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from uuid import uuid4

import uvicorn
from fastapi import FastAPI, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

import hls

VERSION = "0.2.0"
PROJECT_ROOT = Path(__file__).resolve().parent
EXTENSION_DIR = PROJECT_ROOT / "extension"
DEFAULT_OUTPUT_DIR = PROJECT_ROOT / "downloads"
DEFAULT_RUNTIME_DIR = PROJECT_ROOT / ".runtime" / "worker"
DEFAULT_CONFIG_PATH = PROJECT_ROOT / "config" / "worker.json"
DEFAULT_DIST_DIR = PROJECT_ROOT / "dist"

USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/143.0.0.0 Safari/537.36"
)
EXTENSION_ORIGIN_PATTERN = r"chrome-extension://[a-p]{32}"
LOCAL_HOSTS = {"127.0.0.1", "localhost"}
EXPIRED_LINK_STATUSES = {401, 403, 404, 410}
FETCH_ATTEMPTS = 5
MAX_LINK_REFRESHES = 4
BROADCAST_INTERVAL = 0.5
SPEED_WINDOW_SECONDS = 15.0
DISK_RESERVE_BYTES = 1_000_000_000
SIZE_SAMPLES = 5

ACTIVE = {"downloading", "finishing"}
PENDING = {"queued", "needs_link"} | ACTIVE
FINISHED = {"completed", "failed", "canceled"}


class WorkerConfig(BaseModel):
    host: str = "127.0.0.1"
    port: int = 8767
    max_parallel: int = Field(default=2, ge=1, le=5)
    connections: int = Field(default=3, ge=1, le=8)
    downloads_dir: str | None = None


class ItemRequest(BaseModel):
    page: str
    media_id: int
    manifest_url: str
    title: str
    item_id: int | None = None
    kind: str = "movie"
    original_title: str | None = None
    year: str | int | None = None
    season: int | None = None
    episode: int | None = None
    episode_title: str | None = None
    duration: float | None = None
    poster: str | None = None
    thumb: str | None = None
    quality: int | None = None
    audio: list[str] = Field(default_factory=list)
    subtitles: list[str] = Field(default_factory=list)


class QueueRequest(BaseModel):
    items: list[ItemRequest] = Field(min_length=1, max_length=1000)


class ProbeRequest(BaseModel):
    manifest_url: str
    measure: bool = False


class LinkRequest(BaseModel):
    manifest_url: str


class SettingsRequest(BaseModel):
    max_parallel: int = Field(ge=1, le=5)


class PathRequest(BaseModel):
    path: str
    action: str = "reveal"


class Canceled(Exception):
    pass


class LinkExpired(Exception):
    pass


class DownloadError(Exception):
    pass


# --------------------------------------------------------------------------- names


def clean_text(value: str | int | None) -> str:
    return re.sub(r"\s+", " ", str(value or "")).strip()


def safe_name(value: str, limit: int = 180) -> str:
    """File name that is valid everywhere and fits the 255-byte limit."""
    cleaned = clean_text(re.sub(r'[<>:"/\\|?*\x00-\x1F]', " ", value)).strip(". ")[:limit]
    while len(cleaned.encode("utf-8")) > 230:
        cleaned = cleaned[:-1]
    return cleaned.strip() or "video"


def episode_code(request: ItemRequest) -> str:
    return f"S{request.season or 0:02d}E{request.episode or 0:02d}"


def display_label(request: ItemRequest) -> str:
    title = clean_text(request.title)
    if request.kind == "episode":
        parts = [title, episode_code(request), clean_text(request.episode_title)]
    else:
        parts = [title, clean_text(request.original_title), clean_text(request.year)]
    return " · ".join(part for part in dict.fromkeys(parts) if part)


def output_path_for(request: ItemRequest, downloads_dir: Path) -> Path:
    title = clean_text(request.title)
    if request.kind == "episode":
        show = safe_name(title)
        name = f"{show} - {episode_code(request)}"
        if clean_text(request.episode_title):
            name += f" - {clean_text(request.episode_title)}"
        return downloads_dir / show / f"Season {request.season or 0:02d}" / f"{safe_name(name)}.mkv"

    original = clean_text(request.original_title)
    name = f"{title} - {original}" if original and original.lower() != title.lower() else title
    if clean_text(request.year):
        name += f" ({clean_text(request.year)})"
    return downloads_dir / safe_name(name) / f"{safe_name(name)}.mkv"


# --------------------------------------------------------------------------- network


def fetch(url: str, *, cancel: threading.Event | None = None, attempts: int = FETCH_ATTEMPTS) -> tuple[str, bytes]:
    """GET a URL, following redirects and retrying hiccups. Returns (final URL, body)."""
    if not url.lower().startswith(("https://", "http://")):
        raise DownloadError("Expected a web address.")
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": "*/*"})
    problem: Exception | None = None
    for attempt in range(attempts):
        if cancel is not None and cancel.is_set():
            raise Canceled()
        try:
            with urllib.request.urlopen(request, timeout=30) as response:
                return response.geturl(), response.read()
        except urllib.error.HTTPError as error:
            if error.code in EXPIRED_LINK_STATUSES:
                raise LinkExpired(f"The site answered {error.code}.") from error
            problem = error
        except Exception as error:  # timeouts, resets, short reads: all worth another try
            problem = error
        if attempt + 1 < attempts:
            delay = min(2**attempt, 15)
            if cancel is None:
                time.sleep(delay)
            elif cancel.wait(delay):
                raise Canceled()
    raise DownloadError(f"Network problem: {problem}") from problem


def fetch_text(url: str, **options: Any) -> tuple[str, str]:
    final_url, body = fetch(url, **options)
    return final_url, body.decode("utf-8", errors="replace")


def measure_bitrate(playlist: hls.MediaPlaylist) -> float | None:
    """Real bits per second, from the sizes of a few pieces spread over the video.

    The bitrate advertised by the site can be several times too high.
    """
    count = len(playlist.segments)
    picks = [playlist.segments[(2 * index + 1) * count // (2 * SIZE_SAMPLES)] for index in range(SIZE_SAMPLES)]

    def size(segment: hls.Segment) -> int:
        request = urllib.request.Request(segment.uri, method="HEAD", headers={"User-Agent": USER_AGENT})
        with urllib.request.urlopen(request, timeout=10) as response:
            return int(response.headers["Content-Length"])

    try:
        with ThreadPoolExecutor(SIZE_SAMPLES) as pool:
            total = sum(pool.map(size, picks))
        return total * 8 / sum(segment.duration for segment in picks)
    except (OSError, TypeError, ValueError, ZeroDivisionError):
        return None  # an estimate is nice to have, never a reason to stop


def probe_manifest(manifest_url: str, measure: bool = False) -> dict[str, Any]:
    """Describe what a stream offers. Measuring bitrates takes a few seconds more."""
    base_url, text = fetch_text(manifest_url, attempts=2)
    master = hls.parse_master(text, base_url)
    variants = master.qualities()
    audio = []
    for track in master.audio_for(variants[0]):
        entry = {"label": track.label, "language": track.language, "default": track.default}
        if all(entry["label"] != known["label"] for known in audio):
            audio.append(entry)

    def bitrate(variant: hls.Variant) -> float | None:
        try:
            final_url, media = fetch_text(variant.uri, attempts=1)
            return measure_bitrate(hls.parse_media(media, final_url))
        except (LinkExpired, DownloadError, hls.PlaylistError):
            return None

    bitrates: list[float | None] = [None] * len(variants)
    if measure:
        with ThreadPoolExecutor(len(variants)) as pool:
            bitrates = list(pool.map(bitrate, variants))
    languages: dict[str, int] = {}
    for track in master.subtitles:
        languages[track.language] = languages.get(track.language, 0) + 1
    return {
        "qualities": [
            {
                "quality": variant.quality,
                "width": variant.width,
                "height": variant.height,
                "bitrate": rate,
            }
            for variant, rate in zip(variants, bitrates)
        ],
        "audio": audio,
        "subtitles": [{"language": language, "count": count} for language, count in languages.items()],
    }


# --------------------------------------------------------------------------- queue item


@dataclass
class Item:
    id: str
    request: ItemRequest
    output: Path
    status: str = "queued"
    error: str | None = None
    notes: list[str] = field(default_factory=list)
    picked: dict[str, Any] = field(default_factory=dict)
    percent: float = 0.0
    bytes_done: int = 0
    size: int | None = None
    refreshes: int = 0
    added_at: float = field(default_factory=time.time)
    finished_at: float | None = None
    cancel: threading.Event = field(default_factory=threading.Event)
    samples: deque[tuple[float, int, float]] = field(default_factory=lambda: deque(maxlen=400))

    def begin(self) -> None:
        self.cancel = threading.Event()
        self.samples.clear()
        self.error = None
        self.notes = []
        self.percent = 0.0
        self.bytes_done = 0
        self.finished_at = None

    def rates(self) -> tuple[float | None, float | None]:
        """Bytes per second and seconds left, over the recent past."""
        if self.status != "downloading" or len(self.samples) < 2:
            return None, None
        now = time.time()
        first = next((entry for entry in self.samples if entry[0] >= now - SPEED_WINDOW_SECONDS), self.samples[-1])
        elapsed = now - first[0]
        if elapsed < 1:
            return None, None
        speed = (self.bytes_done - first[1]) / elapsed
        progress = (self.percent - first[2]) / elapsed
        return speed, (1 - self.percent) / progress if progress > 0 else None

    def to_payload(self) -> dict[str, Any]:
        speed, eta = self.rates()
        request = self.request
        return {
            "id": self.id,
            "media_id": request.media_id,
            "item_id": request.item_id,
            "page": request.page,
            "kind": request.kind,
            "label": display_label(request),
            "title": request.title,
            "code": episode_code(request) if request.kind == "episode" else None,
            "season": request.season,
            "episode": request.episode,
            "episode_title": request.episode_title,
            "poster": request.poster,
            "thumb": request.thumb,
            "status": self.status,
            "error": self.error,
            "notes": self.notes,
            "picked": self.picked,
            "percent": round(self.percent, 4),
            "bytes": self.bytes_done,
            "speed": speed,
            "eta": eta,
            "size": self.size,
            "output": str(self.output),
            "added_at": self.added_at,
            "finished_at": self.finished_at,
        }

    def to_disk(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "request": self.request.model_dump(),
            "output": str(self.output),
            "status": self.status,
            "error": self.error,
            "notes": self.notes,
            "picked": self.picked,
            "percent": self.percent,
            "size": self.size,
            "refreshes": self.refreshes,
            "added_at": self.added_at,
            "finished_at": self.finished_at,
        }

    @classmethod
    def from_disk(cls, payload: dict[str, Any]) -> Item:
        data = dict(payload)
        data["request"] = ItemRequest(**data["request"])
        data["output"] = Path(data["output"])
        if data["status"] in ACTIVE:
            data["status"] = "queued"
        return cls(**data)


# --------------------------------------------------------------------------- pipeline


class Pipeline:
    """Downloads one item: segments to disk, then one clean MKV."""

    def __init__(self, item: Item, work_dir: Path, connections: int, on_change: Any) -> None:
        self.item = item
        self.cancel = item.cancel
        self.work_dir = work_dir
        self.connections = connections
        self.on_change = on_change
        self.lock = threading.Lock()

    def run(self) -> None:
        item, request = self.item, self.item.request
        base_url, text = fetch_text(request.manifest_url, cancel=self.cancel)
        master = hls.parse_master(text, base_url)
        variant = hls.select_variant(master, request.quality)
        audio, notes = hls.select_audio(master, variant, request.audio)
        subtitles = hls.select_subtitles(master, request.subtitles)
        if request.quality and variant.quality != request.quality:
            notes.append(f"{request.quality}p is not available here, used {variant.quality}p.")
        missing = [
            language for language in request.subtitles if all(track.language != language for track in subtitles)
        ]
        if missing:
            notes.append(f"No subtitles in: {', '.join(missing)}.")
        item.notes = notes
        item.picked = {
            "quality": variant.quality,
            "audio": [track.label for track in audio],
            "subtitles": list(dict.fromkeys(track.language for track in subtitles)),
        }

        sources = [("video", variant.uri, variant.bandwidth or 4_000_000)]
        sources += [(f"audio{index}", track.uri, hls.DEFAULT_AUDIO_BANDWIDTH) for index, track in enumerate(audio)]
        playlists = {name: self.load_playlist(uri) for name, uri, _ in sources}
        expected = playlists["video"].duration
        video_bitrate = measure_bitrate(playlists["video"]) or 0
        self.check_disk_space(expected * (video_bitrate + hls.DEFAULT_AUDIO_BANDWIDTH * len(audio)) / 8)
        self.prepare_work_dir(variant, playlists)
        self.download_segments([(name, playlists[name], rate) for name, _, rate in sources])

        item.status = "finishing"
        self.on_change()
        subtitle_files = self.build_subtitles(subtitles)
        self.mux(audio, subtitle_files, expected)

    def load_playlist(self, uri: str) -> hls.MediaPlaylist:
        final_url, text = fetch_text(uri, cancel=self.cancel)
        return hls.parse_media(text, final_url)

    def check_disk_space(self, estimate: float) -> None:
        # Segments and the finished file exist side by side for a moment.
        already = sum(path.stat().st_size for path in self.work_dir.rglob("*") if path.is_file())
        self.item.output.parent.mkdir(parents=True, exist_ok=True)
        free = shutil.disk_usage(self.item.output.parent).free
        needed = estimate * 2 - already
        if needed + DISK_RESERVE_BYTES > free:
            raise DownloadError(
                f"Not enough disk space: about {format_bytes(needed)} needed, {format_bytes(free)} free."
            )

    def prepare_work_dir(self, variant: hls.Variant, playlists: dict[str, hls.MediaPlaylist]) -> None:
        """Keep segments from an earlier run only if they belong to the same streams."""
        plan = {
            "quality": variant.quality,
            "tracks": self.item.picked["audio"],
            "streams": {name: [len(entry.segments), round(entry.duration, 2)] for name, entry in playlists.items()},
        }
        plan_path = self.work_dir / "plan.json"
        if read_json(plan_path) != plan:
            shutil.rmtree(self.work_dir, ignore_errors=True)
            self.work_dir.mkdir(parents=True, exist_ok=True)
            write_json(plan_path, plan)
        for name, playlist in playlists.items():
            (self.work_dir / name).mkdir(exist_ok=True)
            (self.work_dir / name / "index.m3u8").write_text(playlist.local_text, encoding="utf-8")

    def download_segments(self, streams: list[tuple[str, hls.MediaPlaylist, int]]) -> None:
        item = self.item
        total = sum(playlist.duration * rate for _, playlist, rate in streams) or 1.0
        done = 0.0
        tasks: list[tuple[str, Path, float]] = []
        for name, playlist, rate in streams:
            entries = ([playlist.init] if playlist.init else []) + playlist.segments
            for segment in entries:
                target = self.work_dir / name / segment.file_name
                weight = segment.duration * rate
                if target.exists():
                    done += weight
                    item.bytes_done += target.stat().st_size
                else:
                    tasks.append((segment.uri, target, weight))
        # Interleave audio with video so the work left always matches the progress shown.
        item.percent = done / total
        item.samples.append((time.time(), item.bytes_done, item.percent))
        self.on_change()

        def download(task: tuple[str, Path, float]) -> None:
            nonlocal done
            uri, target, weight = task
            _, body = fetch(uri, cancel=self.cancel)
            if not body:
                raise DownloadError("The site returned an empty piece of the video.")
            if shutil.disk_usage(self.work_dir).free < DISK_RESERVE_BYTES / 2:
                raise DownloadError("The disk is almost full.")
            partial = target.with_name(target.name + ".tmp")
            partial.write_bytes(body)
            os.replace(partial, target)
            with self.lock:
                done += weight
                item.bytes_done += len(body)
                item.percent = min(done / total, 1.0)
                item.samples.append((time.time(), item.bytes_done, item.percent))
            self.on_change()

        with ThreadPoolExecutor(self.connections, thread_name_prefix="segment") as pool:
            futures = [pool.submit(download, task) for task in tasks]
            finished, waiting = wait(futures, return_when=FIRST_EXCEPTION)
            for future in waiting:
                future.cancel()
        if self.cancel.is_set():
            raise Canceled()
        for future in finished:
            future.result()

    def build_subtitles(self, tracks: list[hls.Track]) -> list[tuple[hls.Track, Path]]:
        """Fetch subtitles as SRT. A broken subtitle never costs you the video."""
        ready: list[tuple[hls.Track, Path]] = []
        for index, track in enumerate(tracks):
            folder = self.work_dir / f"subtitles{index}"
            target = folder / "subtitles.srt"
            try:
                playlist = self.load_playlist(track.uri)
                folder.mkdir(exist_ok=True)
                for segment in playlist.segments:
                    (folder / segment.file_name).write_bytes(fetch(segment.uri, cancel=self.cancel)[1])
                (folder / "index.m3u8").write_text(playlist.local_text, encoding="utf-8")
                self.ffmpeg(["-i", str(folder / "index.m3u8"), "-c:s", "srt", str(target)], f"subtitles{index}.log")
                if target.stat().st_size:
                    ready.append((track, target))
            except Canceled:
                raise
            except Exception as error:
                self.item.notes.append(f"Subtitles “{track.label}” were skipped: {error}")
        return ready

    def mux(self, audio: list[hls.Track], subtitles: list[tuple[hls.Track, Path]], expected: float) -> None:
        output = self.item.output
        partial = output.with_name(f".{self.item.id}.part.mkv")
        # Every playlist is its own input and -copyts keeps the source clock, so
        # picture, sound and subtitles stay exactly as aligned as on the site.
        inputs = ["-copyts", "-i", str(self.work_dir / "video" / "index.m3u8")]
        maps = ["-map", "0:v:0"] + ([] if audio else ["-map", "0:a?"])
        metadata = ["-metadata", f"title={display_label(self.item.request)}"]
        for index, track in enumerate(audio):
            inputs += ["-i", str(self.work_dir / f"audio{index}" / "index.m3u8")]
            maps += ["-map", f"{index + 1}:a:0"]
            metadata += [f"-metadata:s:a:{index}", f"title={track.label}"]
            metadata += [f"-metadata:s:a:{index}", f"language={track.language or 'und'}"]
            metadata += [f"-disposition:a:{index}", "default" if index == 0 else "0"]
        for index, (track, path) in enumerate(subtitles):
            inputs += ["-i", str(path)]
            maps += ["-map", f"{1 + len(audio) + index}:s:0"]
            metadata += [f"-metadata:s:s:{index}", f"title={track.language.upper()}{' Forced' if track.forced else ''}"]
            metadata += [f"-metadata:s:s:{index}", f"language={track.language or 'und'}"]
            metadata += [f"-disposition:s:{index}", "forced" if track.forced else "0"]
        try:
            self.ffmpeg([*inputs, *maps, "-c", "copy", "-dn", *metadata, str(partial)], "mux.log")
            actual = media_duration(partial)
            if expected and actual < expected - max(5.0, expected * 0.01):
                raise DownloadError(
                    f"The finished file is too short ({format_clock(actual)} of {format_clock(expected)})."
                )
            output.parent.mkdir(parents=True, exist_ok=True)
            os.replace(partial, output)
        finally:
            partial.unlink(missing_ok=True)
        self.item.size = output.stat().st_size

    def ffmpeg(self, arguments: list[str], log_name: str) -> None:
        log_path = self.work_dir / log_name
        command = ["ffmpeg", "-hide_banner", "-nostdin", "-nostats", "-loglevel", "warning", "-y"]
        # Local playlists may still name a remote decryption key.
        whitelist = ["-protocol_whitelist", "file,http,https,tcp,tls,crypto,data"]
        for argument, following in zip(arguments, [*arguments[1:], ""]):
            if argument == "-i" and following.endswith(".m3u8"):
                command += whitelist
            command.append(argument)
        with log_path.open("wb") as log:
            process = subprocess.Popen(command, stdout=log, stderr=log, stdin=subprocess.DEVNULL)
            while process.poll() is None:
                if self.cancel.wait(0.2):
                    process.kill()
                    process.wait()
                    raise Canceled()
        if process.returncode:
            lines = log_path.read_text("utf-8", errors="replace").strip().splitlines()
            raise DownloadError(f"ffmpeg failed: {lines[-1] if lines else process.returncode}")


def media_duration(path: Path) -> float:
    """Length of the picture. The file as a whole can look longer because of subtitles."""
    result = subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries", "stream_tags=DURATION",
         "-of", "csv=p=0", str(path)],
        capture_output=True,
        text=True,
    )
    try:
        hours, minutes, seconds = result.stdout.strip().split(":")
        return int(hours) * 3600 + int(minutes) * 60 + float(seconds)
    except ValueError as error:
        raise DownloadError("The finished file could not be read back.") from error


def format_clock(seconds: float) -> str:
    minutes, rest = divmod(int(seconds), 60)
    return f"{minutes // 60}:{minutes % 60:02d}:{rest:02d}"


def format_bytes(size: float) -> str:
    value = max(float(size), 0.0)
    for unit in ("B", "KB", "MB"):
        if value < 1000:
            return f"{value:.0f} {unit}"
        value /= 1000
    return f"{value:.1f} GB"


def read_json(path: Path) -> Any:
    try:
        return json.loads(path.read_text("utf-8"))
    except (OSError, ValueError):
        return None


def write_json(path: Path, payload: Any) -> None:
    """Atomic and private: the queue file holds signed stream links."""
    path.parent.mkdir(parents=True, exist_ok=True)
    partial = path.with_name(path.name + ".tmp")
    descriptor = os.open(partial, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
        json.dump(payload, handle, ensure_ascii=False)
    os.replace(partial, path)


# --------------------------------------------------------------------------- manager


class Manager:
    def __init__(self, config: WorkerConfig, runtime_dir: Path = DEFAULT_RUNTIME_DIR) -> None:
        self.config = config
        self.downloads_dir = Path(config.downloads_dir or DEFAULT_OUTPUT_DIR).expanduser().resolve()
        self.parts_dir = runtime_dir / "parts"
        self.queue_path = runtime_dir / "queue.json"
        self.history_path = runtime_dir / "history.json"
        self.settings_path = runtime_dir / "settings.json"
        self.lock = threading.RLock()
        self.items: dict[str, Item] = {}
        self.threads: dict[str, threading.Thread] = {}
        self.history: dict[str, str] = {}
        self.max_parallel = config.max_parallel
        self.dirty = threading.Event()
        self.closing = False
        self.started = False
        self._library: tuple[float, list[dict[str, Any]]] = (0.0, [])

    def start(self) -> None:
        self.downloads_dir.mkdir(parents=True, exist_ok=True)
        self.parts_dir.mkdir(parents=True, exist_ok=True)
        settings = read_json(self.settings_path) or {}
        self.max_parallel = settings.get("max_parallel", self.max_parallel)
        self.history = read_json(self.history_path) or {}
        for payload in read_json(self.queue_path) or []:
            try:
                item = Item.from_disk(payload)
            except (KeyError, TypeError, ValueError) as error:
                print(f"Skipped an unreadable queue entry: {error}", file=sys.stderr)
                continue
            self.items[item.id] = item
        self.started = True
        self.pump()

    def stop(self) -> None:
        """Stop work but leave the queue as is, so the next start picks it up."""
        with self.lock:
            self.closing = True
            for item in self.items.values():
                item.cancel.set()
            threads = list(self.threads.values())
        for thread in threads:
            thread.join(timeout=8)
        with self.lock:
            self.save()

    # State ---------------------------------------------------------------

    def save(self) -> None:
        write_json(self.queue_path, [item.to_disk() for item in self.items.values()])

    def changed(self, *, save: bool = False) -> None:
        if save:
            with self.lock:
                self.save()
        self.dirty.set()

    def get(self, item_id: str) -> Item:
        item = self.items.get(item_id)
        if item is None:
            raise HTTPException(404, "This download is no longer in the queue.")
        return item

    def library(self, *, fresh: bool = False) -> list[dict[str, Any]]:
        checked_at, files = self._library
        if not fresh and time.time() - checked_at < 5:
            return files
        media_ids = {path: int(media_id) for media_id, path in self.history.items()}
        found = []
        for path in self.downloads_dir.rglob("*.mkv"):
            if path.name.startswith("."):
                continue
            with contextlib.suppress(OSError):
                stat = path.stat()
                found.append(
                    {
                        "name": path.stem,
                        "path": str(path),
                        "folder": str(path.parent.relative_to(self.downloads_dir)),
                        "size": stat.st_size,
                        "modified_at": stat.st_mtime,
                        "media_id": media_ids.get(str(path)),
                    }
                )
        found.sort(key=lambda entry: entry["modified_at"], reverse=True)
        self._library = (time.time(), found)
        return found

    def health(self) -> dict[str, Any]:
        return {
            "ok": True,
            "version": VERSION,
            "ffmpeg": bool(shutil.which("ffmpeg") and shutil.which("ffprobe")),
            "downloads_dir": str(self.downloads_dir),
            "free_bytes": shutil.disk_usage(self.downloads_dir).free,
            "max_parallel": self.max_parallel,
            "start_command": shlex.join([str(PROJECT_ROOT / "start.command")]),
        }

    def snapshot(self) -> dict[str, Any]:
        with self.lock:
            return {
                "type": "snapshot",
                "worker": self.health(),
                "items": [item.to_payload() for item in self.items.values()],
                "library": self.library(),
            }

    # Commands ------------------------------------------------------------

    def add(self, requests: list[ItemRequest]) -> dict[str, Any]:
        added: list[str] = []
        skipped: list[dict[str, str]] = []
        with self.lock:
            on_disk = {entry["media_id"] for entry in self.library(fresh=True)}
            for request in requests:
                label = display_label(request)
                if not request.manifest_url.lower().startswith(("https://", "http://")):
                    raise HTTPException(400, f"{label} has no usable stream link.")
                if any(it.request.media_id == request.media_id and it.status in PENDING for it in self.items.values()):
                    skipped.append({"label": label, "reason": "already in the queue"})
                    continue
                output = output_path_for(request, self.downloads_dir)
                if request.media_id in on_disk or output.exists():
                    skipped.append({"label": label, "reason": "already downloaded"})
                    continue
                for old in [it for it in self.items.values() if it.request.media_id == request.media_id]:
                    self.discard(old)
                taken = {it.output for it in self.items.values() if it.status in PENDING}
                stem, number = output.stem, 2
                while output in taken:
                    output = output.with_name(f"{stem} ({number}).mkv")
                    number += 1
                item = Item(id=uuid4().hex, request=request, output=output)
                self.items[item.id] = item
                added.append(item.id)
            self.changed(save=True)
        self.pump()
        return {"added": added, "skipped": skipped}

    def discard(self, item: Item) -> None:
        self.items.pop(item.id, None)
        if item.id not in self.threads:
            shutil.rmtree(self.parts_dir / item.id, ignore_errors=True)

    def cancel(self, item_ids: list[str]) -> None:
        with self.lock:
            for item_id in item_ids:
                item = self.get(item_id)
                if item.status not in PENDING:
                    continue
                item.status = "canceled"
                item.finished_at = time.time()
                item.cancel.set()
                if item.id not in self.threads:
                    shutil.rmtree(self.parts_dir / item.id, ignore_errors=True)
            self.changed(save=True)
        self.pump()

    def retry(self, item_id: str, manifest_url: str | None = None) -> None:
        with self.lock:
            item = self.get(item_id)
            if item.status in ACTIVE or item.id in self.threads:
                raise HTTPException(409, "This download is still running.")
            if item.status == "completed":
                raise HTTPException(409, "This download is already finished.")
            if manifest_url:
                item.request.manifest_url = manifest_url
            else:
                item.refreshes = 0
            item.status = "queued"
            item.error = None
            self.changed(save=True)
        self.pump()

    def remove(self, item_id: str) -> None:
        with self.lock:
            if self.get(item_id).status in PENDING:
                raise HTTPException(409, "Cancel the download first.")
            self.discard(self.items[item_id])
            self.changed(save=True)

    def clear_finished(self) -> None:
        with self.lock:
            for item in [entry for entry in self.items.values() if entry.status in FINISHED]:
                self.discard(item)
            self.changed(save=True)

    def set_parallel(self, value: int) -> None:
        with self.lock:
            self.max_parallel = value
            write_json(self.settings_path, {"max_parallel": value})
            self.changed()
        self.pump()

    # Running -------------------------------------------------------------

    def pump(self) -> None:
        """Start queued downloads while there is room."""
        with self.lock:
            if self.closing or not self.started:
                return
            for item in self.items.values():
                if len(self.threads) >= self.max_parallel:
                    break
                if item.status != "queued" or item.id in self.threads:
                    continue
                item.begin()
                item.status = "downloading"
                thread = threading.Thread(target=self.run, args=(item,), name=f"item-{item.id[:8]}", daemon=True)
                self.threads[item.id] = thread
                thread.start()
            self.changed(save=True)

    def run(self, item: Item) -> None:
        work_dir = self.parts_dir / item.id
        status, error = "completed", None
        try:
            Pipeline(item, work_dir, self.config.connections, self.changed).run()
        except Canceled:
            status = "queued" if self.closing else "canceled"
        except LinkExpired:
            item.refreshes += 1
            if item.refreshes <= MAX_LINK_REFRESHES:
                status, error = "needs_link", "The stream link expired. Waiting for a fresh one."
            else:
                status, error = "failed", "The site keeps refusing this stream."
        except (DownloadError, hls.PlaylistError) as problem:
            status, error = "failed", str(problem)
        except Exception as problem:  # keep the queue alive whatever happens
            status, error = "failed", f"{type(problem).__name__}: {problem}"

        with self.lock:
            self.threads.pop(item.id, None)
            if item.status == "canceled" and status != "completed":
                status, error = "canceled", None
            item.status, item.error = status, error
            if status == "completed":
                item.percent = 1.0
                self.history[str(item.request.media_id)] = str(item.output)
                write_json(self.history_path, self.history)
                self.library(fresh=True)
            if status in FINISHED:
                item.finished_at = time.time()
            if status in {"completed", "canceled"} or item.id not in self.items:
                shutil.rmtree(work_dir, ignore_errors=True)
            self.changed(save=True)
        self.pump()

    def open_path(self, raw_path: str, action: str) -> None:
        path = Path(raw_path).resolve()
        if path != self.downloads_dir and self.downloads_dir not in path.parents:
            raise HTTPException(403, "Only files in the downloads folder can be opened.")
        if not path.exists():
            raise HTTPException(404, "The file is no longer there.")
        if sys.platform == "darwin":
            command = ["open", "-R", str(path)] if action == "reveal" and path.is_file() else ["open", str(path)]
        else:
            command = ["xdg-open", str(path.parent if action == "reveal" and path.is_file() else path)]
        subprocess.Popen(command, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


# --------------------------------------------------------------------------- server


def allowed_caller(host: str, origin: str) -> bool:
    """Only this machine, and in a browser only the extension.

    Without this any website could queue downloads through your browser.
    """
    host_name = host.rsplit(":", 1)[0]
    return host_name in LOCAL_HOSTS and (not origin or bool(re.fullmatch(EXTENSION_ORIGIN_PATTERN, origin)))


def create_app(manager: Manager) -> FastAPI:
    clients: set[WebSocket] = set()

    async def broadcast() -> None:
        while True:
            await asyncio.sleep(BROADCAST_INTERVAL)
            if not manager.dirty.is_set() or not clients:
                continue
            manager.dirty.clear()
            payload = await asyncio.to_thread(manager.snapshot)
            for client in list(clients):
                try:
                    await client.send_json(payload)
                except Exception:
                    clients.discard(client)

    @contextlib.asynccontextmanager
    async def lifespan(_: FastAPI):
        manager.start()
        task = asyncio.create_task(broadcast())
        yield
        task.cancel()
        await asyncio.to_thread(manager.stop)

    app = FastAPI(title="Kinopub Download Worker", version=VERSION, lifespan=lifespan)

    @app.middleware("http")
    async def guard(request: Request, call_next: Any) -> Any:
        if not allowed_caller(request.headers.get("host", ""), request.headers.get("origin", "")):
            return JSONResponse({"detail": "This worker only answers the extension."}, status_code=403)
        return await call_next(request)

    app.add_middleware(
        CORSMiddleware,
        allow_origin_regex=EXTENSION_ORIGIN_PATTERN,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    @app.get("/health")
    @app.get("/runtime")
    def health() -> dict[str, Any]:
        return manager.health()

    @app.get("/queue")
    def queue() -> dict[str, Any]:
        return manager.snapshot()

    @app.post("/probe")
    def probe(payload: ProbeRequest) -> dict[str, Any]:
        try:
            return probe_manifest(payload.manifest_url, payload.measure)
        except LinkExpired as error:
            raise HTTPException(410, "This stream link has expired. Refresh the page.") from error
        except (DownloadError, hls.PlaylistError) as error:
            raise HTTPException(502, str(error)) from error

    @app.post("/queue")
    def add(payload: QueueRequest) -> dict[str, Any]:
        return manager.add(payload.items)

    @app.post("/queue/clear")
    def clear() -> dict[str, Any]:
        manager.clear_finished()
        return manager.snapshot()

    @app.post("/queue/cancel")
    def cancel_all() -> dict[str, Any]:
        manager.cancel([item.id for item in list(manager.items.values()) if item.status in PENDING])
        return manager.snapshot()

    @app.post("/queue/{item_id}/cancel")
    def cancel(item_id: str) -> dict[str, Any]:
        manager.cancel([item_id])
        return manager.snapshot()

    @app.post("/queue/{item_id}/retry")
    def retry(item_id: str) -> dict[str, Any]:
        manager.retry(item_id)
        return manager.snapshot()

    @app.post("/queue/{item_id}/link")
    def link(item_id: str, payload: LinkRequest) -> dict[str, Any]:
        manager.retry(item_id, payload.manifest_url)
        return manager.snapshot()

    @app.delete("/queue/{item_id}")
    def remove(item_id: str) -> dict[str, Any]:
        manager.remove(item_id)
        return manager.snapshot()

    @app.post("/settings")
    def settings(payload: SettingsRequest) -> dict[str, Any]:
        manager.set_parallel(payload.max_parallel)
        return manager.health()

    @app.post("/open")
    def open_file(payload: PathRequest) -> dict[str, Any]:
        manager.open_path(payload.path, payload.action)
        return {"ok": True}

    @app.websocket("/ws")
    async def socket_feed(websocket: WebSocket) -> None:
        if not allowed_caller(websocket.headers.get("host", ""), websocket.headers.get("origin", "")):
            await websocket.close(code=1008)
            return
        await websocket.accept()
        await websocket.send_json(await asyncio.to_thread(manager.snapshot))
        clients.add(websocket)
        try:
            while True:
                await websocket.receive_text()
        except WebSocketDisconnect:
            pass
        finally:
            clients.discard(websocket)

    return app


# --------------------------------------------------------------------------- command line


def load_worker_config(path: Path = DEFAULT_CONFIG_PATH) -> WorkerConfig:
    if not path.exists():
        return WorkerConfig()
    try:
        return WorkerConfig(**json.loads(path.read_text("utf-8")))
    except (TypeError, ValueError) as error:
        raise RuntimeError(f"Invalid worker config at {path}: {error}") from error


def build_extension(output_dir: Path) -> tuple[Path, Path]:
    if not (EXTENSION_DIR / "manifest.json").exists():
        raise RuntimeError(f"Extension manifest was not found in {EXTENSION_DIR}")
    output_dir.mkdir(parents=True, exist_ok=True)
    unpacked_dir = output_dir / "kinopub-downloader-extension"
    zip_path = output_dir / "kinopub-downloader-extension.zip"
    if unpacked_dir.exists():
        shutil.rmtree(unpacked_dir)
    shutil.copytree(EXTENSION_DIR, unpacked_dir, ignore=shutil.ignore_patterns(".DS_Store", "*.map"))
    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for path in sorted(unpacked_dir.rglob("*")):
            if path.is_file():
                archive.write(path, path.relative_to(unpacked_dir))
    return unpacked_dir, zip_path


def port_in_use(host: str, port: int) -> bool:
    try:
        with socket.create_connection((host, port), timeout=0.4):
            return True
    except OSError:
        return False


def main() -> None:
    parser = argparse.ArgumentParser(description="Kinopub download worker")
    parser.add_argument("command", nargs="?", default="serve", choices=["serve", "build-extension"])
    parser.add_argument("--host")
    parser.add_argument("--port", type=int)
    parser.add_argument("--downloads-dir", help="where finished videos go")
    parser.add_argument("--runtime-dir", type=Path, default=DEFAULT_RUNTIME_DIR, help="queue and partial downloads")
    parser.add_argument("--output-dir", type=Path, default=DEFAULT_DIST_DIR, help="used by build-extension")
    args = parser.parse_args()

    if args.command == "build-extension":
        unpacked_dir, zip_path = build_extension(args.output_dir.expanduser().resolve())
        print(f"Unpacked extension: {unpacked_dir}\nPackaged extension: {zip_path}")
        return

    config = load_worker_config()
    overrides = {"host": args.host, "port": args.port, "downloads_dir": args.downloads_dir}
    config = config.model_copy(update={key: value for key, value in overrides.items() if value})
    if port_in_use(config.host, config.port):
        sys.exit(f"Port {config.port} is already in use. Is the worker already running?")
    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        print("Warning: ffmpeg was not found. Install it with: brew install ffmpeg", file=sys.stderr)
    manager = Manager(config, args.runtime_dir.expanduser().resolve())
    uvicorn.run(create_app(manager), host=config.host, port=config.port, log_level="warning")


if __name__ == "__main__":
    main()
