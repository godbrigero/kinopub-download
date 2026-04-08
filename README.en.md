# Kinopub Downloader

Download Kino.pub videos from the Comet extension and keep them running in the background through a local Python worker.

Tested only in the Comet browser.

## What You Need

- Python 3
- `ffmpeg` installed and available in your terminal
- Comet browser
- A working Kino.pub session in Comet

## 1. Install

Open Terminal and run:

```bash
cd /Users/godbrigero/Downloads/kinopub-download
python3 -m pip install -r requirements.txt
```

## 2. Start The Worker

Keep this running in a terminal window:

```bash
cd /Users/godbrigero/Downloads/kinopub-download
python3 download_video.py serve
```

If the worker is running correctly, the extension will show `Worker · online`.

## 3. Load The Extension In Comet

1. Open Comet extensions.
2. Turn on Developer Mode.
3. Choose `Load unpacked`.
4. Select this folder:

```text
/Users/godbrigero/Downloads/kinopub-download/extension
```

## 4. Download Something

1. Open a Kino.pub movie or episode page in Comet.
2. Open the `Kinopub Downloader` extension popup.
3. Wait for the current page info to load.
4. Choose the audio track you want.
5. Click `Add To Queue`.

Preparing usually takes about 5 seconds.

Keep the popup open until the item appears in `Queue`. After that, you can close the popup and the download will stay queued in the worker.

## 5. Check Progress

Open the extension and go to the `Queue` tab.

The queue is paused by default.

When you are ready, press `Start Queue`.

The worker will then download up to 2 items at a time.

There you can:

- see running downloads
- see progress bars
- start or pause the queue
- stop a job
- see completed files

Pausing the queue stops new downloads from starting. It does not interrupt the ones that are already running.

## 6. If A Download Needs To Be Resumed

Sometimes a stream link expires. If that happens, the item will show `needs source tab`.

To resume it:

1. Open the same Kino.pub page again.
2. Open the extension on that page.
3. Click `Resume Download`.

## 7. Where Files Are Saved

Files are saved in:

```text
/Users/godbrigero/Downloads/kinopub-download/downloads
```

Movies are saved in their own folder.

Example:

```text
downloads/Movie Title (2026)/Movie Title (2026).mkv
```

Shows are grouped by show and season.

Example:

```text
downloads/Show Title/Season 01/Show Title - S01E02 - Episode Name.mkv
```

## 8. Settings

The `Settings` button is inside the extension popup.

Use it if you want to change:

- the worker URL
- the command shown when the worker is offline

Most users should leave the defaults as they are.

## 9. Build A Production Extension Package

If you want a packaged copy of the extension, run:

```bash
cd /Users/godbrigero/Downloads/kinopub-download
python3 download_video.py build-extension
```

This creates:

- an unpacked production copy in `dist/kinopub-downloader-extension`
- a zip file in `dist/kinopub-downloader-extension.zip`

You can also choose a different output folder:

```bash
python3 download_video.py build-extension --output-dir /path/to/output
```

## Quick Troubleshooting

If the popup says `Worker · offline`:

- make sure `python3 download_video.py serve` is still running

If the current page does not load correctly:

- refresh the Kino.pub page once
- reopen the popup

If audio looks wrong:

- reopen the movie page
- choose a different audio option
- add it to the queue again
