const DEFAULT_AUDIO_PATTERN =
  "(?i)((оригинал|original).*(eng|english|англ))|((eng|english|англ).*(оригинал|original))";

const state = {
  runtime: null,
  workerBase: "",
  workerWsBase: "",
  previewItem: null,
  previewError: "",
  previewLoading: false,
  previewAudioPattern: DEFAULT_AUDIO_PATTERN,
  queue: [],
  jobs: [],
  downloads: [],
  inspectRequestId: 0,
  socket: null,
  reconnectTimer: null,
};

const elements = {
  workerStatus: document.getElementById("workerStatus"),
  extensionStatus: document.getElementById("extensionStatus"),
  urlInput: document.getElementById("urlInput"),
  inspectButton: document.getElementById("inspectButton"),
  previewPanel: document.getElementById("previewPanel"),
  queueHint: document.getElementById("queueHint"),
  queueList: document.getElementById("queueList"),
  clearQueueButton: document.getElementById("clearQueueButton"),
  configInput: document.getElementById("configInput"),
  startButton: document.getElementById("startButton"),
  refreshJobsButton: document.getElementById("refreshJobsButton"),
  jobsList: document.getElementById("jobsList"),
  downloadsList: document.getElementById("downloadsList"),
  queueItemTemplate: document.getElementById("queueItemTemplate"),
  jobTemplate: document.getElementById("jobTemplate"),
  downloadTemplate: document.getElementById("downloadTemplate"),
};


function escapeHtml(value) {
  return String(value)
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;");
}


function exactAudioPattern(label) {
  const escaped = String(label).replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
  return `(?i)${escaped}`;
}


function itemLabel(item) {
  const parts = [item.title, item.subtitle, item.year];
  return parts.filter(Boolean).join(" · ") || item.page;
}


function queueAudioOptions(entry) {
  const options = [
    { label: "Original ENG", pattern: DEFAULT_AUDIO_PATTERN },
  ];

  for (const track of entry.audioTracks || []) {
    options.push({ label: track, pattern: exactAudioPattern(track) });
  }

  if (
    entry.audioPattern &&
    !options.some((option) => option.pattern === entry.audioPattern)
  ) {
    options.push({ label: "Configured pattern", pattern: entry.audioPattern });
  }

  return options;
}


function bestDefaultAudio(item) {
  const tracks = Array.isArray(item.audio_tracks) ? item.audio_tracks : [];
  const match = tracks.find(
    (track) => /оригинал|original/i.test(track) && /eng|english|англ/i.test(track)
  );
  return match ? exactAudioPattern(match) : DEFAULT_AUDIO_PATTERN;
}


function formatWhen(timestamp) {
  if (!timestamp) return "";
  return new Date(timestamp * 1000).toLocaleString([], {
    month: "short",
    day: "numeric",
    hour: "numeric",
    minute: "2-digit",
  });
}


function renderStatus() {
  const runtime = state.runtime || {};
  const workerOk = Boolean(runtime.worker);
  const extensionOk = Boolean(runtime.extension?.connected);

  elements.workerStatus.textContent = workerOk ? "Worker · online" : "Worker · offline";
  elements.workerStatus.dataset.state = workerOk ? "online" : "offline";

  elements.extensionStatus.textContent = extensionOk
    ? "Extension · connected"
    : "Extension · waiting";
  elements.extensionStatus.dataset.state = extensionOk ? "online" : "idle";
}


function renderPreview() {
  if (state.previewLoading) {
    elements.previewPanel.className = "preview-panel loading";
    elements.previewPanel.innerHTML = `<div class="preview-message">Loading preview…</div>`;
    return;
  }

  if (state.previewError) {
    elements.previewPanel.className = "preview-panel error";
    elements.previewPanel.innerHTML = `<div class="preview-message">${escapeHtml(
      state.previewError
    )}</div>`;
    return;
  }

  if (!state.previewItem) {
    elements.previewPanel.className = "preview-panel empty";
    elements.previewPanel.textContent = "Paste a Kino.pub item URL to load a preview.";
    return;
  }

  const item = state.previewItem;
  const audioOptions = queueAudioOptions({
    audioTracks: item.audio_tracks || [],
    audioPattern: state.previewAudioPattern || bestDefaultAudio(item),
  });
  const meta = [item.year, item.duration, item.episode]
    .filter(Boolean)
    .map((part) => `<span class="meta-pill">${escapeHtml(part)}</span>`)
    .join("");

  elements.previewPanel.className = "preview-panel";
  elements.previewPanel.innerHTML = `
    <div class="preview-shell">
      ${
        item.poster
          ? `<div class="preview-poster"><img src="${escapeHtml(item.poster)}" alt="${escapeHtml(
              item.title || "Poster"
            )}"></div>`
          : `<div class="preview-poster placeholder">No poster</div>`
      }
      <div class="preview-body">
        <div class="preview-title">${escapeHtml(item.title || item.page)}</div>
        ${item.subtitle ? `<div class="preview-subtitle">${escapeHtml(item.subtitle)}</div>` : ""}
        ${meta ? `<div class="preview-meta">${meta}</div>` : ""}
        <div class="preview-url">${escapeHtml(item.page)}</div>
        <label class="field compact">
          <span>Audio</span>
          <select id="previewAudioSelect">
            ${audioOptions
              .map(
                (option) =>
                  `<option value="${escapeHtml(option.pattern)}">${escapeHtml(option.label)}</option>`
              )
              .join("")}
          </select>
        </label>
        <div class="preview-footer">
          <button id="addPreviewButton" class="button primary" type="button">Add To Queue</button>
          <div class="preview-note">${escapeHtml(
            Array.isArray(item.audio_tracks) && item.audio_tracks.length
              ? `${item.audio_tracks.length} audio label${item.audio_tracks.length === 1 ? "" : "s"} found`
              : "No audio labels exposed yet; the default English-original rule will be used."
          )}</div>
        </div>
      </div>
    </div>
  `;

  const select = document.getElementById("previewAudioSelect");
  select.value = state.previewAudioPattern || bestDefaultAudio(item);
  state.previewAudioPattern = select.value;
  select.addEventListener("change", (event) => {
    state.previewAudioPattern = event.target.value;
  });

  document.getElementById("addPreviewButton").addEventListener("click", () => {
    const existingIndex = state.queue.findIndex((entry) => entry.page === item.page);
    const entry = {
      page: item.page,
      title: item.title,
      subtitle: item.subtitle,
      year: item.year,
      label: itemLabel(item),
      audioTracks: item.audio_tracks || [],
      audioPattern: state.previewAudioPattern || bestDefaultAudio(item),
    };
    if (existingIndex >= 0) {
      state.queue[existingIndex] = entry;
    } else {
      state.queue.push(entry);
    }
    renderQueue();
  });
}


function renderQueue() {
  if (!state.queue.length) {
    elements.queueHint.textContent = "Nothing queued yet.";
    elements.queueList.className = "queue-list empty";
    elements.queueList.textContent = "Preview an item, then add it here.";
    return;
  }

  elements.queueHint.textContent =
    state.queue.length === 1 ? "1 item ready." : `${state.queue.length} items ready.`;
  elements.queueList.className = "queue-list";
  elements.queueList.innerHTML = "";

  for (const entry of state.queue) {
    const fragment = elements.queueItemTemplate.content.cloneNode(true);
    fragment.querySelector(".queue-title").textContent = entry.label || entry.page;
    fragment.querySelector(".queue-url").textContent = entry.page;

    const select = fragment.querySelector(".queue-audio-select");
    const options = queueAudioOptions(entry);
    select.innerHTML = options
      .map(
        (option) =>
          `<option value="${escapeHtml(option.pattern)}">${escapeHtml(option.label)}</option>`
      )
      .join("");
    select.value = entry.audioPattern || DEFAULT_AUDIO_PATTERN;
    select.dataset.page = entry.page;

    const removeButton = fragment.querySelector(".queue-remove");
    removeButton.dataset.page = entry.page;

    elements.queueList.append(fragment);
  }
}


function renderJobs() {
  if (!state.jobs.length) {
    elements.jobsList.className = "jobs-list empty";
    elements.jobsList.textContent = "No jobs yet.";
    return;
  }

  elements.jobsList.className = "jobs-list";
  elements.jobsList.innerHTML = "";

  for (const job of state.jobs) {
    const fragment = elements.jobTemplate.content.cloneNode(true);
    const items = Array.isArray(job.items) ? job.items : [];
    const title = items.map((item) => item.label).filter(Boolean).join(", ") || job.id;

    fragment.querySelector(".job-title").textContent = title;
    fragment.querySelector(".job-meta").textContent = [
      `${items.length} item${items.length === 1 ? "" : "s"}`,
      formatWhen(job.created_at),
    ]
      .filter(Boolean)
      .join(" · ");

    const badge = fragment.querySelector(".status-pill");
    badge.textContent = job.status;
    badge.dataset.state = job.status;

    const stopButton = fragment.querySelector(".stop-button");
    stopButton.dataset.jobId = job.id;
    stopButton.hidden = !["queued", "preparing", "downloading", "stopping"].includes(job.status);

    const itemsNode = fragment.querySelector(".job-items");
    itemsNode.innerHTML = items
      .map((item) => {
        const progress = item.progress || {};
        const percent =
          progress.percent != null ? `${Math.max(4, Math.round(progress.percent * 100))}%` : "30%";
        const progressMeta = [
          progress.current_label,
          progress.duration_label ? `/ ${progress.duration_label}` : null,
          progress.speed,
          item.selected_audio_label ? `· ${item.selected_audio_label}` : null,
        ]
          .filter(Boolean)
          .join(" ");

        return `
          <div class="job-item">
            <div class="job-item-head">
              <span class="job-item-label">${escapeHtml(item.label)}</span>
              <span class="job-item-state" data-state="${escapeHtml(item.status)}">${escapeHtml(
                item.status
              )}</span>
            </div>
            <div class="progress-track ${progress.determinate ? "" : "indeterminate"}">
              <div class="progress-fill" style="width:${percent}"></div>
            </div>
            <div class="job-item-meta">${escapeHtml(
              progressMeta || item.output_path || item.page || "Waiting for progress data"
            )}</div>
            ${
              item.error
                ? `<div class="job-item-error">${escapeHtml(item.error)}</div>`
                : ""
            }
          </div>
        `;
      })
      .join("");

    fragment.querySelector(".job-log").textContent = job.log_excerpt || "Waiting for output...";
    elements.jobsList.append(fragment);
  }
}


function renderDownloads() {
  if (!state.downloads.length) {
    elements.downloadsList.className = "downloads-list empty";
    elements.downloadsList.textContent = "No completed files found yet.";
    return;
  }

  elements.downloadsList.className = "downloads-list";
  elements.downloadsList.innerHTML = "";
  for (const entry of state.downloads) {
    const fragment = elements.downloadTemplate.content.cloneNode(true);
    const anchor = fragment.querySelector(".download-item");
    anchor.href = entry.path;
    fragment.querySelector(".download-name").textContent = entry.name;
    fragment.querySelector(".download-meta").textContent = `${entry.size} · ${formatWhen(
      entry.modified_at
    )}`;
    elements.downloadsList.append(fragment);
  }
}


function applySnapshot(payload) {
  state.runtime = payload.runtime || state.runtime;
  state.jobs = payload.jobs || state.jobs;
  state.downloads = payload.downloads || state.downloads;
  renderStatus();
  renderJobs();
  renderDownloads();
}


async function loadRuntimeConfig() {
  const response = await fetch("/runtime-config");
  if (!response.ok) {
    throw new Error("Failed to load runtime config.");
  }
  const payload = await response.json();
  state.workerBase = payload.worker_http_url;
  state.workerWsBase = payload.worker_ws_url;
  if (payload.runtime) {
    state.runtime = payload.runtime;
  }
  renderStatus();
}


async function workerRequest(path, init = {}) {
  const response = await fetch(`${state.workerBase}${path}`, {
    ...init,
    headers: {
      "Content-Type": "application/json",
      ...(init.headers || {}),
    },
  });

  const payload = await response.json().catch(() => ({}));
  if (!response.ok) {
    throw new Error(payload.detail || payload.error || "Worker request failed.");
  }
  return payload;
}


async function refreshRuntime() {
  state.runtime = await workerRequest("/runtime");
  renderStatus();
}


async function refreshJobs() {
  const payload = await workerRequest("/jobs", { headers: {} });
  state.jobs = payload.jobs || [];
  renderJobs();
}


async function refreshDownloads() {
  const payload = await workerRequest("/downloads", { headers: {} });
  state.downloads = payload.downloads || [];
  renderDownloads();
}


function connectWorkerSocket() {
  if (!state.workerWsBase) return;
  if (state.socket) {
    state.socket.close();
  }

  const socket = new WebSocket(`${state.workerWsBase}/ws/ui`);
  state.socket = socket;

  socket.addEventListener("message", (event) => {
    const payload = JSON.parse(event.data);
    if (payload.type === "snapshot") {
      applySnapshot(payload);
    }
  });

  socket.addEventListener("close", () => {
    if (state.socket === socket) {
      state.socket = null;
      if (state.reconnectTimer) {
        window.clearTimeout(state.reconnectTimer);
      }
      state.reconnectTimer = window.setTimeout(connectWorkerSocket, 1500);
    }
  });
}


async function inspectUrl() {
  const page = elements.urlInput.value.trim();
  if (!page) return;

  const requestId = ++state.inspectRequestId;
  state.previewLoading = true;
  state.previewError = "";
  renderPreview();

  try {
    const payload = await workerRequest("/inspect", {
      method: "POST",
      body: JSON.stringify({ page }),
    });

    if (requestId !== state.inspectRequestId) return;

    state.previewItem = payload.item;
    state.previewAudioPattern = bestDefaultAudio(payload.item);
    state.previewError = "";
  } catch (error) {
    if (requestId !== state.inspectRequestId) return;
    state.previewItem = null;
    state.previewError = error.message || "Could not inspect that page.";
  } finally {
    if (requestId === state.inspectRequestId) {
      state.previewLoading = false;
      renderPreview();
    }
  }
}


async function startDownload() {
  if (!state.queue.length) {
    window.alert("Queue at least one item first.");
    return;
  }

  try {
    await workerRequest("/jobs", {
      method: "POST",
      body: JSON.stringify({
        items: state.queue.map((entry) => ({
          page: entry.page,
          label: entry.label,
          audio_pattern: entry.audioPattern,
        })),
      }),
    });
    state.queue = [];
    renderQueue();
    await refreshJobs();
  } catch (error) {
    window.alert(error.message || "Could not start the download job.");
  }
}


async function stopJob(jobId) {
  try {
    await workerRequest(`/jobs/${jobId}/stop`, { method: "POST", body: "{}" });
    await refreshJobs();
  } catch (error) {
    window.alert(error.message || "Could not stop that job.");
  }
}


function importQueue(file) {
  if (!file) return;

  const reader = new FileReader();
  reader.onload = () => {
    try {
      const payload = JSON.parse(String(reader.result || ""));
      const entries = [];

      if (Array.isArray(payload)) {
        for (const entry of payload) {
          if (typeof entry === "string") entries.push({ page: entry });
          if (entry && typeof entry === "object" && typeof entry.page === "string") entries.push(entry);
        }
      } else if (payload && typeof payload === "object") {
        const lists = [];
        if (Array.isArray(payload.urls)) lists.push(...payload.urls.map((page) => ({ page })));
        if (Array.isArray(payload.downloads)) lists.push(...payload.downloads);
        for (const entry of lists) {
          if (typeof entry === "string") entries.push({ page: entry });
          if (entry && typeof entry === "object" && typeof entry.page === "string") entries.push(entry);
        }
      }

      for (const entry of entries) {
        if (state.queue.some((item) => item.page === entry.page)) continue;
        state.queue.push({
          page: entry.page,
          label: entry.label || entry.page,
          audioTracks: [],
          audioPattern: entry.audio_pattern || DEFAULT_AUDIO_PATTERN,
        });
      }

      renderQueue();
    } catch {
      window.alert("Could not parse that JSON file.");
    }
  };

  reader.readAsText(file);
}


function wireEvents() {
  elements.inspectButton.addEventListener("click", inspectUrl);
  elements.urlInput.addEventListener("keydown", (event) => {
    if (event.key === "Enter") {
      event.preventDefault();
      inspectUrl();
    }
  });

  elements.clearQueueButton.addEventListener("click", () => {
    state.queue = [];
    renderQueue();
  });

  elements.queueList.addEventListener("change", (event) => {
    const select = event.target.closest(".queue-audio-select");
    if (!select) return;
    state.queue = state.queue.map((entry) =>
      entry.page === select.dataset.page ? { ...entry, audioPattern: select.value } : entry
    );
  });

  elements.queueList.addEventListener("click", (event) => {
    const removeButton = event.target.closest(".queue-remove");
    if (!removeButton) return;
    state.queue = state.queue.filter((entry) => entry.page !== removeButton.dataset.page);
    renderQueue();
  });

  elements.startButton.addEventListener("click", startDownload);
  elements.refreshJobsButton.addEventListener("click", async () => {
    await Promise.all([refreshRuntime(), refreshJobs(), refreshDownloads()]);
  });

  elements.jobsList.addEventListener("click", (event) => {
    const stopButton = event.target.closest(".stop-button");
    if (!stopButton) return;
    stopJob(stopButton.dataset.jobId);
  });

  elements.configInput.addEventListener("change", (event) => {
    importQueue(event.target.files?.[0]);
    event.target.value = "";
  });
}


async function boot() {
  wireEvents();
  renderStatus();
  renderPreview();
  renderQueue();
  await loadRuntimeConfig();
  await Promise.all([refreshRuntime(), refreshJobs(), refreshDownloads()]);
  connectWorkerSocket();
}


boot().catch((error) => {
  console.error(error);
  window.alert("Failed to initialize the app.");
});
