const $ = (id) => document.getElementById(id);
const pane = $("pane");
const footer = $("footer");

const ICONS = {
  close: "M6 6l12 12M18 6 6 18",
  retry: "M20 11a8 8 0 1 0-2.3 6.2M20 5v6h-6",
  folder: "M3.5 18.5v-12h6l2 2.5h9v9.5z",
  play: "M8 5.5v13l10.5-6.5z",
};

const state = {
  tab: "download",
  worker: null, // details from the last snapshot, null while offline
  items: [],
  library: [],
  startCommand: "",
  settings: null,
  pageState: "loading", // loading | ready | none | error
  pageError: "",
  page: null,
  seasons: new Map(), // season number -> episodes
  season: null,
  selected: new Set(), // media ids
  probe: null,
  probeError: "",
  choice: { quality: null, audio: [], subtitles: [] },
  optionsOpen: false,
  allSubtitles: false,
  busy: false,
};

// ---------------------------------------------------------------- small helpers

/** el("p", { className: "x", onclick }, "text", node, null) */
function el(tag, props = {}, ...children) {
  const node = document.createElement(tag);
  for (const [key, value] of Object.entries(props)) {
    if (key === "dataset") Object.assign(node.dataset, value);
    else if (key.startsWith("aria-")) node.setAttribute(key, value);
    else if (value !== undefined) node[key] = value;
  }
  node.append(...children.flat().filter((child) => child != null && child !== false));
  return node;
}

function icon(name) {
  const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
  svg.setAttribute("viewBox", "0 0 24 24");
  const path = document.createElementNS("http://www.w3.org/2000/svg", "path");
  path.setAttribute("d", ICONS[name]);
  svg.append(path);
  return svg;
}

const iconButton = (name, title, onclick) =>
  el("button", { className: "icon-button", type: "button", title, "aria-label": title, onclick }, icon(name));

const image = (url) =>
  /^https:\/\//.test(url || "")
    ? el("img", { src: url, alt: "", onerror: (event) => event.target.removeAttribute("src") })
    : null;

const plural = (count, word) => `${count} ${word}${count === 1 ? "" : "s"}`;

function showError(error) {
  $("message").textContent = error ? error.message || String(error) : "";
  $("message").hidden = !error;
}

/** Runs a worker command and shows its problem, if any, instead of throwing. */
async function attempt(action) {
  showError(null);
  try {
    const result = await action();
    if (result?.type === "snapshot") applySnapshot(result);
    return result;
  } catch (error) {
    showError(error);
    return null;
  }
}

// ---------------------------------------------------------------- data

const allEpisodes = () => [...state.seasons.values()].flat();
const isDownloaded = (mediaId) => state.library.some((file) => file.media_id === mediaId);
const queued = (mediaId) => state.items.find((item) => item.media_id === mediaId && KPWorker.isPending(item));
const isAvailable = (episode) => !isDownloaded(episode.mediaId) && !queued(episode.mediaId);
const selection = () => allEpisodes().filter((entry) => state.selected.has(entry.mediaId) && isAvailable(entry));

async function loadPage() {
  const [tab] = await chrome.tabs.query({ active: true, currentWindow: true });
  if (!KP.isItemPage(tab?.url)) {
    state.pageState = "none";
    return;
  }
  try {
    // Tabs opened before the extension was installed have no page script yet.
    const fromTab = await chrome.tabs.sendMessage(tab.id, { type: "page" }).catch(() => null);
    usePage(fromTab || (await KP.loadItem(tab.url)));
    state.pageUrl = tab.url;
  } catch (error) {
    state.pageState = "error";
    state.pageError = error.message;
  }
}

function usePage(page) {
  state.page = page;
  state.pageState = "ready";
  state.season = page.season;
  state.seasons = new Map([[page.season, page.episodes]]);
  state.selected = new Set([page.currentMediaId]);
}

async function loadProbe() {
  if (!state.page || !state.worker || state.probe || state.probing) return;
  state.probing = true;
  state.probeError = "";
  const current = () => state.page.episodes.find((entry) => entry.mediaId === state.page.currentMediaId);
  try {
    try {
      state.probe = await KPWorker.probe(current().manifest);
    } catch (error) {
      if (error.status !== 410) throw error;
      // The tab has been open for so long that its links ran out.
      usePage(await KP.loadItem(state.pageUrl));
      state.probe = await KPWorker.probe(current().manifest);
    }
    const { quality, audio, subtitles } = state.settings;
    const qualities = state.probe.qualities.map((entry) => entry.quality);
    state.choice = {
      quality: quality === null ? null : qualities.find((entry) => entry <= quality) ?? qualities.at(-1),
      audio: KP.matchAudio(state.probe.audio, audio),
      subtitles: subtitles.filter((code) => state.probe.subtitles.some((entry) => entry.language === code)),
    };
  } catch (error) {
    state.probeError = error.message;
  } finally {
    state.probing = false;
    if (state.tab === "download") render();
  }
  if (state.probe) measureSizes(current().manifest);
}

/** Sizes are measured on real pieces, which takes a few seconds, so they arrive later. */
async function measureSizes(manifest) {
  const measured = await KPWorker.probe(manifest, true).catch(() => null);
  if (!measured) return;
  state.probe.qualities = measured.qualities;
  if (state.tab === "download") render();
}

async function openSeason(season) {
  showError(null);
  if (!state.seasons.has(season)) {
    state.busy = true;
    render();
    try {
      state.seasons.set(season, await KP.loadSeason(state.page.origin, state.page.itemId, season));
    } catch (error) {
      showError(error);
      return;
    } finally {
      state.busy = false;
      render();
    }
  }
  state.season = season;
  render();
}

async function selectWholeShow() {
  for (const { season } of state.page.seasons) {
    if (!state.seasons.has(season)) await openSeason(season);
    if (!state.seasons.has(season)) return; // the error is on screen
  }
  for (const episode of allEpisodes()) state.selected.add(episode.mediaId);
  render();
}

async function startDownload() {
  const episodes = selection();
  const { quality, audio, subtitles } = state.choice;
  state.busy = true;
  render();
  // Remembered for next time, and for the buttons on the site's pages.
  if (state.probe) {
    // Languages this film lacks stay remembered for the next one.
    const offered = state.probe.subtitles.map((entry) => entry.language);
    const remembered = [...subtitles, ...state.settings.subtitles.filter((code) => !offered.includes(code))];
    Object.assign(state.settings, { quality, audio, subtitles: remembered });
    await chrome.storage.sync.set({ quality, audio, subtitles: remembered });
  }
  const result = await attempt(() =>
    KPWorker.add(episodes.map((episode) => KP.toRequest(state.page, episode, state.choice)))
  );
  state.busy = false;
  if (result) {
    chrome.runtime.sendMessage({ type: "watch" });
    state.selected.clear();
    state.tab = result.added.length ? "queue" : "download";
    const reasons = [...new Set(result.skipped.map((entry) => entry.reason))].join(", ");
    if (result.skipped.length) showError(`${plural(result.skipped.length, "item")} skipped: ${reasons}.`);
    applySnapshot(await KPWorker.queue());
  }
  render();
}

// ---------------------------------------------------------------- live connection

function applySnapshot(snapshot) {
  const wasOffline = !state.worker;
  state.worker = snapshot.worker;
  state.items = snapshot.items;
  state.library = snapshot.library;
  if (state.startCommand !== snapshot.worker.start_command) {
    state.startCommand = snapshot.worker.start_command;
    chrome.storage.local.set({ startCommand: state.startCommand });
  }
  if (wasOffline) {
    render();
    loadProbe();
  } else {
    renderFrame();
    if (state.tab === "queue") renderQueue();
    else if (state.tab === "library") renderLibrary();
    else updateDownload();
  }
}

async function keepConnected() {
  await KPWorker.connect(applySnapshot, () => {
    if (state.worker !== null || !state.connectedOnce) {
      state.worker = null;
      state.connectedOnce = true;
      render();
    }
    setTimeout(keepConnected, 2000);
  });
}

// ---------------------------------------------------------------- frame

function render() {
  renderFrame();
  if (state.tab !== state.renderedTab) pane.replaceChildren();
  state.renderedTab = state.tab;
  if (state.tab === "download") renderDownload();
  else if (state.tab === "queue") renderQueue();
  else renderLibrary();
}

function renderFrame() {
  const pending = state.items.filter(KPWorker.isPending).length;
  for (const tab of document.querySelectorAll(".tab")) {
    tab.setAttribute("aria-selected", String(tab.dataset.tab === state.tab));
  }
  $("queueCount").textContent = pending;
  $("queueCount").hidden = !pending;
  $("offline").hidden = Boolean(state.worker) || !state.connectedOnce;
  $("startCommand").textContent = state.startCommand;
  footer.hidden = state.tab !== "download" || state.pageState !== "ready";
}

const empty = (title, text) => el("div", { className: "empty" }, el("strong", {}, title), text);

// ---------------------------------------------------------------- download tab

function renderDownload() {
  if (state.pageState !== "ready") {
    const messages = {
      loading: ["Reading the page…", ""],
      none: ["Open a film or series first", "Go to its page on zerkalo.xyz and open this window again."],
      error: ["This page could not be read", state.pageError],
    };
    pane.replaceChildren(empty(...messages[state.pageState]));
    return;
  }
  const scroll = pane.scrollTop;
  const listScroll = pane.querySelector(".episodes")?.scrollTop;
  const { page } = state;
  const facts = [page.year, page.isSeries ? plural(page.seasons.length, "season") : KP.formatDuration(page.episodes[0].duration)];
  pane.replaceChildren(
    el("div", { className: "hero" },
      image(page.poster),
      el("div", {},
        el("h1", {}, page.title),
        page.originalTitle && el("p", {}, page.originalTitle),
        el("span", { className: "muted" }, facts.filter(Boolean).join(" · "))
      )
    ),
    ...(page.isSeries ? [episodePicker(), seriesOptions()] : trackOptions())
  );
  pane.scrollTop = scroll;
  if (listScroll) pane.querySelector(".episodes").scrollTop = listScroll;
  renderFooter();
}

function renderFooter() {
  const episodes = selection();
  const seconds = episodes.reduce((sum, entry) => sum + entry.duration, 0);
  const picked = state.probe?.qualities.find((entry) => entry.quality === (state.choice.quality ?? entry.quality));
  const size = picked?.bitrate && seconds ? ` · about ${KP.formatBytes((picked.bitrate * seconds) / 8)}` : "";
  let text = state.page.isSeries ? `Download ${plural(episodes.length, "episode")}${size}` : `Download${size}`;
  if (!episodes.length) {
    const [film] = state.page.episodes;
    text = state.page.isSeries ? "Pick episodes to download" : isDownloaded(film.mediaId) ? "Already downloaded" : "In the queue";
  }
  const disabled = !state.worker || state.busy || !episodes.length;
  footer.replaceChildren(
    el("button", { className: "button primary", type: "button", disabled, onclick: startDownload }, state.busy ? "Working…" : text)
  );
}

function episodeTag(episode) {
  const item = queued(episode.mediaId);
  if (isDownloaded(episode.mediaId)) return el("span", { className: "tag tag--good" }, "Downloaded");
  if (item) {
    return el("span", { className: "tag tag--good" }, item.status === "downloading" ? `${Math.round(item.percent * 100)}%` : "In queue");
  }
  return el("span", { className: "tag" }, episode.watched ? "Watched · " : "", KP.formatDuration(episode.duration));
}

function episodePicker() {
  const episodes = state.seasons.get(state.season);
  const select = (list) => {
    for (const episode of episodes) state.selected.delete(episode.mediaId);
    for (const episode of list) state.selected.add(episode.mediaId);
    render();
  };
  const seasons = state.page.seasons.length > 1 && el("div", { className: "choices", style: "margin-bottom:12px" },
    state.page.seasons.map(({ season }) => {
      const count = (state.seasons.get(season) || []).filter((entry) => state.selected.has(entry.mediaId)).length;
      return el("label", { className: "choice", title: `Season ${season}` },
        el("input", { type: "radio", name: "season", checked: season === state.season, disabled: state.busy, onchange: () => openSeason(season) }),
        el("span", {}, String(season), count ? el("small", {}, `${count} picked`) : null)
      );
    })
  );
  return el("section", {},
    seasons,
    el("div", { className: "section-head" },
      el("h2", {}, `Season ${state.season}`),
      el("div", {},
        el("button", { className: "link", type: "button", onclick: () => select(episodes) }, "All"),
        el("button", { className: "link", type: "button", onclick: () => select(episodes.filter((entry) => !entry.watched)) }, "Unwatched"),
        el("button", { className: "link", type: "button", onclick: () => select([]) }, "None"),
        state.page.seasons.length > 1 &&
          el("button", { className: "link", type: "button", disabled: state.busy, onclick: selectWholeShow }, "Whole show")
      )
    ),
    el("div", { className: "list list--scroll episodes" },
      episodes.map((episode) =>
        el("label", { className: "row", dataset: { media: episode.mediaId } },
          el("input", {
            type: "checkbox",
            checked: state.selected.has(episode.mediaId) && isAvailable(episode),
            disabled: !isAvailable(episode),
            onchange: (event) => {
              if (event.target.checked) state.selected.add(episode.mediaId);
              else state.selected.delete(episode.mediaId);
              renderFooter();
            },
          }),
          el("span", { className: "row-number" }, String(episode.episode)),
          el("span", { className: "row-main row-title" }, episode.title || `Episode ${episode.episode}`),
          episodeTag(episode)
        )
      )
    )
  );
}

/** Progress ticks touch only what changed, so lists do not jump while you use them. */
function updateDownload() {
  if (state.pageState !== "ready") return;
  for (const row of pane.querySelectorAll("[data-media]")) {
    const episode = allEpisodes().find((entry) => entry.mediaId === Number(row.dataset.media));
    if (!episode) continue;
    row.lastElementChild.replaceWith(episodeTag(episode));
    const box = row.querySelector("input");
    box.disabled = !isAvailable(episode);
    if (box.disabled) box.checked = false;
  }
  renderFooter();
}

const qualityLabel = (quality) => (quality >= 2160 ? "4K" : `${quality}p`);

function seriesOptions() {
  const { choice, probe } = state;
  let summary = state.probeError || "Loading quality and audio…";
  if (!state.worker) summary = "Available once the worker is running";
  if (probe) {
    summary = [
      qualityLabel(choice.quality ?? probe.qualities[0].quality),
      choice.audio.join(", "),
      choice.subtitles.length ? `subtitles: ${choice.subtitles.map(KP.languageName).join(", ")}` : "no subtitles",
    ].filter(Boolean).join(" · ");
  }
  return el("details", { className: "options", open: state.optionsOpen, ontoggle: (event) => (state.optionsOpen = event.target.open) },
    el("summary", {}, el("strong", {}, "Quality and audio"), el("span", { className: "row-main row-title", title: summary }, summary)),
    el("div", {}, ...trackOptions(),
      probe && el("p", { className: "muted small-text" }, "If an episode lacks a track, the closest one is used and the queue tells you.")
    )
  );
}

function trackOptions() {
  const { probe, choice } = state;
  if (!state.worker) return [];
  if (state.probeError) return [el("p", { className: "tag--bad" }, state.probeError)];
  if (!probe) return [el("p", { className: "muted" }, "Loading quality and audio…")];

  const toggle = (list, value, on) => (on ? [...list, value] : list.filter((entry) => entry !== value));
  const seconds = state.page.isSeries ? 0 : state.page.episodes[0].duration;
  const best = probe.qualities[0].quality;
  const quality = el("section", { className: "section" },
    el("div", { className: "section-head" }, el("h2", {}, "Quality")),
    el("div", { className: "choices" },
      probe.qualities.map((entry) =>
        el("label", { className: "choice" },
          el("input", {
            type: "radio",
            name: "quality",
            checked: entry.quality === (choice.quality ?? best),
            onchange: () => {
              choice.quality = entry.quality === best ? null : entry.quality;
              render();
            },
          }),
          el("span", {}, qualityLabel(entry.quality),
            seconds && entry.bitrate ? el("small", {}, `about ${KP.formatBytes((entry.bitrate * seconds) / 8)}`) : null)
        )
      )
    )
  );

  const audio = probe.audio.length > 0 && el("section", { className: "section" },
    el("div", { className: "section-head" }, el("h2", {}, "Audio"), el("span", { className: "muted small-text" }, "The first one you pick plays by default")),
    el("div", { className: "list list--scroll audio" },
      probe.audio.map((track) =>
        el("label", { className: "row" },
          el("input", {
            type: "checkbox",
            checked: choice.audio.includes(track.label),
            onchange: (event) => {
              const next = toggle(choice.audio, track.label, event.target.checked);
              if (next.length) choice.audio = next;
              else event.target.checked = true; // a silent film is never what you want
              const summary = pane.querySelector("details.options");
              if (summary) render();
            },
          }),
          el("span", { className: "row-main" }, track.label)
        )
      )
    )
  );

  const preferred = ["rus", "eng", "ukr", ...choice.subtitles, ...state.settings.subtitles];
  const main = probe.subtitles.filter((entry) => preferred.includes(entry.language));
  const shown = state.allSubtitles || !main.length ? probe.subtitles : main;
  const hidden = probe.subtitles.length - shown.length;
  const subtitles = probe.subtitles.length > 0 && el("section", { className: "section" },
    el("div", { className: "section-head" }, el("h2", {}, "Subtitles"),
      hidden > 0 && el("button", { className: "link", type: "button", onclick: () => { state.allSubtitles = true; render(); } }, `${hidden} more`)
    ),
    el("div", { className: "choices" },
      shown.map((entry) =>
        el("label", { className: "choice" },
          el("input", {
            type: "checkbox",
            checked: choice.subtitles.includes(entry.language),
            onchange: (event) => {
              choice.subtitles = toggle(choice.subtitles, entry.language, event.target.checked);
              render();
            },
          }),
          el("span", {}, KP.languageName(entry.language))
        )
      )
    )
  );
  return [quality, audio, subtitles].filter(Boolean);
}

// ---------------------------------------------------------------- queue tab

function formatEta(seconds) {
  if (seconds == null) return "";
  if (seconds < 60) return "less than a minute left";
  return `${KP.formatDuration(seconds)} left`;
}

function describe(item) {
  const picked = item.picked.quality ? qualityLabel(item.picked.quality) : "";
  switch (item.status) {
    case "queued":
      return "Waiting for its turn";
    case "downloading":
      return [`${Math.round(item.percent * 100)}%`, picked, item.speed ? `${KP.formatBytes(item.speed)}/s` : "", formatEta(item.eta)]
        .filter(Boolean).join(" · ");
    case "finishing":
      return "Putting the file together…";
    case "needs_link":
      return "Getting a fresh link from the site…";
    case "completed":
      return ["Done", picked, KP.formatBytes(item.size)].filter(Boolean).join(" · ");
    case "canceled":
      return "Canceled";
    default:
      return "Failed";
  }
}

const QUEUE_ORDER = { downloading: 0, finishing: 0, needs_link: 1, failed: 2, queued: 3, completed: 4, canceled: 5 };

function renderQueue() {
  if (!state.items.length) {
    pane.replaceChildren(empty("Nothing in the queue", "Downloads you start show up here. You can close this window while they run."));
    return;
  }
  const pending = state.items.some(KPWorker.isPending);
  const finished = state.items.some((item) => !KPWorker.isPending(item));
  const items = [...state.items].sort((left, right) => QUEUE_ORDER[left.status] - QUEUE_ORDER[right.status]);

  let list = pane.querySelector(".jobs");
  if (!list) {
    list = el("div", { className: "jobs" });
    pane.replaceChildren(
      el("div", { className: "section-head" }, el("h2", {}, ""),
        el("div", {},
          el("button", { id: "clearFinished", className: "link", type: "button", onclick: () => attempt(KPWorker.clearFinished) }, "Clear finished"),
          el("button", { id: "cancelAll", className: "link", type: "button", onclick: cancelAll }, "Cancel all")
        )
      ),
      list
    );
  }
  const active = state.items.filter((item) => item.status === "downloading");
  const speed = active.reduce((sum, item) => sum + (item.speed || 0), 0);
  pane.querySelector("h2").textContent = [
    pending ? `${state.items.filter(KPWorker.isPending).length} left` : "All done",
    speed ? `${KP.formatBytes(speed)}/s` : "",
  ].filter(Boolean).join(" · ");
  $("clearFinished").hidden = !finished;
  $("cancelAll").hidden = !pending;

  // Rows are reused by id: buttons keep focus and the bar animates.
  const rows = new Map([...list.children].map((row) => [row.dataset.id, row]));
  items.forEach((item, index) => {
    let row = rows.get(item.id);
    rows.delete(item.id);
    if (!row) row = queueRow(item);
    updateQueueRow(row, item);
    if (list.children[index] !== row) list.insertBefore(row, list.children[index] || null);
  });
  for (const row of rows.values()) row.remove();
}

function cancelAll(event) {
  const button = event.currentTarget;
  if (button.dataset.sure) {
    delete button.dataset.sure;
    button.textContent = "Cancel all";
    attempt(KPWorker.cancelAll);
    return;
  }
  button.dataset.sure = "1";
  button.textContent = "Really cancel all?";
  setTimeout(() => {
    delete button.dataset.sure;
    button.textContent = "Cancel all";
  }, 3000);
}

function queueRow(item) {
  return el("article", { className: "job", dataset: { id: item.id } },
    el("div", { className: "job-head" },
      image(item.thumb || item.poster),
      el("div", { className: "row-main" },
        el("div", { className: "job-title", title: item.label }, item.label),
        el("div", { className: "job-status muted small-text" })
      ),
      el("div", { className: "job-actions" })
    ),
    el("div", { className: "bar" }, el("i")),
    el("div", { className: "job-note" })
  );
}

function updateQueueRow(row, item) {
  row.querySelector(".job-status").textContent = describe(item);
  row.querySelector(".bar").hidden = !["downloading", "finishing", "needs_link"].includes(item.status);
  row.querySelector(".bar i").style.width = `${item.percent * 100}%`;
  const note = [item.status === "failed" ? item.error : "", ...item.notes].filter(Boolean).join(" ");
  row.querySelector(".job-note").textContent = note;
  row.querySelector(".job-note").hidden = !note;
  if (row.dataset.status === item.status) return;
  row.dataset.status = item.status;
  const actions = [];
  if (item.status === "completed") {
    actions.push(iconButton("play", "Play", () => attempt(() => KPWorker.open(item.output, "play"))));
    actions.push(iconButton("folder", "Show in folder", () => attempt(() => KPWorker.open(item.output, "reveal"))));
  }
  if (item.status === "failed" || item.status === "canceled") {
    actions.push(
      iconButton("retry", "Try again", async () => {
        if (await attempt(() => KPWorker.retry(item.id))) chrome.runtime.sendMessage({ type: "watch" });
      })
    );
  }
  if (KPWorker.isPending(item)) actions.push(iconButton("close", "Cancel", () => attempt(() => KPWorker.cancel(item.id))));
  else actions.push(iconButton("close", "Remove from the list", () => attempt(() => KPWorker.remove(item.id))));
  row.querySelector(".job-actions").replaceChildren(...actions);
}

// ---------------------------------------------------------------- downloaded tab

function renderLibrary() {
  const signature = state.library.map((file) => file.path + file.size).join("\n") + Boolean(state.worker);
  if (state.librarySignature === signature && pane.querySelector(".library")) return;
  state.librarySignature = signature;
  if (!state.library.length) {
    pane.replaceChildren(empty("No videos yet", state.worker ? "Finished downloads show up here." : "Start the worker to see your files."));
    return;
  }
  const total = state.library.reduce((sum, file) => sum + file.size, 0);
  pane.replaceChildren(
    el("div", { className: "section-head" },
      el("h2", {}, `${plural(state.library.length, "video")} · ${KP.formatBytes(total)}`),
      el("button", { className: "link", type: "button", onclick: () => attempt(() => KPWorker.open(state.worker.downloads_dir, "reveal")) }, "Open folder")
    ),
    el("div", { className: "list library" },
      state.library.map((file) =>
        el("div", { className: "row" },
          el("div", { className: "row-main" },
            el("div", { className: "row-title", title: file.name }, file.name),
            el("div", { className: "muted small-text" }, KP.formatBytes(file.size))
          ),
          iconButton("play", `Play ${file.name}`, () => attempt(() => KPWorker.open(file.path, "play"))),
          iconButton("folder", `Show ${file.name} in folder`, () => attempt(() => KPWorker.open(file.path, "reveal")))
        )
      )
    ),
    el("p", { className: "muted small-text" }, `${KP.formatBytes(state.worker.free_bytes)} free on this disk`)
  );
}

// ---------------------------------------------------------------- start

for (const tab of document.querySelectorAll(".tab")) {
  tab.addEventListener("click", () => {
    state.tab = tab.dataset.tab;
    showError(null);
    render();
  });
}
$("settingsButton").addEventListener("click", () => chrome.runtime.openOptionsPage());
$("copyCommand").addEventListener("click", async () => {
  await navigator.clipboard.writeText(state.startCommand);
  $("copyCommand").textContent = "Copied";
  setTimeout(() => ($("copyCommand").textContent = "Copy"), 1500);
});

async function start() {
  state.settings = await KPWorker.settings();
  const { startCommand } = await chrome.storage.local.get({ startCommand: KPWorker.DEFAULT_START_COMMAND });
  state.startCommand = startCommand;
  render();
  await Promise.all([loadPage(), keepConnected()]);
  // Away from an item page the queue is what you came for.
  if (state.pageState === "none" && state.items.length) state.tab = "queue";
  render();
  loadProbe();
}

start().catch(showError);
