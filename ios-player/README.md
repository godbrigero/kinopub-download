# Kinopub Phone Player

Native SwiftUI iPhone app for the wired development workflow.

## Open

Open the project in Xcode:

```text
/Users/godbrigero/Downloads/kinopub-download/ios-player/KinopubPhonePlayer.xcodeproj
```

## Run

1. Connect the iPhone to the Mac with the trusted `USB-C -> Lightning` cable.
2. Enable iPhone Developer Mode.
3. Launch the app from Xcode on the device.
4. Start the Python worker:

```bash
cd /Users/godbrigero/Downloads/kinopub-download/mobile_worker
python3 -m mobile_worker.main serve
```

The app advertises `_kinopub-phone._tcp` with a WebSocket listener, then uses the worker's remote endpoint to call the worker HTTP API on port `8877`.

Playback is HLS-first. Tapping a movie or episode creates a `/sessions` stream immediately, and the phone starts background `/vod/assets` caching only after playback is already healthy.

## Headless Tests

Run the Swift and Python suites together against a real local worker:

```bash
cd /Users/godbrigero/Downloads/kinopub-download
bash ios-player/scripts/run_local_streaming_checks.sh
```

Run only the Swift headless tests:

```bash
cd /Users/godbrigero/Downloads/kinopub-download
xcodebuild -project ios-player/KinopubPhonePlayer.xcodeproj -scheme KinopubPhonePlayer -sdk iphonesimulator -destination "platform=iOS Simulator,name=iPhone 16e" test CODE_SIGNING_ALLOWED=NO
```

If you want the backend-backed Swift integration tests as well, set `KINOPUB_TEST_BASE_URL` to a running worker before `xcodebuild test`.

## Install On A Real iPhone

The shortest guide is here:

- [INSTALL_ON_IPHONE.md](/Users/godbrigero/Downloads/kinopub-download/ios-player/INSTALL_ON_IPHONE.md)

Automatic CLI install:

```bash
cd /Users/godbrigero/Downloads/kinopub-download
python3 ios-player/install_on_iphone.py --launch
```

The installer script uses Apple `xcodebuild` plus Apple `devicectl` to:

- detect connected iPhones over the wired connection
- build with automatic signing
- install the `.app` on the selected phone
- optionally launch it

If Apple needs passwords, keychain approval, provisioning confirmation, or Developer Mode approval, the script leaves those prompts interactive so you can answer them.

## Raspberry Pi Support

The app now supports a second connection path for a Raspberry Pi over the Lightning cable:

- Mac mode: the worker finds the phone over the dev wired link and pushes the host back through the control socket
- Raspberry Pi mode: the app connects directly to the worker host on port `8877`

When using a Raspberry Pi:

1. Start the worker on the Pi with:

```bash
cd /Users/godbrigero/Downloads/kinopub-download/mobile_worker
python3 run_on_raspberry_pi.py
```

2. Open `Connect` in the iPhone app
3. Let the app auto-probe the direct host, or enter `raspberrypi.local` or the Pi IP manually

More detail:

- [RASPBERRY_PI.md](/Users/godbrigero/Downloads/kinopub-download/mobile_worker/RASPBERRY_PI.md)
