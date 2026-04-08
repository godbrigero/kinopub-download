(function () {
  if (window.__kpDownloaderContentScriptLoaded) {
    return;
  }
  window.__kpDownloaderContentScriptLoaded = true;

  const AUDIO_FALLBACK_PATTERN = /aac|ac3|eng|rus|ukr|spa|fre|heb|оригинал|author|автор/i;
  const MANIFEST_PATTERN = /\.((m3u8)|(mpd))($|[?#])/i;
  const SUBTITLE_PATTERN = /\/subtitles?\//i;
  const TRAILER_PATTERN = /\/trailers?\//i;
  const observedManifests = new Map();
  const {
    normalizePageUrl,
    normalizeMediaKey,
    buildCompletedIndexes,
    buildJobIndexes,
    buildEpisodeLookupKey,
    parseItemIdFromPageUrl,
  } = globalThis.KPDownloaderShared || {};
  const pageStatusState = {
    workerOnline: false,
    downloads: [],
    jobs: [],
    indexes: null,
    pollTimer: null,
    mutationObserver: null,
    mutationTimer: null,
    snapshotSignature: "",
    lastRenderedSignature: "",
    polling: false,
  };

  function manifestKind(url) {
    if (SUBTITLE_PATTERN.test(url)) return "subtitle";
    if (TRAILER_PATTERN.test(url)) return "trailer";
    return "video";
  }

  function shouldTrackManifest(url) {
    const value = String(url || "").trim();
    return Boolean(value) && MANIFEST_PATTERN.test(value) && manifestKind(value) === "video";
  }

  function rememberObservedManifest(url, headers = {}) {
    const value = String(url || "").trim();
    if (!shouldTrackManifest(value)) {
      return;
    }

    const existing = observedManifests.get(value) || { url: value, headers: {} };
    observedManifests.set(value, {
      url: value,
      headers: {
        ...(existing.headers || {}),
        ...(headers || {}),
      },
    });
  }

  function installPageObserver() {
    if (document.documentElement?.dataset.kpDownloaderObserverInstalled === "1") {
      return;
    }
    if (document.documentElement) {
      document.documentElement.dataset.kpDownloaderObserverInstalled = "1";
    }

    window.addEventListener("__kp_manifest_seen__", (event) => {
      const detail = event?.detail || {};
      rememberObservedManifest(detail.url, detail.headers || {});
    });

    const script = document.createElement("script");
    script.textContent = `
      (() => {
        if (window.__kpDownloaderPageObserverInstalled) return;
        window.__kpDownloaderPageObserverInstalled = true;

        const manifestPattern = /\\.((m3u8)|(mpd))($|[?#])/i;
        const subtitlePattern = /\\/subtitles?\\//i;
        const trailerPattern = /\\/trailers?\\//i;

        function shouldTrack(url) {
          const value = String(url || "").trim();
          if (!value || !manifestPattern.test(value)) return false;
          if (subtitlePattern.test(value) || trailerPattern.test(value)) return false;
          return true;
        }

        function emit(url, headers) {
          if (!shouldTrack(url)) return;
          window.dispatchEvent(
            new CustomEvent("__kp_manifest_seen__", {
              detail: {
                url: String(url),
                headers: headers && typeof headers === "object" ? headers : {},
              },
            })
          );
        }

        function normalizeHeaders(input) {
          const result = {};
          if (!input) return result;

          if (input instanceof Headers) {
            for (const [key, value] of input.entries()) {
              result[String(key).toLowerCase()] = String(value);
            }
            return result;
          }

          if (Array.isArray(input)) {
            for (const entry of input) {
              if (!Array.isArray(entry) || entry.length < 2) continue;
              result[String(entry[0]).toLowerCase()] = String(entry[1]);
            }
            return result;
          }

          for (const [key, value] of Object.entries(input)) {
            result[String(key).toLowerCase()] = String(value);
          }
          return result;
        }

        const originalFetch = window.fetch;
        if (typeof originalFetch === "function") {
          window.fetch = function (input, init) {
            const request = input instanceof Request ? input : null;
            const url = request ? request.url : input;
            const headers = normalizeHeaders(init?.headers || request?.headers || null);
            emit(url, headers);
            return originalFetch.apply(this, arguments);
          };
        }

        const open = XMLHttpRequest.prototype.open;
        const setRequestHeader = XMLHttpRequest.prototype.setRequestHeader;
        const send = XMLHttpRequest.prototype.send;

        XMLHttpRequest.prototype.open = function (method, url) {
          this.__kpManifestUrl = url;
          this.__kpManifestHeaders = {};
          return open.apply(this, arguments);
        };

        XMLHttpRequest.prototype.setRequestHeader = function (key, value) {
          if (!this.__kpManifestHeaders) {
            this.__kpManifestHeaders = {};
          }
          this.__kpManifestHeaders[String(key).toLowerCase()] = String(value);
          return setRequestHeader.apply(this, arguments);
        };

        XMLHttpRequest.prototype.send = function () {
          emit(this.__kpManifestUrl, this.__kpManifestHeaders || {});
          return send.apply(this, arguments);
        };

        function emitPerformanceEntries(entries) {
          for (const entry of entries || []) {
            emit(entry?.name || "", {});
          }
        }

        try {
          emitPerformanceEntries(performance.getEntriesByType("resource"));
        } catch (error) {}

        if (typeof PerformanceObserver === "function") {
          try {
            const observer = new PerformanceObserver((list) => {
              emitPerformanceEntries(list.getEntries());
            });
            observer.observe({ type: "resource", buffered: true });
          } catch (error) {}
        }
      })();
    `;

    (document.documentElement || document.head || document.body).appendChild(script);
    script.remove();
  }

  function mediaElementSource() {
    const media = document.querySelector("video, audio");
    const value = media?.currentSrc || media?.src || "";
    return shouldTrackManifest(value) ? value : null;
  }

  function performanceManifestCandidates() {
    const candidates = [];
    try {
      for (const entry of performance.getEntriesByType("resource")) {
        const name = String(entry?.name || "");
        if (shouldTrackManifest(name) && !candidates.includes(name)) {
          candidates.push(name);
        }
      }
    } catch (error) {}
    return candidates;
  }

  function knownManifestCandidates() {
    const combined = [
      ...observedManifests.keys(),
      ...performanceManifestCandidates(),
    ];
    const mediaSource = mediaElementSource();
    if (mediaSource) {
      combined.push(mediaSource);
    }
    return combined.filter((url, index) => shouldTrackManifest(url) && combined.indexOf(url) === index);
  }

  function candidateScore(url, preferred) {
    const lowered = String(url || "").toLowerCase();
    let score = 0;
    if (preferred && url === preferred) score += 600;
    if (!lowered.includes("/index-")) score += 120;
    if (!lowered.includes("/seg-")) score += 120;
    if (!lowered.includes("iframes")) score += 60;
    if (/\/hls\d*\//.test(lowered)) score += 80;
    return score;
  }

  function pickManifestUrl(preferred) {
    const candidates = knownManifestCandidates();
    if (preferred && shouldTrackManifest(preferred) && !candidates.includes(preferred)) {
      candidates.unshift(preferred);
    }
    if (!candidates.length) {
      return preferred && shouldTrackManifest(preferred) ? preferred : null;
    }
    candidates.sort((left, right) => candidateScore(right, preferred) - candidateScore(left, preferred));
    return candidates[0];
  }

  function manifestHeadersFor(url) {
    return { ...(observedManifests.get(url)?.headers || {}) };
  }

  installPageObserver();

  function sleep(ms) {
    return new Promise((resolve) => setTimeout(resolve, ms));
  }

  function formatDuration(totalSeconds) {
    if (!Number.isFinite(totalSeconds) || totalSeconds <= 0) return null;
    const seconds = Math.floor(totalSeconds);
    const hours = Math.floor(seconds / 3600);
    const minutes = Math.floor((seconds % 3600) / 60);
    const remainder = seconds % 60;
    return hours > 0
      ? `${hours}:${String(minutes).padStart(2, "0")}:${String(remainder).padStart(2, "0")}`
      : `${minutes}:${String(remainder).padStart(2, "0")}`;
  }

  function playlistItems() {
    return Array.isArray(window.PLAYER_PLAYLIST) ? window.PLAYER_PLAYLIST : [];
  }

  function playlistEntry() {
    return playlistItems()[0] || {};
  }

  function playlistSeasons() {
    return Array.isArray(window.PLAYER_SEASONS) ? window.PLAYER_SEASONS : [];
  }

  function parseItemId() {
    if (typeof window.PLAYER_ITEM_ID === "number") {
      return window.PLAYER_ITEM_ID;
    }
    const first = playlistEntry();
    if (Number.isFinite(Number(first.id))) {
      return Number(first.id);
    }
    const match = window.location.pathname.match(/\/item\/(?:view|play)\/(\d+)/i);
    return match ? Number(match[1]) : null;
  }

  function splitTitle(rawTitle) {
    const cleaned = String(rawTitle || "").trim();
    if (!cleaned) {
      return { title: window.location.href, subtitle: null, fullTitle: window.location.href };
    }
    const parts = cleaned
      .split("/")
      .map((part) => part.trim())
      .filter(Boolean);
    if (parts.length >= 2) {
      return {
        title: parts[0],
        subtitle: parts.slice(1).join(" / "),
        fullTitle: cleaned,
      };
    }
    return { title: cleaned, subtitle: null, fullTitle: cleaned };
  }

  function resolveAbsoluteUrl(value) {
    const text = String(value || "").trim();
    if (!text) {
      return null;
    }
    try {
      return new URL(text, window.location.href).href;
    } catch (error) {
      return null;
    }
  }

  function extractJsonLdImage() {
    const nodes = document.querySelectorAll("script[type='application/ld+json']");
    for (const node of nodes) {
      try {
        const payload = JSON.parse(node.textContent || "null");
        const entries = Array.isArray(payload) ? payload : [payload];
        for (const entry of entries) {
          const image = entry?.image;
          if (typeof image === "string") {
            return resolveAbsoluteUrl(image);
          }
          if (Array.isArray(image) && image.length) {
            const firstImage = image.find((value) => typeof value === "string");
            if (firstImage) {
              return resolveAbsoluteUrl(firstImage);
            }
          }
          if (image && typeof image === "object" && typeof image.url === "string") {
            return resolveAbsoluteUrl(image.url);
          }
        }
      } catch (error) {}
    }
    return null;
  }

  function extractPosterUrl() {
    const first = playlistEntry();
    if (first.poster) {
      return resolveAbsoluteUrl(first.poster);
    }

    const metaPoster = document.querySelector(
      "meta[property='og:image'], meta[name='twitter:image'], meta[itemprop='image'], link[rel='image_src']"
    );
    const metaValue =
      metaPoster?.getAttribute("content") ||
      metaPoster?.getAttribute("href") ||
      null;
    if (metaValue) {
      return resolveAbsoluteUrl(metaValue);
    }

    const jsonLdPoster = extractJsonLdImage();
    if (jsonLdPoster) {
      return jsonLdPoster;
    }

    const imageNode = document.querySelector(
      ".player-poster img, .player-cover img, img.poster, .page-item img, .view-item img, .film-poster img, .entity-poster img"
    );
    if (imageNode && imageNode.src) {
      return resolveAbsoluteUrl(imageNode.src);
    }

    const backgroundNode = document.querySelector(
      ".player-poster, .player-cover, .video-cover, .page-item__poster, .view-item__poster, .film-poster, .entity-poster"
    );
    const style = backgroundNode ? window.getComputedStyle(backgroundNode).backgroundImage : "";
    const match = style && style.match(/url\(["']?(.*?)["']?\)/i);
    return match ? resolveAbsoluteUrl(match[1]) : null;
  }

  function readPlayer() {
    return document.querySelector("media-player#player, media-player");
  }

  function readAudioTracks() {
    const player = readPlayer();
    const tracks = Array.from(player?.audioTracks || player?.audioTracksList || []);
    return tracks.map((track, index) => ({
      index,
      id: track?.id ?? null,
      label: String(track?.label || "").trim(),
      language: String(track?.language || "").trim(),
      selected: Boolean(track?.selected || track?.enabled),
    }));
  }

  function audioLabelsFromTracks() {
    const labels = [];
    for (const track of readAudioTracks()) {
      const parts = [track.label, track.language ? `[${track.language}]` : ""].filter(Boolean);
      const label = parts.join(" ").trim();
      if (label && !labels.includes(label)) {
        labels.push(label);
      }
    }
    return labels;
  }

  function audioLabelsFromDom() {
    const labels = [];
    const nodes = document.querySelectorAll(".settings-option, #settingsBody li, #settingsBody .settings-option");
    for (const node of nodes) {
      const text = String(node.textContent || "").replace(/\s+/g, " ").trim();
      if (!text || !AUDIO_FALLBACK_PATTERN.test(text) || labels.includes(text)) {
        continue;
      }
      labels.push(text);
    }
    return labels;
  }

  function collectAudioLabels() {
    const combined = [...audioLabelsFromTracks(), ...audioLabelsFromDom()];
    return combined.filter((label, index) => combined.indexOf(label) === index);
  }

  function parseSeasonEpisode() {
    const first = playlistEntry();
    const fromPlaylistSeason = Number.isFinite(Number(first.season)) ? Number(first.season) : null;
    const fromPlaylistEpisode = Number.isFinite(Number(first.episode)) ? Number(first.episode) : null;
    if (fromPlaylistSeason !== null || fromPlaylistEpisode !== null) {
      return {
        seasonNumber: fromPlaylistSeason,
        episodeNumber: fromPlaylistEpisode,
      };
    }

    const match = window.location.pathname.match(/\/s(\d+)e(\d+)/i);
    if (!match) {
      return { seasonNumber: null, episodeNumber: null };
    }

    return {
      seasonNumber: Number(match[1]),
      episodeNumber: Number(match[2]),
    };
  }

  function inferKind() {
    const first = playlistEntry();
    const seasons = playlistSeasons();
    const { seasonNumber, episodeNumber } = parseSeasonEpisode();
    const episodeTitle = String(first.episode_title || "").trim();
    const multiSeason = seasons.some((entry) => Number(entry?.season) > 0 || Number(entry?.count) > 1);
    const multiPlaylist = playlistItems().length > 1;
    const explicitEpisodePath =
      seasonNumber !== null &&
      episodeNumber !== null &&
      (seasonNumber > 0 || episodeNumber > 1);
    const clearlyEpisodic =
      explicitEpisodePath ||
      Boolean(episodeTitle) ||
      multiSeason ||
      multiPlaylist ||
      (seasonNumber !== null && seasonNumber > 0) ||
      (episodeNumber !== null && episodeNumber > 1);

    return clearlyEpisodic ? "episode" : "movie";
  }

  function buildQueueLabel(kind, titleBits, year, seasonNumber, episodeNumber, episodeTitle) {
    if (kind === "episode") {
      const parts = [titleBits.title];
      if (Number.isFinite(seasonNumber) && Number.isFinite(episodeNumber)) {
        parts.push(`S${String(seasonNumber).padStart(2, "0")}E${String(episodeNumber).padStart(2, "0")}`);
      }
      if (episodeTitle) {
        parts.push(episodeTitle);
      }
      return parts.filter(Boolean).join(" · ");
    }

    return [titleBits.title, titleBits.subtitle, year].filter(Boolean).join(" · ");
  }

  function buildPreview() {
    const first = playlistEntry();
    const titleBits = splitTitle(first.title || document.title);
    const yearNode = document.querySelector(".player-title-year");
    const episodeNode = document.querySelector(".player-title-sub");
    const durationNode = document.querySelector(".time-duration");
    const episodeTitle = String(first.episode_title || "").trim() || null;
    const kind = inferKind();
    const { seasonNumber, episodeNumber } = parseSeasonEpisode();
    const year = first.year || first.yeaer || yearNode?.textContent?.trim() || null;

    const manifestUrl = pickManifestUrl(first.manifest || null);
    return {
      page: window.location.href,
      item_id: parseItemId(),
      title: titleBits.title,
      subtitle: titleBits.subtitle,
      full_title: titleBits.fullTitle,
      queue_label: buildQueueLabel(
        kind,
        titleBits,
        year,
        seasonNumber,
        episodeNumber,
        episodeTitle
      ),
      year,
      duration:
        formatDuration(Number(first.duration)) || durationNode?.textContent?.trim() || null,
      poster: extractPosterUrl(),
      audio_tracks: collectAudioLabels(),
      manifest_url: manifestUrl,
      manifest_candidates: knownManifestCandidates(),
      kind,
      show_title: kind === "episode" ? titleBits.title : null,
      season_number: kind === "episode" ? seasonNumber : null,
      episode_number: kind === "episode" ? episodeNumber : null,
      episode_title: kind === "episode" ? episodeTitle : null,
      episode_code: episodeNode?.textContent?.trim() || null,
    };
  }

  async function nudgePlayback() {
    const player = readPlayer();
    if (player && typeof player.play === "function") {
      try {
        await player.play();
      } catch (error) {}
    }

    const video = document.querySelector("video");
    if (video) {
      video.muted = true;
      video.volume = 0;
      try {
        await video.play();
      } catch (error) {}
    }

    const playButton = document.querySelector(
      ".btn-play, .vds-play-button, [data-media-tooltip='play'], button[aria-label*='Play']"
    );
    if (playButton instanceof HTMLElement) {
      playButton.click();
    }
  }

  function pauseMedia() {
    const player = readPlayer();
    if (player && typeof player.pause === "function") {
      try {
        player.pause();
      } catch (error) {}
    }

    const video = document.querySelector("video");
    if (video) {
      video.muted = true;
      video.volume = 0;
      try {
        video.pause();
      } catch (error) {}
    }
  }

  async function collectAudioLabelsFromSettings() {
    const settingsButton = document.querySelector(".btn-settings");
    if (!(settingsButton instanceof HTMLElement)) {
      return [];
    }

    settingsButton.click();
    await sleep(250);

    const rootOptions = Array.from(document.querySelectorAll(".settings-root-option"));
    const audioRoot = rootOptions.find((node) => /аудио|audio/i.test(node.textContent || ""));
    if (!(audioRoot instanceof HTMLElement)) {
      return [];
    }

    audioRoot.click();
    await sleep(300);

    const labels = Array.from(document.querySelectorAll("#settingsBody .settings-option"))
      .map((node) => String(node.textContent || "").replace(/\s+/g, " ").trim())
      .filter(Boolean);

    try {
      settingsButton.click();
    } catch (error) {}

    return labels.filter((label, index) => labels.indexOf(label) === index);
  }

  async function waitForAudioTracks(timeoutMs) {
    const deadline = Date.now() + timeoutMs;
    let tracks = readAudioTracks();
    while (!tracks.length && Date.now() < deadline) {
      await sleep(250);
      tracks = readAudioTracks();
    }
    return tracks;
  }

  function audioTextMatches(text, audioPattern) {
    if (!audioPattern) return false;
    const regex = new RegExp(audioPattern, "i");
    if (regex.test(text)) {
      return true;
    }
    const lowered = text.toLowerCase();
    const hasOriginal = lowered.includes("оригинал") || lowered.includes("original");
    const hasEnglish =
      lowered.includes("eng") ||
      lowered.includes("english") ||
      lowered.includes("англ") ||
      lowered.includes("англий");
    return hasOriginal && hasEnglish;
  }

  function enableAudioTrack(audioPattern) {
    const itemId = parseItemId();
    const player = readPlayer();
    const tracks = Array.from(player?.audioTracks || player?.audioTracksList || []);
    if (!tracks.length) {
      return null;
    }

    let selectedIndex = tracks.findIndex((track) => {
      const combined = `${track?.label || ""} ${track?.language || ""}`.trim();
      return audioTextMatches(combined, audioPattern);
    });

    if (selectedIndex < 0) {
      selectedIndex = tracks.findIndex((track) => {
        const combined = `${track?.label || ""} ${track?.language || ""}`.toLowerCase();
        return combined.includes("eng") || combined.includes("english");
      });
    }

    if (selectedIndex < 0) {
      return null;
    }

    for (let index = 0; index < tracks.length; index += 1) {
      try {
        tracks[index].enabled = index === selectedIndex;
        tracks[index].selected = index === selectedIndex;
      } catch (error) {}
    }

    const selected = readAudioTracks()[selectedIndex] || readAudioTracks().find((track) => track.selected);
    if (selected && itemId != null) {
      const key = selected.id
        ? `id:${selected.id}`
        : selected.language
          ? `lang:${selected.language}`
          : `index:${selectedIndex}`;
      try {
        window.localStorage.setItem(`vp_audio_${itemId}`, key);
      } catch (error) {}
    }

    return selected || null;
  }

  async function selectAudioViaSettings(audioPattern) {
    const settingsButton = document.querySelector(".btn-settings");
    if (!(settingsButton instanceof HTMLElement)) {
      return null;
    }

    settingsButton.click();
    await sleep(250);

    const rootOptions = Array.from(document.querySelectorAll(".settings-root-option"));
    const audioRoot = rootOptions.find((node) => /аудио|audio/i.test(node.textContent || ""));
    if (!(audioRoot instanceof HTMLElement)) {
      return null;
    }

    audioRoot.click();
    await sleep(350);

    const options = Array.from(document.querySelectorAll("#settingsBody .settings-option"));
    const match = options.find((node) => audioTextMatches(String(node.textContent || ""), audioPattern));
    if (!(match instanceof HTMLElement)) {
      return null;
    }

    match.click();
    await sleep(500);
    const current = readAudioTracks().find((track) => track.selected) || null;
    if (current) {
      return current;
    }
    return {
      index: null,
      label: String(match.textContent || "").trim(),
      language: "",
      selected: true,
    };
  }

  async function ensurePreferredAudio(audioPattern) {
    await waitForAudioTracks(8000);

    const current = readAudioTracks().find((track) => track.selected) || null;
    if (current) {
      const summary = `${current.label || ""} ${current.language || ""}`.trim();
      if (!audioPattern || audioTextMatches(summary, audioPattern)) {
        return current;
      }
    }

    if (!audioPattern) {
      return current;
    }

    const selectedByTrack = enableAudioTrack(audioPattern);
    if (selectedByTrack) {
      await sleep(400);
      return readAudioTracks().find((track) => track.selected) || selectedByTrack;
    }

    const selectedByMenu = await selectAudioViaSettings(audioPattern);
    if (selectedByMenu) {
      await sleep(400);
      return readAudioTracks().find((track) => track.selected) || selectedByMenu;
    }

    return current;
  }

  function selectedAudioLabel(track) {
    if (!track) return null;
    const parts = [track.label || "", track.language ? `[${track.language}]` : ""].filter(Boolean);
    return parts.join(" ").trim() || null;
  }

  async function inspectPage() {
    const settingsLabels = await collectAudioLabelsFromSettings();
    const preview = buildPreview();
    if (settingsLabels.length) {
      preview.audio_tracks = settingsLabels;
    }
    pauseMedia();
    return { preview };
  }

  async function prepareDownload(audioPattern) {
    await nudgePlayback();
    const selectedTrack = await ensurePreferredAudio(audioPattern);
    await nudgePlayback();
    await sleep(1200);

    const preview = buildPreview();
    const manifestUrl = pickManifestUrl(preview.manifest_url);
    const settingsLabels = preview.audio_tracks.length ? [] : await collectAudioLabelsFromSettings();
    if (settingsLabels.length) {
      preview.audio_tracks = settingsLabels;
    }
    preview.audio_label = selectedAudioLabel(selectedTrack);
    preview.manifest_url = manifestUrl;
    preview.manifest_candidates = knownManifestCandidates();
    pauseMedia();
    return {
      preview,
      manifest_url: manifestUrl,
      manifest_candidates: preview.manifest_candidates,
      request_headers: manifestUrl ? manifestHeadersFor(manifestUrl) : {},
      page_url: window.location.href,
      user_agent: navigator.userAgent,
      selected_audio_index:
        selectedTrack && Number.isFinite(Number(selectedTrack.index)) ? Number(selectedTrack.index) : null,
      selected_audio_label: selectedAudioLabel(selectedTrack),
    };
  }

  function statusPriority(status) {
    if (status === "downloading") return 3;
    if (status === "failed") return 2;
    if (status === "queued") return 1;
    if (status === "completed") return 0;
    return -1;
  }

  function injectStatusStyles() {
    if (document.getElementById("kpdl-page-status-styles")) {
      return;
    }

    const style = document.createElement("style");
    style.id = "kpdl-page-status-styles";
    style.textContent = `
      [data-kpdl-host="1"] {
        isolation: isolate;
      }
      .kpdl-thumb-badge {
        position: absolute;
        bottom: 8px;
        right: 8px;
        z-index: 8;
        pointer-events: none;
      }
      .kpdl-summary-strip {
        display: inline-flex;
        align-items: center;
        gap: 10px;
        margin: 8px 0 12px;
        padding: 7px 12px;
        border-radius: 999px;
        border: 1px solid rgba(255, 255, 255, 0.08);
        background: rgba(12, 18, 28, 0.72);
        color: #dce7ef;
        font-size: 12px;
        line-height: 1.3;
      }
      .kpdl-summary-copy {
        white-space: normal;
      }
      .kpdl-status-icon {
        position: relative;
        display: inline-flex;
        align-items: center;
        justify-content: center;
        width: 22px;
        height: 22px;
        border-radius: 999px;
        pointer-events: none;
        flex: 0 0 auto;
        box-shadow: 0 3px 10px rgba(0, 0, 0, 0.42);
      }
      .kpdl-status-icon.is-large {
        width: 28px;
        height: 28px;
      }
      .kpdl-status-icon.is-completed {
        background: #1f9d55;
        border: 2px solid rgba(232, 255, 240, 0.95);
        color: #ffffff;
      }
      .kpdl-status-icon.is-failed {
        background: #b42318;
        border: 2px solid rgba(255, 231, 229, 0.95);
        color: #ffffff;
      }
      .kpdl-thumb-badge .kpdl-status-icon {
        width: 24px;
        height: 24px;
        background: rgba(10, 14, 20, 0.92);
      }
      .kpdl-thumb-badge .kpdl-status-icon.is-completed {
        background: #1f9d55;
      }
      .kpdl-thumb-badge .kpdl-status-icon.is-failed {
        background: #b42318;
      }
      .kpdl-status-icon svg {
        display: block;
      }
      .kpdl-spinner {
        width: 14px;
        height: 14px;
        border-radius: 999px;
        border: 2px solid rgba(255, 255, 255, 0.22);
        border-top-color: rgba(255, 255, 255, 0.88);
        animation: kpdl-spin 0.8s linear infinite;
      }
      .kpdl-status-icon.is-large .kpdl-spinner {
        width: 17px;
        height: 17px;
      }
      .kpdl-progress-ring {
        position: relative;
        display: inline-flex;
        align-items: center;
        justify-content: center;
        width: 100%;
        height: 100%;
        border-radius: 999px;
        background:
          radial-gradient(circle at center, rgba(13, 18, 27, 0.92) 53%, transparent 54%),
          conic-gradient(#7fd4ff var(--kpdl-progress, 0%), rgba(255, 255, 255, 0.18) 0);
        border: 1px solid rgba(127, 212, 255, 0.7);
      }
      .kpdl-progress-label {
        position: absolute;
        inset: 0;
        display: flex;
        align-items: center;
        justify-content: center;
        font-size: 8px;
        font-weight: 700;
        color: #dff6ff;
      }
      .kpdl-status-icon:not(.is-large) .kpdl-progress-label {
        display: none;
      }
      @keyframes kpdl-spin {
        from { transform: rotate(0deg); }
        to { transform: rotate(360deg); }
      }
    `;
    (document.head || document.documentElement).appendChild(style);
  }

  function restoreBadgeHosts() {
    for (const host of document.querySelectorAll('[data-kpdl-host="1"]')) {
      const previous = host.getAttribute("data-kpdl-prev-position");
      if (previous) {
        host.style.position = previous;
      } else {
        host.style.removeProperty("position");
      }
      host.removeAttribute("data-kpdl-host");
      host.removeAttribute("data-kpdl-prev-position");
    }
  }

  function removeInjectedStatusNodes() {
    for (const node of document.querySelectorAll("[data-kpdl-node]")) {
      node.remove();
    }
    restoreBadgeHosts();
  }

  function ensureBadgeHost(element) {
    if (!(element instanceof HTMLElement)) {
      return null;
    }
    if (element.dataset.kpdlHost === "1") {
      return element;
    }
    const computedPosition = window.getComputedStyle(element).position;
    if (computedPosition === "static") {
      element.dataset.kpdlPrevPosition = element.style.position || "";
      element.style.position = "relative";
    } else {
      element.dataset.kpdlPrevPosition = "";
    }
    element.dataset.kpdlHost = "1";
    return element;
  }

  function createStatusIcon(status, percent, options = {}) {
    const { compact = false } = options;
    const icon = document.createElement("span");
    icon.className = `kpdl-status-icon${compact ? "" : " is-large"}`;
    icon.dataset.kpdlNode = "status-icon";

    if (status === "completed") {
      icon.classList.add("is-completed");
      icon.innerHTML = `
        <svg width="12" height="12" viewBox="0 0 16 16" aria-hidden="true">
          <path fill="currentColor" d="M6.3 11.4 3.2 8.3l-1.1 1.1 4.2 4.2L14 5.9l-1.1-1.1z"></path>
        </svg>
      `;
      return icon;
    }

    if (status === "failed") {
      icon.classList.add("is-failed");
      icon.innerHTML = `
        <svg width="12" height="12" viewBox="0 0 16 16" aria-hidden="true">
          <path fill="currentColor" d="M8 1.75a6.25 6.25 0 1 0 0 12.5A6.25 6.25 0 0 0 8 1.75Zm0 8.9a.95.95 0 1 1 0 1.9.95.95 0 0 1 0-1.9Zm1-5.15-.18 3.95H7.18L7 5.5h2Z"></path>
        </svg>
      `;
      return icon;
    }

    if (status === "queued") {
      icon.innerHTML = `<span class="kpdl-spinner" aria-hidden="true"></span>`;
      return icon;
    }

    if (status === "downloading") {
      const progress = Math.max(0, Math.min(1, Number(percent) || 0));
      const ring = document.createElement("span");
      ring.className = "kpdl-progress-ring";
      ring.style.setProperty("--kpdl-progress", `${Math.round(progress * 100)}%`);
      icon.appendChild(ring);
      if (!compact) {
        const label = document.createElement("span");
        label.className = "kpdl-progress-label";
        label.textContent = `${Math.round(progress * 100)}%`;
        icon.appendChild(label);
      }
      return icon;
    }

    return icon;
  }

  function createSummaryStrip(text, status, percent) {
    const strip = document.createElement("div");
    strip.className = "kpdl-summary-strip";
    strip.dataset.kpdlNode = "summary-strip";
    strip.appendChild(createStatusIcon(status, percent, { compact: false }));
    const copy = document.createElement("span");
    copy.className = "kpdl-summary-copy";
    copy.textContent = text;
    strip.appendChild(copy);
    return strip;
  }

  function appendSummaryAfterTitle(titleNode, strip) {
    if (!(titleNode instanceof HTMLElement) || !(strip instanceof HTMLElement)) {
      return;
    }
    const nextElement = titleNode.nextElementSibling;
    titleNode.parentNode.insertBefore(strip, nextElement || titleNode.nextSibling);
  }

  function appendBadge(target, status, percent) {
    const host = ensureBadgeHost(target);
    if (!host || status === "none") {
      return;
    }
    const badge = document.createElement("span");
    badge.className = "kpdl-thumb-badge";
    badge.dataset.kpdlNode = "thumb-badge";
    badge.appendChild(createStatusIcon(status, percent, { compact: true }));
    host.appendChild(badge);
  }

  function currentIndexes() {
    return pageStatusState.indexes || {
      completed: buildCompletedIndexes ? buildCompletedIndexes([]) : null,
      jobs: buildJobIndexes ? buildJobIndexes([]) : null,
    };
  }

  function activeOrCompleted(activeEntry, completedEntry) {
    if (activeEntry && statusPriority(activeEntry.status) > 0) {
      return {
        status: activeEntry.status,
        percent: activeEntry.percent ?? null,
      };
    }
    if (completedEntry) {
      return { status: "completed", percent: null };
    }
    return { status: "none", percent: null };
  }

  function firstMappedValue(map, keys) {
    for (const key of keys) {
      if (!key) continue;
      const value = map.get(key);
      if (value) {
        return value;
      }
    }
    return null;
  }

  function collectCandidateTitleKeys(node) {
    const rawValues = [
      node?.getAttribute?.("data-titleru"),
      node?.getAttribute?.("data-titleorig"),
      node?.getAttribute?.("title"),
      node?.getAttribute?.("alt"),
    ];
    const keys = [];
    for (const value of rawValues) {
      const whole = normalizeMediaKey(value);
      if (whole && !keys.includes(whole)) {
        keys.push(whole);
      }
      const parts = String(value || "")
        .split("/")
        .map((part) => normalizeMediaKey(part))
        .filter(Boolean);
      for (const part of parts) {
        if (!keys.includes(part)) {
          keys.push(part);
        }
      }
    }
    return keys;
  }

  function resolveMoviePageStatus(preview, indexes) {
    const itemId = preview?.item_id;
    const pageKey = normalizePageUrl(preview?.page || window.location.href);
    const candidateTitleKeys = [
      normalizeMediaKey(preview?.title || ""),
      normalizeMediaKey(preview?.full_title || ""),
      normalizeMediaKey(
        preview?.title && preview?.subtitle ? `${preview.title} - ${preview.subtitle}` : preview?.title || ""
      ),
    ].filter(Boolean);
    const active =
      (itemId != null && indexes.jobs?.itemsByItemId?.get(itemId)) ||
      indexes.jobs?.itemsByPageUrl?.get(pageKey) ||
      firstMappedValue(indexes.jobs?.moviesByTitleKey || new Map(), candidateTitleKeys) ||
      null;
    const completed = firstMappedValue(indexes.completed?.moviesByKey || new Map(), candidateTitleKeys) || null;
    return activeOrCompleted(active, completed);
  }

  function resolveShowEpisodeStatus(showTitle, seasonNumber, episodeNumber, indexes) {
    const lookupKey = buildEpisodeLookupKey(
      normalizeMediaKey(showTitle || ""),
      seasonNumber,
      episodeNumber
    );
    const active = lookupKey ? indexes.jobs?.episodesByShowSeasonEpisode?.get(lookupKey) || null : null;
    const completed = lookupKey ? indexes.completed?.episodesByShowSeasonEpisode?.get(lookupKey) || null : null;
    return activeOrCompleted(active, completed);
  }

  function showSummaryText(preview, indexes) {
    const showKey = normalizeMediaKey(preview?.show_title || preview?.title || "");
    const activeShow = indexes.jobs?.showsByKey?.get(showKey) || null;
    const completedShow = indexes.completed?.showsByKey?.get(showKey) || null;
    const currentEpisode = resolveShowEpisodeStatus(
      preview?.show_title || preview?.title || "",
      preview?.season_number,
      preview?.episode_number,
      indexes
    );
    const savedCount = Number(completedShow?.savedCount || 0);
    const failedCount = Number(activeShow?.failedCount || 0);
    const queuedCount = Number(activeShow?.queuedCount || 0);
    const downloadingCount = Number(activeShow?.downloadingCount || 0);

    if (
      currentEpisode.status === "none" &&
      savedCount === 0 &&
      failedCount === 0 &&
      queuedCount === 0 &&
      downloadingCount === 0
    ) {
      return null;
    }

    let copy = "";
    if (currentEpisode.status === "downloading") {
      copy = `Downloading current episode · ${Math.round((currentEpisode.percent || 0) * 100)}%`;
    } else if (currentEpisode.status === "failed") {
      copy = "Current episode download failed";
    } else if (currentEpisode.status === "queued") {
      copy = "Current episode queued";
    } else if (currentEpisode.status === "completed") {
      copy = "Current episode saved locally";
    } else if (downloadingCount > 0) {
      copy = "Downloading show episodes";
    } else if (failedCount > 0) {
      copy = "A show download failed";
    } else if (queuedCount > 0) {
      copy = "Queued show episodes";
    } else {
      copy = "Saved episodes available locally";
    }

    const parts = [copy];
    if (savedCount > 0) parts.push(`${savedCount} saved`);
    if (failedCount > 0) parts.push(`${failedCount} failed`);
    if (queuedCount > 0) parts.push(`${queuedCount} queued`);
    if (downloadingCount > 0) parts.push(`${downloadingCount} downloading`);

    const aggregateStatus =
      downloadingCount > 0
        ? "downloading"
        : failedCount > 0
          ? "failed"
          : queuedCount > 0
            ? "queued"
            : savedCount > 0
              ? "completed"
              : "none";
    const aggregatePercent = activeShow?.percent ?? null;
    const finalStatus =
      statusPriority(aggregateStatus) > statusPriority(currentEpisode.status)
        ? aggregateStatus
        : currentEpisode.status;

    return {
      text: parts.join(" · "),
      status: finalStatus,
      percent: finalStatus === currentEpisode.status ? currentEpisode.percent : aggregatePercent,
    };
  }

  function renderMoviePage(indexes) {
    const playerShell = document.querySelector(".player-shell");
    const titleNode = document.querySelector(".page-content .padding > h3");
    if (!(playerShell instanceof HTMLElement) || !(titleNode instanceof HTMLElement)) {
      return;
    }

    const preview = buildPreview();
    if (preview.kind !== "movie") {
      return;
    }

    const status = resolveMoviePageStatus(preview, indexes);
    if (status.status === "none") {
      return;
    }

    const text =
      status.status === "downloading"
        ? `Downloading · ${Math.round((status.percent || 0) * 100)}%`
        : status.status === "failed"
          ? "Download failed"
        : status.status === "queued"
          ? "Queued for download"
          : "Saved locally";
    appendSummaryAfterTitle(titleNode, createSummaryStrip(text, status.status, status.percent));
  }

  function renderShowPage(indexes) {
    const playerShell = document.querySelector(".player-shell");
    const titleNode = document.querySelector(".page-content .padding > h3");
    if (!(playerShell instanceof HTMLElement) || !(titleNode instanceof HTMLElement)) {
      return;
    }

    const preview = buildPreview();
    if (preview.kind !== "episode") {
      return;
    }

    const summary = showSummaryText(preview, indexes);
    if (summary) {
      appendSummaryAfterTitle(titleNode, createSummaryStrip(summary.text, summary.status, summary.percent));
    }

    for (const playlistNode of document.querySelectorAll("#playlist .playlist-item[data-index]")) {
      const index = Number.parseInt(playlistNode.getAttribute("data-index") || "", 10);
      const entry = playlistItems()[index];
      if (!entry) continue;
      const status = resolveShowEpisodeStatus(splitTitle(entry.title || "").title, entry.season, entry.episode, indexes);
      appendBadge(playlistNode, status.status, status.percent);
    }

    const showTitle = preview.show_title || preview.title || "";
    for (const card of document.querySelectorAll(".episode-thumbnail")) {
      const seasonNumber = Number.parseInt(card.getAttribute("data-snumber") || "", 10);
      const episodeNumber = Number.parseInt(card.getAttribute("data-vnumber") || "", 10);
      const status = resolveShowEpisodeStatus(showTitle, seasonNumber, episodeNumber, indexes);
      appendBadge(card, status.status, status.percent);
    }

    for (const node of document.querySelectorAll("#mobileEpisodesList [data-index], #mobileEpisodesList .playlist-item")) {
      const index = Number.parseInt(node.getAttribute("data-index") || "", 10);
      const entry = playlistItems()[index];
      if (!entry) continue;
      const status = resolveShowEpisodeStatus(splitTitle(entry.title || "").title, entry.season, entry.episode, indexes);
      appendBadge(node, status.status, status.percent);
    }
  }

  function isHomePageView() {
    try {
      return new URL(window.location.href).pathname === "/" && document.querySelectorAll("h3.index").length > 0;
    } catch (error) {
      return false;
    }
  }

  function inferCardMediaKind(linkNode) {
    const carousel = linkNode.closest(".util-carousel");
    let heading = carousel?.previousElementSibling || null;
    while (heading && heading.tagName !== "H3") {
      heading = heading.previousElementSibling;
    }
    const text = String(heading?.textContent || "").toLowerCase();
    if (/сериал|tv show|тв шоу|anime|аниме|докусериал|episodes|эпизод/.test(text)) {
      return "show";
    }
    return "movie";
  }

  function resolveHomeCardStatus(linkNode, indexes) {
    const href = linkNode.getAttribute("href") || "";
    const itemId = parseItemIdFromPageUrl ? parseItemIdFromPageUrl(href) : null;
    const titleKeys = collectCandidateTitleKeys(linkNode);

    if (itemId != null) {
      const exact = indexes.jobs?.itemsByItemId?.get(itemId) || null;
      if (exact && statusPriority(exact.status) > 0) {
        return { status: exact.status, percent: exact.percent ?? null };
      }
    }

    const mediaKind = inferCardMediaKind(linkNode);
    if (mediaKind === "show") {
      const activeShow = firstMappedValue(indexes.jobs?.showsByKey || new Map(), titleKeys);
      const completedShow = firstMappedValue(indexes.completed?.showsByKey || new Map(), titleKeys);
      return activeOrCompleted(activeShow, completedShow);
    }

    const activeMovie = firstMappedValue(indexes.jobs?.moviesByTitleKey || new Map(), titleKeys);
    const completedMovie = firstMappedValue(indexes.completed?.moviesByKey || new Map(), titleKeys);
    return activeOrCompleted(activeMovie, completedMovie);
  }

  function renderHomePage(indexes) {
    if (!isHomePageView()) {
      return;
    }
    for (const thumbnail of document.querySelectorAll('a.thumbnail[href*="/item/view/"]')) {
      const status = resolveHomeCardStatus(thumbnail, indexes);
      const badgeHost = thumbnail.closest(".item") || thumbnail;
      appendBadge(badgeHost, status.status, status.percent);
    }
  }

  function buildSnapshotSignature(snapshot) {
    const downloadsSignature = (snapshot.downloads || [])
      .map((entry) => String(entry?.relative_path || entry?.path || ""))
      .sort()
      .join("|");
    const jobsSignature = (snapshot.jobs || [])
      .flatMap((job) =>
        (job?.items || []).map((item) =>
          [
            job?.id || "",
            item?.status || "",
            item?.item_id ?? "",
            item?.page || "",
            item?.show_title || "",
            item?.season_number ?? "",
            item?.episode_number ?? "",
            Number(item?.progress?.percent ?? -1).toFixed(4),
          ].join("::")
        )
      )
      .sort()
      .join("|");
    return `${snapshot.workerOnline ? "1" : "0"}__${downloadsSignature}__${jobsSignature}`;
  }

  function renderPageDecorations(force = false) {
    if (!normalizePageUrl || !normalizeMediaKey || !buildCompletedIndexes || !buildJobIndexes) {
      return;
    }

    injectStatusStyles();
    const indexes = currentIndexes();
    const signature = [
      pageStatusState.snapshotSignature,
      document.querySelectorAll("#playlist .playlist-item[data-index]").length,
      document.querySelectorAll(".episode-thumbnail").length,
      document.querySelectorAll('a.thumbnail[href*="/item/view/"]').length,
      isHomePageView() ? "home" : "page",
      inferKind(),
    ].join("__");

    if (!force && signature === pageStatusState.lastRenderedSignature) {
      return;
    }

    removeInjectedStatusNodes();
    if (!pageStatusState.workerOnline) {
      pageStatusState.lastRenderedSignature = signature;
      return;
    }

    renderMoviePage(indexes);
    renderShowPage(indexes);
    renderHomePage(indexes);
    pageStatusState.lastRenderedSignature = signature;
  }

  function scheduleDecorations(force = false) {
    window.clearTimeout(pageStatusState.mutationTimer);
    pageStatusState.mutationTimer = window.setTimeout(() => {
      renderPageDecorations(force);
    }, force ? 0 : 120);
  }

  function isInjectedStatusNode(node) {
    return (
      node instanceof HTMLElement &&
      (node.dataset.kpdlNode != null || node.id === "kpdl-page-status-styles")
    );
  }

  async function refreshWorkerSnapshot(force = false) {
    if (!chrome?.runtime?.sendMessage) {
      return;
    }
    if (pageStatusState.polling) {
      return;
    }

    pageStatusState.polling = true;
    try {
      const snapshot = await chrome.runtime.sendMessage({ type: "get-worker-status-snapshot" });
      const normalizedSnapshot = {
        workerOnline: Boolean(snapshot?.workerOnline),
        downloads: Array.isArray(snapshot?.downloads) ? snapshot.downloads : [],
        jobs: Array.isArray(snapshot?.jobs) ? snapshot.jobs : [],
      };
      const signature = buildSnapshotSignature(normalizedSnapshot);
      if (!force && signature === pageStatusState.snapshotSignature) {
        return;
      }

      pageStatusState.workerOnline = normalizedSnapshot.workerOnline;
      pageStatusState.downloads = normalizedSnapshot.downloads;
      pageStatusState.jobs = normalizedSnapshot.jobs;
      pageStatusState.snapshotSignature = signature;
      pageStatusState.indexes = {
        completed: buildCompletedIndexes(normalizedSnapshot.downloads),
        jobs: buildJobIndexes(normalizedSnapshot.jobs),
      };

      if (!normalizedSnapshot.workerOnline) {
        removeInjectedStatusNodes();
        pageStatusState.lastRenderedSignature = "";
        return;
      }

      scheduleDecorations(true);
    } catch (error) {
      pageStatusState.workerOnline = false;
      pageStatusState.downloads = [];
      pageStatusState.jobs = [];
      pageStatusState.indexes = {
        completed: buildCompletedIndexes([]),
        jobs: buildJobIndexes([]),
      };
      pageStatusState.snapshotSignature = "offline";
      pageStatusState.lastRenderedSignature = "";
      removeInjectedStatusNodes();
    } finally {
      pageStatusState.polling = false;
    }
  }

  function stopSnapshotPolling() {
    if (pageStatusState.pollTimer) {
      window.clearInterval(pageStatusState.pollTimer);
      pageStatusState.pollTimer = null;
    }
  }

  function startSnapshotPolling() {
    stopSnapshotPolling();
    if (document.visibilityState !== "visible") {
      return;
    }
    refreshWorkerSnapshot(true);
    pageStatusState.pollTimer = window.setInterval(() => {
      if (document.visibilityState !== "visible") {
        return;
      }
      refreshWorkerSnapshot(false);
    }, 3000);
  }

  function installMutationObserver() {
    if (pageStatusState.mutationObserver || !document.body) {
      return;
    }
    pageStatusState.mutationObserver = new MutationObserver((mutations) => {
      const shouldRefresh = mutations.some((mutation) => {
        const addedNodes = Array.from(mutation.addedNodes || []);
        const removedNodes = Array.from(mutation.removedNodes || []);
        return [...addedNodes, ...removedNodes].some((node) => !isInjectedStatusNode(node));
      });
      if (shouldRefresh) {
        scheduleDecorations(true);
      }
    });
    pageStatusState.mutationObserver.observe(document.body, {
      childList: true,
      subtree: true,
    });
  }

  function initializePageStatusController() {
    if (!normalizePageUrl || !normalizeMediaKey || !buildCompletedIndexes || !buildJobIndexes) {
      return;
    }
    injectStatusStyles();
    installMutationObserver();
    startSnapshotPolling();

    document.addEventListener("visibilitychange", () => {
      if (document.visibilityState === "visible") {
        startSnapshotPolling();
      } else {
        stopSnapshotPolling();
      }
    });

    window.addEventListener("focus", () => {
      if (document.visibilityState === "visible") {
        refreshWorkerSnapshot(true);
      }
    });
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", initializePageStatusController, { once: true });
  } else {
    initializePageStatusController();
  }

  chrome.runtime.onMessage.addListener((message, _sender, sendResponse) => {
    const type = message?.type;
    if (type === "inspect_page") {
      inspectPage()
        .then(sendResponse)
        .catch((error) => sendResponse({ error: String(error?.message || error) }));
      return true;
    }

    if (type === "prepare_download") {
      prepareDownload(message.audioPattern)
        .then(sendResponse)
        .catch((error) => sendResponse({ error: String(error?.message || error) }));
      return true;
    }

    return false;
  });
})();
