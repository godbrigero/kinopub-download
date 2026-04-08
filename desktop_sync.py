from __future__ import annotations

import asyncio
import shlex
import threading
import time
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from zeroconf import ServiceBrowser, ServiceInfo, ServiceListener, Zeroconf


def directory_signature(root: Path) -> tuple[tuple[str, int, int], ...]:
    if not root.exists():
        return ()

    entries: list[tuple[str, int, int]] = []
    for path in sorted(candidate for candidate in root.rglob("*") if candidate.is_file()):
        stat = path.stat()
        entries.append((str(path.relative_to(root)), int(stat.st_size), int(stat.st_mtime_ns)))
    return tuple(entries)


def format_host_for_ssh(host: str) -> str:
    return f"[{host}]" if ":" in host and not host.startswith("[") else host


@dataclass(slots=True)
class SyncTarget:
    name: str
    host: str
    ssh_port: int
    ssh_user: str
    remote_path: str
    mode: str

    def to_payload(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "host": self.host,
            "ssh_port": self.ssh_port,
            "ssh_user": self.ssh_user,
            "remote_path": self.remote_path,
            "mode": self.mode,
        }


def parse_sync_target(info: ServiceInfo | None) -> SyncTarget | None:
    if info is None:
        return None

    properties = {
        bytes(key).decode("utf-8", errors="ignore"): bytes(value).decode("utf-8", errors="ignore")
        for key, value in (info.properties or {}).items()
    }
    addresses = info.parsed_addresses()
    host = properties.get("host") or (addresses[0] if addresses else "")
    ssh_user = properties.get("ssh_user", "").strip()
    remote_path = properties.get("remote_path", "").strip()
    mode = properties.get("mode", "").strip()

    if not host or not ssh_user or not remote_path:
        return None

    ssh_port_text = properties.get("ssh_port") or str(info.port or "").strip()
    try:
        ssh_port = int(ssh_port_text)
    except (TypeError, ValueError):
        return None

    return SyncTarget(
        name=properties.get("name") or info.name,
        host=host,
        ssh_port=ssh_port,
        ssh_user=ssh_user,
        remote_path=remote_path,
        mode=mode or "unknown",
    )


class SyncServiceRegistry(ServiceListener):
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._services: dict[str, SyncTarget] = {}

    def _update(self, zeroconf: Zeroconf, service_type: str, name: str) -> None:
        info = zeroconf.get_service_info(service_type, name, timeout=1000)
        target = parse_sync_target(info)
        if target is None:
            return
        with self._lock:
            self._services[name] = target

    def add_service(self, zeroconf: Zeroconf, service_type: str, name: str) -> None:
        self._update(zeroconf, service_type, name)

    def update_service(self, zeroconf: Zeroconf, service_type: str, name: str) -> None:
        self._update(zeroconf, service_type, name)

    def remove_service(self, zeroconf: Zeroconf, service_type: str, name: str) -> None:
        with self._lock:
            self._services.pop(name, None)

    def preferred_target(self) -> SyncTarget | None:
        with self._lock:
            candidates = sorted(self._services.values(), key=lambda item: item.name.lower())
            return candidates[0] if candidates else None


class SyncServiceDiscovery:
    def __init__(self, service_type: str, registry: SyncServiceRegistry | None = None) -> None:
        self.service_type = service_type
        self.registry = registry or SyncServiceRegistry()
        self._zeroconf: Zeroconf | None = None
        self._watcher: ServiceBrowser | None = None

    async def start(self) -> None:
        self._zeroconf = Zeroconf()
        self._watcher = ServiceBrowser(self._zeroconf, self.service_type, self.registry)

    async def stop(self) -> None:
        if self._watcher is not None:
            self._watcher.cancel()
            self._watcher = None
        if self._zeroconf is not None:
            self._zeroconf.close()
            self._zeroconf = None

    def preferred_target(self) -> SyncTarget | None:
        return self.registry.preferred_target()


class AutoSyncManager:
    def __init__(
        self,
        *,
        enabled: bool,
        source_dir: Path,
        service_type: str,
        settle_delay_seconds: float,
        poll_interval_seconds: float,
        rsync_executable: str,
        ssh_connect_timeout_seconds: float,
        retry_backoff_seconds: float,
        discovery: SyncServiceDiscovery | Any | None = None,
        signature_provider: Callable[[Path], tuple[tuple[str, int, int], ...]] | None = None,
        subprocess_factory: Callable[..., Any] | None = None,
    ) -> None:
        self.enabled = enabled
        self.source_dir = source_dir
        self.service_type = service_type
        self.settle_delay_seconds = settle_delay_seconds
        self.poll_interval_seconds = poll_interval_seconds
        self.rsync_executable = rsync_executable
        self.ssh_connect_timeout_seconds = ssh_connect_timeout_seconds
        self.retry_backoff_seconds = retry_backoff_seconds
        self.discovery = discovery or SyncServiceDiscovery(service_type)
        self._signature_provider = signature_provider or directory_signature
        self._subprocess_factory = subprocess_factory or asyncio.create_subprocess_exec
        self._task: asyncio.Task[None] | None = None
        self._stopping = False
        self._last_signature: tuple[tuple[str, int, int], ...] | None = None
        self._dirty = False
        self._last_change_monotonic: float | None = None
        self._last_change_at: float | None = None
        self._sync_task: asyncio.Task[None] | None = None
        self._current_target: SyncTarget | None = None
        self._last_discovery_at: float | None = None
        self.state = "idle"
        self.last_sync_started_at: float | None = None
        self.last_sync_finished_at: float | None = None
        self.last_error: str | None = None
        self.last_sync_output: str = ""

    async def start(self) -> None:
        if not self.enabled:
            return
        self._stopping = False
        await self.discovery.start()
        self._last_signature = self._signature_provider(self.source_dir)
        self._mark_dirty()
        self._task = asyncio.create_task(self._run(), name="desktop-auto-sync")

    async def stop(self) -> None:
        self._stopping = True
        if self._task is not None:
            self._task.cancel()
            with suppress(asyncio.CancelledError):
                await self._task
            self._task = None
        if self._sync_task is not None:
            self._sync_task.cancel()
            with suppress(asyncio.CancelledError):
                await self._sync_task
            self._sync_task = None
        await self.discovery.stop()

    def snapshot(self) -> dict[str, Any]:
        quiet_remaining = 0.0
        if self._dirty and self._last_change_monotonic is not None:
            quiet_remaining = max(0.0, self.settle_delay_seconds - (time.monotonic() - self._last_change_monotonic))

        return {
            "enabled": self.enabled,
            "state": self.state,
            "source_dir": str(self.source_dir),
            "service_type": self.service_type,
            "target_available": self._current_target is not None,
            "target": self._current_target.to_payload() if self._current_target is not None else None,
            "dirty": self._dirty,
            "settle_delay_seconds": self.settle_delay_seconds,
            "quiet_seconds_remaining": round(quiet_remaining, 3),
            "last_change_at": self._last_change_at,
            "last_discovery_at": self._last_discovery_at,
            "last_sync_started_at": self.last_sync_started_at,
            "last_sync_finished_at": self.last_sync_finished_at,
            "last_error": self.last_error,
            "last_sync_output": self.last_sync_output,
        }

    def _mark_dirty(self) -> None:
        now = time.time()
        self._dirty = True
        self._last_change_at = now
        self._last_change_monotonic = time.monotonic()
        if self._sync_task is None:
            self.state = "waiting_for_quiet"

    async def _run(self) -> None:
        while not self._stopping:
            target = self.discovery.preferred_target()
            if target != self._current_target:
                previous = self._current_target
                self._current_target = target
                self._last_discovery_at = time.time() if target is not None else self._last_discovery_at
                if previous is None and target is not None:
                    self._mark_dirty()

            current_signature = self._signature_provider(self.source_dir)
            if self._last_signature is None:
                self._last_signature = current_signature
            elif current_signature != self._last_signature:
                self._last_signature = current_signature
                self._mark_dirty()

            if self._sync_task is not None and self._sync_task.done():
                with suppress(asyncio.CancelledError):
                    await self._sync_task
                self._sync_task = None

            if self._sync_task is None:
                if self._dirty:
                    self.state = "waiting_for_quiet"
                    is_quiet = self._last_change_monotonic is not None and (
                        time.monotonic() - self._last_change_monotonic >= self.settle_delay_seconds
                    )
                    if is_quiet and self._current_target is not None:
                        self._dirty = False
                        self._sync_task = asyncio.create_task(self._run_sync(self._current_target), name="desktop-rsync")
                elif self.state != "error":
                    self.state = "idle"

            await asyncio.sleep(self.poll_interval_seconds)

    async def _run_sync(self, target: SyncTarget) -> None:
        self.state = "syncing"
        self.last_error = None
        self.last_sync_output = ""
        self.last_sync_started_at = time.time()
        try:
            if not self.source_dir.exists():
                self.state = "idle"
                return

            command = self._build_rsync_command(target)
            process = await self._subprocess_factory(
                *command,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
            )

            output_lines: list[str] = []
            if process.stdout is not None:
                while True:
                    line = await process.stdout.readline()
                    if not line:
                        break
                    output_lines.append(line.decode("utf-8", errors="replace").rstrip())

            return_code = await process.wait()
            self.last_sync_output = "\n".join(line for line in output_lines if line).strip()
            if return_code != 0:
                raise RuntimeError(f"rsync exited with code {return_code}.")
            self.state = "idle"
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self.last_error = str(exc)
            self.state = "error"
            if self.retry_backoff_seconds > 0:
                await asyncio.sleep(self.retry_backoff_seconds)
        finally:
            self.last_sync_finished_at = time.time()

    def _build_rsync_command(self, target: SyncTarget) -> list[str]:
        ssh_command = [
            "ssh",
            "-p",
            str(target.ssh_port),
            "-o",
            f"ConnectTimeout={max(1, int(self.ssh_connect_timeout_seconds))}",
            "-o",
            "BatchMode=yes",
        ]
        remote_path = shlex.quote(target.remote_path)
        destination = f"{target.ssh_user}@{format_host_for_ssh(target.host)}:{remote_path}"
        return [
            self.rsync_executable,
            "-az",
            "--partial",
            "-e",
            " ".join(ssh_command),
            f"{self.source_dir}/",
            destination,
        ]
