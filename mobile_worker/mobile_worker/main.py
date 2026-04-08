from __future__ import annotations

import argparse

import uvicorn

from .app import create_app
from .config import (
    DEFAULT_PI_HOTSPOT_ADDRESS,
    DEFAULT_PI_SERVICE_NAME,
    WorkerSettings,
)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Kinopub mobile worker")
    subparsers = parser.add_subparsers(dest="command", required=True)

    serve = subparsers.add_parser("serve", help="Run the wired mobile worker")
    serve.add_argument("--host", default="0.0.0.0")
    serve.add_argument("--port", type=int, default=8877)
    serve.add_argument(
        "--disable-control",
        action="store_true",
        help="Disable the outbound Bonjour/WebSocket control client. Use this on Raspberry Pi.",
    )
    serve.add_argument(
        "--pi-mode",
        action="store_true",
        help="Raspberry Pi mode: bind normally but skip the Mac-only control channel.",
    )
    serve.add_argument(
        "--advertise-host",
        default=DEFAULT_PI_HOTSPOT_ADDRESS,
        help="IP address to advertise in the Bonjour worker record.",
    )
    serve.add_argument(
        "--service-name",
        default=DEFAULT_PI_SERVICE_NAME,
        help="Friendly Bonjour service name for Pi discovery.",
    )
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    if args.command == "serve":
        disable_control = bool(args.disable_control or args.pi_mode)
        worker_name = args.service_name if args.pi_mode else "kinopub-mobile-worker"
        settings = WorkerSettings(
            host=args.host,
            port=args.port,
            enable_control_client=not disable_control,
            worker_name=worker_name,
            enable_service_advertisement=bool(args.pi_mode),
            advertised_service_name=args.service_name,
            advertised_service_host=args.advertise_host,
        )
        app = create_app(settings)
        uvicorn.run(app, host=args.host, port=args.port, log_level="info")


if __name__ == "__main__":
    main()
