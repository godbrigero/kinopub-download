# Install On iPhone

This is the shortest practical path to get the app onto your iPhone for local development over a `USB-C -> Lightning` cable.

## One-Time Setup

1. Install Xcode and open it once.
2. In Xcode, sign in to your Apple ID:
   `Xcode -> Settings -> Accounts`
3. Connect the iPhone to the Mac with the cable.
4. Unlock the iPhone and tap `Trust` if the iPhone asks whether to trust this computer.
5. If macOS asks to allow the accessory or phone connection, approve it.
6. Turn on iPhone Developer Mode if it is not already on:
   `Settings -> Privacy & Security -> Developer Mode`
7. If Developer Mode is missing, keep the phone connected, open Xcode once, and try the install script below. iOS may ask you to restart the phone to finish enabling Developer Mode.

## Fastest Install Path

From Terminal:

```bash
cd /Users/godbrigero/Downloads/kinopub-download
python3 ios-player/install_on_iphone.py
```

To reuse the previously saved Apple Developer Team ID on later runs:

```bash
python3 ios-player/install_on_iphone.py --use-last-device
```

To reuse the previously saved app bundle ID:

```bash
python3 ios-player/install_on_iphone.py --use-last-app-id
```

To reuse both saved values together:

```bash
python3 ios-player/install_on_iphone.py --use-last-device --use-last-app-id
```

The script will:

1. Detect connected iPhones with Apple `devicectl`
2. Ask which phone to use if more than one is connected
3. Ask for your Apple Developer Team ID, unless `--use-last-device` reuses the saved one
4. Build the app with automatic signing, using the provided bundle ID or the saved one from `--use-last-app-id`
5. Install the app on the phone
6. Optionally launch it

If Apple prompts for passwords, keychain access, signing confirmation, or Developer Mode approval, answer those prompts and let the script continue.

## Finding Your Team ID

If you do not know your team ID:

1. Open Xcode
2. Go to `Xcode -> Settings -> Accounts`
3. Select your Apple ID
4. Open the team details and copy the `Team ID`

## Typical Fixes If Install Fails

- No phone found:
  unlock the iPhone, keep it on the Home Screen, reconnect the cable, and tap `Trust` again if prompted
- Developer Mode error:
  enable `Settings -> Privacy & Security -> Developer Mode`, restart the phone, then rerun the script
- Signing error:
  make sure your Apple ID is signed into Xcode and rerun the script with the correct Team ID
- Device registration or provisioning error:
  rerun the script and allow Xcode to manage signing when prompted
- Xcode device tooling error:
  run `sudo xcodebuild -runFirstLaunch`, reopen Xcode once, then rerun the script

## Manual Fallback In Xcode

If you want the GUI route instead:

1. Open [KinopubPhonePlayer.xcodeproj](/Users/godbrigero/Downloads/kinopub-download/ios-player/KinopubPhonePlayer.xcodeproj)
2. Select the `KinopubPhonePlayer` target
3. Set your Apple team in `Signing & Capabilities`
4. Choose the connected iPhone as the run destination
5. Press `Run`

Apple references:

- [Developer Mode on Apple devices](https://developer.apple.com/documentation/xcode/enabling-developer-mode-on-a-device)
- [Running your app on a device](https://developer.apple.com/documentation/xcode/running-your-app-in-simulator-or-on-a-device)
