from __future__ import annotations

import asyncio
import json
import socket
import threading
from dataclasses import dataclass
from contextlib import suppress
from typing import Any

import websockets
from zeroconf import ServiceBrowser, ServiceInfo, ServiceListener, Zeroconf
from zeroconf._exceptions import NonUniqueNameException


def format_host_for_url(host: str) -> str:
    return f"[{host}]" if ":" in host and not host.startswith("[") else host


@dataclass(slots=True)
class DiscoveredService:
    name: str
    host: str
    port: int


class PhoneServiceRegistry(ServiceListener):
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._services: dict[str, DiscoveredService] = {}

    def _update(self, zeroconf: Zeroconf, service_type: str, name: str) -> None:
        info: ServiceInfo | None = zeroconf.get_service_info(service_type, name, timeout=1000)
        if info is None:
            return
        addresses = info.parsed_addresses()
        if not addresses:
            return
        preferred = next((address for address in addresses if ":" not in address), addresses[0])
        with self._lock:
            self._services[name] = DiscoveredService(name=name, host=preferred, port=info.port)

    def add_service(self, zeroconf: Zeroconf, service_type: str, name: str) -> None:
        self._update(zeroconf, service_type, name)

    def update_service(self, zeroconf: Zeroconf, service_type: str, name: str) -> None:
        self._update(zeroconf, service_type, name)

    def remove_service(self, zeroconf: Zeroconf, service_type: str, name: str) -> None:
        with self._lock:
            self._services.pop(name, None)

    def preferred_service(self) -> DiscoveredService | None:
        with self._lock:
            candidates = sorted(self._services.values(), key=lambda service: service.name.lower())
            return candidates[0] if candidates else None


class ControlClient:
    def __init__(self, service_type: str, worker_port: int, worker_name: str = "kinopub-mobile-worker") -> None:
        self.service_type = service_type
        self.worker_port = worker_port
        self.worker_name = worker_name
        self._registry = PhoneServiceRegistry()
        self._queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        self._task: asyncio.Task[None] | None = None
        self._watcher: ServiceBrowser | None = None
        self._zeroconf: Zeroconf | None = None
        self.connected_service: DiscoveredService | None = None
        self._stopping = False

    async def start(self) -> None:
        self._stopping = False
        self._zeroconf = Zeroconf()
        self._watcher = ServiceBrowser(self._zeroconf, self.service_type, self._registry)
        self._task = asyncio.create_task(self._run())

    async def stop(self) -> None:
        self._stopping = True
        await self._queue.put({"type": "__shutdown__"})
        if self._task is not None:
            try:
                await asyncio.wait_for(self._task, timeout=3)
            except asyncio.TimeoutError:
                self._task.cancel()
                with suppress(asyncio.CancelledError):
                    await self._task
        if self._watcher is not None:
            self._watcher.cancel()
        if self._zeroconf is not None:
            self._zeroconf.close()

    async def notify_library_changed(self) -> None:
        await self._queue.put({"type": "library_changed"})

    async def _run(self) -> None:
        while not self._stopping:
            service = self._registry.preferred_service()
            if service is None:
                self.connected_service = None
                await asyncio.sleep(2)
                continue

            url = f"ws://{format_host_for_url(service.host)}:{service.port}"
            try:
                async with websockets.connect(url, open_timeout=5, ping_interval=20, ping_timeout=20) as websocket:
                    self.connected_service = service
                    await websocket.send(
                        json.dumps(
                            {
                                "type": "hello",
                                "payload": {
                                    "worker_name": self.worker_name,
                                    "worker_port": self.worker_port,
                                    "host_name": socket.gethostname(),
                                },
                            }
                        )
                    )
                    await websocket.send(json.dumps({"type": "worker_online"}))
                    consumer = asyncio.create_task(self._consume(websocket))
                    producer = asyncio.create_task(self._produce(websocket))
                    try:
                        done, pending = await asyncio.wait(
                            {consumer, producer},
                            return_when=asyncio.FIRST_EXCEPTION,
                        )
                        for task in done:
                            await task
                    finally:
                        for task in (consumer, producer):
                            task.cancel()
                        for task in (consumer, producer):
                            with suppress(asyncio.CancelledError):
                                await task
            except asyncio.CancelledError:
                raise
            except Exception:
                self.connected_service = None
                if self._stopping:
                    return
                await asyncio.sleep(2)

    async def _consume(self, websocket: websockets.ClientConnection) -> None:
        async for raw_message in websocket:
            try:
                payload = json.loads(raw_message)
            except json.JSONDecodeError:
                continue
            if payload.get("type") == "ping":
                continue

    async def _produce(self, websocket: websockets.ClientConnection) -> None:
        try:
            while True:
                payload = await self._queue.get()
                if payload.get("type") == "__shutdown__":
                    return
                await websocket.send(json.dumps(payload))
        except asyncio.CancelledError:
            return


class WorkerServiceAdvertiser:
    def __init__(
        self,
        *,
        service_type: str,
        service_name: str,
        host: str,
        port: int,
        mode: str,
        extra_properties: dict[bytes, bytes] | None = None,
    ) -> None:
        self.service_type = service_type
        self.service_name = service_name
        self.host = host
        self.port = port
        self.mode = mode
        self.extra_properties = extra_properties or {}
        self._zeroconf: Zeroconf | None = None
        self._service_info: ServiceInfo | None = None

    async def start(self) -> None:
        await asyncio.to_thread(self._start_sync)

    async def stop(self) -> None:
        await asyncio.to_thread(self._stop_sync)

    def _start_sync(self) -> None:
        if self._zeroconf is not None:
            return

        properties = {
            b"host": self.host.encode("utf-8"),
            b"port": str(self.port).encode("utf-8"),
            b"mode": self.mode.encode("utf-8"),
            b"name": self.service_name.encode("utf-8"),
        }
        properties.update(self.extra_properties)
        info = ServiceInfo(
            type_=self.service_type,
            name=f"{self.service_name}.{self.service_type}",
            addresses=[socket.inet_aton(self.host)],
            port=self.port,
            properties=properties,
        )
        zeroconf = Zeroconf()
        try:
            zeroconf.register_service(info, allow_name_change=True)
        except NonUniqueNameException:
            zeroconf.close()
            raise
        self._zeroconf = zeroconf
        self._service_info = info

    def _stop_sync(self) -> None:
        if self._zeroconf is None or self._service_info is None:
            return
        self._zeroconf.unregister_service(self._service_info)
        self._zeroconf.close()
        self._service_info = None
        self._zeroconf = None
