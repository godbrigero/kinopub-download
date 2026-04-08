from __future__ import annotations

import asyncio
import os
import shutil
import subprocess
from pathlib import Path

import pytest

from mobile_worker.hls import HlsSession, SessionManager
from mobile_worker.library import MediaEntry


def ffmpeg_exists() -> bool:
    return shutil.which("ffmpeg") is not None


async def create_fixture_video(
    path: Path,
    *,
    video_codec: str = "libx264",
    audio_codec: str = "aac",
) -> None:
    process = await asyncio.create_subprocess_exec(
        "ffmpeg",
        "-hide_banner",
        "-loglevel",
        "error",
        "-f",
        "lavfi",
        "-i",
        "testsrc=size=640x360:rate=24",
        "-f",
        "lavfi",
        "-i",
        "sine=frequency=880",
        "-t",
        "8",
        "-c:v",
        video_codec,
        "-pix_fmt",
        "yuv420p",
        "-c:a",
        audio_codec,
        str(path),
    )
    assert await process.wait() == 0


def segment_start_time(path: Path) -> float:
    result = subprocess.run(
        [
            "ffprobe",
            "-v",
            "error",
            "-show_format",
            "-of",
            "default=noprint_wrappers=1",
            str(path),
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    for line in result.stdout.splitlines():
        if line.startswith("start_time="):
            return float(line.split("=", 1)[1])
    raise AssertionError("ffprobe did not report start_time")


async def test_hls_session_reuses_pending_request_without_spawning_duplicate_encoder(tmp_path: Path) -> None:
    item = MediaEntry(
        item_id="video:test",
        absolute_path=tmp_path / "fixture.mkv",
        relative_path="fixture.mkv",
        display_name="fixture",
    )
    manager = SessionManager(tmp_path / "runtime", session_ttl_seconds=3600, session_limit=2)
    started = asyncio.Event()
    release = asyncio.Event()
    encode_calls = 0

    async def fake_encode(session):
        nonlocal encode_calls
        encode_calls += 1
        session.buffered_segment_count = 1
        session.ready = True
        session.encoder = "copy"
        session.ready_event.set()
        started.set()
        await release.wait()

    manager._encode_with_fallback = fake_encode  # type: ignore[method-assign]

    first_task = asyncio.create_task(manager.create_session(item))
    second_task = asyncio.create_task(manager.create_session(item))

    await started.wait()
    first, second = await asyncio.gather(first_task, second_task)
    release.set()
    if first.task is not None:
        await first.task

    assert encode_calls == 1
    assert first.session_id == second.session_id


async def test_ready_session_reuse_does_not_restart_encoder_work(tmp_path: Path) -> None:
    item = MediaEntry(
        item_id="video:test",
        absolute_path=tmp_path / "fixture.mkv",
        relative_path="fixture.mkv",
        display_name="fixture",
    )
    manager = SessionManager(tmp_path / "runtime", session_ttl_seconds=3600, session_limit=2)
    encode_calls = 0

    async def fake_encode(session):
        nonlocal encode_calls
        encode_calls += 1
        session.buffered_segment_count = 2
        session.ready = True
        session.encoder = "copy"
        session.ready_event.set()

    manager._encode_with_fallback = fake_encode  # type: ignore[method-assign]

    first = await manager.create_session(item)
    second = await manager.create_session(item)
    third = await manager.create_session(item)

    if first.task is not None:
        await first.task

    assert encode_calls == 1
    assert first.session_id == second.session_id == third.session_id


def test_copy_mode_ffmpeg_args_avoid_expensive_transcode_flags(tmp_path: Path) -> None:
    item = MediaEntry(
        item_id="video:test",
        absolute_path=tmp_path / "fixture.mkv",
        relative_path="fixture.mkv",
        display_name="fixture",
    )
    manager = SessionManager(tmp_path / "runtime", session_ttl_seconds=3600, session_limit=2)
    session = HlsSession(session_id="session", item=item, session_dir=tmp_path / "runtime" / "session")

    args = manager._ffmpeg_args(session, "copy")

    assert ["-c:v", "copy"] == args[args.index("-c:v"): args.index("-c:v") + 2]
    assert ["-c:a", "copy"] == args[args.index("-c:a"): args.index("-c:a") + 2]
    assert "-vf" not in args
    assert "-pix_fmt" not in args
    assert "-force_key_frames" not in args
    assert "libx264" not in args
    assert "h264_videotoolbox" not in args
    assert "h264_v4l2m2m" not in args


@pytest.mark.skipif(not ffmpeg_exists(), reason="ffmpeg is required")
async def test_hls_session_creation_and_cleanup(tmp_path: Path) -> None:
    source_path = tmp_path / "fixture.mkv"
    await create_fixture_video(source_path)

    manager = SessionManager(tmp_path / "runtime", session_ttl_seconds=0, session_limit=1)
    session = await manager.create_session(
        MediaEntry(
            item_id="video:test",
            absolute_path=source_path,
            relative_path="fixture.mkv",
            display_name="fixture",
        )
    )

    assert session.ready is True
    assert session.master_playlist_path.exists()
    assert session.media_playlist_path.exists()
    assert list(session.session_dir.glob("segment_*.ts"))

    session.last_access_at = 0
    await manager.cleanup()
    assert not session.session_dir.exists()


@pytest.mark.skipif(not ffmpeg_exists(), reason="ffmpeg is required")
async def test_hls_session_prefers_copy_for_h264_aac_sources(tmp_path: Path) -> None:
    source_path = tmp_path / "copy-compatible.mkv"
    await create_fixture_video(source_path, video_codec="libx264", audio_codec="aac")

    manager = SessionManager(tmp_path / "runtime", session_ttl_seconds=3600, session_limit=2)
    session = await manager.create_session(
        MediaEntry(
            item_id="video:copy",
            absolute_path=source_path,
            relative_path="copy-compatible.mkv",
            display_name="copy-compatible",
        )
    )

    assert session.encoder == "copy"
    first_segment = sorted(session.session_dir.glob("segment_*.ts"))[0]
    assert segment_start_time(first_segment) < 0.25
    if session.task is not None:
        await session.task


@pytest.mark.skipif(not ffmpeg_exists(), reason="ffmpeg is required")
async def test_hls_session_transcodes_incompatible_sources(tmp_path: Path) -> None:
    source_path = tmp_path / "needs-transcode.mkv"
    await create_fixture_video(source_path, video_codec="mpeg4", audio_codec="mp2")

    manager = SessionManager(tmp_path / "runtime", session_ttl_seconds=3600, session_limit=2)
    session = await manager.create_session(
        MediaEntry(
            item_id="video:transcode",
            absolute_path=source_path,
            relative_path="needs-transcode.mkv",
            display_name="needs-transcode",
        )
    )

    assert session.encoder in {"libx264", "h264_videotoolbox", "h264_v4l2m2m"}
    first_segment = sorted(session.session_dir.glob("segment_*.ts"))[0]
    assert segment_start_time(first_segment) < 0.25
    if session.task is not None:
        await session.task


@pytest.mark.skipif(not ffmpeg_exists(), reason="ffmpeg is required")
async def test_hls_session_recreates_after_expiration(tmp_path: Path) -> None:
    source_path = tmp_path / "fixture.mkv"
    await create_fixture_video(source_path)
    item = MediaEntry(
        item_id="video:test",
        absolute_path=source_path,
        relative_path="fixture.mkv",
        display_name="fixture",
    )

    manager = SessionManager(tmp_path / "runtime", session_ttl_seconds=1, session_limit=2)
    first = await manager.create_session(item)
    first.last_access_at = 0

    await manager.cleanup()

    second = await manager.create_session(item)

    assert second.session_id != first.session_id
    if second.task is not None:
        await second.task


async def test_hls_cleanup_removes_orphaned_session_directories_after_restart(tmp_path: Path) -> None:
    runtime_dir = tmp_path / "runtime"
    stale_dir = runtime_dir / "orphaned-session"
    stale_dir.mkdir(parents=True)
    (stale_dir / "segment_00001.ts").write_bytes(b"segment")
    old_time = 1
    os.utime(stale_dir, (old_time, old_time))
    os.utime(stale_dir / "segment_00001.ts", (old_time, old_time))

    manager = SessionManager(runtime_dir, session_ttl_seconds=10, session_limit=2)

    await manager.cleanup()

    assert not stale_dir.exists()
