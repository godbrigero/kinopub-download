const DEFAULT_WORKER_HTTP_URL = "http://127.0.0.1:8766";
const DEFAULT_WORKER_COMMAND =
  "cd /Users/godbrigero/Downloads/kinopub-download && python3 download_video.py serve";

const workerUrlInput = document.getElementById("workerUrl");
const workerCommandInput = document.getElementById("workerCommand");
const statusNode = document.getElementById("status");

async function loadOptions() {
  const stored = await chrome.storage.sync.get({
    workerHttpUrl: DEFAULT_WORKER_HTTP_URL,
    workerCommand: DEFAULT_WORKER_COMMAND,
  });
  workerUrlInput.value = stored.workerHttpUrl || DEFAULT_WORKER_HTTP_URL;
  workerCommandInput.value = stored.workerCommand || DEFAULT_WORKER_COMMAND;
}

async function saveOptions() {
  const workerHttpUrl = workerUrlInput.value.trim() || DEFAULT_WORKER_HTTP_URL;
  const workerCommand = workerCommandInput.value.trim() || DEFAULT_WORKER_COMMAND;
  await chrome.storage.sync.set({ workerHttpUrl, workerCommand });
  statusNode.textContent = "Saved.";
}

async function resetOptions() {
  workerUrlInput.value = DEFAULT_WORKER_HTTP_URL;
  workerCommandInput.value = DEFAULT_WORKER_COMMAND;
  await chrome.storage.sync.set({
    workerHttpUrl: DEFAULT_WORKER_HTTP_URL,
    workerCommand: DEFAULT_WORKER_COMMAND,
  });
  statusNode.textContent = "Reset to defaults.";
}

document.getElementById("saveButton").addEventListener("click", saveOptions);
document.getElementById("resetButton").addEventListener("click", resetOptions);

loadOptions();
