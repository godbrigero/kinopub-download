from __future__ import annotations

import asyncio
import json

import pytest
import websockets

from mobile_worker.control import ControlClient, DiscoveredService, WorkerServiceAdvertiser


@pytest.mark.asyncio
async def test_control_client_sends_expected_messages() -> None:
    received: list[dict[str, object]] = []
    ready = asyncio.Event()

    async def handler(connection: websockets.ServerConnection) -> None:
        for _ in range(3):
            payload = json.loads(await connection.recv())
            received.append(payload)
            if payload.get("type") == "worker_online":
                await connection.send(json.dumps({"type": "ping"}))
                ready.set()
        await connection.wait_closed()

    async with websockets.serve(handler, "127.0.0.1", 0) as server:
        port = server.sockets[0].getsockname()[1]
        client = ControlClient(service_type="_kinopub-phone._tcp.local.", worker_port=8877)
        client._registry._services["test"] = DiscoveredService(name="test", host="127.0.0.1", port=port)
        await client.start()
        await ready.wait()
        await client.notify_library_changed()
        await asyncio.sleep(0.5)
        await client.stop()

    assert [payload["type"] for payload in received[:3]] == ["hello", "worker_online", "library_changed"]


def test_worker_service_advertiser_allows_name_change(monkeypatch: pytest.MonkeyPatch) -> None:
    recorded: dict[str, object] = {}

    class FakeZeroconf:
        def register_service(self, info, allow_name_change=False):
            recorded["allow_name_change"] = allow_name_change
            info.name = f"Renamed.{info.type}"

        def close(self) -> None:
            recorded["closed"] = True

        def unregister_service(self, info) -> None:
            recorded["unregistered"] = info.name

    monkeypatch.setattr("mobile_worker.control.Zeroconf", FakeZeroconf)

    advertiser = WorkerServiceAdvertiser(
        service_type="_kinopub-worker._tcp.local.",
        service_name="MvPlay Pi",
        host="192.168.77.1",
        port=8877,
        mode="pi-hotspot",
    )
    advertiser._start_sync()

    assert recorded["allow_name_change"] is True
    assert advertiser._service_info is not None
    assert advertiser._service_info.name.startswith("Renamed.")


def test_worker_service_advertiser_includes_extra_properties(monkeypatch: pytest.MonkeyPatch) -> None:
    recorded: dict[str, object] = {}

    class FakeZeroconf:
        def register_service(self, info, allow_name_change=False):
            recorded["properties"] = info.properties

        def close(self) -> None:
            return None

        def unregister_service(self, info) -> None:
            return None

    monkeypatch.setattr("mobile_worker.control.Zeroconf", FakeZeroconf)

    advertiser = WorkerServiceAdvertiser(
        service_type="_kinopub-sync._tcp.local.",
        service_name="Kinopub Pi Sync",
        host="192.168.77.1",
        port=22,
        mode="pi-hotspot",
        extra_properties={
            b"ssh_port": b"22",
            b"ssh_user": b"pi",
            b"remote_path": b"/home/pi/Videos",
        },
    )
    advertiser._start_sync()

    properties = recorded["properties"]
    assert properties[b"ssh_port"] == b"22"
    assert properties[b"ssh_user"] == b"pi"
    assert properties[b"remote_path"] == b"/home/pi/Videos"
