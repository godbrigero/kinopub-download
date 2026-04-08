from __future__ import annotations

import argparse
from pathlib import Path

import uvicorn

from mobile_worker.app import create_app
from mobile_worker.config import WorkerSettings


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Run the Kinopub worker with test-specific paths.")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8877)
    parser.add_argument("--downloads-dir", type=Path, required=True)
    parser.add_argument("--runtime-dir", type=Path, required=True)
    parser.add_argument("--log-level", default="warning")
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    downloads_dir = args.downloads_dir.resolve()
    runtime_dir = args.runtime_dir.resolve()
    runtime_dir.mkdir(parents=True, exist_ok=True)

    settings = WorkerSettings(
        host=args.host,
        port=args.port,
        downloads_dir=downloads_dir,
        runtime_dir=runtime_dir,
        metadata_cache_path=runtime_dir / "metadata-cache.json",
        hls_dir=runtime_dir / "hls",
        vod_dir=runtime_dir / "vod",
        enable_control_client=False,
        enable_service_advertisement=False,
    )

    uvicorn.run(create_app(settings), host=args.host, port=args.port, log_level=args.log_level)


if __name__ == "__main__":
    main()
