from __future__ import annotations

from pathlib import Path

from mobile_worker.library import MetadataCache, LibraryService, build_media_tree


def test_build_media_tree_preserves_folder_structure(tmp_path: Path) -> None:
    season_dir = tmp_path / "Дом дракона" / "Season 01"
    season_dir.mkdir(parents=True)
    movie_dir = tmp_path / "Фильм (2026)"
    movie_dir.mkdir()

    (season_dir / "Дом дракона - S01E01.mkv").write_bytes(b"episode")
    (season_dir / "Дом дракона - S01E01.mkv.ffmpeg.log").write_text("ignore me", encoding="utf-8")
    (movie_dir / "Фильм (2026).mkv").write_bytes(b"movie")

    snapshot = build_media_tree(tmp_path)

    assert snapshot.tree["display_name"] == tmp_path.name
    assert len(snapshot.tree["children"]) == 2
    show_folder = snapshot.tree["children"][0]
    assert show_folder["type"] == "folder"
    season_folder = show_folder["children"][0]
    assert season_folder["display_name"] == "Season 01"
    assert season_folder["children"][0]["display_name"] == "Дом дракона - S01E01"
    assert all(not item.relative_path.endswith(".ffmpeg.log") for item in snapshot.items.values())


def test_library_item_detail_uses_cache(tmp_path: Path) -> None:
    file_path = tmp_path / "Movie.mkv"
    file_path.write_bytes(b"content")

    calls: list[Path] = []

    def fake_probe(path: Path) -> dict[str, object]:
        calls.append(path)
        return {"container": "matroska"}

    service = LibraryService(tmp_path, MetadataCache(tmp_path / "cache.json", probe_func=fake_probe))
    item_id = next(iter(service.refresh().items))

    assert service.item_detail(item_id)["metadata"]["container"] == "matroska"
    assert service.item_detail(item_id)["metadata"]["container"] == "matroska"
    assert len(calls) == 1
