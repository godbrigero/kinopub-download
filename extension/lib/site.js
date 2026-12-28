// Everything that knows how the site is built. Shared by the page script, the
// service worker and the popup, so it stays a classic script on `globalThis.KP`.
(function () {
  const SITE_PATTERN = /^https:\/\/(?:[^/]+\.)?zerkalo\.xyz\//i;
  const ITEM_PATTERN = /^https:\/\/(?:[^/]+\.)?zerkalo\.xyz\/item\/(?:view|play)\/(\d+)/i;
  const LANGUAGE_NAMES = new Intl.DisplayNames(["en"], { type: "language", fallback: "none" });
  // The site uses ISO 639-2/B codes, browsers only know the /T ones.
  const LANGUAGE_ALIASES = {
    alb: "sq", arm: "hy", baq: "eu", bur: "my", chi: "zh", cze: "cs", dut: "nl", fre: "fr", geo: "ka", ger: "de",
    gre: "el", ice: "is", mac: "mk", may: "ms", per: "fa", rum: "ro", slo: "sk", wel: "cy",
  };

  const isSite = (url) => SITE_PATTERN.test(url || "");
  const isItemPage = (url) => ITEM_PATTERN.test(url || "");

  /** Reads `window.NAME = <json>` out of page source without running it. */
  function readAssignment(source, name) {
    const match = new RegExp(`window\\.${name}\\s*=\\s*`).exec(source);
    if (!match) return undefined;
    const start = match.index + match[0].length;
    let depth = 0;
    let quoted = false;
    for (let index = start; index < source.length; index += 1) {
      const char = source[index];
      if (quoted) {
        if (char === "\\") index += 1;
        else if (char === '"') quoted = false;
        continue;
      }
      if (char === '"') quoted = true;
      else if (char === "[" || char === "{") depth += 1;
      else if (char === "]" || char === "}") depth -= 1;
      if (depth === 0 && (char === ";" || char === "\n" || char === "<")) {
        try {
          return JSON.parse(source.slice(start, index));
        } catch {
          return undefined;
        }
      }
    }
    return undefined;
  }

  function splitTitle(value) {
    const [title, ...rest] = String(value || "").split(" / ").map((part) => part.trim()).filter(Boolean);
    return { title: title || "Untitled", originalTitle: rest.join(" / ") || null };
  }

  function readEpisode(entry, origin) {
    return {
      mediaId: Number(entry.media_id),
      itemId: Number(entry.id),
      season: Number(entry.season) || 0,
      episode: Number(entry.episode) || 0,
      title: String(entry.episode_title || "").trim() || null,
      duration: Number(entry.duration) || 0,
      thumb: entry.thumb || null,
      watched: Number(entry.completed) === 1,
      manifest: entry.manifest ? new URL(entry.manifest, origin).href : null,
    };
  }

  const usable = (episode) => episode.mediaId > 0 && Boolean(episode.manifest);

  /** Turns the source of an item page into plain data, or null if it has no video. */
  function parsePage(source, url) {
    const playlist = readAssignment(source, "PLAYER_PLAYLIST");
    if (!Array.isArray(playlist) || !playlist.length) return null;
    const origin = new URL(url).origin;
    const first = playlist[0];
    const episodes = playlist.map((entry) => readEpisode(entry, origin)).filter(usable);
    if (!episodes.length) return null;
    const seasons = (readAssignment(source, "PLAYER_SEASONS") || []).map((entry) => ({
      season: Number(entry.season) || 0,
      count: Number(entry.count) || 0,
    }));
    const place = /\/s(\d+)e(\d+)/i.exec(new URL(url).pathname);
    const current =
      (place && episodes.find((entry) => entry.season === Number(place[1]) && entry.episode === Number(place[2]))) ||
      episodes[0];
    return {
      origin,
      itemId: Number(readAssignment(source, "PLAYER_ITEM_ID")) || episodes[0].itemId,
      ...splitTitle(first.title),
      year: first.year || first.yeaer || null, // "yeaer" is the site's own spelling
      poster: first.poster || null,
      isSeries: episodes.length > 1 || seasons.length > 1 || seasons.some((entry) => entry.season > 0),
      seasons,
      season: episodes[0].season,
      currentMediaId: current.mediaId,
      episodes,
    };
  }

  async function request(url) {
    const response = await fetch(url, { credentials: "include" });
    if (!response.ok) throw new Error(`The site answered ${response.status}.`);
    return response;
  }

  async function loadItem(url) {
    const response = await request(url);
    const page = parsePage(await response.text(), response.url || url);
    if (!page) throw new Error("No video found. Are you signed in to the site?");
    return page;
  }

  async function loadSeason(origin, itemId, season) {
    const response = await request(`${origin}/item/playlist?id=${itemId}&season=${season}`);
    const payload = await response.json().catch(() => null);
    if (!payload?.success || !Array.isArray(payload.episodes)) {
      throw new Error(payload?.error || "The season could not be loaded. Are you signed in to the site?");
    }
    return payload.episodes.map((entry) => readEpisode(entry, origin)).filter(usable);
  }

  /** The shape the worker expects for one download. */
  function toRequest(page, episode, choice = {}) {
    return {
      page: `${page.origin}/item/view/${page.itemId}/s${episode.season}e${episode.episode}`,
      item_id: page.itemId,
      media_id: episode.mediaId,
      manifest_url: episode.manifest,
      kind: page.isSeries ? "episode" : "movie",
      title: page.title,
      original_title: page.originalTitle,
      year: page.year,
      season: episode.season,
      episode: episode.episode,
      episode_title: episode.title,
      duration: episode.duration,
      poster: page.poster,
      thumb: episode.thumb,
      quality: choice.quality ?? null,
      audio: choice.audio || [],
      subtitles: choice.subtitles || [],
    };
  }

  const isOriginal = (label) => /оригинал|original/i.test(label);
  const audioStyle = (label) => label.split(/[.(]/)[0].trim().toLowerCase();
  const audioStudio = (label) => /\.([^(]+)/.exec(label)?.[1].trim().toLowerCase();

  /** Preselects tracks the way the worker does: exact, then same studio, then same kind, then the original. */
  function matchAudio(tracks, wanted) {
    const labels = [];
    for (const label of wanted) {
      const language = /\(([A-Za-z]{3})\)/.exec(label)?.[1].toLowerCase();
      const sameLanguage = tracks.filter((track) => track.language === language);
      const studio = audioStudio(label);
      const match =
        tracks.find((track) => track.label === label) ||
        (studio && sameLanguage.find((track) => audioStudio(track.label) === studio)) ||
        sameLanguage.find((track) => audioStyle(track.label) === audioStyle(label));
      if (match && !labels.includes(match.label)) labels.push(match.label);
    }
    if (labels.length || !tracks.length) return labels;
    const fallback =
      tracks.find((track) => isOriginal(track.label)) || tracks.find((track) => track.default) || tracks[0];
    return [fallback.label];
  }

  function languageName(code) {
    try {
      return LANGUAGE_NAMES.of(LANGUAGE_ALIASES[code] || code) || code.toUpperCase();
    } catch {
      return String(code || "?").toUpperCase();
    }
  }

  function formatBytes(bytes) {
    if (!(bytes > 0)) return "0 MB";
    if (bytes >= 1e9) return `${(bytes / 1e9).toFixed(1)} GB`;
    return `${Math.max(1, Math.round(bytes / 1e6))} MB`;
  }

  function formatDuration(seconds) {
    const minutes = Math.round((seconds || 0) / 60);
    if (minutes < 1) return seconds > 0 ? "<1 min" : "";
    if (minutes < 60) return `${minutes} min`;
    return `${Math.floor(minutes / 60)} h${minutes % 60 ? ` ${minutes % 60} min` : ""}`;
  }

  globalThis.KP = {
    isSite, isItemPage, readAssignment, parsePage, loadItem, loadSeason, toRequest, matchAudio, languageName,
    formatBytes, formatDuration,
  };
})();
