"""A tiny local stand-in for the video CDN: real HLS made with ffmpeg."""

from __future__ import annotations

import http.server
import subprocess
import threading
from pathlib import Path

SECONDS = 24
MASTER = """#EXTM3U
#EXT-X-MEDIA:TYPE=SUBTITLES,GROUP-ID="sub",NAME="RUS #01 Forced",LANGUAGE="rus",FORCED=YES,URI="/s/index.m3u8"
#EXT-X-MEDIA:TYPE=SUBTITLES,GROUP-ID="sub",NAME="ENG #02",LANGUAGE="eng",URI="/s/index.m3u8"
#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="audio1080",NAME="01. Дубляж. Студия (RUS)",LANGUAGE="rus",DEFAULT=YES,URI="/a1/index.m3u8"
#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="audio1080",NAME="02. Оригинал (ENG)",LANGUAGE="eng",DEFAULT=NO,URI="/a2/index.m3u8"
#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="audio480",NAME="01. Дубляж. Студия (RUS)",LANGUAGE="rus",DEFAULT=YES,URI="/a1/index.m3u8"
#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="audio480",NAME="02. Оригинал (ENG)",LANGUAGE="eng",DEFAULT=NO,URI="/a2/index.m3u8"
#EXT-X-STREAM-INF:BANDWIDTH=3098639,RESOLUTION=1920x696,CODECS="avc1.640028,mp4a.40.2",AUDIO="audio1080",SUBTITLES="sub"
/v/index.m3u8
#EXT-X-I-FRAME-STREAM-INF:BANDWIDTH=387329,RESOLUTION=1920x696,URI="/v/iframes.m3u8"
#EXT-X-STREAM-INF:BANDWIDTH=733518,RESOLUTION=720x262,CODECS="avc1.640028,mp4a.40.2",AUDIO="audio480",SUBTITLES="sub"
/v/index.m3u8
"""


def build_stream(root: Path) -> None:
    def ffmpeg(*arguments: str) -> None:
        subprocess.run(["ffmpeg", "-v", "error", "-y", *arguments], check=True)

    hls = ["-f", "hls", "-hls_time", "2", "-hls_playlist_type", "vod", "-hls_segment_filename"]
    for name in ("v", "a1", "a2", "s"):
        (root / name).mkdir(parents=True, exist_ok=True)
    ffmpeg("-f", "lavfi", "-i", f"testsrc2=s=192x108:r=24:d={SECONDS}", "-c:v", "libx264", "-preset", "ultrafast",
           "-g", "48", *hls, str(root / "v/seg-%d.ts"), str(root / "v/index.m3u8"))
    for name, tone in (("a1", 300), ("a2", 900)):
        ffmpeg("-f", "lavfi", "-i", f"sine=f={tone}:d={SECONDS}", "-c:a", "aac",
               *hls, str(root / name / "seg-%d.ts"), str(root / name / "index.m3u8"))
    (root / "s/seg-1.vtt").write_text("WEBVTT\n\n1\n00:00:05.000 --> 00:00:07.000\nHello there\n")
    (root / "s/index.m3u8").write_text(
        f"#EXTM3U\n#EXT-X-TARGETDURATION:{SECONDS}\n#EXTINF:{SECONDS}.0,\nseg-1.vtt\n#EXT-X-ENDLIST\n"
    )
    (root / "master.m3u8").write_text(MASTER, encoding="utf-8")


class StreamServer:
    """Serves the stream and can be told to misbehave."""

    def __init__(self, root: Path) -> None:
        self.hits: list[str] = []
        self.expired_tokens: set[str] = set()
        self.expire_after: dict[str, int] = {}
        self.fail_once: set[str] = set()
        self.delay = 0.0
        outer = self

        class Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def do_HEAD(self) -> None:
                self.do_GET()

            def do_GET(self) -> None:
                # Like the real CDN, a token leads the path: /<token>/v/index.m3u8
                _, token, rest = self.path.split("/", 2)
                if self.command == "GET":
                    outer.hits.append(rest)
                if token in outer.expire_after and "seg-" in rest:
                    outer.expire_after[token] -= 1
                    if outer.expire_after[token] < 0:
                        outer.expired_tokens.add(token)
                if token in outer.expired_tokens:
                    return self.reply(403, b"expired")
                if rest in outer.fail_once:
                    outer.fail_once.discard(rest)
                    return self.reply(502, b"hiccup")
                if outer.delay and "seg-" in rest:
                    threading.Event().wait(outer.delay)
                path = root / rest
                if not path.is_file():
                    return self.reply(404, b"missing")
                body = path.read_bytes()
                if rest == "master.m3u8":
                    body = body.replace(b'URI="/', f'URI="/{token}/'.encode()).replace(b"\n/v/", f"\n/{token}/v/".encode())
                return self.reply(200, body)

            def reply(self, status: int, body: bytes) -> None:
                self.send_response(status)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                if self.command == "HEAD":
                    return
                try:
                    self.wfile.write(body)
                except OSError:
                    pass

            def log_message(self, *_: object) -> None:
                pass

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        self.base = f"http://127.0.0.1:{self.server.server_port}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def url(self, token: str = "t1") -> str:
        return f"{self.base}/{token}/master.m3u8"

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()
