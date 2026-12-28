// Run with: node --test tests/
import assert from "node:assert/strict";
import { existsSync, readdirSync, readFileSync } from "node:fs";
import { test } from "node:test";

const root = new URL("../", import.meta.url);
(0, eval)(readFileSync(new URL("extension/lib/site.js", root), "utf8"));
const { KP } = globalThis;

const entry = (episode, extra = {}) => ({
  id: 7, media_id: 100 + episode, season: 1, episode, title: "Шоу / Show", episode_title: `Part [${episode}]; "x"`,
  manifest: `/manifest/${episode}.m3u8`, duration: 3600, yeaer: 2019, completed: episode === 1 ? 1 : 0, ...extra,
});
const source = (playlist, seasons) =>
  `<script>window.PLAYER_ITEM_ID = 7;\nwindow.PLAYER_PLAYLIST = ${JSON.stringify(playlist)};\n` +
  `window.PLAYER_SEASONS = ${JSON.stringify(seasons)};</script>`;

test("reads a series page", () => {
  const html = source([entry(1), entry(2)], [{ season: 1, count: 2 }, { season: 2, count: 8 }]);
  const page = KP.parsePage(html, "https://zerkalo.xyz/item/view/7/s1e2");
  assert.equal(page.title, "Шоу");
  assert.equal(page.originalTitle, "Show");
  assert.equal(page.year, 2019);
  assert.equal(page.isSeries, true);
  assert.equal(page.currentMediaId, 102);
  assert.equal(page.episodes[0].title, 'Part [1]; "x"');
  assert.equal(page.episodes[0].watched, true);
  assert.equal(page.episodes[0].manifest, "https://zerkalo.xyz/manifest/1.m3u8");
});

test("reads a film page", () => {
  const html = source([entry(1, { season: 0, episode_title: "" })], [{ season: 0, count: 1 }]);
  const page = KP.parsePage(html, "https://zerkalo.xyz/item/view/7/s0e1");
  assert.equal(page.isSeries, false);
  assert.equal(KP.toRequest(page, page.episodes[0]).kind, "movie");
});

test("pages without a video give null instead of an error", () => {
  assert.equal(KP.parsePage("<html>sign in</html>", "https://zerkalo.xyz/item/view/7"), null);
  assert.equal(KP.parsePage("window.PLAYER_PLAYLIST = [broken;", "https://zerkalo.xyz/item/view/7"), null);
});

test("only the real site counts as the site", () => {
  assert.ok(KP.isItemPage("https://zerkalo.xyz/item/view/7/s1e1"));
  assert.ok(!KP.isSite("https://zerkalo.xyz.evil.example/item/view/7"));
  assert.ok(!KP.isSite("https://evil.example/?https://zerkalo.xyz/"));
});

test("remembered audio finds its nearest match", () => {
  const tracks = [
    { label: "Дубляж. Студия (RUS)", language: "rus", default: true },
    { label: "Многоголосый. Другая (RUS)", language: "rus" },
    { label: "Оригинал (ENG)", language: "eng" },
  ];
  assert.deepEqual(KP.matchAudio(tracks, ["Многоголосый. LostFilm (RUS)"]), ["Многоголосый. Другая (RUS)"]);
  assert.deepEqual(KP.matchAudio(tracks, ["Многоголосый. Студия (RUS)"]), ["Дубляж. Студия (RUS)"]);
  assert.deepEqual(KP.matchAudio(tracks, []), ["Оригинал (ENG)"]);
  assert.deepEqual(KP.matchAudio([], ["x"]), []);
});

test("formats for people", () => {
  assert.equal(KP.formatDuration(3609), "1 h");
  assert.equal(KP.formatDuration(6509), "1 h 48 min");
  assert.equal(KP.formatBytes(2.52e9), "2.5 GB");
  assert.equal(KP.languageName("ger"), "German");
});

const examples = new URL("website-examples/", root);
test("reads the saved pages", { skip: !existsSync(examples) }, () => {
  const found = readdirSync(examples).filter((name) => name.endsWith(".html"));
  const pages = found.map((name) => KP.parsePage(readFileSync(new URL(encodeURIComponent(name), examples), "utf8"), "https://zerkalo.xyz/item/view/1/s0e1"));
  const series = pages.find((page) => page?.isSeries);
  assert.equal(series.episodes.length, 8);
  assert.equal(series.seasons.length, 5);
  assert.ok(pages.some((page) => page && !page.isSeries));
  assert.ok(pages.includes(null)); // the home page
});
