# Kinopub Downloader

Download films, episodes and whole seasons from zerkalo.xyz. A browser extension picks what to download, and a small worker on your Mac does the downloading, so you can close the page or the popup.

## Set up once

1. Install ffmpeg: `brew install ffmpeg`
2. In Comet or Chrome open `chrome://extensions` and turn on `Developer mode`.
3. Click `Load unpacked` and choose the folder:

```text
/Users/godbrigero/Documents/kinopub-downloader/extension
```

After updating the project, click the reload arrow on the extension's card there and refresh open site pages.

## Start the worker

Double-click `start.command`, or paste this into Terminal:

```bash
/Users/godbrigero/Documents/kinopub-downloader/start.command
```

The first start installs what it needs. Leave the window open while downloading. It keeps the Mac from falling asleep when idle, but closing the lid still pauses everything.

## Download

**On the site:**

- `Download` next to the title takes this film or episode.
- `Download season` takes every episode of the season you do not have yet.
- The arrow on an episode takes that episode. Point at a film's poster to get the same arrow in lists.

These buttons use the quality, audio and subtitles you last chose in the popup.

**In the popup** you choose quality, one or more audio tracks and subtitles. For a series, tick episodes in any season, or click `Whole show`.

If an episode lacks the chosen audio track, the closest one is used (same studio, then same kind of translation) and the queue says so.

## Good to know

- Interrupted downloads continue where they stopped, also after restarting the worker.
- Stream links expire after about a day. The extension fetches fresh ones by itself while the browser is open and you are signed in.
- The number on the toolbar icon is how many downloads are left. A notification appears when the batch is done.
- Files you already have are skipped.
- Only the extension can control the worker. Other websites are refused.

## Where files go

```text
downloads/Movie Title - Original Title (2026)/Movie Title - Original Title (2026).mkv
downloads/Show Title/Season 01/Show Title - S01E02 - Episode Name.mkv
```

## Settings

The button in the popup's top right corner opens settings: parallel downloads, notifications, buttons on the site and the worker address.

`config/worker.json` accepts more:

| Key | Default | Meaning |
| --- | --- | --- |
| `port` | `8767` | Worker port. Change the address in the extension settings too |
| `downloads_dir` | `downloads` in the project | Where videos are saved |
| `max_parallel` | `2` | Downloads at the same time, until changed in settings |
| `connections` | `3` | Connections per download |

## If something is wrong

- **The worker is not running:** start it as above. The popup connects by itself.
- **No buttons on the site:** reload the extension, then the page.
- **Sign in to continue downloading:** open the site and sign in. Downloads resume within a minute.
- **A download failed:** the reason is shown in the queue. Click the round arrow to try again.

## For developers

```bash
.venv/bin/python -m unittest discover tests
node --test tests/
.venv/bin/python download_video.py build-extension   # packs the extension into dist/
```
