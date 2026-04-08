from __future__ import annotations

import os
import time
from pathlib import Path

from mobile_worker.library import MetadataCache


def test_metadata_cache_invalidates_on_mtime_change(tmp_path: Path) -> None:
    file_path = tmp_path / "sample.mkv"
    file_path.write_bytes(b"v1")
    calls: list[int] = []

    def fake_probe(_: Path) -> dict[str, object]:
        calls.append(len(calls) + 1)
        return {"generation": len(calls)}

    cache = MetadataCache(tmp_path / "metadata.json", probe_func=fake_probe)

    first = cache.get(file_path)
    assert first["generation"] == 1

    time.sleep(0.01)
    file_path.write_bytes(b"v2")
    os.utime(file_path, None)

    second = cache.get(file_path)
    assert second["generation"] == 2
    assert len(calls) == 2
