// Adds download buttons to the site's own pages and answers the popup.
(function () {
  const ICONS = {
    idle: '<path d="M12 4v11m0 0-4.5-4.5M12 15l4.5-4.5M5 19.5h14"/>',
    completed: '<path d="m5 12.5 4.5 4.5L19 7.5"/>',
    failed: '<path d="M12 6v7m0 4.2v.1"/>',
  };
  const buttons = new Map(); // element -> { mediaId } or {}
  let page = null;
  let media = {};
  let timer = null;

  const send = (message) => chrome.runtime.sendMessage(message);
  const alive = () => Boolean(chrome.runtime?.id); // false once the extension was reloaded
  const icon = (name) => `<svg viewBox="0 0 24 24" aria-hidden="true">${ICONS[name]}</svg>`;

  function readPage() {
    if (!KP.isItemPage(location.href)) return null;
    const source = [...document.scripts].find((script) => script.textContent.includes("PLAYER_PLAYLIST"));
    return source ? KP.parsePage(source.textContent, location.href) : null;
  }

  // Feedback --------------------------------------------------------------

  function toast(text, isError = false) {
    document.querySelector(".kpd-toast")?.remove();
    const node = document.createElement("div");
    node.className = `kpd-toast${isError ? " kpd-toast--error" : ""}`;
    node.setAttribute("role", "status");
    node.textContent = text;
    document.body.append(node);
    setTimeout(() => node.remove(), isError ? 7000 : 4000);
  }

  function paint(button, { mediaId }) {
    const entry = media[mediaId];
    const status = entry?.status;
    const busy = ["queued", "downloading", "finishing", "needs_link"].includes(status);
    button.dataset.state = busy ? "busy" : status === "completed" || status === "failed" ? status : "idle";
    button.style.setProperty("--kpd-progress", `${Math.round((entry?.percent || 0) * 100)}%`);
    const text = busy
      ? status === "downloading" ? `${Math.round(entry.percent * 100)}%` : "…"
      : null;
    const face = text ? `<b>${text}</b>` : icon(ICONS[button.dataset.state] ? button.dataset.state : "idle");
    if (button.kpdFace !== face) {
      button.kpdFace = face;
      button.querySelector(".kpd-face").innerHTML = face;
    }
    button.title = {
      busy: "In the download queue",
      completed: "Downloaded",
      failed: "Download failed. Click to try again",
      idle: button.dataset.title,
    }[button.dataset.state];
  }

  async function enqueue(source, episodes, button) {
    button.disabled = true;
    try {
      const result = await send({ type: "enqueue", page: source, episodes });
      if (result.error) {
        toast(result.offline ? "The download worker is not running. Open start.command first." : result.error, true);
        return;
      }
      const { added, skipped } = result;
      if (added.length) {
        const extra = skipped.length ? `, ${skipped.length} skipped` : "";
        toast(added.length === 1 ? `Download queued${extra}` : `${added.length} episodes queued${extra}`);
      } else {
        toast(skipped.length === 1 ? `Skipped: ${skipped[0].reason}` : "Nothing new to download");
      }
      await refresh();
    } catch (error) {
      toast(alive() ? error.message : "The extension was updated. Reload this page.", true);
    } finally {
      button.disabled = false;
    }
  }

  // Buttons ---------------------------------------------------------------

  function makeButton(className, title, label, onClick, target = {}) {
    const button = document.createElement("button");
    button.type = "button";
    button.className = `kpd-button ${className}`;
    button.dataset.title = title;
    button.setAttribute("aria-label", title);
    button.innerHTML = '<span class="kpd-face"></span>';
    if (label) button.append(Object.assign(document.createElement("span"), { textContent: label }));
    button.addEventListener("click", (event) => {
      event.preventDefault();
      event.stopPropagation();
      onClick(button);
    });
    buttons.set(button, target);
    paint(button, target);
    return button;
  }

  function addItemButtons() {
    if (!page) return;
    const controls = document.querySelector(".kp-page-head .kp-controls");
    if (controls && !controls.querySelector(".kpd-button")) {
      const episode = page.episodes.find((entry) => entry.mediaId === page.currentMediaId);
      const title = page.isSeries ? "Download this episode" : "Download this film";
      controls.append(
        makeButton("kpd-button--head", title, "Download", (button) => enqueue(page, [episode], button), {
          mediaId: episode.mediaId,
        })
      );
    }

    const seasons = document.querySelector(".kp-seasons");
    if (seasons && page.isSeries && !seasons.querySelector(".kpd-button")) {
      const missing = () => page.episodes.filter((entry) => media[entry.mediaId]?.status !== "completed");
      const button = makeButton(
        "kpd-button--season",
        `Download all ${page.episodes.length} episodes of this season`,
        "Download season",
        (self) => (missing().length ? enqueue(page, missing(), self) : toast("This season is already downloaded"))
      );
      seasons.insertBefore(button, seasons.querySelector("[data-kp-season-watched]"));
    }

    for (const episode of page.episodes) {
      const card = document.querySelector(`#media-${episode.mediaId} .kp-episode-thumb`);
      if (!card || card.querySelector(".kpd-button")) continue;
      card.append(
        makeButton("kpd-button--corner", "Download this episode", "", (self) => enqueue(page, [episode], self), {
          mediaId: episode.mediaId,
        })
      );
    }
  }

  function addPosterButtons() {
    for (const poster of document.querySelectorAll("a.kp-poster[href*='/item/view/']")) {
      const image = poster.querySelector(".kp-poster-img");
      if (!image || image.querySelector(".kpd-button")) continue;
      image.append(
        makeButton("kpd-button--corner kpd-button--poster", "Download", "", async (button) => {
          button.disabled = true;
          try {
            const item = await KP.loadItem(poster.href);
            if (item.isSeries) {
              toast("This is a series. Opening it so you can pick episodes.");
              location.href = poster.href;
              return;
            }
            buttons.set(button, { mediaId: item.episodes[0].mediaId });
            await enqueue(item, item.episodes, button);
          } catch (error) {
            toast(error.message, true);
          } finally {
            button.disabled = false;
          }
        })
      );
    }
  }

  // Live state ------------------------------------------------------------

  async function refresh() {
    clearTimeout(timer);
    if (!alive()) return;
    let active = false;
    if (!document.hidden) {
      const status = await send({ type: "status" }).catch(() => null);
      media = status?.media || {};
      active = Boolean(status?.active);
      for (const [button, target] of buttons) {
        if (button.isConnected) paint(button, target);
        else buttons.delete(button);
      }
    }
    clearTimeout(timer);
    timer = setTimeout(refresh, active ? 1500 : 15000);
  }

  chrome.runtime.onMessage.addListener((message, _sender, reply) => {
    if (message?.type === "page") reply(readPage());
    else if (message?.type === "refresh" && buttons.size) refresh();
  });

  async function start() {
    page = readPage();
    const { pageButtons } = await send({ type: "settings" });
    if (!pageButtons) return;
    const addButtons = () => {
      addItemButtons();
      addPosterButtons();
    };
    addButtons();
    // Lists on the site grow while you scroll.
    let scheduled = false;
    new MutationObserver(() => {
      if (scheduled) return;
      scheduled = true;
      setTimeout(() => {
        scheduled = false;
        if (alive()) addButtons();
      }, 300);
    }).observe(document.querySelector("#content") || document.body, { childList: true, subtree: true });
    document.addEventListener("visibilitychange", () => {
      if (!document.hidden) refresh();
    });
    await refresh();
  }

  start().catch((error) => console.warn("Kinopub Downloader:", error));
})();
