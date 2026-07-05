#!/usr/bin/env python3

from __future__ import annotations

import argparse
import html
import re
import shutil
import subprocess
import sys
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from html.parser import HTMLParser
from pathlib import Path
from typing import Iterable


MEDIA_EXTENSIONS = {".m3u8", ".mp4", ".webm", ".mov"}
DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0 Safari/537.36"
)
MAX_RESOLVE_DEPTH = 4


@dataclass
class HtmlLinks:
    media: list[str] = field(default_factory=list)
    iframes: list[str] = field(default_factory=list)


@dataclass
class ResolveContext:
    server: int
    referer: str | None
    user_agent: str
    trace: list[str] = field(default_factory=list)
    last_player_url: str | None = None
    visited: set[str] = field(default_factory=set)


@dataclass
class ResolvedMedia:
    media_url: str
    referer: str | None
    source: str
    trace: list[str]


class LinkParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.links = HtmlLinks()

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attr_map = {key.lower(): value for key, value in attrs if value}
        tag_name = tag.lower()
        if tag_name in {"video", "source"} and attr_map.get("src"):
            self.links.media.append(attr_map["src"] or "")
        if tag_name == "iframe" and attr_map.get("src"):
            self.links.iframes.append(attr_map["src"] or "")


def is_http_url(value: str) -> bool:
    return bool(re.match(r"^https?://", value, re.IGNORECASE))


def is_file_url(value: str) -> bool:
    return value.lower().startswith("file://")


def media_extension(value: str) -> str | None:
    parsed = urllib.parse.urlparse(value)
    suffix = Path(parsed.path).suffix.lower()
    return suffix if suffix in MEDIA_EXTENSIONS else None


def is_media_url(value: str) -> bool:
    return media_extension(value) is not None


def clean_url(value: str) -> str:
    return html.unescape(value.strip().replace("\\/", "/"))


def sanitize_file_name(value: str) -> str:
    cleaned = re.sub(r'[<>:"/\\|?*\x00-\x1F]', " ", value)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    return (cleaned[:180] or "video").strip()


def origin_from_url(value: str | None) -> str | None:
    if not value or not is_http_url(value):
        return None
    parsed = urllib.parse.urlparse(value)
    if not parsed.scheme or not parsed.netloc:
        return None
    return f"{parsed.scheme}://{parsed.netloc}"


def headers_for_request(referer: str | None, user_agent: str) -> dict[str, str]:
    headers = {
        "User-Agent": user_agent,
        "Accept": "*/*",
    }
    if referer:
        headers["Referer"] = referer
    origin = origin_from_url(referer)
    if origin:
        headers["Origin"] = origin
    return headers


def ffmpeg_headers_block(referer: str | None, user_agent: str) -> str:
    headers = headers_for_request(referer, user_agent)
    order = ["User-Agent", "Referer", "Origin", "Accept"]
    lines = [f"{key}: {headers[key]}" for key in order if key in headers]
    return "\r\n".join(lines) + "\r\n"


def read_text_source(source: str, context: ResolveContext) -> tuple[str, str]:
    if is_http_url(source):
        request = urllib.request.Request(source, headers=headers_for_request(context.referer, context.user_agent))
        with urllib.request.urlopen(request, timeout=20) as response:
            content_type = response.headers.get("Content-Type", "")
            raw = response.read()
        if "text" not in content_type and "html" not in content_type and b"<html" not in raw[:1000].lower():
            raise RuntimeError(f"URL does not look like static HTML: {source}")
        return raw.decode("utf-8", errors="replace"), source

    if is_file_url(source):
        path = Path(urllib.request.url2pathname(urllib.parse.urlparse(source).path))
    else:
        path = Path(source).expanduser()

    if not path.exists():
        raise RuntimeError(f"File does not exist: {path}")
    return path.read_text("utf-8", errors="replace"), str(path.resolve())


def base_dir_for_source(source: str) -> Path | None:
    if is_http_url(source):
        return None
    if is_file_url(source):
        return Path(urllib.request.url2pathname(urllib.parse.urlparse(source).path)).parent
    return Path(source).expanduser().resolve().parent


def resolve_reference(ref: str, source: str) -> str:
    cleaned = clean_url(ref)
    if is_http_url(cleaned) or is_file_url(cleaned):
        return cleaned
    if is_http_url(source):
        return urllib.parse.urljoin(source, cleaned)

    base_dir = base_dir_for_source(source)
    if base_dir is None:
        return cleaned
    candidate = (base_dir / cleaned).resolve()
    if candidate.exists():
        return str(candidate)

    parts = Path(cleaned).parts
    if parts and parts[0] == base_dir.name and len(parts) > 1:
        saved_page_candidate = (base_dir / Path(*parts[1:])).resolve()
        if saved_page_candidate.exists():
            return str(saved_page_candidate)

    return str(candidate)


def extract_saved_from_url(text: str) -> str | None:
    match = re.search(r"saved from url=\(\d+\)(.*?)\s*-->", text, re.IGNORECASE | re.DOTALL)
    if not match:
        return None
    value = clean_url(match.group(1))
    return value if is_http_url(value) else None


def extract_script_media_urls(text: str) -> list[str]:
    normalized = clean_url(text)
    pattern = re.compile(
        r"https?://[^\s\"'<>]+?\.(?:m3u8|mp4|webm|mov)(?:\?[^\s\"'<>]*)?",
        re.IGNORECASE,
    )
    return [clean_url(match.group(0)) for match in pattern.finditer(normalized)]


def extract_html_links(text: str) -> HtmlLinks:
    parser = LinkParser()
    parser.feed(text)
    parser.links.media.extend(extract_script_media_urls(text))
    parser.links.media = unique(parser.links.media)
    parser.links.iframes = unique(parser.links.iframes)
    return parser.links


def unique(values: Iterable[str]) -> list[str]:
    seen: set[str] = set()
    result: list[str] = []
    for raw in values:
        value = clean_url(raw)
        if not value or value in seen:
            continue
        seen.add(value)
        result.append(value)
    return result


def summarize_exception(exc: Exception) -> str:
    return str(exc).splitlines()[0] if str(exc).strip() else exc.__class__.__name__


def parse_mockup_player_url(text: str, source: str, server: int) -> str | None:
    if "serverPatterns" not in text or "getPlayerUrl" not in text:
        return None

    effective_url = source if is_http_url(source) else extract_saved_from_url(text)
    if not effective_url:
        return None

    params = urllib.parse.parse_qs(urllib.parse.urlparse(effective_url).query)
    item_id = first_param(params, "id")
    if not item_id:
        return None

    item_type = first_param(params, "type") or "movie"
    season = first_param(params, "season") or "1"
    episode = first_param(params, "episode") or "1"

    pattern = re.compile(
        rf"{server}\s*:\s*\{{\s*movie\s*:\s*['\"]([^'\"]+)['\"]\s*,\s*tv\s*:\s*['\"]([^'\"]+)['\"]",
        re.IGNORECASE | re.DOTALL,
    )
    match = pattern.search(text)
    if not match:
        return None

    movie_base, tv_base = match.groups()
    if item_type == "movie":
        player_url = urllib.parse.urljoin(effective_url, movie_base + item_id)
    else:
        player_url = urllib.parse.urljoin(effective_url, f"{tv_base}{item_id}/{season}/{episode}")

    if server == 1:
        separator = "&" if "?" in player_url else "?"
        player_url = f"{player_url}{separator}autoPlay=true"

    return player_url


def first_param(params: dict[str, list[str]], key: str) -> str | None:
    values = params.get(key) or []
    return values[0] if values else None


def resolve_media(input_value: str, context: ResolveContext, depth: int = 0) -> ResolvedMedia:
    source = clean_url(input_value)
    if depth > MAX_RESOLVE_DEPTH:
        raise RuntimeError(f"Reached maximum iframe depth while resolving: {source}")

    if is_media_url(source):
        context.trace.append(f"media: {source}")
        return ResolvedMedia(
            media_url=source,
            referer=context.referer,
            source=source,
            trace=list(context.trace),
        )

    visit_key = source
    if visit_key in context.visited:
        raise RuntimeError(f"Already visited this source while resolving: {source}")
    context.visited.add(visit_key)

    text, resolved_source = read_text_source(source, context)
    context.trace.append(f"html: {resolved_source}")
    page_referer = context.referer or extract_saved_from_url(text) or (resolved_source if is_http_url(resolved_source) else None)

    links = extract_html_links(text)
    for media in links.media:
        media_url = resolve_reference(media, resolved_source)
        if is_media_url(media_url):
            context.trace.append(f"found media in HTML: {media_url}")
            return ResolvedMedia(
                media_url=media_url,
                referer=page_referer,
                source=resolved_source,
                trace=list(context.trace),
            )

    mockup_player_url = parse_mockup_player_url(text, resolved_source, context.server)
    if mockup_player_url:
        context.last_player_url = mockup_player_url
        context.trace.append(f"mockup server {context.server}: {mockup_player_url}")

    # Saved pages often contain a local snapshot of the iframe. Scan it first.
    for iframe in links.iframes:
        iframe_source = resolve_reference(iframe, resolved_source)
        if is_http_url(iframe_source):
            continue
        try:
            child_context = ResolveContext(
                server=context.server,
                referer=page_referer,
                user_agent=context.user_agent,
                trace=list(context.trace) + [f"iframe snapshot: {iframe_source}"],
                last_player_url=context.last_player_url,
                visited=set(context.visited),
            )
            return resolve_media(iframe_source, child_context, depth + 1)
        except Exception as exc:
            context.last_player_url = child_context.last_player_url or context.last_player_url
            context.trace.append(f"iframe snapshot had no media: {iframe_source} ({summarize_exception(exc)})")

    if mockup_player_url:
        try:
            child_context = ResolveContext(
                server=context.server,
                referer=page_referer,
                user_agent=context.user_agent,
                trace=list(context.trace),
                last_player_url=mockup_player_url,
                visited=set(context.visited),
            )
            return resolve_media(mockup_player_url, child_context, depth + 1)
        except Exception as exc:
            context.last_player_url = child_context.last_player_url or context.last_player_url
            context.trace.append(f"mockup player had no static media: {mockup_player_url} ({summarize_exception(exc)})")

    for iframe in links.iframes:
        iframe_source = resolve_reference(iframe, resolved_source)
        if not is_http_url(iframe_source):
            continue
        context.last_player_url = iframe_source
        try:
            child_context = ResolveContext(
                server=context.server,
                referer=page_referer,
                user_agent=context.user_agent,
                trace=list(context.trace) + [f"iframe: {iframe_source}"],
                last_player_url=iframe_source,
                visited=set(context.visited),
            )
            return resolve_media(iframe_source, child_context, depth + 1)
        except Exception as exc:
            context.last_player_url = child_context.last_player_url or context.last_player_url
            context.trace.append(f"iframe had no static media: {iframe_source} ({summarize_exception(exc)})")

    detail = context.last_player_url or resolved_source
    trace = "\n".join(f"  - {line}" for line in context.trace)
    raise RuntimeError(
        "Static parsing did not find a direct downloadable media URL.\n"
        f"Resolved player/page: {detail}\n"
        "If this player creates the media URL only at runtime, pass the authorized .m3u8/.mp4 URL directly.\n"
        f"Resolver trace:\n{trace}"
    )


def default_output_name(media_url: str) -> str:
    parsed = urllib.parse.urlparse(media_url)
    suffix = media_extension(media_url) or ".mkv"
    stem = sanitize_file_name(Path(parsed.path).stem or urllib.parse.urlparse(media_url).netloc or "video")
    if suffix == ".m3u8":
        suffix = ".mkv"
    return f"{stem}{suffix}"


def resolve_output_path(media_url: str, output: str | None, overwrite: bool) -> Path:
    if output:
        path = Path(output).expanduser()
    else:
        path = Path(default_output_name(media_url))

    if not path.is_absolute():
        path = Path.cwd() / path
    path = path.resolve()

    if path.exists() and not overwrite:
        raise RuntimeError(f"Output already exists: {path}. Use --overwrite to replace it.")
    path.parent.mkdir(parents=True, exist_ok=True)
    return path


def build_ffmpeg_args(media_url: str, output_path: Path, referer: str | None, user_agent: str) -> list[str]:
    args = ["ffmpeg", "-hide_banner", "-loglevel", "info", "-y"]
    if is_http_url(media_url):
        args.extend(["-headers", ffmpeg_headers_block(referer, user_agent)])
    args.extend(["-i", media_url, "-map", "0:v:0", "-map", "0:a:0?", "-c", "copy", "-dn", str(output_path)])
    return args


def download_media(media: ResolvedMedia, output_path: Path, user_agent: str) -> None:
    if shutil.which("ffmpeg") is None:
        raise RuntimeError("ffmpeg was not found in PATH. Install ffmpeg and try again.")

    log_path = output_path.with_suffix(output_path.suffix + ".ffmpeg.log")
    args = build_ffmpeg_args(media.media_url, output_path, media.referer, user_agent)
    print(f"Media URL: {media.media_url}")
    if media.referer:
        print(f"Referer: {media.referer}")
    print(f"Output: {output_path}")
    print(f"Log: {log_path}")

    with log_path.open("w", encoding="utf-8") as log_file:
        process = subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        assert process.stdout is not None
        for line in process.stdout:
            log_file.write(line)
            log_file.flush()
            if "time=" in line or "Duration:" in line:
                print(line.rstrip())
        return_code = process.wait()

    if return_code != 0:
        if output_path.exists():
            output_path.unlink()
        raise RuntimeError(f"ffmpeg exited with code {return_code}. See log: {log_path}")

    if not output_path.exists() or output_path.stat().st_size == 0:
        if output_path.exists():
            output_path.unlink()
        raise RuntimeError(f"ffmpeg finished but did not create a non-empty output. See log: {log_path}")


def parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Resolve a static player page or direct media URL and download it with ffmpeg."
    )
    parser.add_argument("player_or_media", help="Local HTML file, player page URL, or direct .m3u8/.mp4/.webm/.mov URL.")
    parser.add_argument("--output", help="Output filename or path. Defaults to the media URL filename in the current folder.")
    parser.add_argument("--server", type=int, choices=range(1, 7), default=1, help="Mockup server number to resolve. Default: 1.")
    parser.add_argument("--referer", help="Referer header to pass to fetched pages and ffmpeg.")
    parser.add_argument("--user-agent", default=DEFAULT_USER_AGENT, help="User-Agent header to pass to fetched pages and ffmpeg.")
    parser.add_argument("--overwrite", action="store_true", help="Replace the output file if it already exists.")
    return parser.parse_args(argv)


def main() -> int:
    args = parse_args(sys.argv[1:])
    context = ResolveContext(server=args.server, referer=args.referer, user_agent=args.user_agent)

    try:
        media = resolve_media(args.player_or_media, context)
        output_path = resolve_output_path(media.media_url, args.output, args.overwrite)
        download_media(media, output_path, args.user_agent)
        print(f"Done: {output_path}")
        return 0
    except KeyboardInterrupt:
        print("Stopped.", file=sys.stderr)
        return 130
    except Exception as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
