#!/usr/bin/env python3

from __future__ import annotations

import argparse
import getpass
import ipaddress
import shlex
import shutil
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path


SCRIPT_DIR = Path(__file__).resolve().parent
REPO_ROOT = SCRIPT_DIR.parent
MOBILE_WORKER_DIR = REPO_ROOT / "mobile_worker"
DOWNLOADS_DIR = REPO_ROOT / "downloads"
SYSTEMD_DIR = MOBILE_WORKER_DIR / "systemd"

WORKER_SERVICE_TEMPLATE = SYSTEMD_DIR / "kinopub-mobile-worker.service.template"
HOTSPOT_SERVICE_TEMPLATE = SYSTEMD_DIR / "kinopub-hotspot.service.template"
HOSTAPD_TEMPLATE = SYSTEMD_DIR / "hostapd.conf.template"
DNSMASQ_TEMPLATE = SYSTEMD_DIR / "dnsmasq-kinopub.conf.template"
DEFAULT_HOSTAPD_TEMPLATE = SYSTEMD_DIR / "default-hostapd.template"
NM_UNMANAGED_TEMPLATE = SYSTEMD_DIR / "networkmanager-unmanaged.template"

DEFAULT_REMOTE_NAME = "kinopub-download-pi"
DEFAULT_PORT = 8877
DEFAULT_SSID = "MvPlay Pi"
DEFAULT_WIFI_PASSWORD = "kinopubmedia"
DEFAULT_SUBNET = "192.168.77.0/24"
DEFAULT_CHANNEL = 6
DEFAULT_INTERFACE = "wlan0"
DEFAULT_SERVICE_NAME = "MvPlay Pi"


def run_command(
    command: list[str], *, capture_output: bool = False, check: bool = True
) -> subprocess.CompletedProcess[str]:
    kwargs: dict[str, object] = {"text": True, "check": check}
    if capture_output:
        kwargs["capture_output"] = True
    return subprocess.run(command, **kwargs)


def prompt_if_missing(value: str | None, label: str, *, secret: bool = False) -> str:
    if value:
        return value
    entered = (
        getpass.getpass(f"{label}: ").strip() if secret else input(f"{label}: ").strip()
    )
    if not entered:
        raise SystemExit(f"{label} is required.")
    return entered


@dataclass(frozen=True, slots=True)
class HotspotConfig:
    ssid: str
    wifi_password: str
    subnet: str
    channel: int
    interface: str = DEFAULT_INTERFACE
    service_name: str = DEFAULT_SERVICE_NAME

    def __post_init__(self) -> None:
        if len(self.wifi_password) < 8 or len(self.wifi_password) > 63:
            raise SystemExit("Wi-Fi password must be between 8 and 63 characters.")
        if self.channel < 1 or self.channel > 11:
            raise SystemExit("Wi-Fi channel must be between 1 and 11.")
        if self.network.num_addresses < 32:
            raise SystemExit(
                "Subnet is too small. Use at least a /27-sized network for the hotspot."
            )

    @property
    def network(self) -> ipaddress.IPv4Network:
        network = ipaddress.ip_network(self.subnet, strict=False)
        if not isinstance(network, ipaddress.IPv4Network):
            raise SystemExit("Only IPv4 hotspot subnets are supported.")
        return network

    @property
    def gateway_ip(self) -> str:
        return str(ipaddress.ip_address(int(self.network.network_address) + 1))

    @property
    def gateway_cidr(self) -> str:
        return f"{self.gateway_ip}/{self.network.prefixlen}"

    @property
    def netmask(self) -> str:
        return str(self.network.netmask)

    @property
    def dhcp_start(self) -> str:
        first_host = int(self.network.network_address) + 1
        last_host = int(self.network.broadcast_address) - 1
        start = min(first_host + 19, last_host)
        return str(ipaddress.ip_address(start))

    @property
    def dhcp_end(self) -> str:
        first_host = int(self.network.network_address) + 1
        last_host = int(self.network.broadcast_address) - 1
        start = int(ipaddress.ip_address(self.dhcp_start))
        end = min(first_host + 139, last_host)
        end = max(end, start)
        return str(ipaddress.ip_address(end))

    @property
    def broadcast_ip(self) -> str:
        return str(self.network.broadcast_address)


class RaspberryPiDeployer:
    def __init__(
        self,
        *,
        host: str,
        user: str,
        password: str,
        port: int,
        remote_root: str | None,
        skip_downloads: bool,
        skip_system_packages: bool,
        offline_python: bool,
        no_start: bool,
        hotspot: HotspotConfig,
    ) -> None:
        self.host = host
        self.user = user
        self.password = password
        self.port = port
        self.remote_root = remote_root
        self.skip_downloads = skip_downloads
        self.skip_system_packages = skip_system_packages
        self.offline_python = offline_python
        self.no_start = no_start
        self.hotspot = hotspot
        self._remote_home: str | None = None
        self._activation_scheduled = False
        self._activation_log_path: str | None = None

    @property
    def remote_host(self) -> str:
        return f"{self.user}@{self.host}"

    @property
    def ssh_options(self) -> list[str]:
        return [
            "-o",
            "StrictHostKeyChecking=accept-new",
            "-o",
            "PreferredAuthentications=password",
            "-o",
            "PubkeyAuthentication=no",
            "-o",
            "ConnectTimeout=10",
        ]

    def sshpass_prefix(self) -> list[str]:
        return ["sshpass", "-p", self.password]

    def ensure_local_tools(self) -> None:
        missing = [
            name
            for name in ("sshpass", "ssh", "scp", "rsync")
            if shutil.which(name) is None
        ]
        if missing:
            raise SystemExit(f"Missing required local tools: {', '.join(missing)}")
        for required_path in (
            MOBILE_WORKER_DIR,
            DOWNLOADS_DIR,
            WORKER_SERVICE_TEMPLATE,
            HOTSPOT_SERVICE_TEMPLATE,
            HOSTAPD_TEMPLATE,
            DNSMASQ_TEMPLATE,
            DEFAULT_HOSTAPD_TEMPLATE,
            NM_UNMANAGED_TEMPLATE,
        ):
            if not required_path.exists():
                raise SystemExit(f"Required path was not found: {required_path}")

    def ssh_command(self, remote_command: str) -> list[str]:
        return [
            *self.sshpass_prefix(),
            "ssh",
            *self.ssh_options,
            self.remote_host,
            remote_command,
        ]

    def run_remote(
        self, remote_command: str, *, sudo: bool = False, capture_output: bool = False
    ) -> subprocess.CompletedProcess[str]:
        if sudo:
            remote_command = f"printf '%s\\n' {shlex.quote(self.password)} | sudo -S -p '' bash -lc {shlex.quote(remote_command)}"
        return run_command(
            self.ssh_command(remote_command), capture_output=capture_output
        )

    def remote_home(self) -> str:
        if self._remote_home is None:
            result = self.run_remote("printf '%s' \"$HOME\"", capture_output=True)
            home = result.stdout.strip()
            if not home:
                raise SystemExit("Could not determine the Raspberry Pi home directory.")
            self._remote_home = home
        return self._remote_home

    def resolved_remote_root(self) -> str:
        return self.remote_root or f"{self.remote_home()}/{DEFAULT_REMOTE_NAME}"

    def rsync_to_remote(
        self,
        source: Path,
        destination: str,
        *,
        delete: bool = False,
        checksum: bool = False,
        excludes: list[str] | None = None,
    ) -> None:
        command = [
            *self.sshpass_prefix(),
            "rsync",
            "-az",
            "--info=progress2",
            "--partial",
            "--append-verify",
        ]
        if checksum:
            command.append("--checksum")
        if delete:
            command.append("--delete")
        for pattern in excludes or []:
            command.extend(["--exclude", pattern])
        command.extend(
            [
                "-e",
                " ".join(["ssh", *self.ssh_options]),
                f"{source}/",
                f"{self.remote_host}:{destination}/",
            ]
        )
        run_command(command)

    def scp_to_remote(self, source: Path, destination: str) -> None:
        run_command(
            [
                *self.sshpass_prefix(),
                "scp",
                *self.ssh_options,
                str(source),
                f"{self.remote_host}:{destination}",
            ]
        )

    def install_system_packages(self) -> None:
        if self.skip_system_packages:
            print(
                "\nSkipping Raspberry Pi apt package installation and assuming all required system packages are already installed."
            )
            return
        print("\nInstalling Raspberry Pi system packages...")
        self.run_remote(
            "export DEBIAN_FRONTEND=noninteractive && "
            "apt-get update && "
            "apt-get install -y python3 python3-venv python3-pip ffmpeg rsync avahi-daemon libnss-mdns hostapd dnsmasq rfkill",
            sudo=True,
        )

    def sync_project(self) -> None:
        remote_root = self.resolved_remote_root()
        print(f"\nCreating deployment directory: {remote_root}")
        self.run_remote(
            f"mkdir -p {shlex.quote(remote_root)} {shlex.quote(remote_root + '/downloads')} "
            f"{shlex.quote(remote_root + '/mobile_worker')} {shlex.quote(remote_root + '/.deploy')}"
        )

        worker_excludes = [
            ".git",
            "__pycache__",
            ".pytest_cache",
            ".mypy_cache",
            ".ruff_cache",
            ".venv",
            ".runtime",
            "*.pyc",
            "*.pyo",
            "*.egg-info",
        ]

        print("\nSyncing mobile_worker/ to the Raspberry Pi...")
        self.rsync_to_remote(
            MOBILE_WORKER_DIR,
            f"{remote_root}/mobile_worker",
            delete=True,
            checksum=True,
            excludes=worker_excludes,
        )

        if not self.skip_downloads:
            print("\nSyncing downloads/ to the Raspberry Pi...")
            self.rsync_to_remote(
                DOWNLOADS_DIR,
                f"{remote_root}/downloads",
                delete=True,
                excludes=[".DS_Store", "*.ffmpeg.log"],
            )

    def install_python_environment(self) -> None:
        remote_root = self.resolved_remote_root()
        worker_dir = f"{remote_root}/mobile_worker"
        print("\nCreating the worker virtualenv on the Raspberry Pi...")
        if self.offline_python:
            print(
                "Using offline Python install mode and assuming the Pi venv already has the required packages."
            )
            self.run_remote(
                " && ".join(
                    [
                        f"cd {shlex.quote(worker_dir)}",
                        "if [ ! -x .venv/bin/python ]; then python3 -m venv --system-site-packages .venv; fi",
                        ".venv/bin/python - <<'PY'\n"
                        "import sysconfig\n"
                        "from pathlib import Path\n"
                        "\n"
                        f"worker_dir = Path({worker_dir!r})\n"
                        "purelib = Path(sysconfig.get_paths()[\"purelib\"])\n"
                        "purelib.mkdir(parents=True, exist_ok=True)\n"
                        "(purelib / \"kinopub_mobile_worker_local.pth\").write_text(str(worker_dir) + \"\\n\", encoding=\"utf-8\")\n"
                        "print(purelib)\n"
                        "PY",
                    ]
                ),
            )
            return

        self.run_remote(
            f"cd {shlex.quote(worker_dir)} && "
            "python3 -m venv .venv && "
            ".venv/bin/python -m pip install --upgrade pip && "
            ".venv/bin/python -m pip install -e .",
        )

    def render_template(self, template_path: Path, replacements: dict[str, str]) -> str:
        text = template_path.read_text("utf-8")
        for key, value in replacements.items():
            text = text.replace(key, value)
        return text

    def stage_remote_text(self, filename: str, contents: str) -> str:
        remote_root = self.resolved_remote_root()
        remote_path = f"{remote_root}/.deploy/{filename}"
        with tempfile.NamedTemporaryFile("w", delete=False, encoding="utf-8") as handle:
            handle.write(contents)
            local_path = Path(handle.name)
        try:
            self.scp_to_remote(local_path, remote_path)
        finally:
            local_path.unlink(missing_ok=True)
        return remote_path

    def schedule_remote_script(
        self,
        filename: str,
        contents: str,
        *,
        log_filename: str,
        delay_seconds: int = 2,
        sudo: bool = False,
    ) -> str:
        remote_script = self.stage_remote_text(filename, contents)
        remote_root = self.resolved_remote_root()
        log_path = f"{remote_root}/.deploy/{log_filename}"
        delayed_command = f"sleep {delay_seconds}; {shlex.quote(remote_script)}"
        launch_snippet = "\n".join(
            [
                "import subprocess",
                f"log_path = {log_path!r}",
                f"command = {delayed_command!r}",
                "with open(log_path, 'ab', buffering=0) as handle:",
                "    subprocess.Popen(",
                "        ['/bin/sh', '-lc', command],",
                "        stdin=subprocess.DEVNULL,",
                "        stdout=handle,",
                "        stderr=subprocess.STDOUT,",
                "        start_new_session=True,",
                "        close_fds=True,",
                "    )",
                "print(log_path)",
                "",
            ]
        )
        self.run_remote(
            " && ".join(
                [
                    f"chmod 755 {shlex.quote(remote_script)}",
                    "python3 - <<'PY'\n" + launch_snippet + "PY",
                ]
            ),
            sudo=sudo,
        )
        return log_path

    def install_hotspot_and_services(self) -> None:
        remote_root = self.resolved_remote_root()
        worker_dir = f"{remote_root}/mobile_worker"
        interface = self.hotspot.interface

        worker_service_text = self.render_template(
            WORKER_SERVICE_TEMPLATE,
            {
                "__USER__": self.user,
                "__WORKDIR__": worker_dir,
                "__EXECSTART__": (
                    f"{worker_dir}/.venv/bin/python -m mobile_worker.main serve --host 0.0.0.0 "
                    f"--port {self.port} --pi-mode --advertise-host {self.hotspot.gateway_ip} "
                    f"--service-name {shlex.quote(self.hotspot.service_name)}"
                ),
            },
        )
        hotspot_service_text = self.render_template(
            HOTSPOT_SERVICE_TEMPLATE,
            {
                "__EXECSTART__": (
                    f"rfkill unblock wlan || true; "
                    f"ip link set {interface} up; "
                    f"ip addr flush dev {interface}; "
                    f"ip addr add {self.hotspot.gateway_cidr} dev {interface}"
                ),
                "__EXECSTOP__": f"ip addr flush dev {interface} || true",
            },
        )
        hostapd_text = self.render_template(
            HOSTAPD_TEMPLATE,
            {
                "__INTERFACE__": interface,
                "__SSID__": self.hotspot.ssid,
                "__CHANNEL__": str(self.hotspot.channel),
                "__WIFI_PASSWORD__": self.hotspot.wifi_password,
            },
        )
        dnsmasq_text = self.render_template(
            DNSMASQ_TEMPLATE,
            {
                "__INTERFACE__": interface,
                "__DHCP_START__": self.hotspot.dhcp_start,
                "__DHCP_END__": self.hotspot.dhcp_end,
                "__NETMASK__": self.hotspot.netmask,
                "__GATEWAY__": self.hotspot.gateway_ip,
            },
        )
        default_hostapd_text = DEFAULT_HOSTAPD_TEMPLATE.read_text("utf-8")
        networkmanager_text = self.render_template(
            NM_UNMANAGED_TEMPLATE,
            {
                "__INTERFACE__": interface,
            },
        )

        remote_files = {
            "kinopub-mobile-worker.service": self.stage_remote_text(
                "kinopub-mobile-worker.service", worker_service_text
            ),
            "kinopub-hotspot.service": self.stage_remote_text(
                "kinopub-hotspot.service", hotspot_service_text
            ),
            "hostapd.conf": self.stage_remote_text(
                "kinopub-hotspot.hostapd.conf", hostapd_text
            ),
            "dnsmasq.conf": self.stage_remote_text(
                "kinopub-hotspot.dnsmasq.conf", dnsmasq_text
            ),
            "default-hostapd": self.stage_remote_text(
                "default-hostapd", default_hostapd_text
            ),
            "networkmanager-unmanaged.conf": self.stage_remote_text(
                "kinopub-hotspot-unmanaged.conf", networkmanager_text
            ),
        }

        print("\nInstalling hotspot and boot services on the Raspberry Pi...")
        self.run_remote(
            " && ".join(
                [
                    f"install -Dm644 {shlex.quote(remote_files['kinopub-mobile-worker.service'])} /etc/systemd/system/kinopub-mobile-worker.service",
                    f"install -Dm644 {shlex.quote(remote_files['kinopub-hotspot.service'])} /etc/systemd/system/kinopub-hotspot.service",
                    f"install -Dm644 {shlex.quote(remote_files['hostapd.conf'])} /etc/hostapd/kinopub-hotspot.conf",
                    "ln -sf /etc/hostapd/kinopub-hotspot.conf /etc/hostapd/hostapd.conf",
                    f"install -Dm644 {shlex.quote(remote_files['dnsmasq.conf'])} /etc/dnsmasq.d/kinopub-hotspot.conf",
                    f"install -Dm644 {shlex.quote(remote_files['default-hostapd'])} /etc/default/hostapd",
                    f"install -Dm644 {shlex.quote(remote_files['networkmanager-unmanaged.conf'])} /etc/NetworkManager/conf.d/kinopub-hotspot-unmanaged.conf",
                    "systemctl unmask hostapd || true",
                    "systemctl daemon-reload",
                    "systemctl enable avahi-daemon.service dnsmasq.service hostapd.service kinopub-hotspot.service kinopub-mobile-worker.service",
                ]
            ),
            sudo=True,
        )

        if not self.no_start:
            print(
                "\nScheduling hotspot and worker activation in the background so the current SSH session can exit before wlan0 is reconfigured..."
            )
            activation_script = "\n".join(
                [
                    "#!/bin/sh",
                    "set -eux",
                    "systemctl restart kinopub-mobile-worker.service",
                    "if systemctl list-unit-files | grep -q '^NetworkManager.service'; then systemctl restart NetworkManager || true; fi",
                    "systemctl restart avahi-daemon.service",
                    "systemctl restart kinopub-hotspot.service",
                    "systemctl restart dnsmasq.service || true",
                    "systemctl restart hostapd.service || true",
                    "systemctl --no-pager --full status kinopub-hotspot.service hostapd.service dnsmasq.service kinopub-mobile-worker.service",
                    "",
                ]
            )
            self._activation_log_path = self.schedule_remote_script(
                "activate-hotspot-and-worker.sh",
                activation_script,
                log_filename="activate-hotspot-and-worker.log",
                sudo=True,
            )
            self._activation_scheduled = True

    def print_summary(self) -> None:
        remote_root = self.resolved_remote_root()
        print("\nDeployment complete.")
        print(f"Raspberry Pi root: {remote_root}")
        print(f"Hotspot SSID: {self.hotspot.ssid}")
        print(f"Hotspot password: {self.hotspot.wifi_password}")
        print(f"Hotspot subnet: {self.hotspot.subnet}")
        print(f"Worker IP on hotspot: {self.hotspot.gateway_ip}")
        print(f"Health URL: http://{self.hotspot.gateway_ip}:{self.port}/health")
        print(f"Bonjour service: {self.hotspot.service_name} (_kinopub-worker._tcp)")
        if self.no_start:
            print(
                "Hotspot and worker services were installed and enabled, but not started."
            )
            print("Start them on the Pi with:")
            print(
                "  sudo systemctl start kinopub-hotspot.service dnsmasq.service hostapd.service kinopub-mobile-worker.service"
            )
        else:
            if self._activation_scheduled:
                print(
                    "Hotspot and worker services were installed and enabled at boot. Their restart was queued in the background so the hotspot SSH session is not interrupted mid-deploy."
                )
                print("Give the Pi roughly 10 seconds to finish reconfiguring wlan0.")
                if self._activation_log_path is not None:
                    print(f"Activation log: {self._activation_log_path}")
            else:
                print(
                    "Hotspot and worker services were installed, enabled at boot, and started."
                )
        print("\nOn the iPhone:")
        print(f"  1. Join Wi-Fi network '{self.hotspot.ssid}'")
        print("  2. Open the app and allow Local Network access")
        print("  3. Let Bonjour discovery find the worker")

    def deploy(self) -> None:
        self.ensure_local_tools()
        print(f"Connecting to Raspberry Pi at {self.host} as {self.user}...")
        self.remote_home()
        self.install_system_packages()
        self.sync_project()
        self.install_python_environment()
        self.install_hotspot_and_services()
        self.print_summary()


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Deploy the Kinopub worker and hotspot to a Raspberry Pi."
    )
    parser.add_argument(
        "--host", required=True, help="Raspberry Pi IP address or hostname for SSH."
    )
    parser.add_argument(
        "--user", default="pi", help="SSH username on the Raspberry Pi."
    )
    parser.add_argument(
        "--password", help="SSH password. If omitted, the script prompts for it."
    )
    parser.add_argument(
        "--port",
        type=int,
        default=DEFAULT_PORT,
        help="Worker port on the Raspberry Pi.",
    )
    parser.add_argument(
        "--remote-root",
        help=f"Remote deployment root. Defaults to the remote home directory plus '{DEFAULT_REMOTE_NAME}'.",
    )
    parser.add_argument(
        "--skip-downloads", action="store_true", help="Do not sync downloads/."
    )
    parser.add_argument(
        "--skip-system-packages",
        "--assume-system-packages-installed",
        action="store_true",
        help="Skip remote apt package installation and assume the Pi already has python3, ffmpeg, rsync, avahi-daemon, hostapd, dnsmasq, and rfkill installed.",
    )
    parser.add_argument(
        "--offline-python",
        "--assume-python-deps-installed",
        action="store_true",
        help="Do not upgrade pip or fetch Python packages from the internet. Reuse the existing Pi venv dependencies and expose the synced worker source via a .pth file instead of pip install.",
    )
    parser.add_argument(
        "--no-start",
        action="store_true",
        help="Do not start the services after installation.",
    )
    parser.add_argument(
        "--ssid",
        default=DEFAULT_SSID,
        help="Hotspot SSID to broadcast from the Raspberry Pi.",
    )
    parser.add_argument(
        "--wifi-password",
        default=DEFAULT_WIFI_PASSWORD,
        help="Hotspot WPA2 passphrase.",
    )
    parser.add_argument(
        "--subnet", default=DEFAULT_SUBNET, help="Hotspot IPv4 subnet in CIDR form."
    )
    parser.add_argument(
        "--channel",
        type=int,
        default=DEFAULT_CHANNEL,
        help="Hotspot Wi-Fi channel (1-11).",
    )
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    hotspot = HotspotConfig(
        ssid=args.ssid,
        wifi_password=args.wifi_password,
        subnet=args.subnet,
        channel=args.channel,
    )
    deployer = RaspberryPiDeployer(
        host=args.host,
        user=args.user,
        password=prompt_if_missing(args.password, "Raspberry Pi password", secret=True),
        port=args.port,
        remote_root=args.remote_root,
        skip_downloads=args.skip_downloads,
        skip_system_packages=args.skip_system_packages,
        offline_python=args.offline_python,
        no_start=args.no_start,
        hotspot=hotspot,
    )
    deployer.deploy()


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\nCancelled.", file=sys.stderr)
        raise SystemExit(130)
