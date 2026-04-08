from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, HTMLResponse
from pydantic import BaseModel

from .config import WorkerSettings
from .control import ControlClient, WorkerServiceAdvertiser
from .diagnostics import DiagnosticsCollector, render_dashboard
from .hls import SessionManager
from .library import LibraryService, MetadataCache
from .vod import VodAssetManager


class SessionCreateRequest(BaseModel):
    item_id: str


class VodAssetCreateRequest(BaseModel):
    item_id: str


class AppState:
    def __init__(self, settings: WorkerSettings) -> None:
        self.settings = settings
        self.library = LibraryService(
            downloads_dir=settings.downloads_dir,
            metadata_cache=MetadataCache(settings.metadata_cache_path),
        )
        self.sessions = SessionManager(
            runtime_dir=settings.hls_dir,
            session_ttl_seconds=settings.hls_session_ttl_seconds,
            session_limit=settings.hls_session_limit,
        )
        self.vod_assets = VodAssetManager(
            runtime_dir=settings.vod_dir,
            ttl_seconds=settings.vod_asset_ttl_seconds,
            max_bytes=settings.vod_asset_max_bytes,
        )
        self.control = (
            ControlClient(
                service_type=settings.service_type,
                worker_port=settings.port,
                worker_name=settings.worker_name,
            )
            if settings.enable_control_client
            else None
        )
        self.advertiser = (
            WorkerServiceAdvertiser(
                service_type=settings.advertised_service_type,
                service_name=settings.advertised_service_name,
                host=settings.advertised_service_host,
                port=settings.port,
                mode=settings.advertised_service_mode,
            )
            if settings.enable_service_advertisement
            else None
        )
        self.sync_advertiser = (
            WorkerServiceAdvertiser(
                service_type=settings.advertised_sync_service_type,
                service_name=settings.advertised_sync_service_name,
                host=settings.advertised_sync_service_host,
                port=settings.advertised_sync_ssh_port,
                mode=settings.advertised_sync_service_mode,
                extra_properties={
                    b"ssh_port": str(settings.advertised_sync_ssh_port).encode("utf-8"),
                    b"ssh_user": settings.advertised_sync_ssh_user.encode("utf-8"),
                    b"remote_path": settings.advertised_sync_remote_path.encode("utf-8"),
                },
            )
            if settings.enable_sync_service_advertisement
            else None
        )
        self.watch_task: asyncio.Task[None] | None = None
        self.diagnostics = DiagnosticsCollector()

    async def start(self) -> None:
        self.library.refresh(force=True)
        if self.settings.startup_cleanup_enabled:
            await self.sessions.cleanup()
            await self.vod_assets.cleanup()
        if self.advertiser is not None:
            await self.advertiser.start()
        if self.sync_advertiser is not None:
            await self.sync_advertiser.start()
        if self.control is not None:
            await self.control.start()
        self.watch_task = asyncio.create_task(self.watch_library())

    async def stop(self) -> None:
        if self.watch_task is not None:
            self.watch_task.cancel()
            try:
                await self.watch_task
            except asyncio.CancelledError:
                pass
        if self.control is not None:
            await self.control.stop()
        if self.sync_advertiser is not None:
            await self.sync_advertiser.stop()
        if self.advertiser is not None:
            await self.advertiser.stop()

    async def watch_library(self) -> None:
        previous_signature = self.library.signature()
        while True:
            await asyncio.sleep(self.settings.watch_interval_seconds)
            self.library.invalidate()
            current_signature = self.library.signature()
            if current_signature != previous_signature:
                previous_signature = current_signature
                if self.control is not None:
                    await self.control.notify_library_changed()


def base_url_from_request(request: Request) -> str:
    base = str(request.base_url).rstrip("/")
    return base

def create_app(settings: WorkerSettings | None = None) -> FastAPI:
    settings = settings or WorkerSettings()
    app_state = AppState(settings)

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        await app_state.start()
        try:
            yield
        finally:
            await app_state.stop()

    app = FastAPI(title="Kinopub Mobile Worker", lifespan=lifespan)
    app.state.services = app_state
    app.add_middleware(
        CORSMiddleware,
        allow_origins=["*"],
        allow_methods=["*"],
        allow_headers=["*"],
    )

    @app.get("/health")
    async def health() -> dict[str, Any]:
        return {
            "ok": True,
            "downloads_dir": str(settings.downloads_dir),
            "control_enabled": settings.enable_control_client,
            "control_connected": app_state.control.connected_service is not None if app_state.control is not None else False,
            "service_advertised": settings.enable_service_advertisement,
            "advertised_service_type": settings.advertised_service_type if settings.enable_service_advertisement else None,
            "advertised_service_host": settings.advertised_service_host if settings.enable_service_advertisement else None,
            "sync_service_advertised": settings.enable_sync_service_advertisement,
            "advertised_sync_service_type": (
                settings.advertised_sync_service_type if settings.enable_sync_service_advertisement else None
            ),
            "advertised_sync_service_host": (
                settings.advertised_sync_service_host if settings.enable_sync_service_advertisement else None
            ),
            "advertised_sync_ssh_port": (
                settings.advertised_sync_ssh_port if settings.enable_sync_service_advertisement else None
            ),
            "advertised_sync_ssh_user": (
                settings.advertised_sync_ssh_user if settings.enable_sync_service_advertisement else None
            ),
            "advertised_sync_remote_path": (
                settings.advertised_sync_remote_path if settings.enable_sync_service_advertisement else None
            ),
            "worker_port": settings.port,
            "worker_name": settings.worker_name,
            "startup_cleanup_enabled": settings.startup_cleanup_enabled,
            "hls_session_ttl_seconds": settings.hls_session_ttl_seconds,
            "vod_asset_ttl_seconds": settings.vod_asset_ttl_seconds,
            "vod_asset_max_bytes": settings.vod_asset_max_bytes,
        }

    @app.get("/diagnostics.json")
    async def diagnostics_json() -> dict[str, Any]:
        return app_state.diagnostics.snapshot(app_state)

    @app.get("/diagnostics", response_class=HTMLResponse)
    async def diagnostics_page() -> HTMLResponse:
        payload = app_state.diagnostics.snapshot(app_state)
        return HTMLResponse(render_dashboard(payload))

    @app.get("/library/tree")
    async def library_tree() -> dict[str, Any]:
        return app_state.library.tree_payload()

    @app.get("/library/items/{item_id}")
    async def library_item(item_id: str) -> dict[str, Any]:
        try:
            return app_state.library.item_detail(item_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="Item not found.") from exc

    @app.delete("/library/items/{item_id}")
    async def delete_library_item(item_id: str) -> dict[str, Any]:
        try:
            deleted = app_state.library.delete_entry(item_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="Item not found.") from exc
        except FileNotFoundError as exc:
            raise HTTPException(status_code=409, detail="Item disappeared before deletion.") from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return deleted

    @app.post("/sessions")
    async def create_session(payload: SessionCreateRequest, request: Request) -> dict[str, Any]:
        try:
            item = app_state.library.resolve_item(payload.item_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="Item not found.") from exc

        try:
            session = await app_state.sessions.create_session(item)
        except asyncio.TimeoutError as exc:
            raise HTTPException(status_code=504, detail="Timed out preparing HLS session.") from exc
        except RuntimeError as exc:
            raise HTTPException(status_code=500, detail=str(exc)) from exc

        return app_state.sessions.session_response(session, base_url_from_request(request))

    @app.post("/vod/assets")
    async def create_vod_asset(payload: VodAssetCreateRequest, request: Request) -> dict[str, Any]:
        try:
            item = app_state.library.resolve_item(payload.item_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="Item not found.") from exc

        try:
            asset = await app_state.vod_assets.create_asset(item)
        except RuntimeError as exc:
            raise HTTPException(status_code=500, detail=str(exc)) from exc

        return app_state.vod_assets.asset_response(asset, base_url_from_request(request))

    @app.get("/vod/assets/{asset_id}/status")
    async def vod_asset_status(asset_id: str, request: Request) -> dict[str, Any]:
        try:
            asset = app_state.vod_assets.get_asset(asset_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="Asset not found.") from exc
        return app_state.vod_assets.asset_response(asset, base_url_from_request(request))

    @app.get("/vod/assets/{asset_id}", response_model=None)
    async def vod_asset_stream(asset_id: str):
        try:
            asset = app_state.vod_assets.get_asset(asset_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="Asset not found.") from exc

        if (
            not asset.ready
            or not asset.cached_on_pi
            or not asset.output_path.exists()
            or asset.output_path.stat().st_size == 0
        ):
            raise HTTPException(status_code=503, detail="Asset is not ready yet.")
        return FileResponse(
            asset.output_path,
            media_type="video/mp4",
            filename=asset.item.absolute_path.stem + ".mp4",
            headers={"Cache-Control": "no-store"},
        )

    @app.get("/sessions/{session_id}/master.m3u8")
    async def master_playlist(session_id: str) -> FileResponse:
        try:
            session = app_state.sessions.get_session(session_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="Session not found.") from exc
        return FileResponse(session.master_playlist_path, media_type="application/vnd.apple.mpegurl")

    @app.get("/sessions/{session_id}/segments/{segment_name:path}")
    async def session_segment(session_id: str, segment_name: str) -> FileResponse:
        try:
            session = app_state.sessions.get_session(session_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="Session not found.") from exc

        file_path = (session.session_dir / Path(segment_name)).resolve()
        if session.session_dir.resolve() not in file_path.parents and file_path != session.session_dir.resolve():
            raise HTTPException(status_code=400, detail="Invalid segment path.")
        if not file_path.exists():
            raise HTTPException(status_code=404, detail="Segment not found.")

        media_type = "application/vnd.apple.mpegurl" if file_path.suffix == ".m3u8" else "video/mp2t"
        return FileResponse(file_path, media_type=media_type)

    return app
