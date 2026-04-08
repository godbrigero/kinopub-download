#!/usr/bin/env python3

from __future__ import annotations

import json
import shutil
import socket
import subprocess
import sys
from pathlib import Path


PROJECT_ROOT = Path(__file__).resolve().parent
WORKER_DIR = PROJECT_ROOT / "mobile_worker"
PORT = 8877
HOTSPOT_IP = "192.168.77.1"
SERVICE_NAME = "Kinopub Pi"


def list_candidate_hosts() -> list[str]:
    hosts: list[str] = []
    try:
        hostname = socket.gethostname()
        fqdn = socket.getfqdn()
        if hostname:
            hosts.append(hostname)
        if fqdn and fqdn not in hosts:
            hosts.append(fqdn)
    except OSError:
        pass

    try:
        output = subprocess.run(["hostname", "-I"], capture_output=True, text=True, check=True).stdout.strip()
        for token in output.split():
            if token not in hosts:
                hosts.append(token)
    except (subprocess.CalledProcessError, FileNotFoundError):
        pass

    if "raspberrypi.local" not in hosts:
        hosts.append("raspberrypi.local")
    if "kinopub-pi.local" not in hosts:
        hosts.append("kinopub-pi.local")
    if HOTSPOT_IP not in hosts:
        hosts.insert(0, HOTSPOT_IP)

    for fallback in ("172.20.10.2", "172.20.10.3", "172.20.10.4"):
        if fallback not in hosts:
            hosts.append(fallback)
    return hosts


def print_banner() -> None:
    print("Kinopub mobile worker: Raspberry Pi mode")
    print(f"Project: {WORKER_DIR}")
    print(f"Port: {PORT}")
    print(f"Bonjour service: {SERVICE_NAME} (_kinopub-worker._tcp)")
    print("\nLikely host values for the iPhone app:")
    for host in list_candidate_hosts():
        print(f"  - {host}")
    print("\nJoin the iPhone to the Kinopub Pi hotspot, then open the app and let Bonjour discovery find the worker.")
    print("If discovery fails, use the hotspot IP shown above as the manual fallback host.\n")


def main() -> None:
    if shutil.which("python3") is None:
        raise SystemExit("python3 is required")
    print_banner()
    command = [
        sys.executable,
        "-m",
        "mobile_worker.main",
        "serve",
        "--host",
        "0.0.0.0",
        "--port",
        str(PORT),
        "--pi-mode",
        "--advertise-host",
        HOTSPOT_IP,
        "--service-name",
        SERVICE_NAME,
    ]
    raise SystemExit(subprocess.call(command, cwd=WORKER_DIR))


if __name__ == "__main__":
    main()
