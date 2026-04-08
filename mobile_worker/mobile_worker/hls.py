from __future__ import annotations

import asyncio
import json
import platform
import shutil
import subprocess
import time
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from typing import Any
from uuid import uuid4

from .runtime_cleanup import CleanupReport, path_size_bytes

from .library import MediaEntry


SAFE_H264_PIXEL_FORMATS = {"yuv420p", "yuvj420p"}
SAFE_AAC_PROFILES = {"", "LC", "HE-AAC", "HE-AACv2"}


def _encoder_args(codec: str) -> list[str]:
    if codec == "h264_videotoolbox":
        return [
            "-c:v",
            "h264_videotoolbox",
            "-b:v",
            "3500k",
            "-maxrate",
            "4000k",
            "-bufsize",
            "8000k",
        ]
    if codec == "h264_v4l2m2m":
        return [
            "-c:v",
            "h264_v4l2m2m",
            "-b:v",
            "3500k",
            "-maxrate",
            "4000k",
            "-bufsize",
            "8000k",
        ]
    return [
        "-c:v",
        "libx264",
        "-preset",
        "ultrafast",
        "-crf",
        "23",
        "-tune",
        "zerolatency",
    ]


@lru_cache(maxsize=1)
def _available_ffmpeg_encoders() -> set[str]:
    result = subprocess.run(
        ["ffmpeg", "-hide_banner", "-encoders"],
        capture_output=True,
        text=True,
        check=False,
    )
    combined = "\n".join(part for part in (result.stdout, result.stderr) if part)
    encoders: set[str] = set()
    for line in combined.splitlines():
        parts = line.split()
        if len(parts) >= 2 and parts[0].startswith("V"):
            encoders.add(parts[1])
    return encoders


def _preferred_transcode_codecs() -> list[str]:
    if platform.system() == "Darwin":
        return ["h264_videotoolbox", "libx264"]
    if platform.system() == "Linux" and "h264_v4l2m2m" in _available_ffmpeg_encoders():
        return ["h264_v4l2m2m", "libx264"]
    return ["libx264"]


def _probe_streams(path: Path) -> dict[str, Any]:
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
    return json.loads(result.stdout or "{}")


def _source_supports_copy(path: Path) -> bool:
    try:
        payload = _probe_streams(path)
    except (subprocess.CalledProcessError, OSError, json.JSONDecodeError):
        return False

    streams = payload.get("streams") or []
    video_stream = next((stream for stream in streams if stream.get("codec_type") == "video"), None)
    if not isinstance(video_stream, dict):
        return False

    if video_stream.get("codec_name") != "h264":
        return False

    pixel_format = str(video_stream.get("pix_fmt") or "")
    if pixel_format and pixel_format not in SAFE_H264_PIXEL_FORMATS:
        return False

    audio_streams = [stream for stream in streams if stream.get("codec_type") == "audio"]
    for audio_stream in audio_streams:
        if audio_stream.get("codec_name") != "aac":
            return False
        profile = str(audio_stream.get("profile") or "")
        if profile not in SAFE_AAC_PROFILES:
            return False

    return True


@dataclass(slots=True)
class HlsSession:
    session_id: str
    item: MediaEntry
    session_dir: Path
    created_at: float = field(default_factory=time.time)
    last_access_at: float = field(default_factory=time.time)
    buffered_segment_count: int = 0
    encoder: str | None = None
    ready: bool = False
    error: str | None = None
    task: asyncio.Task[None] | None = None
    ready_event: asyncio.Event = field(default_factory=asyncio.Event)

    @property
    def master_playlist_path(self) -> Path:
        return self.session_dir / "master.m3u8"

    @property
    def media_playlist_path(self) -> Path:
        return self.session_dir / "media.m3u8"

    def touch(self) -> None:
        self.last_access_at = time.time()


class SessionManager:
    def __init__(self, runtime_dir: Path, session_ttl_seconds: int, session_limit: int) -> None:
        self.runtime_dir = runtime_dir
        self.runtime_dir.mkdir(parents=True, exist_ok=True)
        self.session_ttl_seconds = session_ttl_seconds
        self.session_limit = session_limit
        self._lock = asyncio.Lock()
        self._sessions: dict[str, HlsSession] = {}
        self._session_ids_by_item_id: dict[str, str] = {}
        self.last_cleanup_report = CleanupReport(scope="mobile-worker-hls").finish()

    def _write_master_playlist(self, session: HlsSession) -> None:
        session.session_dir.mkdir(parents=True, exist_ok=True)
        session.master_playlist_path.write_text(
            "#EXTM3U\n"
            "#EXT-X-VERSION:3\n"
            '#EXT-X-STREAM-INF:BANDWIDTH=4000000,AVERAGE-BANDWIDTH=3000000,RESOLUTION=1280x720,CODECS="avc1.64001F,mp4a.40.2"\n'
            "segments/media.m3u8\n",
            encoding="utf-8",
        )

    def _ffmpeg_args(self, session: HlsSession, mode: str) -> list[str]:
        segment_pattern = session.session_dir / "segment_%05d.ts"
        args: list[str] = [
            "ffmpeg",
            "-hide_banner",
            "-loglevel",
            "error",
            "-y",
            "-i",
            str(session.item.absolute_path),
            "-map",
            "0:v:0",
            "-map",
            "0:a:0?",
            "-dn",
            "-sn",
        ]

        if mode == "copy":
            args.extend(
                [
                    "-c:v",
                    "copy",
                    "-c:a",
                    "copy",
                ]
            )
        else:
            args.extend(
                [
                    "-vf",
                    "scale=w='min(1280,iw)':h='min(720,ih)':force_original_aspect_ratio=decrease",
                    "-pix_fmt",
                    "yuv420p",
                    *_encoder_args(mode),
                    "-force_key_frames",
                    "expr:gte(t,n_forced*6)",
                    "-c:a",
                    "aac",
                    "-b:a",
                    "128k",
                    "-ac",
                    "2",
                ]
            )

        args.extend(
            [
                "-muxpreload",
                "0",
                "-muxdelay",
                "0",
                "-f",
                "hls",
                "-hls_playlist_type",
                "event",
                "-hls_time",
                "6",
                "-hls_list_size",
                "0",
                "-hls_segment_type",
                "mpegts",
                "-hls_flags",
                "independent_segments",
                "-hls_segment_filename",
                str(segment_pattern),
                str(session.media_playlist_path),
            ]
        )
        return args

    async def _run_ffmpeg(self, session: HlsSession, mode: str) -> None:
        process = await asyncio.create_subprocess_exec(
            *self._ffmpeg_args(session, mode),
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.PIPE,
        )

        try:
            while True:
                await asyncio.sleep(0.5)
                segment_count = len(list(session.session_dir.glob("segment_*.ts")))
                session.buffered_segment_count = segment_count
                if session.media_playlist_path.exists() and segment_count >= 1:
                    session.ready = True
                    session.encoder = mode
                    session.ready_event.set()

                if process.returncode is not None:
                    break

                if process.stderr is not None and process.stderr.at_eof():
                    await process.wait()
        except asyncio.CancelledError:
            if process.returncode is None:
                process.terminate()
                try:
                    await asyncio.wait_for(process.wait(), timeout=3)
                except asyncio.TimeoutError:
                    process.kill()
                    await process.wait()
            raise

        return_code = await process.wait()
        if return_code != 0:
            stderr_text = ""
            if process.stderr is not None:
                stderr_output = await process.stderr.read()
                stderr_text = stderr_output.decode("utf-8", errors="replace").strip()
            raise RuntimeError(stderr_text or f"ffmpeg exited with code {return_code}")

        session.buffered_segment_count = len(list(session.session_dir.glob("segment_*.ts")))
        session.ready = session.media_playlist_path.exists() and session.buffered_segment_count >= 1
        if session.ready:
            session.encoder = mode
            session.ready_event.set()

    async def _encode_with_fallback(self, session: HlsSession) -> None:
        modes: list[str] = []
        if _source_supports_copy(session.item.absolute_path):
            modes.append("copy")
        modes.extend(_preferred_transcode_codecs())

        last_error: Exception | None = None

        for index, mode in enumerate(modes):
            try:
                await self._run_ffmpeg(session, mode)
                session.error = None
                return
            except Exception as exc:  # pragma: no cover - exercised in integration tests
                last_error = exc
                if index == len(modes) - 1:
                    break
                shutil.rmtree(session.session_dir, ignore_errors=True)
                self._write_master_playlist(session)

        session.error = str(last_error) if last_error is not None else "Unknown encoding failure"
        session.ready_event.set()

    async def create_session(self, item: MediaEntry) -> HlsSession:
        async with self._lock:
            await self.cleanup()
            existing_session_id = self._session_ids_by_item_id.get(item.item_id)
            if existing_session_id is not None:
                existing_session = self._sessions.get(existing_session_id)
                if existing_session is not None:
                    existing_session.touch()
                    if existing_session.ready:
                        return existing_session
                    pending_session = existing_session
                else:
                    self._session_ids_by_item_id.pop(item.item_id, None)
                    pending_session = None
            else:
                pending_session = None

            if pending_session is not None:
                session = pending_session
            else:
                session_id = uuid4().hex
                session_dir = self.runtime_dir / session_id
                session = HlsSession(session_id=session_id, item=item, session_dir=session_dir)
                self._write_master_playlist(session)
                session.task = asyncio.create_task(self._encode_with_fallback(session))
                self._sessions[session_id] = session
                self._session_ids_by_item_id[item.item_id] = session_id
        await asyncio.wait_for(session.ready_event.wait(), timeout=90)
        if not session.ready:
            raise RuntimeError(session.error or "Session did not become ready.")
        return session

    async def cleanup(self) -> None:
        report = CleanupReport(scope="mobile-worker-hls")
        now = time.time()
        stale_ids: list[str] = []

        for session_id, session in self._sessions.items():
            if now - session.last_access_at > self.session_ttl_seconds:
                stale_ids.append(session_id)

        overflow = max(0, len(self._sessions) - self.session_limit)
        if overflow > 0:
            ordered = sorted(self._sessions.values(), key=lambda candidate: candidate.last_access_at)
            stale_ids.extend(session.session_id for session in ordered[:overflow])

        for session_id in dict.fromkeys(stale_ids):
            session = self._sessions.pop(session_id, None)
            if session is None:
                continue
            self._session_ids_by_item_id.pop(session.item.item_id, None)
            if session.task and not session.task.done():
                session.task.cancel()
                try:
                    await session.task
                except asyncio.CancelledError:
                    pass
            bytes_before = path_size_bytes(session.session_dir)
            shutil.rmtree(session.session_dir, ignore_errors=True)
            if bytes_before > 0:
                report.add_deleted(session.session_dir, kind="hls-session", bytes_before=bytes_before)

        active_dirs = {
            session.session_dir.resolve()
            for session in self._sessions.values()
        }
        for session_dir in sorted(path for path in self.runtime_dir.iterdir() if path.is_dir()):
            if session_dir.resolve() in active_dirs:
                continue
            if (now - session_dir.stat().st_mtime) <= self.session_ttl_seconds:
                continue
            bytes_before = path_size_bytes(session_dir)
            shutil.rmtree(session_dir, ignore_errors=True)
            if bytes_before > 0:
                report.add_deleted(session_dir, kind="orphaned-hls-session", bytes_before=bytes_before)

        self.last_cleanup_report = report.finish()

    def get_session(self, session_id: str) -> HlsSession:
        session = self._sessions.get(session_id)
        if session is None:
            raise KeyError(session_id)
        session.touch()
        return session

    def session_response(self, session: HlsSession, base_url: str) -> dict[str, Any]:
        session.touch()
        return {
            "session_id": session.session_id,
            "playlist_url": f"{base_url}/sessions/{session.session_id}/master.m3u8",
            "ready": session.ready,
            "buffered_segment_count": session.buffered_segment_count,
            "encoder": session.encoder,
        }

    def storage_stats(self) -> dict[str, Any]:
        return {
            "path": str(self.runtime_dir),
            "session_count": len(self._sessions),
            "bytes": path_size_bytes(self.runtime_dir),
            "last_cleanup": self.last_cleanup_report.to_payload(),
        }
