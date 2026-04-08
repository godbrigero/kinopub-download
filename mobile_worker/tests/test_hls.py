from __future__ import annotations

import asyncio
import shutil
from pathlib import Path

import pytest

from mobile_worker.hls import SessionManager
from mobile_worker.library import MediaEntry


def ffmpeg_exists() -> bool:
    return shutil.which("ffmpeg") is not None


@pytest.mark.skipif(not ffmpeg_exists(), reason="ffmpeg is required")
async def test_hls_session_creation_and_cleanup(tmp_path: Path) -> None:
    source_path = tmp_path / "fixture.mkv"
    create_fixture = await asyncio.create_subprocess_exec(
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
        "libx264",
        "-pix_fmt",
        "yuv420p",
        "-c:a",
        "aac",
        str(source_path),
    )
    assert await create_fixture.wait() == 0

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
