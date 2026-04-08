from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from .runtime_cleanup import DEFAULT_VOD_ASSET_MAX_BYTES, DEFAULT_VOD_ASSET_TTL_SECONDS


PROJECT_ROOT = Path(__file__).resolve().parents[2]
DOWNLOADS_DIR = PROJECT_ROOT / "downloads"
RUNTIME_DIR = PROJECT_ROOT / ".runtime" / "mobile-worker"
METADATA_CACHE_PATH = RUNTIME_DIR / "metadata-cache.json"
HLS_DIR = RUNTIME_DIR / "hls"
VOD_DIR = RUNTIME_DIR / "vod"
DEFAULT_PI_HOTSPOT_SUBNET = "192.168.77.0/24"
DEFAULT_PI_HOTSPOT_ADDRESS = "192.168.77.1"
DEFAULT_PI_SERVICE_NAME = "Kinopub Pi"
DEFAULT_PI_SERVICE_TYPE = "_kinopub-worker._tcp.local."
DEFAULT_PI_SYNC_SERVICE_NAME = "Kinopub Pi Sync"
DEFAULT_PI_SYNC_SERVICE_TYPE = "_kinopub-sync._tcp.local."
DEFAULT_PI_SYNC_SSH_PORT = 22
DEFAULT_PI_SYNC_SSH_USER = "pi"
DEFAULT_PI_SYNC_REMOTE_PATH = "/home/pi/Videos"


@dataclass(slots=True)
class WorkerSettings:
    host: str = "0.0.0.0"
    port: int = 8877
    downloads_dir: Path = DOWNLOADS_DIR
    runtime_dir: Path = RUNTIME_DIR
    metadata_cache_path: Path = METADATA_CACHE_PATH
    hls_dir: Path = HLS_DIR
    vod_dir: Path = VOD_DIR
    hls_session_ttl_seconds: int = 60 * 60
    hls_session_limit: int = 8
    vod_asset_ttl_seconds: int = DEFAULT_VOD_ASSET_TTL_SECONDS
    vod_asset_max_bytes: int = DEFAULT_VOD_ASSET_MAX_BYTES
    startup_cleanup_enabled: bool = True
    watch_interval_seconds: float = 3.0
    service_type: str = "_kinopub-phone._tcp.local."
    enable_control_client: bool = True
    worker_name: str = "kinopub-mobile-worker"
    enable_service_advertisement: bool = False
    advertised_service_type: str = DEFAULT_PI_SERVICE_TYPE
    advertised_service_name: str = DEFAULT_PI_SERVICE_NAME
    advertised_service_host: str = DEFAULT_PI_HOTSPOT_ADDRESS
    advertised_service_mode: str = "pi-hotspot"
    enable_sync_service_advertisement: bool = False
    advertised_sync_service_type: str = DEFAULT_PI_SYNC_SERVICE_TYPE
    advertised_sync_service_name: str = DEFAULT_PI_SYNC_SERVICE_NAME
    advertised_sync_service_host: str = DEFAULT_PI_HOTSPOT_ADDRESS
    advertised_sync_service_mode: str = "pi-hotspot"
    advertised_sync_ssh_port: int = DEFAULT_PI_SYNC_SSH_PORT
    advertised_sync_ssh_user: str = DEFAULT_PI_SYNC_SSH_USER
    advertised_sync_remote_path: str = DEFAULT_PI_SYNC_REMOTE_PATH
