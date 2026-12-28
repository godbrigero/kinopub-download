// Runs in the background: queues downloads from the site's own pages, keeps the
// toolbar badge current, renews expired links and says when things are done.
importScripts("lib/site.js", "lib/worker.js");

const TICK = "tick";
const LINK_RETRY_MS = 60_000;

let socket = null;
let connecting = false;
let snapshot = null;
let known = null; // item id -> status, survives service worker restarts in session storage
const linkAttempts = new Map();

// ---------------------------------------------------------------- live connection

async function watch() {
  if (socket || connecting) return;
  connecting = true;
  try {
    const opened = await KPWorker.connect(
      (next) => handleSnapshot(next).catch(console.error),
      () => {
        if (socket !== opened) return;
        socket = null;
        // Closed while work was going on: the alarm reconnects once the worker is back.
        if (snapshot?.items.some(KPWorker.isPending)) showBadge("off", "#8089a0", "The download worker stopped");
        snapshot = null;
      }
    );
    socket = opened;
    await chrome.alarms.create(TICK, { periodInMinutes: 1 });
  } finally {
    connecting = false;
  }
}

function rest() {
  const closing = socket;
  socket = null;
  snapshot = null;
  closing?.close();
  chrome.alarms.clear(TICK);
}

chrome.alarms.onAlarm.addListener((alarm) => {
  if (alarm.name === TICK) watch();
});
chrome.runtime.onStartup.addListener(watch);
chrome.runtime.onInstalled.addListener(watch);

// ---------------------------------------------------------------- reacting to changes

async function handleSnapshot(next) {
  snapshot = next;
  if (!known) {
    known = new Map(Object.entries((await chrome.storage.session.get({ known: {} })).known));
  }
  const pending = next.items.filter(KPWorker.isPending);
  updateBadge(next.items, pending);

  const changes = next.items.filter((item) => known.get(item.id) !== item.status);
  if (changes.length || known.size !== next.items.length) {
    const wasPending = new Map(known);
    known = new Map(next.items.map((item) => [item.id, item.status]));
    await chrome.storage.session.set({ known: Object.fromEntries(known) });
    const fresh = (status) =>
      changes.filter((item) => item.status === status && wasPending.has(item.id));
    await announce(fresh("completed"), fresh("failed"), pending.length);
  }

  for (const item of pending) {
    if (item.status === "needs_link") renewLink(item).catch(console.error);
  }
  if (!pending.length && socket) rest();
}

function showBadge(text, color, title) {
  chrome.action.setBadgeText({ text });
  chrome.action.setBadgeBackgroundColor({ color });
  chrome.action.setTitle({ title: title || "Kinopub Downloader" });
}

function updateBadge(items, pending) {
  if (pending.length) {
    const active = pending.filter((item) => item.status === "downloading");
    const percent = active.length ? active.reduce((sum, item) => sum + item.percent, 0) / active.length : 0;
    const title = `${pending.length} left` + (active.length ? ` · ${Math.round(percent * 100)}%` : "");
    showBadge(String(pending.length), "#23a86e", title);
  } else if (items.some((item) => item.status === "failed")) {
    showBadge("!", "#ef5b5b", "A download failed");
  } else {
    showBadge("", "#23a86e");
  }
}

async function notify(id, title, message) {
  if (!(await KPWorker.settings()).notifications) return;
  chrome.notifications.create(id, { type: "basic", iconUrl: "icons/128.png", title, message });
}

async function announce(completed, failed, left) {
  for (const item of failed) {
    await notify(`failed:${item.id}`, "Download failed", `${item.label}\n${item.error || ""}`);
  }
  // One message per batch, not one per episode.
  const { batch } = await chrome.storage.session.get({ batch: [] });
  const done = [...batch, ...completed.map((item) => ({ label: item.label, output: item.output }))];
  if (left || !done.length) {
    if (completed.length) await chrome.storage.session.set({ batch: done });
    return;
  }
  await chrome.storage.session.set({ batch: [], lastOutput: done.at(-1).output });
  if (done.length === 1) await notify("done", "Ready to watch", done[0].label);
  else await notify("done", `${done.length} downloads finished`, `Last one: ${done.at(-1).label}`);
}

chrome.notifications.onClicked.addListener(async (id) => {
  chrome.notifications.clear(id);
  if (id === "done") {
    const { lastOutput } = await chrome.storage.session.get("lastOutput");
    if (lastOutput) await KPWorker.open(lastOutput, "reveal").catch(console.error);
  }
});

// ---------------------------------------------------------------- expired links

async function findManifest(item) {
  if (!KP.isSite(item.page)) throw new Error("Unknown site.");
  if (item.kind === "episode") {
    const episodes = await KP.loadSeason(new URL(item.page).origin, item.item_id, item.season);
    return episodes.find((entry) => entry.mediaId === item.media_id)?.manifest;
  }
  return (await KP.loadItem(item.page)).episodes.find((entry) => entry.mediaId === item.media_id)?.manifest;
}

async function renewLink(item) {
  if (Date.now() - (linkAttempts.get(item.id) || 0) < LINK_RETRY_MS) return;
  linkAttempts.set(item.id, Date.now());
  try {
    const manifest = await findManifest(item);
    if (!manifest) throw new Error("The site no longer offers this video.");
    await KPWorker.refreshLink(item.id, manifest);
  } catch (error) {
    console.warn("Could not renew a link:", error);
    await notify("signin", "Sign in to continue downloading", "Open the site and sign in. Downloads resume by themselves.");
  }
}

// ---------------------------------------------------------------- messages from pages

/** What the site's pages need to paint their buttons: media id -> state. */
function pageStatus(source) {
  const media = {};
  for (const file of source.library) {
    if (file.media_id) media[file.media_id] = { status: "completed", percent: 1 };
  }
  for (const item of source.items) {
    if (item.status !== "completed") media[item.media_id] = { status: item.status, percent: item.percent };
  }
  return { online: true, active: source.items.some(KPWorker.isPending), media };
}

/** Open site tabs check rarely while idle, so tell them when work starts. */
async function nudgeTabs() {
  const tabs = await chrome.tabs.query({ url: "https://*.zerkalo.xyz/*" });
  await Promise.allSettled(tabs.map((tab) => chrome.tabs.sendMessage(tab.id, { type: "refresh" })));
}

const handlers = {
  async status() {
    try {
      return pageStatus(snapshot || (await KPWorker.queue()));
    } catch {
      return { online: false, active: false, media: {} };
    }
  },
  async enqueue({ page, episodes }) {
    const { quality, audio, subtitles } = await KPWorker.settings();
    const choice = { quality, audio, subtitles };
    const result = await KPWorker.add(episodes.map((episode) => KP.toRequest(page, episode, choice)));
    await watch();
    return result;
  },
  async watch() {
    await watch();
    await nudgeTabs();
    return {};
  },
  async settings() {
    return KPWorker.settings();
  },
};

chrome.runtime.onMessage.addListener((message, _sender, reply) => {
  const handler = handlers[message?.type];
  if (!handler) return false;
  handler(message).then(reply, (error) =>
    reply({ error: error.message, offline: error instanceof KPWorker.WorkerOffline })
  );
  return true;
});
