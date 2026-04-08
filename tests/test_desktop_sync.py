from __future__ import annotations

import asyncio
import sys
from pathlib import Path

import pytest
from zeroconf import ServiceInfo

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from desktop_sync import AutoSyncManager, SyncServiceRegistry, SyncTarget, parse_sync_target


class ManualDiscovery:
    def __init__(self) -> None:
        self.target: SyncTarget | None = None

    async def start(self) -> None:
        return None

    async def stop(self) -> None:
        return None

    def preferred_target(self) -> SyncTarget | None:
        return self.target


class FakeProcess:
    def __init__(self, *, return_code: int = 0, wait_event: asyncio.Event | None = None) -> None:
        self.return_code = return_code
        self.wait_event = wait_event
        self.stdout = None

    async def wait(self) -> int:
        if self.wait_event is not None:
            await self.wait_event.wait()
        return self.return_code


async def wait_until(predicate, timeout: float = 1.5) -> None:
    deadline = asyncio.get_running_loop().time() + timeout
    while asyncio.get_running_loop().time() < deadline:
        if predicate():
            return
        await asyncio.sleep(0.01)
    raise AssertionError("Timed out waiting for predicate.")


def test_parse_sync_target_reads_expected_properties() -> None:
    info = ServiceInfo(
        type_="_kinopub-sync._tcp.local.",
        name="Kinopub Pi Sync._kinopub-sync._tcp.local.",
        addresses=[b"\x7f\x00\x00\x01"],
        port=22,
        properties={
            b"host": b"192.168.77.1",
            b"ssh_port": b"2222",
            b"ssh_user": b"pi",
            b"remote_path": b"/home/pi/Videos",
            b"mode": b"pi-hotspot",
            b"name": b"Kinopub Pi Sync",
        },
    )

    target = parse_sync_target(info)

    assert target is not None
    assert target.host == "192.168.77.1"
    assert target.ssh_port == 2222
    assert target.ssh_user == "pi"
    assert target.remote_path == "/home/pi/Videos"


def test_sync_registry_updates_from_zeroconf_info() -> None:
    class FakeZeroconf:
        def get_service_info(self, service_type: str, name: str, timeout: int = 1000):
            return ServiceInfo(
                type_=service_type,
                name=name,
                addresses=[b"\x7f\x00\x00\x01"],
                port=22,
                properties={
                    b"host": b"192.168.77.1",
                    b"ssh_port": b"22",
                    b"ssh_user": b"pi",
                    b"remote_path": b"/srv/media",
                    b"mode": b"pi-hotspot",
                    b"name": b"Kinopub Pi Sync",
                },
            )

    registry = SyncServiceRegistry()
    registry.add_service(FakeZeroconf(), "_kinopub-sync._tcp.local.", "Kinopub Pi Sync._kinopub-sync._tcp.local.")

    target = registry.preferred_target()
    assert target is not None
    assert target.remote_path == "/srv/media"


@pytest.mark.asyncio
async def test_auto_sync_waits_for_quiet_period_before_sync(tmp_path: Path) -> None:
    source_dir = tmp_path / "downloads"
    source_dir.mkdir()
    movie = source_dir / "Movie.mkv"
    movie.write_text("v1", encoding="utf-8")

    discovery = ManualDiscovery()
    discovery.target = SyncTarget(
        name="Pi",
        host="127.0.0.1",
        ssh_port=22,
        ssh_user="pi",
        remote_path="/srv/media",
        mode="pi-hotspot",
    )

    commands: list[list[str]] = []

    async def subprocess_factory(*command, **kwargs):
        commands.append(list(command))
        return FakeProcess(return_code=0)

    manager = AutoSyncManager(
        enabled=True,
        source_dir=source_dir,
        service_type="_kinopub-sync._tcp.local.",
        settle_delay_seconds=0.08,
        poll_interval_seconds=0.01,
        rsync_executable="rsync",
        ssh_connect_timeout_seconds=1,
        retry_backoff_seconds=0,
        discovery=discovery,
        subprocess_factory=subprocess_factory,
    )

    await manager.start()
    movie.write_text("v2", encoding="utf-8")
    await asyncio.sleep(0.03)
    movie.write_text("v3", encoding="utf-8")
    await asyncio.sleep(0.03)

    assert commands == []

    await wait_until(lambda: len(commands) == 1)
    assert manager.snapshot()["state"] == "idle"
    await manager.stop()


@pytest.mark.asyncio
async def test_auto_sync_queues_follow_up_sync_when_source_changes_during_sync(tmp_path: Path) -> None:
    source_dir = tmp_path / "downloads"
    source_dir.mkdir()
    movie = source_dir / "Movie.mkv"
    movie.write_text("v1", encoding="utf-8")

    discovery = ManualDiscovery()
    discovery.target = SyncTarget(
        name="Pi",
        host="127.0.0.1",
        ssh_port=22,
        ssh_user="pi",
        remote_path="/srv/media",
        mode="pi-hotspot",
    )

    commands: list[list[str]] = []
    first_done = asyncio.Event()

    async def subprocess_factory(*command, **kwargs):
        commands.append(list(command))
        if len(commands) == 1:
            return FakeProcess(return_code=0, wait_event=first_done)
        return FakeProcess(return_code=0)

    manager = AutoSyncManager(
        enabled=True,
        source_dir=source_dir,
        service_type="_kinopub-sync._tcp.local.",
        settle_delay_seconds=0.05,
        poll_interval_seconds=0.01,
        rsync_executable="rsync",
        ssh_connect_timeout_seconds=1,
        retry_backoff_seconds=0,
        discovery=discovery,
        subprocess_factory=subprocess_factory,
    )

    await manager.start()
    await wait_until(lambda: len(commands) == 1)

    movie.write_text("v2", encoding="utf-8")
    await asyncio.sleep(0.08)
    assert len(commands) == 1

    first_done.set()
    await wait_until(lambda: len(commands) == 2)
    await manager.stop()


@pytest.mark.asyncio
async def test_auto_sync_records_failure_and_retries_after_next_change(tmp_path: Path) -> None:
    source_dir = tmp_path / "downloads"
    source_dir.mkdir()
    movie = source_dir / "Movie.mkv"
    movie.write_text("v1", encoding="utf-8")

    discovery = ManualDiscovery()
    discovery.target = SyncTarget(
        name="Pi",
        host="127.0.0.1",
        ssh_port=22,
        ssh_user="pi",
        remote_path="/srv/media",
        mode="pi-hotspot",
    )

    commands: list[list[str]] = []
    return_codes = [23, 0]

    async def subprocess_factory(*command, **kwargs):
        commands.append(list(command))
        return FakeProcess(return_code=return_codes.pop(0))

    manager = AutoSyncManager(
        enabled=True,
        source_dir=source_dir,
        service_type="_kinopub-sync._tcp.local.",
        settle_delay_seconds=0.05,
        poll_interval_seconds=0.01,
        rsync_executable="rsync",
        ssh_connect_timeout_seconds=1,
        retry_backoff_seconds=0,
        discovery=discovery,
        subprocess_factory=subprocess_factory,
    )

    await manager.start()
    await wait_until(lambda: manager.snapshot()["state"] == "error")
    assert "rsync exited with code 23" in (manager.snapshot()["last_error"] or "")

    movie.write_text("v2", encoding="utf-8")
    await wait_until(lambda: len(commands) == 2)
    await wait_until(lambda: manager.snapshot()["state"] == "idle")
    await manager.stop()
