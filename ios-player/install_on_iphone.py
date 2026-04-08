#!/usr/bin/env python3

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any


PROJECT_ROOT = Path(__file__).resolve().parent
XCODE_PROJECT = PROJECT_ROOT / "KinopubPhonePlayer.xcodeproj"
TARGET_NAME = "KinopubPhonePlayer"
DEFAULT_BUNDLE_ID = "com.godbrigero.KinopubPhonePlayer"
DEFAULT_CONFIGURATION = "Debug"
DEFAULT_BUILD_DIR = PROJECT_ROOT / ".build" / "device-install"
DEVICECTL = Path("/Applications/Xcode.app/Contents/Developer/usr/bin/devicectl")
LAST_DEVICE_PATH = PROJECT_ROOT / ".last-used-device.json"


def run_command(
    command: list[str],
    *,
    capture_output: bool = False,
    check: bool = True,
    env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    kwargs: dict[str, Any] = {
        "text": True,
        "check": check,
    }
    if capture_output:
        kwargs["capture_output"] = True
    return subprocess.run(command, env=env, **kwargs)


def run_devicectl_json(command: list[str]) -> dict[str, Any]:
    with tempfile.NamedTemporaryFile(suffix=".json", delete=False) as handle:
        json_path = Path(handle.name)
    try:
        result = run_command(
            [str(DEVICECTL), *command, "--json-output", str(json_path)],
            capture_output=True,
            check=False,
        )
        if result.returncode != 0:
            combined = f"{result.stdout}\n{result.stderr}".strip()
            raise SystemExit(combined or "devicectl failed.")
        return json.loads(json_path.read_text("utf-8"))
    finally:
        json_path.unlink(missing_ok=True)


def nested_get(payload: dict[str, Any], path: str) -> Any:
    current: Any = payload
    for chunk in path.split("."):
        if not isinstance(current, dict):
            return None
        current = current.get(chunk)
    return current


def recursive_find_first(payload: Any, keys: set[str]) -> Any:
    if isinstance(payload, dict):
        for key, value in payload.items():
            if key in keys and isinstance(value, (str, int, float, bool)):
                return value
            found = recursive_find_first(value, keys)
            if found is not None:
                return found
    elif isinstance(payload, list):
        for item in payload:
            found = recursive_find_first(item, keys)
            if found is not None:
                return found
    return None


def summarize_device(payload: dict[str, Any]) -> dict[str, str]:
    identifier_paths = (
        "identifier",
        "hardwareProperties.udid",
        "deviceProperties.udid",
        "udid",
    )
    name_paths = (
        "deviceProperties.name",
        "name",
        "hardwareProperties.name",
    )
    os_paths = (
        "deviceProperties.osVersionNumber",
        "softwareProperties.osVersionNumber",
        "osVersionNumber",
        "deviceProperties.osVersion",
    )
    model_paths = (
        "hardwareProperties.productType",
        "deviceProperties.productType",
        "hardwareProperties.modelNumber",
    )
    transport_paths = (
        "connectionProperties.transportType",
        "transportType",
    )

    def pick(paths: tuple[str, ...], fallback_keys: set[str]) -> str | None:
        for path in paths:
            value = nested_get(payload, path)
            if value not in (None, ""):
                return str(value)
        value = recursive_find_first(payload, fallback_keys)
        return None if value in (None, "") else str(value)

    identifier = pick(identifier_paths, {"identifier", "udid"})
    name = pick(name_paths, {"name", "deviceName"})
    os_version = pick(os_paths, {"osVersionNumber", "osVersion"})
    model = pick(model_paths, {"productType", "modelNumber"})
    transport = pick(transport_paths, {"transportType"})
    return {
        "identifier": identifier or "",
        "name": name or "Unknown iPhone",
        "os_version": os_version or "Unknown iOS",
        "model": model or "Unknown model",
        "transport": transport or "unknown transport",
    }


def connected_devices() -> list[dict[str, str]]:
    payload = run_devicectl_json(["list", "devices", "--timeout", "10"])
    devices = payload.get("result", {}).get("devices", [])
    if not isinstance(devices, list):
        return []
    summaries = [summarize_device(device) for device in devices]
    return [device for device in summaries if device["identifier"]]


def ensure_tools() -> None:
    if shutil.which("xcodebuild") is None:
        raise SystemExit("xcodebuild is not installed or not on PATH.")
    if not DEVICECTL.exists():
        raise SystemExit(f"devicectl was not found at {DEVICECTL}. Install Xcode first.")


def ensure_project_is_buildable() -> None:
    result = run_command(
        [
            "xcodebuild",
            "-project",
            str(XCODE_PROJECT),
            "-target",
            TARGET_NAME,
            "-sdk",
            "iphoneos",
            "-showBuildSettings",
        ],
        capture_output=True,
        check=False,
    )
    if result.returncode == 0:
        return

    combined = f"{result.stdout}\n{result.stderr}".strip()
    if "runFirstLaunch" in combined or "plug-in failed to load" in combined:
        raise SystemExit(
            "Xcode command line tools are not fully initialized.\n"
            "Run: sudo xcodebuild -runFirstLaunch\n"
            "Then open Xcode once and rerun this installer."
        )
    raise SystemExit(combined or "xcodebuild could not read the iPhone project.")


def prompt(text: str, *, default: str | None = None) -> str:
    suffix = f" [{default}]" if default else ""
    value = input(f"{text}{suffix}: ").strip()
    return value or (default or "")


def load_last_used_values() -> dict[str, str]:
    if not LAST_DEVICE_PATH.exists():
        return {}
    try:
        payload = json.loads(LAST_DEVICE_PATH.read_text("utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    if not isinstance(payload, dict):
        return {}

    values: dict[str, str] = {}
    for key in ("identifier", "name", "team_id", "bundle_id"):
        value = payload.get(key)
        if isinstance(value, str) and value:
            values[key] = value
    return values


def save_last_used_values(device: dict[str, str], team_id: str, bundle_id: str) -> None:
    payload: dict[str, str] = {
        "identifier": device["identifier"],
        "name": device["name"],
        "team_id": team_id,
        "bundle_id": bundle_id,
    }
    LAST_DEVICE_PATH.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")


def choose_device(devices: list[dict[str, str]], preferred_id: str | None) -> dict[str, str]:
    if preferred_id:
        for device in devices:
            if device["identifier"] == preferred_id or device["name"] == preferred_id:
                return device
        raise SystemExit(f"Device '{preferred_id}' was not found in the connected device list.")

    if not devices:
        raise SystemExit(
            "No connected iPhone was detected.\n"
            "Check the Lightning cable, unlock the phone, tap Trust, and rerun the script."
        )

    if len(devices) == 1:
        return devices[0]

    print("\nConnected devices:")
    for index, device in enumerate(devices, start=1):
        print(
            f"  {index}. {device['name']} | {device['os_version']} | {device['model']} | "
            f"{device['transport']} | {device['identifier']}"
        )
    while True:
        choice = input("Choose a device number: ").strip()
        if choice.isdigit() and 1 <= int(choice) <= len(devices):
            return devices[int(choice) - 1]
        print("Enter one of the listed device numbers.")


def maybe_pair(device_identifier: str, requested: bool) -> None:
    if not requested:
        return
    print("\nPairing with the iPhone through Apple device tools...")
    run_command([str(DEVICECTL), "manage", "pair", "--device", device_identifier], check=True)


def build_app(team_id: str, bundle_id: str, configuration: str, build_dir: Path) -> Path:
    build_dir.mkdir(parents=True, exist_ok=True)
    configuration_dir = build_dir / f"{configuration}-iphoneos"
    print("\nBuilding signed iPhone app...")
    command = [
        "xcodebuild",
        "-project",
        str(XCODE_PROJECT),
        "-target",
        TARGET_NAME,
        "-configuration",
        configuration,
        "-sdk",
        "iphoneos",
        "-allowProvisioningUpdates",
        "-allowProvisioningDeviceRegistration",
        f"SYMROOT={build_dir}",
        "CODE_SIGN_STYLE=Automatic",
        f"DEVELOPMENT_TEAM={team_id}",
        f"PRODUCT_BUNDLE_IDENTIFIER={bundle_id}",
        "build",
    ]
    run_command(command, check=True)
    app_path = configuration_dir / f"{TARGET_NAME}.app"
    if not app_path.exists():
        raise SystemExit(f"Build finished but the app bundle was not found at {app_path}")
    return app_path


def install_app(device_identifier: str, app_path: Path) -> None:
    print("\nInstalling the app onto the iPhone...")
    run_command([str(DEVICECTL), "device", "install", "app", "--device", device_identifier, str(app_path)], check=True)


def launch_app(device_identifier: str, bundle_id: str) -> None:
    print("\nLaunching the app on the iPhone...")
    run_command(
        [
            str(DEVICECTL),
            "device",
            "process",
            "launch",
            "--device",
            device_identifier,
            "--terminate-existing",
            bundle_id,
        ],
        check=True,
    )


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Build and install KinopubPhonePlayer on a connected iPhone.")
    parser.add_argument("--team-id", help="Apple Developer Team ID for automatic signing.")
    parser.add_argument("--bundle-id", default=DEFAULT_BUNDLE_ID, help="Bundle identifier to sign and install.")
    parser.add_argument("--configuration", default=DEFAULT_CONFIGURATION, choices=["Debug", "Release"])
    parser.add_argument("--device", help="Device identifier or name. If omitted, the script auto-selects or prompts.")
    parser.add_argument(
        "--use-last-device",
        action="store_true",
        help="Reuse the Apple Developer Team ID saved from the previous install.",
    )
    parser.add_argument(
        "--use-last-app-id",
        action="store_true",
        help="Reuse the bundle identifier saved from the previous install.",
    )
    parser.add_argument("--pair", action="store_true", help="Attempt to pair with the device before installing.")
    parser.add_argument("--launch", action="store_true", help="Launch the app after installation.")
    parser.add_argument("--list-devices", action="store_true", help="List connected devices and exit.")
    parser.add_argument("--build-dir", type=Path, default=DEFAULT_BUILD_DIR, help="Build output folder.")
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    ensure_tools()
    ensure_project_is_buildable()
    last_used = load_last_used_values()

    devices = connected_devices()
    if args.list_devices:
        if not devices:
            print("No connected iPhone was detected.")
            return
        for device in devices:
            print(
                f"{device['name']} | {device['os_version']} | {device['model']} | "
                f"{device['transport']} | {device['identifier']}"
            )
        return

    device = choose_device(devices, args.device)

    if args.use_last_device and args.team_id:
        raise SystemExit("Use either --team-id or --use-last-device, not both.")
    if args.use_last_app_id and args.bundle_id != DEFAULT_BUNDLE_ID:
        raise SystemExit("Use either --bundle-id or --use-last-app-id, not both.")

    team_id = args.team_id
    if args.use_last_device:
        team_id = last_used.get("team_id")
        if not team_id:
            raise SystemExit(
                f"No previously used Apple Developer Team ID was found at {LAST_DEVICE_PATH}.\n"
                "Run the installer once without --use-last-device, or pass --team-id explicitly."
            )
        print(f"Using previously selected Apple Developer Team ID: {team_id}")
    if not team_id:
        team_id = prompt("Apple Developer Team ID", default=last_used.get("team_id"))
    if not team_id:
        raise SystemExit("A Team ID is required for code signing.")

    bundle_id = args.bundle_id
    if args.use_last_app_id:
        bundle_id = last_used.get("bundle_id")
        if not bundle_id:
            raise SystemExit(
                f"No previously used app bundle ID was found at {LAST_DEVICE_PATH}.\n"
                "Run the installer once without --use-last-app-id, or pass --bundle-id explicitly."
            )
        print(f"Using previously selected app bundle ID: {bundle_id}")

    maybe_pair(device["identifier"], args.pair)
    app_path = build_app(team_id=team_id, bundle_id=bundle_id, configuration=args.configuration, build_dir=args.build_dir)
    install_app(device["identifier"], app_path)
    save_last_used_values(device, team_id, bundle_id)

    if args.launch:
        launch_app(device["identifier"], bundle_id)

    print("\nInstall complete.")
    print(f"Device: {device['name']} ({device['identifier']})")
    print(f"Team ID: {team_id}")
    print(f"Bundle ID: {bundle_id}")
    print(f"App bundle: {app_path}")
    if not args.launch:
        print("Open the app manually on the iPhone, or rerun with --launch.")


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\nCancelled.")
        sys.exit(130)
