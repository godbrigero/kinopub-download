from __future__ import annotations

import asyncio
import json
import shutil
import time
import types
from pathlib import Path

import pytest

from mobile_worker.library import MediaEntry
from mobile_worker.vod import VodAssetManager, asset_id_for


def ffmpeg_exists() -> bool:
    return shutil.which("ffmpeg") is not None


async def create_fixture_video(path: Path) -> None:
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
        "sine=frequency=440",
        "-t",
        "8",
        "-c:v",
        "libx264",
        "-pix_fmt",
        "yuv420p",
        "-c:a",
        "aac",
        str(path),
    )
    assert await process.wait() == 0


@pytest.mark.skipif(not ffmpeg_exists(), reason="ffmpeg is required")
async def test_vod_asset_creation_and_reuse(tmp_path: Path) -> None:
    source_path = tmp_path / "fixture.mkv"
    await create_fixture_video(source_path)
    item = MediaEntry(
        item_id="video:test",
        absolute_path=source_path,
        relative_path="fixture.mkv",
        display_name="fixture",
    )

    manager = VodAssetManager(tmp_path / "runtime", ttl_seconds=3600, max_bytes=1024 * 1024 * 1024)
    first = await manager.create_asset(item, initial_wait_seconds=20)
    second = await manager.create_asset(item, initial_wait_seconds=0)

    assert first.asset_id == asset_id_for(item)
    assert second.asset_id == first.asset_id
    assert first.output_path.exists()
    assert first.bytes_ready > 0
    assert first.encoder == "copy"
    assert second.bytes_ready == first.output_path.stat().st_size
    if first.task is not None:
        await first.task


@pytest.mark.skipif(not ffmpeg_exists(), reason="ffmpeg is required")
async def test_vod_asset_signature_changes_when_source_changes(tmp_path: Path) -> None:
    source_path = tmp_path / "fixture.mkv"
    await create_fixture_video(source_path)
    item = MediaEntry(
        item_id="video:test",
        absolute_path=source_path,
        relative_path="fixture.mkv",
        display_name="fixture",
    )

    manager = VodAssetManager(tmp_path / "runtime", ttl_seconds=3600, max_bytes=1024 * 1024 * 1024)
    first = await manager.create_asset(item, initial_wait_seconds=20)

    source_path.touch()
    changed_item = MediaEntry(
        item_id=item.item_id,
        absolute_path=source_path,
        relative_path=item.relative_path,
        display_name=item.display_name,
    )
    second = await manager.create_asset(changed_item, initial_wait_seconds=20)

    assert first.asset_id != second.asset_id
    if first.task is not None:
        await first.task
    if second.task is not None:
        await second.task


async def test_vod_asset_is_not_ready_until_full_file_is_cached(tmp_path: Path) -> None:
    source_path = tmp_path / "fixture.mkv"
    source_path.write_bytes(b"source")
    item = MediaEntry(
        item_id="video:test",
        absolute_path=source_path,
        relative_path="fixture.mkv",
        display_name="fixture",
    )

    manager = VodAssetManager(tmp_path / "runtime", ttl_seconds=3600, max_bytes=1024 * 1024 * 1024)

    async def fake_encode(self: VodAssetManager, asset) -> None:
        asset.asset_dir.mkdir(parents=True, exist_ok=True)
        asset.output_path.write_bytes(b"partial")
        asset.refresh_file_state()
        await asyncio.sleep(0.1)
        asset.output_path.write_bytes(b"complete-file")
        asset.ready = True
        asset.cached_on_pi = True
        asset.encoder = "copy"
        asset.refresh_file_state()
        asset.completion_marker_path.write_text("complete\n", encoding="utf-8")
        asset.ready_event.set()
        self._write_metadata(asset)

    manager._encode_asset = types.MethodType(fake_encode, manager)

    asset = await manager.create_asset(item, initial_wait_seconds=0.01)
    assert asset.ready is False
    assert asset.cached_on_pi is False
    assert asset.bytes_ready == len(b"partial")

    assert asset.task is not None
    await asset.task

    refreshed = manager.get_asset(asset.asset_id)
    assert refreshed.ready is True
    assert refreshed.cached_on_pi is True
    assert refreshed.bytes_ready == len(b"complete-file")


async def test_vod_cleanup_removes_stale_assets(tmp_path: Path) -> None:
    runtime_dir = tmp_path / "runtime"
    manager = VodAssetManager(runtime_dir, ttl_seconds=10, max_bytes=1024 * 1024)

    asset_dir = runtime_dir / "vod_stale"
    asset_dir.mkdir(parents=True)
    video_path = asset_dir / "video.mp4"
    video_path.write_bytes(b"stale-video")
    metadata_path = asset_dir / "metadata.json"
    metadata_path.write_text(
        json.dumps(
            {
                "asset_id": "vod:stale",
                "item_id": "video:stale",
                "relative_path": "stale.mkv",
                "source_path": str(tmp_path / "downloads" / "stale.mkv"),
                "source_signature": "sig",
                "created_at": 1.0,
                "last_access_at": 1.0,
                "ready": True,
                "cached_on_pi": True,
                "bytes_ready": len(b"stale-video"),
            }
        ),
        encoding="utf-8",
    )

    await manager.cleanup()

    assert not asset_dir.exists()


async def test_vod_cleanup_enforces_budget_by_last_access(tmp_path: Path) -> None:
    runtime_dir = tmp_path / "runtime"
    manager = VodAssetManager(runtime_dir, ttl_seconds=3600, max_bytes=1300)
    base_time = time.time() - 300

    for name, last_access_at, payload in (
        ("vod_old", base_time, b"oldest-video" * 32),
        ("vod_mid", base_time + 10, b"middle-video" * 32),
        ("vod_new", base_time + 20, b"newest-video" * 32),
    ):
        asset_dir = runtime_dir / name
        asset_dir.mkdir(parents=True)
        (asset_dir / "video.mp4").write_bytes(payload)
        (asset_dir / "metadata.json").write_text(
            json.dumps(
                {
                    "asset_id": f"vod:{name}",
                    "item_id": f"video:{name}",
                    "relative_path": f"{name}.mkv",
                    "source_path": str(tmp_path / "downloads" / f"{name}.mkv"),
                    "source_signature": name,
                    "created_at": last_access_at,
                    "last_access_at": last_access_at,
                    "ready": True,
                    "cached_on_pi": True,
                    "bytes_ready": len(payload),
                }
            ),
            encoding="utf-8",
        )

    await manager.cleanup()

    assert not (runtime_dir / "vod_old").exists()
    assert (runtime_dir / "vod_new").exists()


async def test_vod_get_asset_reloads_metadata_after_restart(tmp_path: Path) -> None:
    runtime_dir = tmp_path / "runtime"
    asset_dir = runtime_dir / "vod_reload"
    asset_dir.mkdir(parents=True)
    video_path = asset_dir / "video.mp4"
    video_path.write_bytes(b"reload-video")
    (asset_dir / ".complete").write_text("complete\n", encoding="utf-8")
    (asset_dir / "metadata.json").write_text(
        json.dumps(
            {
                "asset_id": "vod:reload",
                "item_id": "video:reload",
                "relative_path": "reload.mkv",
                "source_path": str(tmp_path / "downloads" / "reload.mkv"),
                "source_signature": "reload-sig",
                "created_at": 100.0,
                "last_access_at": 200.0,
                "ready": True,
                "cached_on_pi": True,
                "bytes_ready": len(b"reload-video"),
                "content_length": len(b"reload-video"),
                "encoder": "copy",
            }
        ),
        encoding="utf-8",
    )

    manager = VodAssetManager(runtime_dir, ttl_seconds=3600, max_bytes=1024 * 1024)
    asset = manager.get_asset("vod:reload")

    assert asset.asset_id == "vod:reload"
    assert asset.ready is True
    assert asset.cached_on_pi is True
    assert asset.bytes_ready == len(b"reload-video")
