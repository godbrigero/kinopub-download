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

  function normalizeAudioText(text) {
    return String(text || "")
      .replace(/[\[\](){}]/g, " ")
      .replace(/\s+/g, " ")
      .trim()
      .toLowerCase();
  }

  function audioLabelMatches(text, audioLabel) {
    const normalizedText = normalizeAudioText(text);
    const normalizedLabel = normalizeAudioText(audioLabel);
    return Boolean(normalizedLabel) && normalizedText === normalizedLabel;
  }

  function compileAudioPattern(audioPattern) {
    if (!audioPattern) return false;
    const source = String(audioPattern).replace(/^\(\?i\)/, "");
    try {
      return new RegExp(source, "i");
    } catch (error) {
      return null;
    }
  }

  function audioTextMatches(text, audioPattern, options = {}) {
    if (!audioPattern) return false;
    const regex = compileAudioPattern(audioPattern);
    if (!regex) {
      return false;
    }
    if (regex.test(text)) {
      return true;
    }
    if (!options.allowHeuristic) {
      return false;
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

  function enableAudioTrack(audioPattern, audioLabel) {
    const itemId = parseItemId();
    const player = readPlayer();
    const tracks = Array.from(player?.audioTracks || player?.audioTracksList || []);
    if (!tracks.length) {
      return null;
    }

    const requestedLabel = String(audioLabel || "").trim();
    let selectedIndex = requestedLabel
      ? tracks.findIndex((track) => {
          const combined = `${track?.label || ""} ${track?.language || ""}`.trim();
          return audioLabelMatches(combined, requestedLabel);
        })
      : -1;

    if (selectedIndex < 0) {
      selectedIndex = tracks.findIndex((track) => {
        const combined = `${track?.label || ""} ${track?.language || ""}`.trim();
        return audioTextMatches(combined, audioPattern, { allowHeuristic: !requestedLabel });
      });
    }

    if (selectedIndex < 0 && !requestedLabel) {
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

  async function selectAudioViaSettings(audioPattern, audioLabel) {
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
    const requestedLabel = String(audioLabel || "").trim();
    const beforeCurrent = readAudioTracks().find((track) => track.selected) || null;
    const beforeIndex = beforeCurrent && Number.isFinite(Number(beforeCurrent.index))
      ? Number(beforeCurrent.index)
      : null;
    const match =
      (requestedLabel
        ? options.find((node) => audioLabelMatches(String(node.textContent || ""), requestedLabel))
        : null) ||
      options.find((node) =>
        audioTextMatches(String(node.textContent || ""), audioPattern, { allowHeuristic: !requestedLabel })
      );
    if (!(match instanceof HTMLElement)) {
      return null;
    }

    match.click();
    const deadline = Date.now() + 1200;
    let current = readAudioTracks().find((track) => track.selected) || null;
    while (Date.now() < deadline) {
      current = readAudioTracks().find((track) => track.selected) || null;
      const currentIndex = current && Number.isFinite(Number(current.index))
        ? Number(current.index)
        : null;
      const currentSummary = current ? `${current.label || ""} ${current.language || ""}`.trim() : "";
      if (
        current &&
        (!requestedLabel ||
          audioLabelMatches(currentSummary, requestedLabel) ||
          (beforeIndex !== null && currentIndex !== null && currentIndex !== beforeIndex))
      ) {
        return current;
      }
      await sleep(150);
    }

    if (current && !requestedLabel) {
      return current;
    }
    if (requestedLabel) {
      return {
        index: null,
        label: String(match.textContent || "").replace(/\s+/g, " ").trim(),
        language: "",
        selected: true,
      };
    }
    return {
      index: null,
      label: String(match.textContent || "").trim(),
      language: "",
      selected: true,
    };
  }

  async function ensurePreferredAudio(audioPattern, audioLabel) {
    await waitForAudioTracks(8000);

    const requestedLabel = String(audioLabel || "").trim();
    const current = readAudioTracks().find((track) => track.selected) || null;
    if (current) {
      const summary = `${current.label || ""} ${current.language || ""}`.trim();
      if (
        (!requestedLabel && !audioPattern) ||
        (requestedLabel && audioLabelMatches(summary, requestedLabel)) ||
        (!requestedLabel && audioTextMatches(summary, audioPattern, { allowHeuristic: true }))
      ) {
        return current;
      }
    }

    if (!audioPattern) {
      return current;
    }

    if (requestedLabel) {
      const selectedByMenu = await selectAudioViaSettings(audioPattern, requestedLabel);
      if (selectedByMenu) {
        await sleep(400);
        return selectedByMenu;
      }
    }

    const selectedByTrack = enableAudioTrack(audioPattern, requestedLabel);
    if (selectedByTrack) {
      await sleep(400);
      return readAudioTracks().find((track) => track.selected) || selectedByTrack;
    }

    if (!requestedLabel) {
      const selectedByMenu = await selectAudioViaSettings(audioPattern, "");
      if (selectedByMenu) {
        await sleep(400);
        return readAudioTracks().find((track) => track.selected) || selectedByMenu;
      }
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

  async function prepareDownload(audioPattern, audioLabel) {
    const requestedAudioLabel = String(audioLabel || "").trim();
    await nudgePlayback();
    const selectedTrack = await ensurePreferredAudio(audioPattern, requestedAudioLabel);
    if (requestedAudioLabel && !selectedTrack) {
      throw new Error(`Could not resolve selected audio track: ${requestedAudioLabel}`);
    }
    await nudgePlayback();
    await sleep(1200);

    const preview = buildPreview();
    const manifestUrl = pickManifestUrl(preview.manifest_url);
    const settingsLabels = preview.audio_tracks.length ? [] : await collectAudioLabelsFromSettings();
    if (settingsLabels.length) {
      preview.audio_tracks = settingsLabels;
    }
    preview.audio_label = requestedAudioLabel || selectedAudioLabel(selectedTrack);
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
      selected_audio_label: requestedAudioLabel || selectedAudioLabel(selectedTrack),
    };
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
      prepareDownload(message.audioPattern, message.audioLabel)
        .then(sendResponse)
        .catch((error) => sendResponse({ error: String(error?.message || error) }));
      return true;
    }

    return false;
  });
})();
