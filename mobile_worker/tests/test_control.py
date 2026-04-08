from __future__ import annotations

import asyncio
import json

import pytest
import websockets

from mobile_worker.control import ControlClient, DiscoveredService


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
