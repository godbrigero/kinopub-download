from __future__ import annotations

import os
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import ui_app
from runtime_cleanup import CleanupReport, cleanup_directory_children, prune_log_file


def test_cleanup_directory_children_leaves_recent_entries(tmp_path: Path) -> None:
    parent = tmp_path / "jobs"
    parent.mkdir()
    recent = parent / "recent-job"
    stale = parent / "stale-job"
    recent.mkdir()
    stale.mkdir()
    (recent / "data.bin").write_bytes(b"recent")
    (stale / "data.bin").write_bytes(b"stale")

    old_time = time.time() - 3600
    os.utime(stale, (old_time, old_time))
    os.utime(stale / "data.bin", (old_time, old_time))

    report = CleanupReport(scope="ui-test")
    cleanup_directory_children(parent, report=report, kind="ui-job", older_than_seconds=300)

    assert recent.exists()
    assert not stale.exists()
    assert report.reclaimed_bytes >= len(b"stale")


def test_prune_log_file_trims_to_tail(tmp_path: Path) -> None:
    log_path = tmp_path / "worker-launch.log"
    log_path.write_text("a" * 64 + "tail", encoding="utf-8")

    reclaimed = prune_log_file(log_path, max_bytes=32, keep_bytes=8)

    assert reclaimed > 0
    assert log_path.read_text("utf-8") == "aaaa" + "tail"


def test_ui_cleanup_runtime_removes_stale_artifacts(tmp_path: Path, monkeypatch) -> None:
    runtime_dir = tmp_path / "ui"
    comet_profile_dir = tmp_path / "comet-profile"
    jobs_dir = runtime_dir / "jobs"
    inspect_dir = runtime_dir / "inspect"
    for path in (jobs_dir / "job1", inspect_dir / "inspect1", comet_profile_dir / "Default"):
        path.mkdir(parents=True)
        (path / "payload.bin").write_bytes(b"payload")
        old_time = time.time() - 3600

        os.utime(path, (old_time, old_time))
        os.utime(path / "payload.bin", (old_time, old_time))

    monkeypatch.setattr(ui_app, "RUNTIME_DIR", runtime_dir)
    monkeypatch.setattr(ui_app, "COMET_PROFILE_DIR", comet_profile_dir)

    report = ui_app.cleanup_ui_runtime()

    assert not any(jobs_dir.iterdir())
    assert not any(inspect_dir.iterdir())
    assert not any(comet_profile_dir.iterdir())
    assert report.reclaimed_bytes > 0
