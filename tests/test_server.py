import json
import tempfile
import threading
import unittest
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from app.server import make_server, parse_byte_range, scan_tracks


class ScanTracksTests(unittest.TestCase):
    def test_returns_only_mp3_files_sorted_with_public_urls(self):
        with tempfile.TemporaryDirectory() as tmp:
            music = Path(tmp)
            (music / "Zeta.mp3").write_bytes(b"z")
            (music / "alfa.MP3").write_bytes(b"a")
            (music / "notas.txt").write_text("ignorar")

            self.assertEqual(
                scan_tracks(music),
                [
                    {"title": "alfa", "filename": "alfa.MP3", "url": "/media/alfa.MP3", "bytes": 1},
                    {"title": "Zeta", "filename": "Zeta.mp3", "url": "/media/Zeta.mp3", "bytes": 1},
                ],
            )


class ByteRangeTests(unittest.TestCase):
    def test_parses_open_and_closed_ranges(self):
        self.assertEqual(parse_byte_range("bytes=2-5", 10), (2, 5))
        self.assertEqual(parse_byte_range("bytes=7-", 10), (7, 9))
        self.assertEqual(parse_byte_range("bytes=-3", 10), (7, 9))


class StaticAssetTests(unittest.TestCase):
    def test_hidden_player_has_an_explicit_display_rule(self):
        css = Path("app/static/styles.css").read_text()
        self.assertIn(".player[hidden] { display: none; }", css)


class HttpServerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.music = root / "music"
        self.static = root / "static"
        self.music.mkdir()
        self.static.mkdir()
        (self.static / "index.html").write_text("<h1>El Más Arrecho</h1>")
        self.server = make_server("127.0.0.1", 0, self.music, self.static)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.base = f"http://127.0.0.1:{self.server.server_port}"

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.tmp.cleanup()

    def test_health_endpoint_reports_ready(self):
        with urlopen(f"{self.base}/health") as response:
            self.assertEqual(response.status, 200)
            self.assertEqual(json.load(response), {"status": "ok"})

    def test_tracks_endpoint_lists_current_library(self):
        (self.music / "Mi canción.mp3").write_bytes(b"audio")
        with urlopen(f"{self.base}/api/tracks") as response:
            payload = json.load(response)
        self.assertEqual(payload["count"], 1)
        self.assertEqual(payload["tracks"][0]["title"], "Mi canción")
        self.assertEqual(payload["tracks"][0]["url"], "/media/Mi%20canci%C3%B3n.mp3")

    def test_media_endpoint_supports_audio_byte_ranges(self):
        (self.music / "tema.mp3").write_bytes(b"0123456789")
        request = Request(f"{self.base}/media/tema.mp3", headers={"Range": "bytes=2-5"})
        with urlopen(request) as response:
            self.assertEqual(response.status, 206)
            self.assertEqual(response.headers["Content-Range"], "bytes 2-5/10")
            self.assertEqual(response.read(), b"2345")


if __name__ == "__main__":
    unittest.main()
