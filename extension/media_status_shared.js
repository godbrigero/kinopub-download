(function (root) {
  const DEFAULT_WORKER_HTTP_URL = "http://127.0.0.1:8766";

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

  function normalizePositiveInteger(value) {
    const parsed = Number.parseInt(String(value ?? "").trim(), 10);
    return Number.isFinite(parsed) && parsed > 0 ? parsed : null;
  }

  function movieKeysForMatching(value) {
    const raw = String(value || "").trim();
    const strippedYear = raw.replace(/\s+\((19|20)\d{2}\)\s*$/i, "").trim();
    const keys = [normalizeMediaKey(raw), normalizeMediaKey(strippedYear)].filter(Boolean);
    return keys.filter((key, index) => keys.indexOf(key) === index);
  }

  function movieKeysFromPayload(item) {
    const title = String(item?.title || "").trim();
    const subtitle = String(item?.subtitle || "").trim();
    const fullTitle =
      title && subtitle && subtitle.toLowerCase() !== title.toLowerCase()
        ? `${title} - ${subtitle}`
        : title;
    const rawKeys = [title, fullTitle, `${title} / ${subtitle}`];
    const normalized = rawKeys
      .flatMap((value) => movieKeysForMatching(value))
      .filter(Boolean);
    return normalized.filter((key, index) => normalized.indexOf(key) === index);
  }

  function parseItemIdFromPageUrl(value) {
    const match = String(value || "").match(/\/item\/(?:view|play)\/(\d+)/i);
    return match ? Number.parseInt(match[1], 10) : null;
  }

  function buildEpisodeLookupKey(showKey, seasonNumber, episodeNumber) {
    const normalizedShowKey = normalizeMediaKey(showKey);
    const normalizedSeason = normalizePositiveInteger(seasonNumber);
    const normalizedEpisode = normalizePositiveInteger(episodeNumber);
    if (!normalizedShowKey || normalizedSeason == null || normalizedEpisode == null) {
      return "";
    }
    return `${normalizedShowKey}::${normalizedSeason}::${normalizedEpisode}`;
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

  function badgeStatusForJob(value) {
    const status = String(value || "").toLowerCase();
    if (status === "downloading") {
      return "downloading";
    }
    if (status === "failed" || status === "needs_source_tab") {
      return "failed";
    }
    if (status === "queued" || status === "retrying") {
      return "queued";
    }
    return "none";
  }

  function createActiveAggregate(seed = {}) {
    return {
      ...seed,
      status: "none",
      percent: null,
      failedCount: 0,
      queuedCount: 0,
      downloadingCount: 0,
      activeCount: 0,
      _progressValues: [],
      items: [],
    };
  }

  function finalizeActiveAggregate(aggregate) {
    if (aggregate.downloadingCount > 0) {
      aggregate.status = "downloading";
      const values = aggregate._progressValues;
      aggregate.percent = values.length ? values.reduce((sum, value) => sum + value, 0) / values.length : 0;
    } else if (aggregate.failedCount > 0) {
      aggregate.status = "failed";
      aggregate.percent = null;
    } else if (aggregate.queuedCount > 0) {
      aggregate.status = "queued";
      aggregate.percent = null;
    } else {
      aggregate.status = "none";
      aggregate.percent = null;
    }
    delete aggregate._progressValues;
    return aggregate;
  }

  function addJobRecord(map, key, record, labelBuilder) {
    if (!key) {
      return;
    }
    const existing = map.get(key) || createActiveAggregate(labelBuilder ? labelBuilder(record) : {});
    existing.activeCount += 1;
    existing.items.push(record);
    if (record.status === "downloading") {
      existing.downloadingCount += 1;
      if (Number.isFinite(record.percent)) {
        existing._progressValues.push(record.percent);
      }
    } else if (record.status === "failed") {
      existing.failedCount += 1;
    } else if (record.status === "queued") {
      existing.queuedCount += 1;
    }
    map.set(key, existing);
  }

  function buildCompletedIndexes(entries) {
    const grouped = groupDownloads(entries);
    const moviesByKey = new Map();
    const showsByKey = new Map();
    const episodesByShowSeasonEpisode = new Map();

    for (const movie of grouped.movies) {
      for (const key of movieKeysForMatching(movie.movieTitle)) {
        if (!moviesByKey.has(key)) {
          moviesByKey.set(key, movie);
        }
      }
    }

    for (const show of grouped.shows) {
      const savedCount = show.totalEpisodes || 0;
      showsByKey.set(show.showKey, {
        showTitle: show.showTitle,
        showKey: show.showKey,
        savedCount,
        totalEpisodes: show.totalEpisodes,
        seasons: show.seasons,
      });
      for (const season of show.seasons) {
        for (const episode of season.episodes) {
          const lookupKey = buildEpisodeLookupKey(show.showKey, season.seasonNumber, episode.episodeNumber);
          if (lookupKey) {
            episodesByShowSeasonEpisode.set(lookupKey, episode);
          }
        }
      }
    }

    return {
      grouped,
      moviesByKey,
      showsByKey,
      episodesByShowSeasonEpisode,
    };
  }

  function buildJobIndexes(jobs) {
    const itemsByItemId = new Map();
    const itemsByPageUrl = new Map();
    const moviesByTitleKey = new Map();
    const episodesByShowSeasonEpisode = new Map();
    const showsByKey = new Map();

    for (const job of jobs || []) {
      for (const item of job?.items || []) {
        const status = badgeStatusForJob(item?.status);
        if (status === "none") {
          continue;
        }

        const kind = String(item?.kind || "").toLowerCase() === "episode" ? "episode" : "movie";
        const itemId = Number.isFinite(Number(item?.item_id)) ? Number(item.item_id) : parseItemIdFromPageUrl(item?.page);
        const pageKey = normalizePageUrl(item?.page || "");
        const titleKey = normalizeMediaKey(item?.title || "");
        const showKey = normalizeMediaKey(item?.show_title || item?.title || "");
        const seasonNumber = normalizePositiveInteger(item?.season_number);
        const episodeNumber = normalizePositiveInteger(item?.episode_number);
        const percentValue = Number(item?.progress?.percent);
        const percent = Number.isFinite(percentValue) ? Math.max(0, Math.min(1, percentValue)) : null;

        const record = {
          jobId: String(job?.id || ""),
          itemId,
          pageKey,
          titleKey,
          showKey,
          kind,
          seasonNumber,
          episodeNumber,
          status,
          percent,
          item,
        };

        addJobRecord(itemsByItemId, itemId, record);
        addJobRecord(itemsByPageUrl, pageKey, record);

        if (kind === "movie") {
          for (const key of movieKeysFromPayload(item)) {
            addJobRecord(moviesByTitleKey, key, record);
          }
          continue;
        }

        const episodeKey = buildEpisodeLookupKey(showKey, seasonNumber, episodeNumber);
        addJobRecord(episodesByShowSeasonEpisode, episodeKey, record);
        addJobRecord(showsByKey, showKey, record, (currentRecord) => ({
          showTitle: currentRecord.item?.show_title || currentRecord.item?.title || "",
          showKey: currentRecord.showKey,
        }));
      }
    }

    for (const aggregate of itemsByItemId.values()) {
      finalizeActiveAggregate(aggregate);
    }
    for (const aggregate of itemsByPageUrl.values()) {
      finalizeActiveAggregate(aggregate);
    }
    for (const aggregate of moviesByTitleKey.values()) {
      finalizeActiveAggregate(aggregate);
    }
    for (const aggregate of episodesByShowSeasonEpisode.values()) {
      finalizeActiveAggregate(aggregate);
    }
    for (const aggregate of showsByKey.values()) {
      finalizeActiveAggregate(aggregate);
    }

    return {
      itemsByItemId,
      itemsByPageUrl,
      moviesByTitleKey,
      episodesByShowSeasonEpisode,
      showsByKey,
    };
  }

  root.KPDownloaderShared = {
    DEFAULT_WORKER_HTTP_URL,
    normalizePageUrl,
    normalizeMediaKey,
    parseDownloadEntry,
    groupDownloads,
    buildCompletedIndexes,
    buildJobIndexes,
    buildEpisodeLookupKey,
    parseItemIdFromPageUrl,
  };
})(typeof globalThis !== "undefined" ? globalThis : window);
