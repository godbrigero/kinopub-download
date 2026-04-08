importScripts("media_status_shared.js");

const { DEFAULT_WORKER_HTTP_URL } = self.KPDownloaderShared || {};
const MANIFEST_PATTERN = /\.((m3u8)|(mpd))($|[?#])/i;
const SUBTITLE_PATTERN = /\/subtitles?\//i;
const TRAILER_PATTERN = /\/trailers?\//i;

const state = {
  captureByTab: new Map(),
};


function sleep(ms) {
  return new Promise((resolve) => setTimeout(resolve, ms));
}


async function currentWorkerHttpUrl() {
  const stored = await chrome.storage.sync.get({
    workerHttpUrl: DEFAULT_WORKER_HTTP_URL,
  });
  return String(stored.workerHttpUrl || DEFAULT_WORKER_HTTP_URL).trim() || DEFAULT_WORKER_HTTP_URL;
}


async function fetchWorkerJson(baseUrl, path, init = {}) {
  const response = await fetch(`${String(baseUrl || "").replace(/\/+$/, "")}${path}`, {
    ...init,
    headers: {
      "Content-Type": "application/json",
      ...(init.headers || {}),
    },
  });

  let payload = null;
  try {
    payload = await response.json();
  } catch (error) {}

  if (!response.ok) {
    throw new Error(String(payload?.detail || `HTTP ${response.status}`));
  }

  return payload;
}


async function fetchWorkerStatusSnapshot() {
  const workerHttpUrl = await currentWorkerHttpUrl();
  try {
    await fetchWorkerJson(workerHttpUrl, "/health");
    const [downloadsPayload, jobsPayload] = await Promise.all([
      fetchWorkerJson(workerHttpUrl, "/downloads"),
      fetchWorkerJson(workerHttpUrl, "/jobs"),
    ]);
    return {
      workerOnline: true,
      downloads: Array.isArray(downloadsPayload?.downloads) ? downloadsPayload.downloads : [],
      jobs: Array.isArray(jobsPayload?.jobs) ? jobsPayload.jobs : [],
      fetchedAt: Date.now(),
    };
  } catch (error) {
    return {
      workerOnline: false,
      downloads: [],
      jobs: [],
      fetchedAt: Date.now(),
    };
  }
}


function normalizeHeaders(requestHeaders = []) {
  const headers = {};
  for (const entry of requestHeaders) {
    const key = String(entry.name || "").trim().toLowerCase();
    const value = String(entry.value || "").trim();
    if (!key || !value) continue;
    headers[key] = value;
  }
  return headers;
}


function deriveOrigin(url) {
  try {
    const parsed = new URL(url);
    return `${parsed.protocol}//${parsed.host}`;
  } catch (error) {
    return null;
  }
}


function manifestKind(url) {
  if (SUBTITLE_PATTERN.test(url)) return "subtitle";
  if (TRAILER_PATTERN.test(url)) return "trailer";
  return "video";
}


function upsertManifest(tabId, url, patch) {
  const capture = state.captureByTab.get(tabId);
  if (!capture) return;
  const existing = capture.manifests.get(url) || { url, kind: manifestKind(url), headers: {} };
  capture.manifests.set(url, {
    ...existing,
    ...patch,
    headers: {
      ...(existing.headers || {}),
      ...(patch.headers || {}),
    },
  });
}


function bestManifestCandidate(capture, preferredManifest) {
  if (!capture) return null;
  const candidates = Array.from(capture.manifests.values())
    .filter((candidate) => MANIFEST_PATTERN.test(candidate.url))
    .filter((candidate) => candidate.kind !== "subtitle" && candidate.kind !== "trailer");

  if (!candidates.length) {
    return null;
  }

  const score = (candidate) => {
    const url = candidate.url.toLowerCase();
    let value = 0;
    if (preferredManifest && candidate.url === preferredManifest) value += 600;
    if (!url.includes("/index-")) value += 140;
    if (!url.includes("/seg-")) value += 140;
    if (!url.includes("iframes")) value += 50;
    if (/\/hls\d*\//.test(url)) value += 80;
    if (candidate.statusCode && candidate.statusCode < 400) value += 40;
    if (candidate.headers && Object.keys(candidate.headers).length) value += 40;
    return value;
  };

  candidates.sort((left, right) => score(right) - score(left));
  return candidates[0];
}


function bestFallbackManifest(candidates, preferredManifest) {
  const items = Array.isArray(candidates)
    ? candidates.filter((candidate) => MANIFEST_PATTERN.test(String(candidate || "")))
    : [];

  if (!items.length) {
    return null;
  }

  const score = (url) => {
    const value = String(url || "").toLowerCase();
    let result = 0;
    if (preferredManifest && url === preferredManifest) result += 600;
    if (!value.includes("/index-")) result += 140;
    if (!value.includes("/seg-")) result += 140;
    if (!value.includes("iframes")) result += 50;
    if (/\/hls\d*\//.test(value)) result += 80;
    return result;
  };

  items.sort((left, right) => score(right) - score(left));
  return items[0];
}


async function ensureTabHelper(tabId) {
  try {
    await chrome.scripting.executeScript({
      target: { tabId },
      files: ["media_status_shared.js", "content_script.js"],
    });
  } catch (error) {
    // The helper is usually already present on Kino.pub pages.
  }
}


async function sendTabCommand(tabId, message, timeoutMs = 10000) {
  const deadline = Date.now() + timeoutMs;
  let lastError = null;
  let injected = false;

  while (Date.now() < deadline) {
    try {
      const response = await chrome.tabs.sendMessage(tabId, message);
      if (response?.error) {
        throw new Error(response.error);
      }
      return response;
    } catch (error) {
      lastError = error;
      if (!injected) {
        injected = true;
        await ensureTabHelper(tabId);
      }
      await sleep(250);
    }
  }

  throw lastError || new Error("Timed out waiting for the page helper.");
}


async function waitForManifest(tabId, timeoutMs, preferredManifest) {
  const deadline = Date.now() + timeoutMs;
  let candidate = bestManifestCandidate(state.captureByTab.get(tabId), preferredManifest);
  while (!candidate && Date.now() < deadline) {
    await sleep(300);
    candidate = bestManifestCandidate(state.captureByTab.get(tabId), preferredManifest);
  }
  return candidate;
}


function mergeRequestHeaders(candidateHeaders, pageUrl, userAgent) {
  const headers = { ...(candidateHeaders || {}) };
  if (userAgent && !headers["user-agent"]) {
    headers["user-agent"] = userAgent;
  }
  if (pageUrl && !headers["referer"]) {
    headers["referer"] = pageUrl;
  }
  const origin = deriveOrigin(pageUrl);
  if (origin && !headers["origin"]) {
    headers["origin"] = origin;
  }
  if (!headers["accept"]) {
    headers["accept"] = "*/*";
  }
  return headers;
}


async function waitForTabComplete(tabId, timeoutMs = 20000) {
  const existing = await chrome.tabs.get(tabId);
  if (existing.status === "complete") {
    return existing;
  }

  return await new Promise((resolve, reject) => {
    const timeoutId = setTimeout(() => {
      chrome.tabs.onUpdated.removeListener(listener);
      reject(new Error("Timed out waiting for the Kino.pub tab to finish reloading."));
    }, timeoutMs);

    const listener = (updatedTabId, changeInfo, tab) => {
      if (updatedTabId !== tabId) {
        return;
      }
      if (changeInfo.status === "complete") {
        clearTimeout(timeoutId);
        chrome.tabs.onUpdated.removeListener(listener);
        resolve(tab);
      }
    };

    chrome.tabs.onUpdated.addListener(listener);
  });
}


async function reloadTabAndWait(tabId) {
  await new Promise((resolve, reject) => {
    let sawLoading = false;
    const timeoutId = setTimeout(() => {
      chrome.tabs.onUpdated.removeListener(listener);
      reject(new Error("Timed out waiting for the Kino.pub tab to reload."));
    }, 20000);

    const listener = (updatedTabId, changeInfo, tab) => {
      if (updatedTabId !== tabId) {
        return;
      }
      if (changeInfo.status === "loading") {
        sawLoading = true;
        return;
      }
      if (changeInfo.status === "complete" && sawLoading) {
        clearTimeout(timeoutId);
        chrome.tabs.onUpdated.removeListener(listener);
        resolve(tab);
      }
    };

    chrome.tabs.onUpdated.addListener(listener);
    chrome.tabs.reload(tabId).catch((error) => {
      clearTimeout(timeoutId);
      chrome.tabs.onUpdated.removeListener(listener);
      reject(error);
    });
  });
  await sleep(750);
}


async function inspectTab(tabId) {
  await ensureTabHelper(tabId);
  const response = await sendTabCommand(tabId, { type: "inspect_page" }, 10000);
  return { preview: response.preview || response };
}


async function prepareTabDownloadAttempt(tabId, audioPattern, options = {}) {
  const { reloadFirst = false } = options;
  state.captureByTab.set(tabId, { manifests: new Map(), startedAt: Date.now() });

  try {
    if (reloadFirst) {
      await reloadTabAndWait(tabId);
    }

    await ensureTabHelper(tabId);
    const response = await sendTabCommand(
      tabId,
      { type: "prepare_download", audioPattern: audioPattern || "" },
      30000
    );
    const preview = response.preview || {};
    const preferredManifest = response.manifest_url || preview.manifest_url || null;
    const fallbackManifest = bestFallbackManifest(
      response.manifest_candidates || preview.manifest_candidates || [],
      preferredManifest
    );
    const manifestHint = preferredManifest || fallbackManifest;
    let candidate = bestManifestCandidate(state.captureByTab.get(tabId), manifestHint);

    if (!candidate && !manifestHint) {
      candidate = await waitForManifest(tabId, 6000, preferredManifest);
    }

    const manifestUrl =
      preferredManifest ||
      candidate?.url ||
      fallbackManifest;

    if (!manifestUrl) {
      throw new Error("No manifest request was captured for this page. Refresh the Kino.pub tab once and try again.");
    }

    return {
      item: {
        page: response.page_url || preview.page || "",
        item_id: preview.item_id ?? null,
        title: preview.title || "",
        subtitle: preview.subtitle || null,
        full_title: preview.full_title || null,
        queue_label: preview.queue_label || null,
        year: preview.year || null,
        duration: preview.duration || null,
        poster: preview.poster || null,
        kind: preview.kind || "movie",
        show_title: preview.show_title || null,
        season_number: preview.season_number ?? null,
        episode_number: preview.episode_number ?? null,
        episode_title: preview.episode_title || null,
        audio_tracks: Array.isArray(preview.audio_tracks) ? preview.audio_tracks : [],
        audio_label: response.selected_audio_label || preview.audio_label || null,
        selected_audio_index: response.selected_audio_index ?? null,
        manifest_url: manifestUrl,
        request_headers: mergeRequestHeaders(
          candidate?.headers || response.request_headers || {},
          response.page_url || preview.page || "",
          response.user_agent || null
        ),
      },
    };
  } finally {
    state.captureByTab.delete(tabId);
  }
}


async function prepareTabDownload(tabId, audioPattern) {
  try {
    return await prepareTabDownloadAttempt(tabId, audioPattern, { reloadFirst: false });
  } catch (error) {
    const message = String(error?.message || error);
    if (!message.includes("No manifest request was captured for this page")) {
      throw error;
    }
  }

  return await prepareTabDownloadAttempt(tabId, audioPattern, { reloadFirst: true });
}


chrome.runtime.onMessage.addListener((message, _sender, sendResponse) => {
  if (message?.type === "inspect-tab") {
    inspectTab(Number(message.tabId))
      .then(sendResponse)
      .catch((error) => sendResponse({ error: String(error?.message || error) }));
    return true;
  }

  if (message?.type === "prepare-tab-download") {
    prepareTabDownload(Number(message.tabId), String(message.audioPattern || ""))
      .then(sendResponse)
      .catch((error) => sendResponse({ error: String(error?.message || error) }));
    return true;
  }

  if (message?.type === "ping") {
    sendResponse({ ok: true });
    return false;
  }

  if (message?.type === "get-worker-status-snapshot") {
    fetchWorkerStatusSnapshot()
      .then(sendResponse)
      .catch(() =>
        sendResponse({
          workerOnline: false,
          downloads: [],
          jobs: [],
          fetchedAt: Date.now(),
        })
      );
    return true;
  }

  return false;
});


chrome.webRequest.onBeforeRequest.addListener(
  (details) => {
    if (!state.captureByTab.has(details.tabId) || !MANIFEST_PATTERN.test(details.url)) {
      return;
    }
    upsertManifest(details.tabId, details.url, {
      method: details.method,
      timeStamp: details.timeStamp,
    });
  },
  { urls: ["https://*/*", "http://*/*"] }
);

chrome.webRequest.onBeforeSendHeaders.addListener(
  (details) => {
    if (!state.captureByTab.has(details.tabId) || !MANIFEST_PATTERN.test(details.url)) {
      return;
    }
    upsertManifest(details.tabId, details.url, {
      headers: normalizeHeaders(details.requestHeaders),
    });
  },
  { urls: ["https://*/*", "http://*/*"] },
  ["requestHeaders", "extraHeaders"]
);

chrome.webRequest.onCompleted.addListener(
  (details) => {
    if (!state.captureByTab.has(details.tabId) || !MANIFEST_PATTERN.test(details.url)) {
      return;
    }
    upsertManifest(details.tabId, details.url, {
      statusCode: details.statusCode,
    });
  },
  { urls: ["https://*/*", "http://*/*"] }
);
