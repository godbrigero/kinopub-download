#!/usr/bin/env python3

from __future__ import annotations

import argparse
import json
import subprocess
import sys
import time
import urllib.error
import urllib.request
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import uvicorn
from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

from runtime_cleanup import (
    DEFAULT_UI_ARTIFACT_TTL_SECONDS,
    DEFAULT_UI_LOG_KEEP_BYTES,
    DEFAULT_UI_LOG_MAX_BYTES,
    CleanupReport,
    cleanup_directory_children,
    prune_log_file,
)


PROJECT_ROOT = Path(__file__).resolve().parent
WEB_DIR = PROJECT_ROOT / "web"
CONFIG_DIR = PROJECT_ROOT / "config"
RUNTIME_DIR = PROJECT_ROOT / ".runtime" / "ui"
COMET_PROFILE_DIR = PROJECT_ROOT / ".runtime" / "comet-profile"
WORKER_CONFIG_PATH = CONFIG_DIR / "worker.json"
WORKER_ENTRYPOINT = PROJECT_ROOT / "download_video.py"

DEFAULT_UI_HOST = "127.0.0.1"
DEFAULT_UI_PORT = 8421
DEFAULT_WORKER_HOST = "127.0.0.1"
DEFAULT_WORKER_PORT = 8766


def load_worker_config() -> dict[str, Any]:
    if not WORKER_CONFIG_PATH.exists():
        return {"host": DEFAULT_WORKER_HOST, "port": DEFAULT_WORKER_PORT}
    payload = json.loads(WORKER_CONFIG_PATH.read_text("utf-8"))
    if not isinstance(payload, dict):
        raise RuntimeError(f"Invalid worker config at {WORKER_CONFIG_PATH}.")
    return {
        "host": str(payload.get("host") or DEFAULT_WORKER_HOST),
        "port": int(payload.get("port") or DEFAULT_WORKER_PORT),
    }


def worker_http_url(config: dict[str, Any]) -> str:
    return f"http://{config['host']}:{config['port']}"


def worker_ws_url(config: dict[str, Any]) -> str:
    return f"ws://{config['host']}:{config['port']}"


def fetch_worker_json(config: dict[str, Any], path: str, timeout: float = 1.0) -> dict[str, Any] | None:
    url = f"{worker_http_url(config)}{path}"
    try:
        with urllib.request.urlopen(url, timeout=timeout) as response:
            return json.loads(response.read().decode("utf-8"))
    except (urllib.error.URLError, urllib.error.HTTPError, TimeoutError, json.JSONDecodeError):
        return None


def worker_alive(config: dict[str, Any]) -> bool:
    payload = fetch_worker_json(config, "/health", timeout=0.7)
    return bool(payload and payload.get("ok"))


def start_worker(config: dict[str, Any]) -> subprocess.Popen[str]:
    RUNTIME_DIR.mkdir(parents=True, exist_ok=True)
    log_path = RUNTIME_DIR / "worker-launch.log"
    prune_log_file(log_path, max_bytes=DEFAULT_UI_LOG_MAX_BYTES, keep_bytes=DEFAULT_UI_LOG_KEEP_BYTES)
    log_handle = log_path.open("a", encoding="utf-8")
    process = subprocess.Popen(
        [
            sys.executable,
            str(WORKER_ENTRYPOINT),
            "serve",
            "--host",
            str(config["host"]),
            "--port",
            str(config["port"]),
        ],
        cwd=PROJECT_ROOT,
        stdout=log_handle,
        stderr=subprocess.STDOUT,
        text=True,
    )
    return process


def ensure_worker(config: dict[str, Any], timeout: float = 8.0) -> bool:
    if worker_alive(config):
        return True

    start_worker(config)
    deadline = time.time() + timeout
    while time.time() < deadline:
        if worker_alive(config):
            return True
        time.sleep(0.25)
    return False


def cleanup_ui_runtime() -> CleanupReport:
    RUNTIME_DIR.mkdir(parents=True, exist_ok=True)
    report = CleanupReport(scope="ui-runtime")
    cleanup_directory_children(
        RUNTIME_DIR / "jobs",
        report=report,
        kind="ui-job",
        older_than_seconds=DEFAULT_UI_ARTIFACT_TTL_SECONDS,
        delete_hidden=True,
    )
    cleanup_directory_children(
        RUNTIME_DIR / "inspect",
        report=report,
        kind="ui-inspect",
        older_than_seconds=DEFAULT_UI_ARTIFACT_TTL_SECONDS,
        delete_hidden=True,
    )
    cleanup_directory_children(
        COMET_PROFILE_DIR,
        report=report,
        kind="comet-profile",
        older_than_seconds=DEFAULT_UI_ARTIFACT_TTL_SECONDS,
        delete_hidden=True,
    )
    return report.finish()


WORKER_CONFIG = load_worker_config()


@asynccontextmanager
async def lifespan(_: FastAPI):
    cleanup_ui_runtime()
    ensure_worker(WORKER_CONFIG)
    yield


app = FastAPI(title="Kinopub UI Host", lifespan=lifespan)
app.mount("/static", StaticFiles(directory=WEB_DIR), name="static")


@app.get("/")
async def index() -> FileResponse:
    return FileResponse(WEB_DIR / "index.html")


@app.get("/runtime-config")
async def runtime_config() -> dict[str, Any]:
    alive = ensure_worker(WORKER_CONFIG)
    runtime = fetch_worker_json(WORKER_CONFIG, "/runtime", timeout=1.2) if alive else None
    return {
        "worker_http_url": worker_http_url(WORKER_CONFIG),
        "worker_ws_url": worker_ws_url(WORKER_CONFIG),
        "worker_alive": alive,
        "runtime": runtime,
    }


@app.get("/health")
async def health() -> dict[str, Any]:
    return {"ok": True, "worker_alive": worker_alive(WORKER_CONFIG)}


def parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Kinopub UI host")
    parser.add_argument("--host", default=DEFAULT_UI_HOST)
    parser.add_argument("--port", type=int, default=DEFAULT_UI_PORT)
    return parser.parse_args(argv)


def main() -> None:
    args = parse_args(sys.argv[1:])
    uvicorn.run(app, host=args.host, port=args.port, log_level="info")


if __name__ == "__main__":
    main()
