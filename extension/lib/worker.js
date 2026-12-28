// Client for the local worker, plus saved settings. Used by every extension page.
(function () {
  const DEFAULT_URL = "http://127.0.0.1:8767";
  // Shown until the worker has been reached once and reports where it really lives.
  const DEFAULT_START_COMMAND = "/Users/godbrigero/Documents/kinopub-downloader/start.command";
  const DEFAULTS = {
    workerHttpUrl: DEFAULT_URL,
    notifications: true,
    pageButtons: true,
    quality: null, // null means the best there is
    audio: [], // empty means the original track
    subtitles: [],
  };
  const PENDING = ["queued", "downloading", "finishing", "needs_link"];

  class WorkerOffline extends Error {}

  async function settings() {
    const stored = await chrome.storage.sync.get(DEFAULTS);
    // 8766 was the default of older versions.
    if (!stored.workerHttpUrl || /^http:\/\/127\.0\.0\.1:8766\/?$/.test(stored.workerHttpUrl)) {
      stored.workerHttpUrl = DEFAULT_URL;
    }
    stored.workerHttpUrl = stored.workerHttpUrl.replace(/\/+$/, "");
    return stored;
  }

  async function call(path, { method = "GET", body } = {}) {
    const { workerHttpUrl } = await settings();
    let response;
    try {
      response = await fetch(workerHttpUrl + path, {
        method,
        headers: body ? { "Content-Type": "application/json" } : {},
        body: body ? JSON.stringify(body) : undefined,
      });
    } catch {
      throw new WorkerOffline("The download worker is not running.");
    }
    const payload = await response.json().catch(() => null);
    if (!response.ok) {
      const detail = typeof payload?.detail === "string" ? payload.detail : `The worker answered ${response.status}.`;
      throw Object.assign(new Error(detail), { status: response.status });
    }
    return payload;
  }

  /** Live snapshots. Calls `onClose` once when the connection ends or never opens. */
  async function connect(onSnapshot, onClose) {
    const { workerHttpUrl } = await settings();
    const socket = new WebSocket(`${workerHttpUrl.replace(/^http/, "ws")}/ws`);
    socket.addEventListener("message", (event) => onSnapshot(JSON.parse(event.data)));
    socket.addEventListener("close", () => onClose());
    return socket;
  }

  globalThis.KPWorker = {
    DEFAULTS,
    DEFAULT_START_COMMAND,
    WorkerOffline,
    settings,
    connect,
    isPending: (item) => PENDING.includes(item.status),
    queue: () => call("/queue"),
    health: () => call("/health"),
    probe: (manifestUrl, measure = false) =>
      call("/probe", { method: "POST", body: { manifest_url: manifestUrl, measure } }),
    add: (items) => call("/queue", { method: "POST", body: { items } }),
    cancel: (id) => call(`/queue/${id}/cancel`, { method: "POST" }),
    cancelAll: () => call("/queue/cancel", { method: "POST" }),
    retry: (id) => call(`/queue/${id}/retry`, { method: "POST" }),
    remove: (id) => call(`/queue/${id}`, { method: "DELETE" }),
    clearFinished: () => call("/queue/clear", { method: "POST" }),
    refreshLink: (id, manifestUrl) =>
      call(`/queue/${id}/link`, { method: "POST", body: { manifest_url: manifestUrl } }),
    setParallel: (value) => call("/settings", { method: "POST", body: { max_parallel: value } }),
    open: (path, action) => call("/open", { method: "POST", body: { path, action } }),
  };
})();
