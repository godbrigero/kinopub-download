"""HLS playlist parsing and track selection. No I/O lives here."""

from __future__ import annotations

import re
import urllib.parse
from dataclasses import dataclass, field
from pathlib import PurePosixPath

ATTRIBUTE_PATTERN = re.compile(r'([A-Z0-9-]+)=("[^"]*"|[^,]*)')
TRACK_NUMBER_PATTERN = re.compile(r"^\s*\d+[.)]\s*")
ORIGINAL_PATTERN = re.compile(r"оригинал|original", re.IGNORECASE)
# (quality, minimum width, minimum height). Widescreen films are cropped, so
# 1920x696 is still "1080p"; 4:3 shows are narrow, so 1440x1080 is as well.
QUALITY_STEPS = ((2160, 3200, 1700), (1440, 2300, 1300), (1080, 1700, 900), (720, 1100, 620))
LOWEST_QUALITY = 480
SEGMENT_SUFFIXES = {".ts", ".m4s", ".mp4", ".aac", ".vtt"}
DEFAULT_AUDIO_BANDWIDTH = 256_000


class PlaylistError(Exception):
    """The playlist cannot be used for a download."""


@dataclass(frozen=True)
class Variant:
    uri: str
    width: int = 0
    height: int = 0
    bandwidth: int = 0
    codecs: str = ""
    audio_group: str = ""

    @property
    def quality(self) -> int:
        for quality, width, height in QUALITY_STEPS:
            if self.width >= width or self.height >= height:
                return quality
        return LOWEST_QUALITY


@dataclass(frozen=True)
class Track:
    name: str
    language: str
    uri: str
    group: str = ""
    forced: bool = False
    default: bool = False

    @property
    def label(self) -> str:
        """Name without its position, which differs between episodes."""
        return TRACK_NUMBER_PATTERN.sub("", self.name).strip() or self.language or "Audio"

    @property
    def style(self) -> str:
        """Leading word of the label: dub, voice-over, original..."""
        return self.label.split(".")[0].split("(")[0].strip().lower()

    @property
    def studio(self) -> str:
        """Who made the track, e.g. "lostfilm" in "Многоголосый. LostFilm (RUS)"."""
        return self.label.partition(".")[2].split("(")[0].strip().lower()


@dataclass
class Master:
    variants: list[Variant] = field(default_factory=list)
    audio: list[Track] = field(default_factory=list)
    subtitles: list[Track] = field(default_factory=list)

    def qualities(self) -> list[Variant]:
        """Best variant of each quality, highest first."""
        best: dict[int, Variant] = {}
        for variant in self.variants:
            current = best.get(variant.quality)
            if current is None or variant.bandwidth > current.bandwidth:
                best[variant.quality] = variant
        return [best[quality] for quality in sorted(best, reverse=True)]

    def audio_for(self, variant: Variant) -> list[Track]:
        return [track for track in self.audio if track.group == variant.audio_group and track.uri]


@dataclass(frozen=True)
class Segment:
    uri: str
    duration: float
    file_name: str


@dataclass
class MediaPlaylist:
    segments: list[Segment]
    init: Segment | None
    local_text: str

    @property
    def duration(self) -> float:
        return sum(segment.duration for segment in self.segments)


def parse_attributes(line: str) -> dict[str, str]:
    _, _, raw = line.partition(":")
    return {key: value.strip().strip('"') for key, value in ATTRIBUTE_PATTERN.findall(raw)}


def to_int(value: str | None) -> int:
    try:
        return int(value or 0)
    except ValueError:
        return 0


def absolute_uri(base_url: str, uri: str) -> str:
    resolved = urllib.parse.urljoin(base_url, uri.strip())
    if not resolved.lower().startswith(("https://", "http://")):
        raise PlaylistError("The playlist points at something that is not a web address.")
    return resolved


def parse_master(text: str, base_url: str) -> Master:
    if not text.lstrip("\ufeff \r\n").startswith("#EXTM3U"):
        raise PlaylistError("The site did not return a stream playlist.")
    if "#EXTINF" in text:
        return Master(variants=[Variant(uri=base_url)])

    master = Master()
    pending: dict[str, str] | None = None
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if line.startswith("#EXT-X-MEDIA:"):
            attrs = parse_attributes(line)
            track = Track(
                name=attrs.get("NAME", ""),
                language=attrs.get("LANGUAGE", "").lower(),
                uri=absolute_uri(base_url, attrs["URI"]) if attrs.get("URI") else "",
                group=attrs.get("GROUP-ID", ""),
                forced=attrs.get("FORCED") == "YES" or "forced" in attrs.get("NAME", "").lower(),
                default=attrs.get("DEFAULT") == "YES",
            )
            if attrs.get("TYPE") == "AUDIO":
                master.audio.append(track)
            elif attrs.get("TYPE") == "SUBTITLES" and track.uri:
                master.subtitles.append(track)
        elif line.startswith("#EXT-X-STREAM-INF:"):
            pending = parse_attributes(line)
        elif line and not line.startswith("#") and pending is not None:
            width, _, height = pending.get("RESOLUTION", "").partition("x")
            master.variants.append(
                Variant(
                    uri=absolute_uri(base_url, line),
                    width=to_int(width),
                    height=to_int(height),
                    bandwidth=to_int(pending.get("BANDWIDTH")),
                    codecs=pending.get("CODECS", ""),
                    audio_group=pending.get("AUDIO", ""),
                )
            )
            pending = None
    if not master.variants:
        raise PlaylistError("The stream playlist has no video in it.")
    return master


def parse_media(text: str, base_url: str) -> MediaPlaylist:
    """Parse a media playlist and build a copy that points at local files."""
    segments: list[Segment] = []
    init: Segment | None = None
    local_lines: list[str] = []
    duration = 0.0

    def file_name(uri: str, stem: str) -> str:
        suffix = PurePosixPath(urllib.parse.urlparse(uri).path).suffix.lower()
        return stem + (suffix if suffix in SEGMENT_SUFFIXES else ".ts")

    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if line.startswith("#EXT-X-BYTERANGE") or (line.startswith("#EXT-X-MAP") and "BYTERANGE" in line):
            raise PlaylistError("This stream uses byte ranges, which are not supported.")
        if line.startswith("#EXT-X-MAP:"):
            uri = absolute_uri(base_url, parse_attributes(line).get("URI", ""))
            if init is not None and init.uri != uri:
                raise PlaylistError("This stream changes format midway, which is not supported.")
            init = Segment(uri, 0.0, file_name(uri, "init"))
            local_lines.append(f'#EXT-X-MAP:URI="{init.file_name}"')
        elif line.startswith("#EXT-X-KEY:") and parse_attributes(line).get("URI"):
            key_uri = parse_attributes(line)["URI"]
            local_lines.append(line.replace(key_uri, absolute_uri(base_url, key_uri)))
        elif line.startswith("#"):
            if line.startswith("#EXTINF:"):
                duration = float(re.match(r"#EXTINF:\s*([\d.]*)", line).group(1) or 0)
            local_lines.append(line)
        else:
            uri = absolute_uri(base_url, line)
            segment = Segment(uri, duration, file_name(uri, f"{len(segments):05d}"))
            segments.append(segment)
            local_lines.append(segment.file_name)
            duration = 0.0

    if not segments:
        raise PlaylistError("The stream playlist is empty.")
    if "#EXT-X-ENDLIST" not in local_lines:
        local_lines.append("#EXT-X-ENDLIST")
    return MediaPlaylist(segments, init, "\n".join(local_lines) + "\n")


def select_variant(master: Master, quality: int | None) -> Variant:
    """Best variant that does not exceed the wanted quality."""
    options = master.qualities()
    if quality is None:
        return options[0]
    return next((variant for variant in options if variant.quality <= quality), options[-1])


def language_of(label: str) -> str:
    match = re.search(r"\(([A-Za-z]{3})\)", label)
    return match.group(1).lower() if match else ""


def select_audio(master: Master, variant: Variant, wanted: list[str]) -> tuple[list[Track], list[str]]:
    """Resolve wanted labels to tracks. Returns tracks and notes on substitutions."""
    tracks = master.audio_for(variant)
    if not tracks:
        return [], []

    default = next((track for track in tracks if track.default), tracks[0])
    original = next((track for track in tracks if ORIGINAL_PATTERN.search(track.name)), None)
    if not wanted:
        return [original or default], []

    chosen: list[Track] = []
    notes: list[str] = []
    for raw_label in wanted:
        label = TRACK_NUMBER_PATTERN.sub("", raw_label).strip()
        probe = Track(name=label, language=language_of(label), uri="")
        same_language = [track for track in tracks if probe.language and track.language == probe.language]
        match = (
            next((track for track in tracks if track.label.lower() == label.lower()), None)
            or next((track for track in same_language if probe.studio and track.studio == probe.studio), None)
            or next((track for track in same_language if track.style == probe.style), None)
            or (original if ORIGINAL_PATTERN.search(label) else None)
            or next(iter(same_language), None)
            or default
        )
        if match.label.lower() != label.lower():
            notes.append(f"“{label}” is not available here, used “{match.label}” instead.")
        if match not in chosen:
            chosen.append(match)
    return chosen, notes


def select_subtitles(master: Master, languages: list[str]) -> list[Track]:
    wanted = [language.lower() for language in languages]
    tracks = [track for track in master.subtitles if track.language in wanted]
    return sorted(tracks, key=lambda track: wanted.index(track.language))
