# Kinopub Mobile Worker

Standalone Python worker that exposes the existing `downloads/` folder as a browseable media library and on-demand HLS stream source for the Raspberry Pi hotspot iPhone app.

## Install

```bash
cd /Users/godbrigero/Downloads/kinopub-download/mobile_worker
python3 -m pip install -e ".[dev]"
```

## Run

```bash
cd /Users/godbrigero/Downloads/kinopub-download/mobile_worker
python3 -m mobile_worker.main serve
```

The worker serves HTTP on port `8877` by default. In Raspberry Pi mode it also advertises `_kinopub-worker._tcp` over Bonjour so the iPhone app can discover it on the Pi hotspot.

Playback uses `POST /sessions` as the primary HLS contract. `POST /vod/assets` remains available for background full-file phone caching after playback has already started.

## API

- `GET /health`
- `GET /library/tree`
- `GET /library/items/{item_id}`
- `POST /sessions`
- `GET /sessions/{session_id}/master.m3u8`
- `GET /sessions/{session_id}/segments/{segment_name}`
- `POST /vod/assets`
- `GET /vod/assets/{asset_id}/status`
- `GET /vod/assets/{asset_id}`

## Tests

Run the worker test suite:

```bash
cd /Users/godbrigero/Downloads/kinopub-download/mobile_worker
pytest -q tests
```

Run the combined backend plus headless Swift verification:

```bash
cd /Users/godbrigero/Downloads/kinopub-download
bash ios-player/scripts/run_local_streaming_checks.sh
```

## Raspberry Pi Mode

If the Python worker runs on a Raspberry Pi 5, use Pi mode to advertise the worker over Bonjour and stream over the Pi hotspot:

```bash
cd /Users/godbrigero/Downloads/kinopub-download/mobile_worker
python3 run_on_raspberry_pi.py
```

Or directly:

```bash
python3 -m mobile_worker.main serve --pi-mode
```

Pi mode advertises `Kinopub Pi` over `_kinopub-worker._tcp` and expects the iPhone app to join the Pi hotspot and discover the worker automatically.

## Deploy To Raspberry Pi

From the repo root on the Mac:

```bash
cd /Users/godbrigero/Downloads/kinopub-download
python3 mobile_worker/deploy_to_raspberry_pi.py --host 192.168.1.50 --user pi
```

The deploy script:

- installs required Raspberry Pi packages for the worker and hotspot
- rsyncs `downloads/` and `mobile_worker/` with resumable transfers
- creates the worker virtualenv on the Pi
- installs the worker package there
- configures the `Kinopub Pi` hotspot on `192.168.77.0/24`
- installs and enables `kinopub-hotspot.service`, `hostapd`, `dnsmasq`, and `kinopub-mobile-worker.service`

If deployment happens over the Pi hotspot itself, the script queues the final network/service restart in the background so `wlan0` can be reconfigured without hanging the active SSH session.
