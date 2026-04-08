from __future__ import annotations

import asyncio
import hashlib
import json
import shutil
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .library import MediaEntry

ASSET_PIPELINE_VERSION = "v2"


def source_signature_for(item: MediaEntry) -> str:
    stat = item.absolute_path.stat()
    return f"{stat.st_mtime_ns}:{stat.st_size}"


def asset_id_for(item: MediaEntry) -> str:
    digest = hashlib.sha1(
        f"{ASSET_PIPELINE_VERSION}|{item.item_id}|{source_signature_for(item)}".encode("utf-8")
    ).hexdigest()[:24]
    return f"vod:{digest}"


@dataclass(slots=True)
class VodAsset:
    asset_id: str
    item: MediaEntry
    source_signature: str
    asset_dir: Path
    output_path: Path
    created_at: float = field(default_factory=time.time)
    last_access_at: float = field(default_factory=time.time)
    ready: bool = False
    cached_on_pi: bool = False
    bytes_ready: int = 0
    content_length: int | None = None
    encoder: str | None = None
    error: str | None = None
    task: asyncio.Task[None] | None = None
    ready_event: asyncio.Event = field(default_factory=asyncio.Event)

    @property
    def metadata_path(self) -> Path:
        return self.asset_dir / "metadata.json"

    @property
    def completion_marker_path(self) -> Path:
        return self.asset_dir / ".complete"

    def touch(self) -> None:
        self.last_access_at = time.time()

    def refresh_file_state(self) -> None:
        if self.output_path.exists():
            self.bytes_ready = self.output_path.stat().st_size
            if self.cached_on_pi:
                self.content_length = self.bytes_ready


class VodAssetManager:
    def __init__(self, runtime_dir: Path) -> None:
        self.runtime_dir = runtime_dir
        self.runtime_dir.mkdir(parents=True, exist_ok=True)
        self._lock = asyncio.Lock()
        self._assets: dict[str, VodAsset] = {}

    def _asset_paths(self, asset_id: str) -> tuple[Path, Path]:
        asset_dir = self.runtime_dir / asset_id.replace(":", "_")
        return asset_dir, asset_dir / "video.mp4"

    def _write_metadata(self, asset: VodAsset) -> None:
        asset.asset_dir.mkdir(parents=True, exist_ok=True)
        payload = {
            "asset_id": asset.asset_id,
            "item_id": asset.item.item_id,
            "relative_path": asset.item.relative_path,
            "source_signature": asset.source_signature,
            "ready": asset.ready,
            "cached_on_pi": asset.cached_on_pi,
            "bytes_ready": asset.bytes_ready,
            "content_length": asset.content_length,
            "encoder": asset.encoder,
            "error": asset.error,
            "updated_at": time.time(),
        }
        asset.metadata_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")

    def _load_existing_asset(self, item: MediaEntry) -> VodAsset | None:
        asset_id = asset_id_for(item)
        asset_dir, output_path = self._asset_paths(asset_id)
        metadata_path = asset_dir / "metadata.json"
        completion_marker_path = asset_dir / ".complete"
        if not output_path.exists() or not metadata_path.exists():
            return None

        try:
            metadata = json.loads(metadata_path.read_text("utf-8"))
        except (OSError, json.JSONDecodeError):
            metadata = {}

        source_signature = source_signature_for(item)
        if metadata.get("source_signature") != source_signature or not completion_marker_path.exists():
            shutil.rmtree(asset_dir, ignore_errors=True)
            return None

        asset = VodAsset(
            asset_id=asset_id,
            item=item,
            source_signature=source_signature,
            asset_dir=asset_dir,
            output_path=output_path,
            ready=True,
            cached_on_pi=True,
            encoder=metadata.get("encoder"),
            error=metadata.get("error"),
        )
        asset.refresh_file_state()
        if asset.bytes_ready > 0:
            asset.ready = True
            asset.cached_on_pi = True
            asset.content_length = asset.bytes_ready
            asset.ready_event.set()
        return asset

    def _copy_args(self, asset: VodAsset) -> list[str]:
        return [
            "ffmpeg",
            "-hide_banner",
            "-loglevel",
            "error",
            "-y",
            "-i",
            str(asset.item.absolute_path),
            "-map",
            "0:v:0",
            "-map",
            "0:a:0?",
            "-dn",
            "-sn",
            "-c",
            "copy",
            "-movflags",
            "+faststart",
            "-f",
            "mp4",
            str(asset.output_path),
        ]

    async def _run_ffmpeg(
        self,
        asset: VodAsset,
        args: list[str],
        *,
        mode: str,
    ) -> None:
        process = await asyncio.create_subprocess_exec(
            *args,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.PIPE,
        )

        try:
            while True:
                await asyncio.sleep(0.4)
                if asset.output_path.exists():
                    asset.refresh_file_state()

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

        asset.ready = True
        asset.cached_on_pi = True
        asset.encoder = mode
        asset.refresh_file_state()
        asset.completion_marker_path.write_text("complete\n", encoding="utf-8")
        asset.ready_event.set()
        self._write_metadata(asset)

    async def _encode_asset(self, asset: VodAsset) -> None:
        try:
            await self._run_ffmpeg(
                asset,
                self._copy_args(asset),
                mode="copy",
            )
            asset.error = None
        except Exception as exc:
            asset.error = str(exc)
            asset.ready_event.set()
            self._write_metadata(asset)

    async def create_asset(self, item: MediaEntry, initial_wait_seconds: float = 8.0) -> VodAsset:
        async with self._lock:
            asset_id = asset_id_for(item)
            existing = self._assets.get(asset_id)
            if existing is None:
                existing = self._load_existing_asset(item)
                if existing is not None:
                    self._assets[asset_id] = existing

            if existing is None:
                asset_dir, output_path = self._asset_paths(asset_id)
                source_signature = source_signature_for(item)
                asset = VodAsset(
                    asset_id=asset_id,
                    item=item,
                    source_signature=source_signature,
                    asset_dir=asset_dir,
                    output_path=output_path,
                )
                asset_dir.mkdir(parents=True, exist_ok=True)
                asset.completion_marker_path.unlink(missing_ok=True)
                asset.task = asyncio.create_task(self._encode_asset(asset))
                self._assets[asset_id] = asset
                self._write_metadata(asset)
            else:
                asset = existing
                asset.touch()

        if not asset.ready and asset.task is not None:
            try:
                await asyncio.wait_for(asset.ready_event.wait(), timeout=initial_wait_seconds)
            except asyncio.TimeoutError:
                pass

        asset.refresh_file_state()
        if asset.error and not asset.ready:
            raise RuntimeError(asset.error)
        return asset

    def get_asset(self, asset_id: str) -> VodAsset:
        asset = self._assets.get(asset_id)
        if asset is None:
            raise KeyError(asset_id)
        asset.touch()
        asset.refresh_file_state()
        return asset

    async def refresh_or_load_asset(self, asset_id: str, item_lookup: callable | None = None) -> VodAsset:
        asset = self._assets.get(asset_id)
        if asset is not None:
            asset.touch()
            asset.refresh_file_state()
            return asset
        if item_lookup is None:
            raise KeyError(asset_id)
        item = item_lookup(asset_id)
        return await self.create_asset(item, initial_wait_seconds=0)

    def asset_response(self, asset: VodAsset, base_url: str) -> dict[str, Any]:
        asset.touch()
        asset.refresh_file_state()
        return {
            "asset_id": asset.asset_id,
            "stream_url": f"{base_url}/vod/assets/{asset.asset_id}",
            "ready": asset.ready and asset.bytes_ready > 0,
            "cached_on_pi": asset.cached_on_pi,
            "source_signature": asset.source_signature,
            "bytes_ready": asset.bytes_ready,
            "content_length": asset.content_length,
            "encoder": asset.encoder,
            "error": asset.error,
        }
