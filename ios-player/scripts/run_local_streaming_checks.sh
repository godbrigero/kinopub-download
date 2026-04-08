#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
TMP_DIR="$(mktemp -d "${TMPDIR:-/tmp}/kinopub-streaming-tests.XXXXXX")"
TEST_BASE_URL_FILE="/tmp/kinopub-test-base-url.txt"
WORKER_PID=""

cleanup() {
  if [[ -n "${WORKER_PID}" ]] && kill -0 "${WORKER_PID}" 2>/dev/null; then
    kill "${WORKER_PID}" 2>/dev/null || true
    wait "${WORKER_PID}" 2>/dev/null || true
  fi
  rm -f "${TEST_BASE_URL_FILE}"
  rm -rf "${TMP_DIR}"
}

trap cleanup EXIT

PORT="${KINOPUB_TEST_PORT:-$(python3 - <<'PY'
import socket

with socket.socket() as sock:
    sock.bind(("127.0.0.1", 0))
    print(sock.getsockname()[1])
PY
)}"

DOWNLOADS_DIR="${TMP_DIR}/downloads"
RUNTIME_DIR="${TMP_DIR}/runtime"
mkdir -p "${DOWNLOADS_DIR}" "${RUNTIME_DIR}"

ffmpeg \
  -hide_banner \
  -loglevel error \
  -f lavfi \
  -i testsrc=size=640x360:rate=24 \
  -f lavfi \
  -i sine=frequency=440 \
  -t 8 \
  -c:v libx264 \
  -pix_fmt yuv420p \
  -c:a aac \
  "${DOWNLOADS_DIR}/Movie.mkv"

python3 "${ROOT_DIR}/mobile_worker/run_test_server.py" \
  --host 127.0.0.1 \
  --port "${PORT}" \
  --downloads-dir "${DOWNLOADS_DIR}" \
  --runtime-dir "${RUNTIME_DIR}" \
  >"${TMP_DIR}/worker.log" 2>&1 &
WORKER_PID=$!

python3 - "${PORT}" <<'PY'
import sys
import time
import urllib.error
import urllib.request

port = int(sys.argv[1])
url = f"http://127.0.0.1:{port}/health"
deadline = time.time() + 30

while time.time() < deadline:
    try:
        with urllib.request.urlopen(url, timeout=1) as response:
            if response.status == 200:
                raise SystemExit(0)
    except (urllib.error.URLError, TimeoutError):
        time.sleep(0.5)

print("Worker did not become healthy in time.", file=sys.stderr)
raise SystemExit(1)
PY

printf 'http://127.0.0.1:%s/\n' "${PORT}" > "${TEST_BASE_URL_FILE}"

(
  cd "${ROOT_DIR}/mobile_worker"
  pytest -q tests
)

SIMULATOR_ID="$(xcrun simctl list devices available | awk -F '[()]' '/iPhone/ { print $2; exit }')"
if [[ -z "${SIMULATOR_ID}" ]]; then
  echo "No available iPhone simulator found." >&2
  exit 1
fi

(
  cd "${ROOT_DIR}"
  xcodebuild \
    -project ios-player/KinopubPhonePlayer.xcodeproj \
    -scheme KinopubPhonePlayer \
    -sdk iphonesimulator \
    -destination "platform=iOS Simulator,id=${SIMULATOR_ID}" \
    test \
    CODE_SIGNING_ALLOWED=NO
)
