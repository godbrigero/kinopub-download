from __future__ import annotations

import asyncio
import shutil
from pathlib import Path
from urllib.parse import urlparse

import pytest
from fastapi.testclient import TestClient

from mobile_worker.app import create_app
from mobile_worker.config import WorkerSettings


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


def first_video(node: dict[str, object]) -> dict[str, object] | None:
    if node.get("type") == "video":
        return node
    for child in node.get("children") or []:
        result = first_video(child)
        if result is not None:
            return result
    return None


def first_folder(node: dict[str, object]) -> dict[str, object] | None:
    if node.get("type") == "folder" and node.get("item_id") != "folder:root":
        return node
    for child in node.get("children") or []:
        result = first_folder(child)
        if result is not None:
            return result
    return None


def test_diagnostics_endpoints_render_html_and_json(tmp_path: Path) -> None:
    downloads_dir = tmp_path / "downloads"
    downloads_dir.mkdir()

    settings = WorkerSettings(
        downloads_dir=downloads_dir,
        runtime_dir=tmp_path / "runtime",
        metadata_cache_path=tmp_path / "runtime" / "metadata-cache.json",
        hls_dir=tmp_path / "runtime" / "hls",
        vod_dir=tmp_path / "runtime" / "vod",
        enable_control_client=False,
        enable_service_advertisement=False,
    )

    app = create_app(settings)
    with TestClient(app) as client:
        diagnostics = client.get("/diagnostics.json")
        assert diagnostics.status_code == 200
        payload = diagnostics.json()
        assert payload["worker"]["downloads_dir"] == str(downloads_dir)
        assert "cpu_percent" in payload["system"]
        assert "top" in payload["processes"]
        assert payload["filesystem"]["root_path"] == str(downloads_dir)
        assert payload["filesystem"]["tree"]["item_id"] == "folder:root"

        page = client.get("/diagnostics")
        assert page.status_code == 200
        assert "Kinopub Pi Diagnostics" in page.text
        assert "/diagnostics.json" in page.text
        assert "Filesystem" in page.text


@pytest.mark.skipif(not ffmpeg_exists(), reason="ffmpeg is required")
def test_library_and_session_endpoints_stream_fixture(tmp_path: Path) -> None:
    downloads_dir = tmp_path / "downloads"
    downloads_dir.mkdir()
    asyncio.run(create_fixture_video(downloads_dir / "Movie.mkv"))

    settings = WorkerSettings(
        downloads_dir=downloads_dir,
        runtime_dir=tmp_path / "runtime",
        metadata_cache_path=tmp_path / "runtime" / "metadata-cache.json",
        hls_dir=tmp_path / "runtime" / "hls",
        vod_dir=tmp_path / "runtime" / "vod",
        enable_control_client=False,
        enable_service_advertisement=False,
    )

    app = create_app(settings)
    with TestClient(app) as client:
        health = client.get("/health")
        assert health.status_code == 200
        assert health.json()["ok"] is True
        assert health.json()["sync_service_advertised"] is False

        tree = client.get("/library/tree")
        assert tree.status_code == 200
        video = first_video(tree.json()["root"])
        assert video is not None

        detail = client.get(f"/library/items/{video['item_id']}")
        assert detail.status_code == 200
        assert detail.json()["title"] == "Movie"

        session_response = client.post("/sessions", json={"item_id": video["item_id"]})
        assert session_response.status_code == 200
        payload = session_response.json()
        assert payload["ready"] is True
        assert payload["buffered_segment_count"] >= 1

        playlist_path = urlparse(payload["playlist_url"]).path
        master = client.get(playlist_path)
        assert master.status_code == 200
        assert "#EXTM3U" in master.text
        assert "segments/media.m3u8" in master.text

        media_playlist = client.get(f"/sessions/{payload['session_id']}/segments/media.m3u8")
        assert media_playlist.status_code == 200
        assert "#EXT-X-PLAYLIST-TYPE:EVENT" in media_playlist.text
        segment_name = next(
            line.strip()
            for line in media_playlist.text.splitlines()
            if line.strip() and not line.startswith("#")
        )

        segment = client.get(f"/sessions/{payload['session_id']}/segments/{segment_name}")
        assert segment.status_code == 200
        assert segment.content


@pytest.mark.skipif(not ffmpeg_exists(), reason="ffmpeg is required")
def test_missing_segment_returns_not_found(tmp_path: Path) -> None:
    downloads_dir = tmp_path / "downloads"
    downloads_dir.mkdir()
    asyncio.run(create_fixture_video(downloads_dir / "Movie.mkv"))

    settings = WorkerSettings(
        downloads_dir=downloads_dir,
        runtime_dir=tmp_path / "runtime",
        metadata_cache_path=tmp_path / "runtime" / "metadata-cache.json",
        hls_dir=tmp_path / "runtime" / "hls",
        vod_dir=tmp_path / "runtime" / "vod",
        enable_control_client=False,
        enable_service_advertisement=False,
    )

    app = create_app(settings)
    with TestClient(app) as client:
        video = first_video(client.get("/library/tree").json()["root"])
        assert video is not None

        payload = client.post("/sessions", json={"item_id": video["item_id"]}).json()
        session = client.app.state.services.sessions.get_session(payload["session_id"])
        media_playlist = client.get(f"/sessions/{payload['session_id']}/segments/media.m3u8")
        segment_name = next(
            line.strip()
            for line in media_playlist.text.splitlines()
            if line.strip() and not line.startswith("#")
        )

        (session.session_dir / segment_name).unlink()

        missing = client.get(f"/sessions/{payload['session_id']}/segments/{segment_name}")
        assert missing.status_code == 404


@pytest.mark.skipif(not ffmpeg_exists(), reason="ffmpeg is required")
def test_duplicate_session_requests_reuse_existing_hls_session(tmp_path: Path) -> None:
    downloads_dir = tmp_path / "downloads"
    downloads_dir.mkdir()
    asyncio.run(create_fixture_video(downloads_dir / "Movie.mkv"))

    settings = WorkerSettings(
        downloads_dir=downloads_dir,
        runtime_dir=tmp_path / "runtime",
        metadata_cache_path=tmp_path / "runtime" / "metadata-cache.json",
        hls_dir=tmp_path / "runtime" / "hls",
        vod_dir=tmp_path / "runtime" / "vod",
        enable_control_client=False,
        enable_service_advertisement=False,
    )

    app = create_app(settings)
    with TestClient(app) as client:
        video = first_video(client.get("/library/tree").json()["root"])
        assert video is not None

        first = client.post("/sessions", json={"item_id": video["item_id"]})
        second = client.post("/sessions", json={"item_id": video["item_id"]})

        assert first.status_code == 200
        assert second.status_code == 200
        assert first.json()["session_id"] == second.json()["session_id"]


@pytest.mark.skipif(not ffmpeg_exists(), reason="ffmpeg is required")
def test_repeated_playlist_and_segment_reads_do_not_start_extra_sessions(tmp_path: Path) -> None:
    downloads_dir = tmp_path / "downloads"
    downloads_dir.mkdir()
    asyncio.run(create_fixture_video(downloads_dir / "Movie.mkv"))

    settings = WorkerSettings(
        downloads_dir=downloads_dir,
        runtime_dir=tmp_path / "runtime",
        metadata_cache_path=tmp_path / "runtime" / "metadata-cache.json",
        hls_dir=tmp_path / "runtime" / "hls",
        vod_dir=tmp_path / "runtime" / "vod",
        enable_control_client=False,
        enable_service_advertisement=False,
    )

    app = create_app(settings)
    with TestClient(app) as client:
        video = first_video(client.get("/library/tree").json()["root"])
        assert video is not None

        payload = client.post("/sessions", json={"item_id": video["item_id"]}).json()
        sessions = client.app.state.services.sessions
        session = sessions.get_session(payload["session_id"])
        original_task = session.task
        original_session_ids = set(sessions._sessions)

        master_path = urlparse(payload["playlist_url"]).path
        media_playlist = client.get(f"/sessions/{payload['session_id']}/segments/media.m3u8")
        segment_name = next(
            line.strip()
            for line in media_playlist.text.splitlines()
            if line.strip() and not line.startswith("#")
        )

        for _ in range(5):
            master = client.get(master_path)
            assert master.status_code == 200

            playlist = client.get(f"/sessions/{payload['session_id']}/segments/media.m3u8")
            assert playlist.status_code == 200

            segment = client.get(f"/sessions/{payload['session_id']}/segments/{segment_name}")
            assert segment.status_code == 200
            assert segment.content

        assert set(sessions._sessions) == original_session_ids
        assert sessions.get_session(payload["session_id"]).task is original_task


@pytest.mark.skipif(not ffmpeg_exists(), reason="ffmpeg is required")
def test_diagnostics_reports_active_worker_jobs(tmp_path: Path) -> None:
    downloads_dir = tmp_path / "downloads"
    downloads_dir.mkdir()
    asyncio.run(create_fixture_video(downloads_dir / "Movie.mkv"))

    settings = WorkerSettings(
        downloads_dir=downloads_dir,
        runtime_dir=tmp_path / "runtime",
        metadata_cache_path=tmp_path / "runtime" / "metadata-cache.json",
        hls_dir=tmp_path / "runtime" / "hls",
        vod_dir=tmp_path / "runtime" / "vod",
        enable_control_client=False,
        enable_service_advertisement=False,
    )

    app = create_app(settings)
    with TestClient(app) as client:
        video = first_video(client.get("/library/tree").json()["root"])
        assert video is not None

        session_response = client.post("/sessions", json={"item_id": video["item_id"]})
        assert session_response.status_code == 200

        asset_response = client.post("/vod/assets", json={"item_id": video["item_id"]})
        assert asset_response.status_code == 200

        diagnostics = client.get("/diagnostics.json")
        assert diagnostics.status_code == 200
        payload = diagnostics.json()

        assert payload["sessions"]["count"] >= 1
        assert any(item["item_id"] == video["item_id"] for item in payload["sessions"]["items"])
        assert payload["vod_assets"]["count"] >= 1
        assert any(item["item_id"] == video["item_id"] for item in payload["vod_assets"]["items"])


@pytest.mark.skipif(not ffmpeg_exists(), reason="ffmpeg is required")
def test_diagnostics_reports_recently_served_hls_session_state(tmp_path: Path) -> None:
    downloads_dir = tmp_path / "downloads"
    downloads_dir.mkdir()
    asyncio.run(create_fixture_video(downloads_dir / "Movie.mkv"))

    settings = WorkerSettings(
        downloads_dir=downloads_dir,
        runtime_dir=tmp_path / "runtime",
        metadata_cache_path=tmp_path / "runtime" / "metadata-cache.json",
        hls_dir=tmp_path / "runtime" / "hls",
        vod_dir=tmp_path / "runtime" / "vod",
        enable_control_client=False,
        enable_service_advertisement=False,
    )

    app = create_app(settings)
    with TestClient(app) as client:
        video = first_video(client.get("/library/tree").json()["root"])
        assert video is not None

        payload = client.post("/sessions", json={"item_id": video["item_id"]}).json()
        client.get(f"/sessions/{payload['session_id']}/master.m3u8")

        diagnostics = client.get("/diagnostics.json")
        assert diagnostics.status_code == 200
        session = next(item for item in diagnostics.json()["sessions"]["items"] if item["item_id"] == video["item_id"])
        assert session["state"] in {"serving", "ready"}
        assert session["last_access_age_seconds"] >= 0


@pytest.mark.skipif(not ffmpeg_exists(), reason="ffmpeg is required")
def test_delete_library_file_updates_tree_and_diagnostics(tmp_path: Path) -> None:
    downloads_dir = tmp_path / "downloads"
    downloads_dir.mkdir()
    video_path = downloads_dir / "Movie.mkv"
    asyncio.run(create_fixture_video(video_path))

    settings = WorkerSettings(
        downloads_dir=downloads_dir,
        runtime_dir=tmp_path / "runtime",
        metadata_cache_path=tmp_path / "runtime" / "metadata-cache.json",
        hls_dir=tmp_path / "runtime" / "hls",
        vod_dir=tmp_path / "runtime" / "vod",
        enable_control_client=False,
        enable_service_advertisement=False,
    )

    app = create_app(settings)
    with TestClient(app) as client:
        tree = client.get("/library/tree").json()["root"]
        video = first_video(tree)
        assert video is not None

        deleted = client.delete(f"/library/items/{video['item_id']}")
        assert deleted.status_code == 200
        assert deleted.json()["item_id"] == video["item_id"]
        assert deleted.json()["relative_path"] == "Movie.mkv"
        assert not video_path.exists()

        next_tree = client.get("/library/tree").json()["root"]
        assert first_video(next_tree) is None

        diagnostics = client.get("/diagnostics.json").json()
        assert diagnostics["filesystem"]["tree"]["media_count"] == 0


@pytest.mark.skipif(not ffmpeg_exists(), reason="ffmpeg is required")
def test_delete_library_folder_removes_nested_media(tmp_path: Path) -> None:
    downloads_dir = tmp_path / "downloads"
    folder = downloads_dir / "Show"
    folder.mkdir(parents=True)
    asyncio.run(create_fixture_video(folder / "Episode.mkv"))

    settings = WorkerSettings(
        downloads_dir=downloads_dir,
        runtime_dir=tmp_path / "runtime",
        metadata_cache_path=tmp_path / "runtime" / "metadata-cache.json",
        hls_dir=tmp_path / "runtime" / "hls",
        vod_dir=tmp_path / "runtime" / "vod",
        enable_control_client=False,
        enable_service_advertisement=False,
    )

    app = create_app(settings)
    with TestClient(app) as client:
        tree = client.get("/library/tree").json()["root"]
        folder_node = first_folder(tree)
        assert folder_node is not None

        deleted = client.delete(f"/library/items/{folder_node['item_id']}")
        assert deleted.status_code == 200
        assert deleted.json()["type"] == "folder"
        assert not folder.exists()
        assert first_folder(client.get("/library/tree").json()["root"]) is None


def test_delete_library_missing_item_returns_not_found(tmp_path: Path) -> None:
    downloads_dir = tmp_path / "downloads"
    downloads_dir.mkdir()

    settings = WorkerSettings(
        downloads_dir=downloads_dir,
        runtime_dir=tmp_path / "runtime",
        metadata_cache_path=tmp_path / "runtime" / "metadata-cache.json",
        hls_dir=tmp_path / "runtime" / "hls",
        vod_dir=tmp_path / "runtime" / "vod",
        enable_control_client=False,
        enable_service_advertisement=False,
    )

    app = create_app(settings)
    with TestClient(app) as client:
        missing = client.delete("/library/items/video:notreal")
        assert missing.status_code == 404
