"""Run with: .venv/bin/python -m unittest discover tests"""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import download_video as worker  # noqa: E402
import hls  # noqa: E402
from fake_stream import MASTER, SECONDS, StreamServer, build_stream  # noqa: E402

BASE = "https://example.test/x/master.m3u8"


def request(server_url: str, media_id: int = 1, **changes: object) -> worker.ItemRequest:
    fields = {
        "page": "https://zerkalo.xyz/item/view/52759/s1e1", "media_id": media_id, "manifest_url": server_url,
        "title": "Пацаны", "original_title": "The Boys", "kind": "episode", "season": 1, "episode": media_id,
        "episode_title": "Такая игра",
    }
    return worker.ItemRequest(**{**fields, **changes})


def streams(path: str | Path) -> list[dict]:
    result = subprocess.run(["ffprobe", "-v", "error", "-show_streams", "-of", "json", str(path)],
                            capture_output=True, text=True, check=True)
    return json.loads(result.stdout)["streams"]


class PlaylistTests(unittest.TestCase):
    def setUp(self) -> None:
        self.master = hls.parse_master(MASTER, BASE)

    def test_cropped_widescreen_still_counts_as_full_hd(self) -> None:
        self.assertEqual([variant.quality for variant in self.master.qualities()], [1080, 480])
        self.assertEqual(hls.Variant("u", 1440, 1080).quality, 1080)
        self.assertEqual(hls.Variant("u", 3840, 1600).quality, 2160)

    def test_quality_never_exceeds_the_request(self) -> None:
        self.assertEqual(hls.select_variant(self.master, 720).quality, 480)
        self.assertEqual(hls.select_variant(self.master, None).quality, 1080)
        self.assertEqual(hls.select_variant(self.master, 240).quality, 480)

    def test_audio_matches_despite_different_numbering(self) -> None:
        variant = self.master.variants[0]
        tracks, notes = hls.select_audio(self.master, variant, ["07. Оригинал (ENG)"])
        self.assertEqual([track.name for track in tracks], ["02. Оригинал (ENG)"])
        self.assertEqual(notes, [])

    def test_audio_substitution_is_reported(self) -> None:
        variant = self.master.variants[0]
        tracks, notes = hls.select_audio(self.master, variant, ["Дубляж. Другая (RUS)"])
        self.assertEqual(tracks[0].label, "Дубляж. Студия (RUS)")
        self.assertEqual(len(notes), 1)

    def test_audio_prefers_the_same_studio(self) -> None:
        text = MASTER.replace("01. Дубляж. Студия", "01. Дубляж. Первая").replace("Оригинал (ENG)\",LANGUAGE=\"eng", "Многоголосый. LostFilm (RUS)\",LANGUAGE=\"rus")
        master = hls.parse_master(text, BASE)
        tracks, _ = hls.select_audio(master, master.variants[0], ["Дубляж. LostFilm (RUS)"])
        self.assertEqual(tracks[0].label, "Многоголосый. LostFilm (RUS)")

    def test_original_audio_is_the_default(self) -> None:
        tracks, _ = hls.select_audio(self.master, self.master.variants[0], [])
        self.assertEqual(tracks[0].language, "eng")

    def test_local_files_in_playlists_are_refused(self) -> None:
        with self.assertRaises(hls.PlaylistError):
            hls.parse_media("#EXTM3U\n#EXTINF:1,\nfile:///etc/passwd\n", BASE)
        with self.assertRaises(hls.PlaylistError):
            hls.parse_media('#EXTM3U\n#EXT-X-KEY:METHOD=AES-128,URI="file:///etc/passwd"\n#EXTINF:1,\na.ts\n', BASE)


class NameTests(unittest.TestCase):
    def test_paths(self) -> None:
        root = Path("/d")
        self.assertEqual(worker.output_path_for(request("x"), root),
                         root / "Пацаны/Season 01/Пацаны - S01E01 - Такая игра.mkv")
        movie = request("x", kind="movie", title="Клэйфейс", original_title="Clayface", year=2026)
        self.assertEqual(worker.output_path_for(movie, root).name, "Клэйфейс - Clayface (2026).mkv")

    def test_names_cannot_escape_or_overflow(self) -> None:
        path = worker.output_path_for(request("x", title="../../etc", episode_title="я" * 400), Path("/d"))
        self.assertNotIn("..", path.parts)
        self.assertLess(len(path.name.encode()), 255)


class CallerTests(unittest.TestCase):
    def test_only_the_extension_may_call(self) -> None:
        extension = "chrome-extension://" + "a" * 32
        self.assertTrue(worker.allowed_caller("127.0.0.1:8767", extension))
        self.assertTrue(worker.allowed_caller("localhost:8767", ""))
        self.assertFalse(worker.allowed_caller("127.0.0.1:8767", "https://evil.example"))
        self.assertFalse(worker.allowed_caller("127.0.0.1:8767", "null"))
        self.assertFalse(worker.allowed_caller("evil.example:8767", ""))


class DownloadTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.media = tempfile.TemporaryDirectory()
        build_stream(Path(cls.media.name))

    @classmethod
    def tearDownClass(cls) -> None:
        cls.media.cleanup()

    def setUp(self) -> None:
        self.server = StreamServer(Path(self.media.name))
        self.folder = tempfile.TemporaryDirectory()
        self.manager = self.make_manager()
        self.addCleanup(self.folder.cleanup)
        self.addCleanup(self.server.close)
        self.addCleanup(lambda: self.manager.stop())

    def make_manager(self) -> worker.Manager:
        root = Path(self.folder.name)
        manager = worker.Manager(worker.WorkerConfig(downloads_dir=str(root / "out")), root / "run")
        manager.start()
        return manager

    def wait_for(self, item_id: str, *statuses: str, timeout: float = 30) -> worker.Item:
        deadline = time.time() + timeout
        while time.time() < deadline:
            item = self.manager.items[item_id]
            if item.status in statuses and item_id not in self.manager.threads:
                return item
            time.sleep(0.02)
        self.fail(f"still {item.status}: {item.error}")

    def test_full_download(self) -> None:
        self.server.fail_once.add("v/seg-3.ts")
        added = self.manager.add([request(self.server.url(), audio=["Оригинал (ENG)", "Дубляж. Студия (RUS)"],
                                          subtitles=["eng", "rus", "fre"])])
        item = self.wait_for(added["added"][0], "completed", "failed")
        self.assertEqual(item.status, "completed", item.error)
        self.assertEqual(item.notes, ["No subtitles in: fre."])
        found = streams(item.output)
        self.assertEqual([entry["codec_type"] for entry in found], ["video", "audio", "audio", "subtitle", "subtitle"])
        self.assertEqual([entry["tags"]["language"] for entry in found[1:]], ["eng", "rus", "eng", "rus"])
        self.assertAlmostEqual(worker.media_duration(item.output), SECONDS, delta=2)
        self.assertEqual(list(item.output.parent.iterdir()), [item.output])
        self.assertFalse((self.manager.parts_dir / item.id).exists())
        again = self.manager.add([request(self.server.url())])
        self.assertEqual(again["skipped"][0]["reason"], "already downloaded")

    def test_picture_and_sound_keep_the_source_offset(self) -> None:
        item = self.wait_for(self.manager.add([request(self.server.url())])["added"][0], "completed", "failed")

        def start(path: Path, kind: str) -> float:
            return next(float(entry["start_time"]) for entry in streams(path) if entry["codec_type"] == kind)

        media = Path(self.media.name)
        source = start(media / "v/seg-0.ts", "video") - start(media / "a2/seg-0.ts", "audio")
        self.assertAlmostEqual(start(item.output, "video") - start(item.output, "audio"), source, delta=0.03)

    def test_expired_link_continues_with_a_fresh_one(self) -> None:
        self.server.expire_after["old"] = 6
        item = self.wait_for(self.manager.add([request(self.server.url("old"))])["added"][0], "needs_link")
        kept = {f"{path.parent.name}/{path.name}" for path in (self.manager.parts_dir / item.id).rglob("0*.ts")}
        self.assertTrue(kept)
        self.server.hits.clear()
        self.manager.retry(item.id, self.server.url("new"))
        self.assertEqual(self.wait_for(item.id, "completed", "failed").status, "completed")
        fetched = [hit for hit in self.server.hits if "seg-" in hit]
        self.assertEqual(len(fetched) + len(kept), len(list(Path(self.media.name).glob("v/*.ts")))
                         + len(list(Path(self.media.name).glob("a2/*.ts"))))

    def test_restart_resumes_the_queue(self) -> None:
        self.server.delay = 0.15
        ids = self.manager.add([request(self.server.url(), number) for number in (1, 2, 3)])["added"]
        time.sleep(0.8)
        self.manager.stop()
        self.server.delay = 0
        self.manager = self.make_manager()
        self.assertEqual(list(self.manager.items), ids)
        for item_id in ids:
            self.assertEqual(self.wait_for(item_id, "completed", "failed").status, "completed")

    def test_parallel_limit_cancel_and_retry(self) -> None:
        self.server.delay = 0.1
        ids = self.manager.add([request(self.server.url(), number) for number in range(1, 6)])["added"]
        self.assertEqual(sum(item.status == "downloading" for item in self.manager.items.values()), 2)
        self.manager.cancel(ids)
        for item_id in ids:
            self.wait_for(item_id, "canceled")
        self.assertEqual(list(self.manager.parts_dir.iterdir()), [])
        self.server.delay = 0
        self.manager.retry(ids[0])
        self.assertEqual(self.wait_for(ids[0], "completed", "failed").status, "completed")

    def test_low_disk_space_is_refused_up_front(self) -> None:
        usage = mock.Mock(free=worker.DISK_RESERVE_BYTES)
        with mock.patch.object(worker.shutil, "disk_usage", return_value=usage):
            item = self.wait_for(self.manager.add([request(self.server.url())])["added"][0], "failed", "completed")
        self.assertIn("disk space", item.error or "")

    def test_size_estimate_is_measured_not_advertised(self) -> None:
        offer = worker.probe_manifest(self.server.url(), measure=True)
        actual = sum(path.stat().st_size for path in Path(self.media.name).glob("v/*.ts")) * 8 / SECONDS
        self.assertLess(abs(offer["qualities"][0]["bitrate"] - actual), actual * 0.5)

    def test_truncated_video_is_caught_even_with_long_subtitles(self) -> None:
        video = Path(self.folder.name) / "short.mkv"
        subtitles = Path(self.folder.name) / "long.srt"
        subtitles.write_text("1\n00:00:01,000 --> 00:10:00,000\nHi\n")
        subprocess.run(["ffmpeg", "-v", "error", "-i", str(Path(self.media.name) / "v/seg-0.ts"), "-i", str(subtitles),
                        "-c:v", "copy", str(video)], check=True)
        self.assertLess(worker.media_duration(video), 5)

    def test_files_outside_downloads_cannot_be_opened(self) -> None:
        with self.assertRaises(worker.HTTPException):
            self.manager.open_path("/etc/hosts", "reveal")


if __name__ == "__main__":
    unittest.main()
