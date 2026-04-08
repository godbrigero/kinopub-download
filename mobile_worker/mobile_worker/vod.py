from __future__ import annotations

import asyncio
import hashlib
import json
import shutil
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .runtime_cleanup import CleanupReport, path_size_bytes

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
    def __init__(self, runtime_dir: Path, *, ttl_seconds: int, max_bytes: int) -> None:
        self.runtime_dir = runtime_dir
        self.runtime_dir.mkdir(parents=True, exist_ok=True)
        self.ttl_seconds = ttl_seconds
        self.max_bytes = max_bytes
        self._lock = asyncio.Lock()
        self._assets: dict[str, VodAsset] = {}
        self.last_cleanup_report = CleanupReport(scope="mobile-worker-vod").finish()

    def _asset_paths(self, asset_id: str) -> tuple[Path, Path]:
        asset_dir = self.runtime_dir / asset_id.replace(":", "_")
        return asset_dir, asset_dir / "video.mp4"

    def _write_metadata(self, asset: VodAsset) -> None:
        asset.asset_dir.mkdir(parents=True, exist_ok=True)
        payload = {
            "asset_id": asset.asset_id,
            "item_id": asset.item.item_id,
            "source_path": str(asset.item.absolute_path),
            "relative_path": asset.item.relative_path,
            "source_signature": asset.source_signature,
            "created_at": asset.created_at,
            "last_access_at": asset.last_access_at,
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
            created_at=float(metadata.get("created_at") or time.time()),
            last_access_at=float(metadata.get("last_access_at") or time.time()),
            ready=bool(metadata.get("ready")),
            cached_on_pi=bool(metadata.get("cached_on_pi")),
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

    def _load_metadata_by_asset_id(self, asset_id: str) -> tuple[dict[str, Any], Path, Path]:
        asset_dir, output_path = self._asset_paths(asset_id)
        metadata_path = asset_dir / "metadata.json"
        if not metadata_path.exists():
            raise KeyError(asset_id)
        try:
            payload = json.loads(metadata_path.read_text("utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise KeyError(asset_id) from exc
        if not isinstance(payload, dict):
            raise KeyError(asset_id)
        return payload, asset_dir, output_path

    def _load_asset_by_id(self, asset_id: str) -> VodAsset:
        metadata, asset_dir, output_path = self._load_metadata_by_asset_id(asset_id)
        item = MediaEntry(
            item_id=str(metadata.get("item_id") or asset_id),
            absolute_path=Path(str(metadata.get("source_path") or output_path)),
            relative_path=str(metadata.get("relative_path") or output_path.name),
            display_name=Path(str(metadata.get("relative_path") or output_path.stem)).stem,
        )
        asset = VodAsset(
            asset_id=asset_id,
            item=item,
            source_signature=str(metadata.get("source_signature") or ""),
            asset_dir=asset_dir,
            output_path=output_path,
            created_at=float(metadata.get("created_at") or time.time()),
            last_access_at=float(metadata.get("last_access_at") or time.time()),
            ready=bool(metadata.get("ready")) and output_path.exists(),
            cached_on_pi=bool(metadata.get("cached_on_pi")) and output_path.exists(),
            bytes_ready=int(metadata.get("bytes_ready") or 0),
            content_length=metadata.get("content_length"),
            encoder=metadata.get("encoder"),
            error=metadata.get("error"),
        )
        asset.refresh_file_state()
        if asset.ready and asset.bytes_ready > 0:
            asset.ready_event.set()
        self._assets[asset_id] = asset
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
            await self.cleanup()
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
                self._write_metadata(asset)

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
            asset = self._load_asset_by_id(asset_id)
        asset.touch()
        asset.refresh_file_state()
        self._write_metadata(asset)
        return asset

    async def cleanup(self) -> None:
        report = CleanupReport(scope="mobile-worker-vod")
        now = time.time()

        active_assets: set[str] = set()
        for asset_id, asset in list(self._assets.items()):
            if asset.task is not None and not asset.task.done():
                active_assets.add(asset_id)
                continue
            if (now - asset.last_access_at) > self.ttl_seconds:
                bytes_before = path_size_bytes(asset.asset_dir)
                shutil.rmtree(asset.asset_dir, ignore_errors=True)
                self._assets.pop(asset_id, None)
                if bytes_before > 0:
                    report.add_deleted(asset.asset_dir, kind="vod-asset", bytes_before=bytes_before)

        for asset_dir in sorted(path for path in self.runtime_dir.iterdir() if path.is_dir()):
            metadata_path = asset_dir / "metadata.json"
            asset_id = asset_dir.name.replace("_", ":", 1) if asset_dir.name.startswith("vod_") else None
            try:
                payload = json.loads(metadata_path.read_text("utf-8")) if metadata_path.exists() else {}
            except (OSError, json.JSONDecodeError):
                payload = {}
            if not isinstance(payload, dict):
                payload = {}
            asset_id = str(payload.get("asset_id") or asset_id or asset_dir.name)
            if asset_id in active_assets:
                continue
            last_access_at = float(payload.get("last_access_at") or asset_dir.stat().st_mtime)
            if (now - last_access_at) <= self.ttl_seconds:
                continue
            bytes_before = path_size_bytes(asset_dir)
            shutil.rmtree(asset_dir, ignore_errors=True)
            self._assets.pop(asset_id, None)
            if bytes_before > 0:
                report.add_deleted(asset_dir, kind="stale-vod-asset", bytes_before=bytes_before)

        retained: list[tuple[float, int, str, Path]] = []
        total_bytes = 0
        for asset_dir in sorted(path for path in self.runtime_dir.iterdir() if path.is_dir()):
            metadata_path = asset_dir / "metadata.json"
            try:
                payload = json.loads(metadata_path.read_text("utf-8")) if metadata_path.exists() else {}
            except (OSError, json.JSONDecodeError):
                payload = {}
            if not isinstance(payload, dict):
                payload = {}
            asset_id = str(payload.get("asset_id") or asset_dir.name)
            if asset_id in active_assets:
                total_bytes += path_size_bytes(asset_dir)
                continue
            last_access_at = float(payload.get("last_access_at") or asset_dir.stat().st_mtime)
            bytes_before = path_size_bytes(asset_dir)
            total_bytes += bytes_before
            retained.append((last_access_at, bytes_before, asset_id, asset_dir))

        if self.max_bytes > 0 and total_bytes > self.max_bytes:
            retained.sort(key=lambda item: item[0])
            for _, bytes_before, asset_id, asset_dir in retained:
                if total_bytes <= self.max_bytes:
                    break
                shutil.rmtree(asset_dir, ignore_errors=True)
                self._assets.pop(asset_id, None)
                total_bytes -= bytes_before
                if bytes_before > 0:
                    report.add_deleted(asset_dir, kind="budget-vod-asset", bytes_before=bytes_before)

        self.last_cleanup_report = report.finish()

    async def refresh_or_load_asset(self, asset_id: str, item_lookup: callable | None = None) -> VodAsset:
        asset = self._assets.get(asset_id)
        if asset is not None:
            asset.touch()
            asset.refresh_file_state()
            self._write_metadata(asset)
            return asset
        if item_lookup is None:
            return self.get_asset(asset_id)
        item = item_lookup(asset_id)
        return await self.create_asset(item, initial_wait_seconds=0)

    def asset_response(self, asset: VodAsset, base_url: str) -> dict[str, Any]:
        asset.touch()
        asset.refresh_file_state()
        self._write_metadata(asset)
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

    def storage_stats(self) -> dict[str, Any]:
        return {
            "path": str(self.runtime_dir),
            "asset_count": len([path for path in self.runtime_dir.iterdir() if path.is_dir()]) if self.runtime_dir.exists() else 0,
            "bytes": path_size_bytes(self.runtime_dir),
            "ttl_seconds": self.ttl_seconds,
            "max_bytes": self.max_bytes,
            "last_cleanup": self.last_cleanup_report.to_payload(),
        }
