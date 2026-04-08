# Raspberry Pi Hotspot Setup

This mode assumes:

- the iPhone app is already installed
- the Raspberry Pi 5 runs the Python worker
- the Pi broadcasts its own Wi-Fi hotspot
- the iPhone joins that hotspot and discovers the worker over Bonjour

## Start The Worker On The Pi

```bash
cd /Users/godbrigero/Downloads/kinopub-download/mobile_worker
python3 -m pip install -e ".[dev]"
python3 run_on_raspberry_pi.py
```

That script:

- starts the worker in `--pi-mode`
- advertises `Kinopub Pi` over `_kinopub-worker._tcp`
- uses the default hotspot worker IP `192.168.77.1`

## Deploy From The Mac In One Step

From the repo root on the Mac:

```bash
cd /Users/godbrigero/Downloads/kinopub-download
python3 mobile_worker/deploy_to_raspberry_pi.py --host <pi-ip> --user <pi-user>
```

The script prompts for the Raspberry Pi password if you do not pass `--password`.

It will:

- install `python3-venv`, `ffmpeg`, `rsync`, and mDNS packages on the Pi
- rsync `downloads/` and `mobile_worker/` to the Pi
- create the worker virtualenv
- install the worker package
- install `/etc/systemd/system/kinopub-mobile-worker.service`
- enable and start that service

Useful flags:

- `--skip-downloads` if the Pi already has the media library
- `--skip-system-packages` if the Pi is already prepared
- `--offline-python` if the Pi already has the worker dependencies installed and should not fetch Python packages from the internet
- `--remote-root /some/path` to deploy outside the default home-directory location
- `--no-start` to install the service without starting it immediately

When the deploy script does start the hotspot services, it now queues that restart in the background before returning. That avoids hanging the deploy if SSH is coming in over the Pi's own Wi-Fi hotspot and `wlan0` is reconfigured during the final step.

## On The iPhone

Join the Wi-Fi network named `Kinopub Pi`, then open the app and go to `Connect`.

If Bonjour discovery works, the app will find the worker automatically.

If it does not, enter one of these values manually:

- `192.168.77.1`
- `kinopub-pi.local`

Then press `Connect To Fallback Host`.

## Diagnostics Page

The worker now exposes a built-in diagnostics page on the same port as the API.

From any device connected to the Pi network, open one of these URLs:

- `http://192.168.77.1:8877/diagnostics`
- `http://kinopub-pi.local:8877/diagnostics`

The page is intentionally simple and shows:

- current CPU, memory, disk, load average, and temperature
- top CPU-hungry processes on the Pi
- active HLS sessions and VOD jobs inside the worker
- control-channel connection state and basic worker metadata

If you want the raw payload for debugging or scripting, use:

- `http://192.168.77.1:8877/diagnostics.json`

## Notes

- In Pi mode the phone connects to the worker over the Pi-hosted Wi-Fi hotspot.
- If the iPhone cannot reach the Pi, verify `hostapd`, `dnsmasq`, and `kinopub-hotspot.service` are running and that the worker is listening on port `8877`.
- If name resolution does not work, use the raw Pi hotspot IP address instead of `.local`.
