const DEFAULT_WORKER_HTTP_URL = "http://127.0.0.1:8766";
const DEFAULT_WORKER_COMMAND =
  "cd /Users/godbrigero/Downloads/kinopub-download && python3 download_video.py serve";
const SUPPORTED_PAGE_PATTERN = /^https:\/\/(?:[^/]+\.)?kino\.pub\/item\/(?:view|play)\//i;
const DEFAULT_AUDIO_PATTERN =
  "((оригинал|original).*(eng|english|англ))|((eng|english|англ).*(оригинал|original))";

const elements = {
  workerStatus: document.getElementById("workerStatus"),
  openSettingsButton: document.getElementById("openSettingsButton"),
  tabCurrent: document.getElementById("tabCurrent"),
  tabQueue: document.getElementById("tabQueue"),
  paneCurrent: document.getElementById("paneCurrent"),
  paneQueue: document.getElementById("paneQueue"),
  paneSettings: document.getElementById("paneSettings"),
  currentPageContent: document.getElementById("currentPageContent"),
  queueContent: document.getElementById("queueContent"),
  queueSectionCopy: document.getElementById("queueSectionCopy"),
  toggleQueueButton: document.getElementById("toggleQueueButton"),
  refreshQueueButton: document.getElementById("refreshQueueButton"),
  workerUrlInput: document.getElementById("workerUrlInput"),
  workerCommandInput: document.getElementById("workerCommandInput"),
  saveSettingsButton: document.getElementById("saveSettingsButton"),
  resetSettingsButton: document.getElementById("resetSettingsButton"),
  settingsStatus: document.getElementById("settingsStatus"),
};

const state = {
  activeTabName: "current",
  workerHttpUrl: DEFAULT_WORKER_HTTP_URL,
  workerCommand: DEFAULT_WORKER_COMMAND,
  workerOnline: false,
  workerRuntime: null,
  workerSocket: null,
  activeTab: null,
  currentPreview: null,
  currentPreviewError: null,
  currentOverrideKey: null,
  currentOverrides: {
    kind: "auto",
    seasonNumber: "",
    episodeNumber: "",
  },
  jobs: [],
  downloads: [],
  loadingPreview: false,
  submitting: false,
};


function workerWsUrl(baseUrl) {
  const trimmed = String(baseUrl || DEFAULT_WORKER_HTTP_URL).replace(/\/+$/, "");
  if (trimmed.startsWith("https://")) {
    return `wss://${trimmed.slice("https://".length)}/ws/ui`;
  }
  if (trimmed.startsWith("http://")) {
    return `ws://${trimmed.slice("http://".length)}/ws/ui`;
  }
  return `ws://${trimmed}/ws/ui`;
}


function escapeHtml(value) {
  return String(value ?? "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")
    .replace(/'/g, "&#39;");
}


function safeImageUrl(value) {
  const text = String(value || "").trim();
  return /^https?:\/\//i.test(text) ? text : "";
}


function normalizePageUrl(value) {
  try {
    const url = new URL(value);
    return `${url.origin}${url.pathname}`;
  } catch (error) {
    return String(value || "");
  }
}


function normalizeMediaKey(value) {
  return String(value || "")
    .normalize("NFKC")
    .toLowerCase()
    .replace(/[^\p{L}\p{N}]+/gu, " ")
    .trim();
}


function stripExtension(value) {
  return String(value || "").replace(/\.[^.]+$/, "");
}


function parseDownloadEntry(entry) {
  const relativePath = String(entry?.relative_path || entry?.path || "");
  const parts = relativePath.split("/").filter(Boolean);
  const fileName = parts.at(-1) || "";
  const fileStem = stripExtension(fileName);

  if (parts.length >= 3) {
    const seasonMatch = parts[1].match(/^Season\s+(\d+)$/i);
    if (seasonMatch) {
      const showTitle = parts[0];
      const codeMatch = fileStem.match(/S(\d+)E(\d+)/i);
      const titleMatch = fileStem.match(/S\d+E\d+\s*-\s*(.+)$/i);
      const seasonNumber = Number.parseInt(seasonMatch[1], 10);
      const episodeNumber = codeMatch ? Number.parseInt(codeMatch[2], 10) : null;
      return {
        kind: "episode",
        showTitle,
        showKey: normalizeMediaKey(showTitle),
        seasonNumber: Number.isFinite(seasonNumber) ? seasonNumber : null,
        episodeNumber: Number.isFinite(episodeNumber) ? episodeNumber : null,
        episodeCode: codeMatch ? `S${codeMatch[1].padStart(2, "0")}E${codeMatch[2].padStart(2, "0")}` : null,
        episodeTitle: titleMatch ? titleMatch[1].trim() : null,
        fileName,
        relativePath,
        size: entry?.size || "",
        modifiedAt: Number(entry?.modified_at || 0),
      };
    }
  }

  const movieTitle = parts.length >= 2 ? parts[0] : fileStem || relativePath;
  return {
    kind: "movie",
    movieTitle,
    movieKey: normalizeMediaKey(movieTitle),
    fileName,
    relativePath,
    size: entry?.size || "",
    modifiedAt: Number(entry?.modified_at || 0),
  };
}


function groupDownloads(entries) {
  const showsByKey = new Map();
  const movies = [];

  for (const entry of entries || []) {
    const parsed = parseDownloadEntry(entry);
    if (parsed.kind === "episode") {
      const existingShow = showsByKey.get(parsed.showKey) || {
        showTitle: parsed.showTitle,
        showKey: parsed.showKey,
        seasonsByNumber: new Map(),
      };
      const seasonKey = parsed.seasonNumber ?? 0;
      const existingSeason = existingShow.seasonsByNumber.get(seasonKey) || {
        seasonNumber: parsed.seasonNumber,
        episodes: [],
      };
      existingSeason.episodes.push(parsed);
      existingShow.seasonsByNumber.set(seasonKey, existingSeason);
      showsByKey.set(parsed.showKey, existingShow);
      continue;
    }

    movies.push(parsed);
  }

  const shows = Array.from(showsByKey.values()).map((show) => {
    const seasons = Array.from(show.seasonsByNumber.values())
      .sort((left, right) => (left.seasonNumber ?? 0) - (right.seasonNumber ?? 0))
      .map((season) => ({
        seasonNumber: season.seasonNumber,
        episodes: season.episodes.sort((left, right) => {
          const leftEpisode = left.episodeNumber ?? 0;
          const rightEpisode = right.episodeNumber ?? 0;
          if (leftEpisode !== rightEpisode) {
            return leftEpisode - rightEpisode;
          }
          return right.modifiedAt - left.modifiedAt;
        }),
      }));
    const totalEpisodes = seasons.reduce((sum, season) => sum + season.episodes.length, 0);
    return {
      showTitle: show.showTitle,
      showKey: show.showKey,
      seasons,
      totalEpisodes,
    };
  });

  shows.sort((left, right) => left.showTitle.localeCompare(right.showTitle, "ru"));
  movies.sort((left, right) => right.modifiedAt - left.modifiedAt);

  return { shows, movies };
}


function currentShowDownloadGroup(preview) {
  const shouldShowEpisodes = state.currentOverrides.kind === "episode" || preview?.kind === "episode";
  if (!shouldShowEpisodes) {
    return null;
  }

  const targetTitle = preview?.show_title || preview?.title || "";
  const targetKey = normalizeMediaKey(targetTitle);
  if (!targetKey) {
    return null;
  }

  const grouped = groupDownloads(state.downloads);
  return grouped.shows.find((show) => show.showKey === targetKey) || null;
}


function renderSeasonSummary(showGroup, currentSeasonNumber, currentEpisodeNumber) {
  return showGroup.seasons
    .map((season) => {
      const seasonLabel = season.seasonNumber != null ? `Season ${String(season.seasonNumber).padStart(2, "0")}` : "Season";
      const episodeMarkup = season.episodes
        .map((episode) => {
          const isCurrent =
            currentSeasonNumber != null &&
            currentEpisodeNumber != null &&
            season.seasonNumber === currentSeasonNumber &&
            episode.episodeNumber === currentEpisodeNumber;
          const chipLabel = episode.episodeTitle
            ? `${episode.episodeCode || "Episode"} · ${episode.episodeTitle}`
            : episode.episodeCode || episode.fileName;
          return `<span class="episode-chip${isCurrent ? " is-current" : ""}">${escapeHtml(chipLabel)}</span>`;
        })
        .join("");

      return `
        <div class="season-block">
          <div class="season-title">${escapeHtml(seasonLabel)}</div>
          <div class="episode-chip-list">${episodeMarkup}</div>
        </div>
      `;
    })
    .join("");
}


function exactAudioPattern(label) {
  const escaped = String(label || "").replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
  return `^${escaped}$`;
}


function audioPatternForSelection(label) {
  if (!label) {
    return DEFAULT_AUDIO_PATTERN;
  }
  const lowered = String(label).toLowerCase();
  const hasOriginal = lowered.includes("оригинал") || lowered.includes("original");
  const hasEnglish =
    lowered.includes("eng") ||
    lowered.includes("english") ||
    lowered.includes("англ") ||
    lowered.includes("англий");
  if (hasOriginal && hasEnglish) {
    return DEFAULT_AUDIO_PATTERN;
  }
  return exactAudioPattern(label);
}


function normalizePositiveInteger(value) {
  const parsed = Number.parseInt(String(value ?? "").trim(), 10);
  return Number.isFinite(parsed) && parsed > 0 ? parsed : null;
}


function syncCurrentOverrides() {
  const preview = state.currentPreview;
  const key = preview ? normalizePageUrl(preview.page || state.activeTab?.url || "") : null;
  if (!preview || !key) {
    state.currentOverrideKey = null;
    state.currentOverrides = { kind: "auto", seasonNumber: "", episodeNumber: "" };
    return;
  }

  if (state.currentOverrideKey === key) {
    return;
  }

  state.currentOverrideKey = key;
  state.currentOverrides = {
    kind: "auto",
    seasonNumber:
      preview.season_number != null && Number.isFinite(Number(preview.season_number))
        ? String(preview.season_number)
        : "",
    episodeNumber:
      preview.episode_number != null && Number.isFinite(Number(preview.episode_number))
        ? String(preview.episode_number)
        : "",
  };
}


function applyAdvancedOverrides(item) {
  const overrideKind = state.currentOverrides.kind;
  const seasonNumber = normalizePositiveInteger(state.currentOverrides.seasonNumber);
  const episodeNumber = normalizePositiveInteger(state.currentOverrides.episodeNumber);

  if (overrideKind === "movie") {
    item.kind = "movie";
    item.show_title = null;
    item.season_number = null;
    item.episode_number = null;
    item.episode_title = null;
    item.queue_label = null;
    return;
  }

  if (overrideKind === "episode") {
    if (seasonNumber == null || episodeNumber == null) {
      throw new Error("For a show override, set both Season and Episode.");
    }
    item.kind = "episode";
    item.show_title = item.show_title || item.title || null;
    item.season_number = seasonNumber;
    item.episode_number = episodeNumber;
    item.queue_label = null;
  }
}


async function loadSettings() {
  const stored = await chrome.storage.sync.get({
    workerHttpUrl: DEFAULT_WORKER_HTTP_URL,
    workerCommand: DEFAULT_WORKER_COMMAND,
  });
  state.workerHttpUrl = stored.workerHttpUrl || DEFAULT_WORKER_HTTP_URL;
  state.workerCommand = stored.workerCommand || DEFAULT_WORKER_COMMAND;
  elements.workerUrlInput.value = state.workerHttpUrl;
  elements.workerCommandInput.value = state.workerCommand;
}


async function saveSettings() {
  const workerHttpUrl = elements.workerUrlInput.value.trim() || DEFAULT_WORKER_HTTP_URL;
  const workerCommand = elements.workerCommandInput.value.trim() || DEFAULT_WORKER_COMMAND;
  await chrome.storage.sync.set({ workerHttpUrl, workerCommand });
  state.workerHttpUrl = workerHttpUrl;
  state.workerCommand = workerCommand;
  elements.settingsStatus.textContent = "Saved.";
  await refreshWorkerState();
  render();
}


async function resetSettings() {
  elements.workerUrlInput.value = DEFAULT_WORKER_HTTP_URL;
  elements.workerCommandInput.value = DEFAULT_WORKER_COMMAND;
  await chrome.storage.sync.set({
    workerHttpUrl: DEFAULT_WORKER_HTTP_URL,
    workerCommand: DEFAULT_WORKER_COMMAND,
  });
  state.workerHttpUrl = DEFAULT_WORKER_HTTP_URL;
  state.workerCommand = DEFAULT_WORKER_COMMAND;
  elements.settingsStatus.textContent = "Reset to defaults.";
  await refreshWorkerState();
  render();
}


async function fetchWorkerJson(path, init = {}) {
  const response = await fetch(`${state.workerHttpUrl}${path}`, {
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
    const detail = payload?.detail || `HTTP ${response.status}`;
    throw new Error(String(detail));
  }

  return payload;
}


async function refreshWorkerState() {
  try {
    await fetchWorkerJson("/health");
    const [runtimePayload, jobsPayload, downloadsPayload] = await Promise.all([
      fetchWorkerJson("/runtime"),
      fetchWorkerJson("/jobs"),
      fetchWorkerJson("/downloads"),
    ]);
    state.workerOnline = true;
    state.workerRuntime = runtimePayload;
    state.jobs = Array.isArray(jobsPayload.jobs) ? jobsPayload.jobs : [];
    state.downloads = Array.isArray(downloadsPayload.downloads) ? downloadsPayload.downloads : [];
    connectWorkerSocket();
  } catch (error) {
    state.workerOnline = false;
    state.workerRuntime = null;
    state.jobs = [];
    state.downloads = [];
    closeWorkerSocket();
  }
}


function closeWorkerSocket() {
  if (state.workerSocket) {
    try {
      state.workerSocket.close();
    } catch (error) {}
  }
  state.workerSocket = null;
}


function connectWorkerSocket() {
  if (!state.workerOnline) {
    closeWorkerSocket();
    return;
  }

  if (state.workerSocket) {
    const ready = state.workerSocket.readyState;
    if (ready === WebSocket.OPEN || ready === WebSocket.CONNECTING) {
      return;
    }
  }

  const socket = new WebSocket(workerWsUrl(state.workerHttpUrl));
  state.workerSocket = socket;

  socket.addEventListener("message", (event) => {
    let payload = null;
    try {
      payload = JSON.parse(event.data);
    } catch (error) {
      return;
    }

    if (!payload || payload.type !== "snapshot") {
      return;
    }

    state.workerRuntime = payload.runtime || null;
    state.jobs = Array.isArray(payload.jobs) ? payload.jobs : [];
    state.downloads = Array.isArray(payload.downloads) ? payload.downloads : [];
    render();
  });

  socket.addEventListener("close", () => {
    if (state.workerSocket === socket) {
      state.workerSocket = null;
    }
  });
}


async function loadActiveTab() {
  const [tab] = await chrome.tabs.query({ active: true, currentWindow: true });
  state.activeTab = tab || null;
}


async function inspectCurrentPage() {
  state.loadingPreview = true;
  state.currentPreview = null;
  state.currentPreviewError = null;
  render();

  try {
    if (!state.activeTab?.id || !SUPPORTED_PAGE_PATTERN.test(state.activeTab.url || "")) {
      state.currentPreview = null;
      state.currentPreviewError = null;
      return;
    }

    const response = await chrome.runtime.sendMessage({
      type: "inspect-tab",
      tabId: state.activeTab.id,
    });

    if (response?.error) {
      throw new Error(response.error);
    }

    state.currentPreview = response?.preview || null;
    state.currentPreviewError = null;
    syncCurrentOverrides();
  } catch (error) {
    state.currentPreview = null;
    state.currentPreviewError = String(error?.message || error);
    syncCurrentOverrides();
  } finally {
    state.loadingPreview = false;
    render();
  }
}


function matchingNeedsSourceItem() {
  if (!state.currentPreview) return null;
  const previewPage = normalizePageUrl(state.currentPreview.page || state.activeTab?.url || "");
  const previewItemId = state.currentPreview.item_id != null ? Number(state.currentPreview.item_id) : null;

  for (const job of state.jobs) {
    for (const item of job.items || []) {
      if (item.status !== "needs_source_tab") continue;
      const itemPage = normalizePageUrl(item.page || "");
      const itemId = item.item_id != null ? Number(item.item_id) : null;
      if (previewItemId !== null && itemId !== null && previewItemId === itemId) {
        return { jobId: job.id, itemId: item.id, item };
      }
      if (previewPage && itemPage && previewPage === itemPage) {
        return { jobId: job.id, itemId: item.id, item };
      }
    }
  }

  return null;
}


function pickDefaultAudio(preview, resumable) {
  const tracks = Array.isArray(preview?.audio_tracks) ? preview.audio_tracks : [];
  if (resumable?.item?.audio_label && tracks.includes(resumable.item.audio_label)) {
    return resumable.item.audio_label;
  }

  const exactOriginal = tracks.find((label) => {
    const lowered = String(label).toLowerCase();
    return (
      (lowered.includes("оригинал") || lowered.includes("original")) &&
      (lowered.includes("eng") ||
        lowered.includes("english") ||
        lowered.includes("англ") ||
        lowered.includes("англий"))
    );
  });

  return exactOriginal || tracks[0] || "";
}


async function submitCurrentPage() {
  if (!state.workerOnline || !state.activeTab?.id || !state.currentPreview || state.submitting) {
    return;
  }

  const audioSelect = document.getElementById("audioSelect");
  const selectedAudioLabel = audioSelect ? audioSelect.value : "";
  const audioPattern = audioPatternForSelection(selectedAudioLabel);
  const resumable = matchingNeedsSourceItem();

  state.submitting = true;
  render();

  try {
    const response = await chrome.runtime.sendMessage({
      type: "prepare-tab-download",
      tabId: state.activeTab.id,
      audioPattern,
    });

    if (response?.error) {
      throw new Error(response.error);
    }

    const item = response?.item;
    if (!item || !item.page || !item.manifest_url) {
      throw new Error("The current page did not return a valid prepared item.");
    }

    if (selectedAudioLabel) {
      item.audio_label = selectedAudioLabel;
      item.selected_audio_label = selectedAudioLabel;
    }

    applyAdvancedOverrides(item);

    if (resumable) {
      await fetchWorkerJson(`/jobs/${resumable.jobId}/items/${resumable.itemId}/resume`, {
        method: "POST",
        body: JSON.stringify(item),
      });
    } else {
      await fetchWorkerJson("/jobs", {
        method: "POST",
        body: JSON.stringify({ items: [item] }),
      });
    }

    await refreshWorkerState();
    switchTab("queue");
  } catch (error) {
    window.alert(String(error?.message || error));
  } finally {
    state.submitting = false;
    render();
  }
}


async function stopJob(jobId) {
  try {
    await fetchWorkerJson(`/jobs/${jobId}/stop`, { method: "POST" });
    await refreshWorkerState();
    render();
  } catch (error) {
    window.alert(String(error?.message || error));
  }
}


async function toggleQueuePaused() {
  if (!state.workerOnline) {
    return;
  }

  const paused = Boolean(state.workerRuntime?.queue?.paused);
  const path = paused ? "/queue/resume" : "/queue/pause";

  try {
    await fetchWorkerJson(path, { method: "POST" });
    await refreshWorkerState();
    render();
  } catch (error) {
    window.alert(String(error?.message || error));
  }
}


function switchTab(name) {
  state.activeTabName = name;
  render();
}


function renderCurrentPage() {
  const container = elements.currentPageContent;

  if (!state.activeTab || !SUPPORTED_PAGE_PATTERN.test(state.activeTab.url || "")) {
    container.innerHTML = `
      <div class="notice">
        <strong>Open a Kino.pub item page first.</strong>
        <div class="muted">This popup only works on the current visible <code>kino.pub/item/view</code> or <code>kino.pub/item/play</code> page.</div>
      </div>
    `;
    return;
  }

  if (state.loadingPreview) {
    container.innerHTML = `
      <div class="notice">
        <strong>Reading the current page…</strong>
        <div class="muted">The extension is parsing this tab directly. No hidden helper page is used.</div>
      </div>
    `;
    return;
  }

  const resumable = matchingNeedsSourceItem();
  const offlineNotice = !state.workerOnline
    ? `
        <div class="notice">
          <strong>Worker offline</strong>
          <div class="muted">Start the local backend first, then reopen the popup or press Refresh in Queue.</div>
          <div class="code">${escapeHtml(state.workerCommand)}</div>
        </div>
      `
    : "";

  if (state.currentPreviewError) {
    container.innerHTML = `
      ${offlineNotice}
      <div class="notice">
        <strong>Preview failed</strong>
        <div class="muted">${escapeHtml(state.currentPreviewError)}</div>
      </div>
    `;
    return;
  }

  if (!state.currentPreview) {
    container.innerHTML = `
      ${offlineNotice}
      <div class="notice">
        <strong>No preview available</strong>
        <div class="muted">Reload the Kino.pub page and reopen the popup.</div>
      </div>
    `;
    return;
  }

  const preview = state.currentPreview;
  const posterUrl = safeImageUrl(preview.poster);
  const poster = posterUrl
    ? `<img class="poster" src="${escapeHtml(posterUrl)}" alt="">`
    : `<div class="poster placeholder">No Poster</div>`;

  const chips = [
    preview.kind === "episode" ? "Show" : "Movie",
    preview.year || null,
    preview.duration || null,
    preview.kind === "episode" && preview.season_number != null && preview.episode_number != null
      ? `S${String(preview.season_number).padStart(2, "0")}E${String(preview.episode_number).padStart(2, "0")}`
      : null,
  ]
    .filter(Boolean)
    .map((entry) => `<span class="chip">${escapeHtml(entry)}</span>`)
    .join("");

  const tracks = Array.isArray(preview.audio_tracks) ? preview.audio_tracks : [];
  syncCurrentOverrides();
  const selectedAudio = pickDefaultAudio(preview, resumable);
  const audioOptions = tracks.length
    ? tracks
        .map((label) => {
          const selected = label === selectedAudio ? " selected" : "";
          return `<option value="${escapeHtml(label)}"${selected}>${escapeHtml(label)}</option>`;
        })
        .join("")
    : `<option value="">No audio labels found</option>`;
  const manifestNotice = !preview.manifest_url
    ? `<div class="notice">
         <strong>Fresh stream request not seen yet</strong>
         <div class="muted">This tab has page metadata, but no usable manifest has been captured yet. Add To Queue will refresh this Kino.pub tab once if needed, then retry automatically.</div>
       </div>`
    : "";
  const preparingNotice = state.submitting
    ? `<div class="notice">
         <strong>Preparing the download</strong>
         <div class="muted">This usually takes about 5 seconds while the extension selects audio and captures a fresh manifest. Keep the popup open until the item lands in Queue. After that, you can close it and the download keeps running.</div>
       </div>`
    : `<div class="notice">
         <strong>Before you queue it</strong>
         <div class="muted">Preparing usually takes about 5 seconds. Once the item appears in Queue, you can close the popup and the download will keep running in the worker.</div>
       </div>`;
  const overrideKind = state.currentOverrides.kind || "auto";
  const showOverride = overrideKind === "episode";
  const showGroup = currentShowDownloadGroup(preview);
  const currentSeasonNumber =
    showOverride
      ? normalizePositiveInteger(state.currentOverrides.seasonNumber)
      : preview.season_number != null
        ? Number(preview.season_number)
        : null;
  const currentEpisodeNumber =
    showOverride
      ? normalizePositiveInteger(state.currentOverrides.episodeNumber)
      : preview.episode_number != null
        ? Number(preview.episode_number)
        : null;
  const currentEpisodeDownloaded = Boolean(
    showGroup?.seasons.some(
      (season) =>
        season.seasonNumber === currentSeasonNumber &&
        season.episodes.some((episode) => episode.episodeNumber === currentEpisodeNumber)
    )
  );
  const downloadedShowMarkup = showGroup
    ? `
        <div class="card download-summary">
          <strong>Downloaded for this show</strong>
          <div class="muted">
            ${escapeHtml(showGroup.showTitle)} · ${showGroup.seasons.length} season(s) · ${showGroup.totalEpisodes} episode(s)
            ${currentEpisodeDownloaded ? " · Current episode already downloaded" : ""}
          </div>
          <div class="season-list">
            ${renderSeasonSummary(showGroup, currentSeasonNumber, currentEpisodeNumber)}
          </div>
        </div>
      `
    : "";

  container.innerHTML = `
    ${offlineNotice}
    <div class="card preview">
      <div class="preview-head">
        ${poster}
        <div>
          <h1 class="title">${escapeHtml(preview.title || "Untitled")}</h1>
          ${preview.subtitle ? `<div class="subtitle">${escapeHtml(preview.subtitle)}</div>` : ""}
          <div class="chips">${chips}</div>
        </div>
      </div>

      <div class="field">
        <label for="audioSelect">Audio</label>
        <select id="audioSelect" class="select" ${tracks.length ? "" : "disabled"}>
          ${audioOptions}
        </select>
      </div>

      <details class="advanced-panel" ${showOverride ? "open" : ""}>
        <summary>Advanced options</summary>
        <div class="advanced-stack">
          <div class="field">
            <label for="kindOverrideSelect">Type override</label>
            <select id="kindOverrideSelect" class="select">
              <option value="auto"${overrideKind === "auto" ? " selected" : ""}>Auto detect</option>
              <option value="movie"${overrideKind === "movie" ? " selected" : ""}>Movie</option>
              <option value="episode"${overrideKind === "episode" ? " selected" : ""}>Show</option>
            </select>
          </div>

          <div id="episodeOverrideFields" class="episode-override-fields${showOverride ? " is-visible" : ""}">
            <div class="field">
              <label for="seasonOverrideInput">Season</label>
              <input
                id="seasonOverrideInput"
                class="input"
                type="number"
                min="1"
                step="1"
                placeholder="1"
                value="${escapeHtml(state.currentOverrides.seasonNumber)}"
              >
            </div>

            <div class="field">
              <label for="episodeOverrideInput">Episode</label>
              <input
                id="episodeOverrideInput"
                class="input"
                type="number"
                min="1"
                step="1"
                placeholder="1"
                value="${escapeHtml(state.currentOverrides.episodeNumber)}"
              >
            </div>
          </div>
        </div>
      </details>

      ${manifestNotice}
      ${preparingNotice}
      ${downloadedShowMarkup}

      ${
        resumable
          ? `<div class="notice">
               <strong>Resume available</strong>
               <div class="muted">This page matches a queued item that needs a fresh manifest. The button below will resume that item instead of creating a new one.</div>
             </div>`
          : ""
      }

      <button id="submitCurrentButton" class="button primary" type="button" ${
        !state.workerOnline || state.submitting ? "disabled" : ""
      }>
        ${state.submitting ? "Preparing (about 5s)..." : resumable ? "Resume Download" : "Add To Queue"}
      </button>
    </div>
  `;

  document.getElementById("kindOverrideSelect")?.addEventListener("change", (event) => {
    state.currentOverrides.kind = event.target.value;
    render();
  });
  document.getElementById("seasonOverrideInput")?.addEventListener("input", (event) => {
    state.currentOverrides.seasonNumber = event.target.value;
  });
  document.getElementById("episodeOverrideInput")?.addEventListener("input", (event) => {
    state.currentOverrides.episodeNumber = event.target.value;
  });
  document.getElementById("submitCurrentButton")?.addEventListener("click", submitCurrentPage);
}


function renderQueue() {
  const container = elements.queueContent;

  if (!state.workerOnline) {
    container.innerHTML = `
      <div class="notice">
        <strong>Worker offline</strong>
        <div class="muted">Start the backend, then press Refresh.</div>
        <div class="code">${escapeHtml(state.workerCommand)}</div>
      </div>
    `;
    return;
  }

  const jobsMarkup = state.jobs.length
    ? state.jobs
        .map((job) => {
          const itemsMarkup = (job.items || [])
            .map((item) => {
              const percent = item.progress?.percent != null ? item.progress.percent * 100 : 0;
              const progressLabel = item.progress?.percent_label || "Waiting";
              const timing = [item.progress?.current_label, item.progress?.duration_label]
                .filter(Boolean)
                .join(" / ");

              return `
                <div class="item">
                  <div class="item-head">
                    <div>
                      <div class="item-title">${escapeHtml(item.label)}</div>
                      <div class="muted">${escapeHtml(item.audio_label || item.selected_audio_label || "Audio not set")}</div>
                    </div>
                    <span class="badge status-${item.status}">${escapeHtml(item.status.replace(/_/g, " "))}</span>
                  </div>

                  <div class="progress">
                    <div class="progress-track">
                      <div class="progress-fill" style="width:${percent}%"></div>
                    </div>
                    <div class="progress-meta">
                      <span>${escapeHtml(progressLabel)}</span>
                      <span>${escapeHtml(timing || item.progress?.speed || "")}</span>
                    </div>
                  </div>

                  ${
                    item.status === "needs_source_tab"
                      ? `<div class="muted">Open the matching Kino.pub page and use Current Page to resume this item.</div>`
                      : ""
                  }

                  ${item.error ? `<div class="muted">${escapeHtml(item.error)}</div>` : ""}
                  ${item.output_path ? `<div class="muted path">${escapeHtml(item.output_path)}</div>` : ""}
                </div>
              `;
            })
            .join("");

          return `
            <div class="job">
              <div class="job-head">
                <div>
                  <div class="job-title">${escapeHtml(job.id)}</div>
                  <div class="muted">${escapeHtml(job.status.replace(/_/g, " "))}</div>
                </div>
                ${
                  !["completed", "failed", "stopped"].includes(job.status)
                    ? `<button class="button ghost small" data-stop-job="${job.id}" type="button">Stop</button>`
                    : ""
                }
              </div>
              <div class="item-list">${itemsMarkup}</div>
            </div>
          `;
        })
        .join("")
    : `<div class="notice"><strong>No jobs yet.</strong><div class="muted">Add something from Current Page.</div></div>`;

  const groupedDownloads = groupDownloads(state.downloads);
  const showDownloadsMarkup = groupedDownloads.shows
    .map(
      (show) => `
        <div class="download-group">
          <div class="item-title">${escapeHtml(show.showTitle)}</div>
          <div class="muted">${show.seasons.length} season(s) · ${show.totalEpisodes} episode(s)</div>
          <div class="season-list">
            ${renderSeasonSummary(show, null, null)}
          </div>
        </div>
      `
    )
    .join("");
  const movieDownloadsMarkup = groupedDownloads.movies
    .slice(0, 12)
    .map(
      (entry) => `
        <div class="download">
          <div class="item-title">${escapeHtml(entry.movieTitle)}</div>
          <div class="muted path">${escapeHtml(entry.relativePath)}</div>
          <div class="muted">${escapeHtml(entry.size)}</div>
        </div>
      `
    )
    .join("");
  const downloadsMarkup = showDownloadsMarkup || movieDownloadsMarkup
    ? `
        ${showDownloadsMarkup}
        ${movieDownloadsMarkup}
      `
    : `<div class="notice"><strong>No completed files yet.</strong><div class="muted">Finished downloads will show up here.</div></div>`;

  container.innerHTML = `
    <div class="job-list">${jobsMarkup}</div>
    <div class="section-head">
      <div>
        <div class="section-title">Downloaded Files</div>
        <div class="section-copy">Latest items from the local downloads folder.</div>
      </div>
    </div>
    <div class="download-list">${downloadsMarkup}</div>
  `;

  container.querySelectorAll("[data-stop-job]").forEach((button) => {
    button.addEventListener("click", () => stopJob(button.getAttribute("data-stop-job")));
  });
}


function render() {
  elements.workerStatus.textContent = state.workerOnline
    ? `Worker · online`
    : `Worker · offline`;

  const queuePaused = Boolean(state.workerRuntime?.queue?.paused ?? true);
  const maxConcurrent = Number(state.workerRuntime?.queue?.max_concurrent_downloads || 2);
  const runningCount = Number(state.workerRuntime?.queue?.running || 0);
  const queuedCount = Number(state.workerRuntime?.queue?.queued || 0);

  elements.toggleQueueButton.textContent = queuePaused ? "Start Queue" : "Pause Queue";
  elements.toggleQueueButton.disabled = !state.workerOnline;
  elements.queueSectionCopy.textContent = queuePaused
    ? `Queue is paused. No new downloads will start until you press Start Queue. It runs up to ${maxConcurrent} at a time.${runningCount ? ` ${runningCount} active.` : ""}${queuedCount ? ` ${queuedCount} waiting.` : ""}`
    : `Queue is running up to ${maxConcurrent} downloads at a time. ${runningCount} active${queuedCount ? `, ${queuedCount} waiting.` : "."}`;

  elements.tabCurrent.classList.toggle("is-active", state.activeTabName === "current");
  elements.tabQueue.classList.toggle("is-active", state.activeTabName === "queue");
  elements.openSettingsButton.classList.toggle("is-active", state.activeTabName === "settings");
  elements.paneCurrent.classList.toggle("is-active", state.activeTabName === "current");
  elements.paneQueue.classList.toggle("is-active", state.activeTabName === "queue");
  elements.paneSettings.classList.toggle("is-active", state.activeTabName === "settings");

  renderCurrentPage();
  renderQueue();
}


async function refreshAll() {
  await loadActiveTab();
  await refreshWorkerState();
  await inspectCurrentPage();
  render();
}


elements.tabCurrent.addEventListener("click", () => switchTab("current"));
elements.tabQueue.addEventListener("click", () => switchTab("queue"));
elements.toggleQueueButton.addEventListener("click", toggleQueuePaused);
elements.refreshQueueButton.addEventListener("click", async () => {
  await refreshWorkerState();
  render();
});
elements.openSettingsButton.addEventListener("click", () => switchTab("settings"));
elements.saveSettingsButton.addEventListener("click", saveSettings);
elements.resetSettingsButton.addEventListener("click", resetSettings);

window.addEventListener("beforeunload", () => {
  closeWorkerSocket();
});

refreshAll().catch((error) => {
  console.error("Popup failed to initialize:", error);
  render();
});
