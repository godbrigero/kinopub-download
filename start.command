#!/bin/zsh
# Double-click to start the download worker. Leave the window open while downloading.
cd "$(dirname "$0")" || exit 1

if ! command -v ffmpeg >/dev/null; then
  echo "ffmpeg is missing. Install it with: brew install ffmpeg"
  exit 1
fi
if [[ ! -x .venv/bin/python ]]; then
  echo "First start: setting up…"
  python3 -m venv .venv || exit 1
fi
if ! .venv/bin/python -c "import fastapi, uvicorn, websockets" 2>/dev/null; then
  .venv/bin/python -m pip install --quiet -r requirements.txt || exit 1
fi

echo "Kinopub worker is running. Close this window to stop it."
# Keep the Mac from idling to sleep in the middle of a download.
exec caffeinate -i .venv/bin/python download_video.py serve
