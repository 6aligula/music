import json
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import quote, unquote, urlsplit


def parse_byte_range(value: str, size: int) -> tuple[int, int]:
    if not value.startswith("bytes=") or "," in value or size <= 0:
        raise ValueError("invalid range")
    start_text, end_text = value[6:].split("-", 1)
    if not start_text:
        length = int(end_text)
        if length <= 0:
            raise ValueError("invalid range")
        return max(0, size - length), size - 1
    start = int(start_text)
    end = int(end_text) if end_text else size - 1
    if start < 0 or start >= size or end < start:
        raise ValueError("invalid range")
    return start, min(end, size - 1)


def scan_tracks(music_dir: Path) -> list[dict]:
    tracks = []
    for path in music_dir.iterdir():
        if path.is_file() and path.suffix.lower() == ".mp3":
            tracks.append(
                {
                    "title": path.stem,
                    "filename": path.name,
                    "url": f"/media/{quote(path.name)}",
                    "bytes": path.stat().st_size,
                }
            )
    return sorted(tracks, key=lambda track: track["title"].casefold())


class MusicHandler(SimpleHTTPRequestHandler):
    def __init__(self, *args, music_dir: Path, static_dir: Path, **kwargs):
        self.music_dir = music_dir
        super().__init__(*args, directory=str(static_dir), **kwargs)

    def serve_media(self, filename: str):
        music_root = self.music_dir.resolve()
        candidate = (music_root / filename).resolve()
        if candidate.parent != music_root or candidate.suffix.lower() != ".mp3" or not candidate.is_file():
            self.send_error(404, "Track not found")
            return

        size = candidate.stat().st_size
        range_header = self.headers.get("Range")
        try:
            start, end = parse_byte_range(range_header, size) if range_header else (0, size - 1)
        except (ValueError, TypeError):
            self.send_response(416)
            self.send_header("Content-Range", f"bytes */{size}")
            self.end_headers()
            return

        length = end - start + 1
        self.send_response(206 if range_header else 200)
        self.send_header("Content-Type", "audio/mpeg")
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(length))
        if range_header:
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        self.end_headers()
        with candidate.open("rb") as audio:
            audio.seek(start)
            self.wfile.write(audio.read(length))

    def do_GET(self):
        path = urlsplit(self.path).path
        if path.startswith("/media/"):
            self.serve_media(unquote(path.removeprefix("/media/")))
            return
        if path == "/health":
            payload = {"status": "ok"}
        elif self.path == "/api/tracks":
            tracks = scan_tracks(self.music_dir)
            payload = {"count": len(tracks), "tracks": tracks}
        else:
            super().do_GET()
            return
        body = json.dumps(payload, ensure_ascii=False).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def make_server(host: str, port: int, music_dir: Path, static_dir: Path) -> ThreadingHTTPServer:
    handler = partial(MusicHandler, music_dir=music_dir, static_dir=static_dir)
    return ThreadingHTTPServer((host, port), handler)
