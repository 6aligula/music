import io
import json
import tempfile
import threading
import time
import unittest
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from app.server import (
    CobaltImporter,
    ImportManager,
    make_server,
    parse_byte_range,
    safe_mp3_filename,
    scan_tracks,
    SearchBusyError,
    SearchTimeoutError,
    SearchUpstreamError,
    SlidingWindowRateLimiter,
    validate_source_url,
    YouTubeSearcher,
)


class FakeImportManager:
    def __init__(self):
        self.urls = []

    def submit(self, url):
        self.urls.append(url)
        return {"id": "job-1", "status": "queued"}

    def get(self, job_id):
        return {"id": job_id, "status": "done", "track": {"title": "Tema"}}


class FakeSearcher:
    def __init__(self):
        self.queries = []

    def search(self, query):
        self.queries.append(query)
        return [{
            "id": "abc123",
            "title": "Artista - Tema",
            "channel": "Artista",
            "duration": 185,
            "thumbnail": "https://i.ytimg.com/vi/abc123/hqdefault.jpg",
            "url": "https://www.youtube.com/watch?v=abc123",
        }]


class FakeRateLimiter:
    def __init__(self, allowed=True):
        self.allowed = allowed

    def allow(self, key):
        return self.allowed


class YouTubeSearcherTests(unittest.TestCase):
    def test_returns_normalized_video_results(self):
        payload = {
            "entries": [{
                "id": "abc123",
                "title": "Artista - Tema",
                "channel": "Canal oficial",
                "duration": 185,
                "thumbnails": [{"url": "https://img.example/small.jpg", "width": 120},
                               {"url": "https://img.example/large.jpg", "width": 480}],
                "webpage_url": "https://www.youtube.com/watch?v=abc123",
            }]
        }
        calls = []

        def runner(command, **kwargs):
            calls.append(command)
            return type("Result", (), {"returncode": 0, "stdout": json.dumps(payload), "stderr": ""})()

        results = YouTubeSearcher(runner=runner).search("Rels B")

        self.assertEqual(results, [{
            "id": "abc123",
            "title": "Artista - Tema",
            "channel": "Canal oficial",
            "duration": 185,
            "thumbnail": "https://img.example/large.jpg",
            "url": "https://www.youtube.com/watch?v=abc123",
        }])
        self.assertIn("ytsearch8:Rels B", calls[0])

    def test_rejects_empty_or_excessively_long_queries(self):
        searcher = YouTubeSearcher(runner=lambda *args, **kwargs: None)
        for query in ("", "   ", "x" * 121):
            with self.subTest(query=query), self.assertRaises(ValueError):
                searcher.search(query)

    def test_accepts_results_without_thumbnail_lists(self):
        payload = {"entries": [{"id": "abc123", "title": "Tema", "thumbnails": None}]}

        def runner(*args, **kwargs):
            return type("Result", (), {"returncode": 0, "stdout": json.dumps(payload), "stderr": ""})()

        result = YouTubeSearcher(runner=runner).search("Tema")
        self.assertEqual(result[0]["thumbnail"], "")

    def test_filters_and_normalizes_malformed_result_fields(self):
        payload = {"entries": [
            {"id": None, "title": None},
            {
                "id": "abc123",
                "title": "Tema",
                "duration": {"bad": True},
                "webpage_url": 123,
                "thumbnails": [
                    {"url": "https://img.example/one.jpg", "width": "wide"},
                    {"url": "https://img.example/two.jpg", "width": 320},
                ],
            },
        ]}

        def runner(*args, **kwargs):
            return type("Result", (), {"returncode": 0, "stdout": json.dumps(payload), "stderr": ""})()

        result = YouTubeSearcher(runner=runner).search("Tema")
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0]["duration"], None)
        self.assertEqual(result[0]["thumbnail"], "https://img.example/two.jpg")
        self.assertEqual(result[0]["url"], "https://www.youtube.com/watch?v=abc123")

    def test_handles_non_list_entries_thumbnails_and_infinite_duration(self):
        payloads = [
            {"entries": 7},
            {"entries": [{
                "id": "abc123",
                "title": "Tema",
                "duration": float("inf"),
                "thumbnails": 7,
            }]},
        ]

        def runner(*args, **kwargs):
            payload = payloads.pop(0)
            return type("Result", (), {"returncode": 0, "stdout": json.dumps(payload), "stderr": ""})()

        searcher = YouTubeSearcher(runner=runner)
        self.assertEqual(searcher.search("Primera"), [])
        result = searcher.search("Segunda")
        self.assertEqual(result[0]["thumbnail"], "")
        self.assertEqual(result[0]["duration"], None)

    def test_reuses_recent_search_results(self):
        calls = []
        payload = {"entries": [{"id": "abc123", "title": "Tema"}]}

        def runner(*args, **kwargs):
            calls.append(1)
            return type("Result", (), {"returncode": 0, "stdout": json.dumps(payload), "stderr": ""})()

        searcher = YouTubeSearcher(runner=runner)
        searcher.search("Tema")
        searcher.search(" tema ")
        self.assertEqual(len(calls), 1)

    def test_rejects_search_when_worker_queue_is_full(self):
        class BusySemaphore:
            def acquire(self, blocking):
                self.blocking = blocking
                return False

        semaphore = BusySemaphore()
        searcher = YouTubeSearcher(runner=lambda *args, **kwargs: None, semaphore=semaphore)
        with self.assertRaisesRegex(ValueError, "ocupado"):
            searcher.search("Tema")
        self.assertFalse(semaphore.blocking)

    def test_hides_downloader_error_details(self):
        def runner(*args, **kwargs):
            return type("Result", (), {"returncode": 1, "stdout": "", "stderr": "secret command details"})()

        with self.assertRaisesRegex(ValueError, "No se pudo buscar en YouTube") as caught:
            YouTubeSearcher(runner=runner).search("Tema")
        self.assertNotIn("secret", str(caught.exception))


class SearchRateLimiterTests(unittest.TestCase):
    def test_limits_requests_inside_the_window(self):
        limiter = SlidingWindowRateLimiter(limit=2, window_seconds=60, clock=lambda: 100)
        self.assertTrue(limiter.allow("client"))
        self.assertTrue(limiter.allow("client"))
        self.assertFalse(limiter.allow("client"))

    def test_prunes_expired_clients_and_caps_distinct_keys(self):
        now = [0]
        limiter = SlidingWindowRateLimiter(
            limit=2,
            window_seconds=60,
            max_keys=2,
            clock=lambda: now[0],
        )
        self.assertTrue(limiter.allow("one"))
        self.assertTrue(limiter.allow("two"))
        self.assertFalse(limiter.allow("three"))
        now[0] = 61
        self.assertTrue(limiter.allow("three"))
        self.assertNotIn("one", limiter.hits)
        self.assertNotIn("two", limiter.hits)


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


class SourceUrlTests(unittest.TestCase):
    def test_accepts_only_public_https_urls(self):
        self.assertEqual(validate_source_url("https://example.com/video"), "https://example.com/video")
        for value in ("http://example.com/video", "file:///etc/passwd", "https://localhost/video", "not-a-url"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                validate_source_url(value)


class FilenameTests(unittest.TestCase):
    def test_sanitizes_remote_filename_and_forces_mp3(self):
        self.assertEqual(safe_mp3_filename("../../Tema\x00 raro.webm"), "Tema raro.mp3")


class CobaltImporterTests(unittest.TestCase):
    def test_downloads_tunnel_result_atomically_as_mp3(self):
        class Response(io.BytesIO):
            def __enter__(self):
                return self

            def __exit__(self, *_):
                self.close()

        calls = []

        def opener(request, timeout):
            calls.append((request.full_url, request.data, timeout))
            if request.data is not None:
                return Response(json.dumps({
                    "status": "tunnel",
                    "url": "https://media.example/file",
                    "filename": "Artista - Tema.webm",
                }).encode())
            return Response(b"mp3-data")

        with tempfile.TemporaryDirectory() as tmp:
            result = CobaltImporter("https://cobalt.example/", opener=opener).download(
                "https://video.example/watch/123", Path(tmp)
            )
            self.assertEqual(result["filename"], "Artista - Tema.mp3")
            self.assertEqual((Path(tmp) / result["filename"]).read_bytes(), b"mp3-data")
            self.assertEqual(len(calls), 2)


    def test_falls_back_when_first_instance_fails(self):
        class Response(io.BytesIO):
            def __enter__(self):
                return self

            def __exit__(self, *_):
                self.close()

        def opener(request, timeout):
            if request.full_url == "https://one.example/":
                raise HTTPError(request.full_url, 403, "Forbidden", None, None)
            if request.data is not None:
                return Response(json.dumps({
                    "status": "tunnel",
                    "url": "https://media.example/file",
                    "filename": "Tema.mp3",
                }).encode())
            return Response(b"mp3")

        with tempfile.TemporaryDirectory() as tmp:
            importer = CobaltImporter(
                ["https://one.example/", "https://two.example/"], opener=opener
            )
            result = importer.download("https://video.example/1", Path(tmp))
            self.assertEqual(result["filename"], "Tema.mp3")


    def test_uses_injected_stream_downloader(self):
        class Response(io.BytesIO):
            def __enter__(self):
                return self

            def __exit__(self, *_):
                self.close()

        calls = []

        def opener(request, timeout):
            return Response(json.dumps({
                "status": "tunnel",
                "url": "https://media.example/file",
                "filename": "Tema.mp3",
            }).encode())

        def stream_downloader(url, destination, max_bytes):
            calls.append((url, max_bytes))
            destination.write_bytes(b"audio")
            return 5

        with tempfile.TemporaryDirectory() as tmp:
            importer = CobaltImporter(
                "https://cobalt.example/",
                opener=opener,
                stream_downloader=stream_downloader,
            )
            result = importer.download("https://video.example/1", Path(tmp))
            self.assertEqual(result["bytes"], 5)
            self.assertEqual(calls[0][0], "https://media.example/file")


    def test_uses_injected_api_requester(self):
        calls = []

        def api_requester(endpoint, payload):
            calls.append((endpoint, payload["url"]))
            return {
                "status": "tunnel",
                "url": "https://media.example/file",
                "filename": "Tema.mp3",
            }

        def stream_downloader(url, destination, max_bytes):
            destination.write_bytes(b"audio")
            return 5

        with tempfile.TemporaryDirectory() as tmp:
            importer = CobaltImporter(
                "https://cobalt.example/",
                api_requester=api_requester,
                stream_downloader=stream_downloader,
            )
            importer.download("https://video.example/1", Path(tmp))
            self.assertEqual(calls, [("https://cobalt.example/", "https://video.example/1")])


    def test_retries_instances_after_transient_failure(self):
        attempts = []

        def api_requester(endpoint, payload):
            attempts.append(endpoint)
            if len(attempts) == 1:
                raise ValueError("temporal")
            return {
                "status": "tunnel",
                "url": "https://media.example/file",
                "filename": "Tema.mp3",
            }

        def stream_downloader(url, destination, max_bytes):
            destination.write_bytes(b"audio")
            return 5

        with tempfile.TemporaryDirectory() as tmp:
            importer = CobaltImporter(
                "https://cobalt.example/",
                api_requester=api_requester,
                stream_downloader=stream_downloader,
                attempts=2,
                retry_delay=0,
            )
            importer.download("https://video.example/1", Path(tmp))
            self.assertEqual(len(attempts), 2)


class ImportManagerTests(unittest.TestCase):
    def test_runs_job_and_records_completed_track(self):
        class Importer:
            def download(self, url, music_dir):
                return {"filename": "Tema.mp3", "title": "Tema", "bytes": 8}

        with tempfile.TemporaryDirectory() as tmp:
            manager = ImportManager(Importer(), Path(tmp))
            queued = manager.submit("https://example.com/video")
            job = queued
            deadline = time.monotonic() + 2
            while time.monotonic() < deadline:
                job = manager.get(queued["id"])
                if job and job["status"] == "done":
                    break
                time.sleep(0.01)
            self.assertIsNotNone(job)
            self.assertEqual(job["status"], "done")
            self.assertEqual(job["track"]["title"], "Tema")
            self.assertNotIn("url", job)


class StaticAssetTests(unittest.TestCase):
    def test_hidden_player_has_an_explicit_display_rule(self):
        css = Path("app/static/styles.css").read_text()
        self.assertIn(".player[hidden] { display: none; }", css)

    def test_page_exposes_installable_pwa_metadata(self):
        html = Path("app/static/index.html").read_text()
        self.assertIn('rel="manifest" href="/manifest.json"', html)
        self.assertIn('rel="apple-touch-icon"', html)
        self.assertIn('name="apple-mobile-web-app-capable" content="yes"', html)
        manifest = json.loads(Path("app/static/manifest.json").read_text())
        self.assertEqual(manifest["display"], "standalone")
        self.assertEqual(manifest["start_url"], "/")

    def test_pwa_registers_service_worker_without_caching_audio_or_api(self):
        script = Path("app/static/app.js").read_text()
        worker_path = Path("app/static/service-worker.js")
        self.assertTrue(worker_path.exists())
        worker = worker_path.read_text()
        self.assertIn("serviceWorker.register('/service-worker.js')", script)
        self.assertIn("'/media/'", worker)
        self.assertIn("'/api/'", worker)
        self.assertIn("event.respondWith(fetch(request))", worker)

    def test_player_has_previous_and_next_controls(self):
        html = Path("app/static/index.html").read_text()
        script = Path("app/static/app.js").read_text()
        self.assertIn('id="previous"', html)
        self.assertIn('id="next"', html)
        self.assertIn("playRelative(-1)", script)
        self.assertIn("playRelative(1)", script)

    def test_player_registers_lock_screen_track_controls(self):
        script = Path("app/static/app.js").read_text()
        self.assertIn("setActionHandler('previoustrack'", script)
        self.assertIn("setActionHandler('nexttrack'", script)
        self.assertIn("new MediaMetadata", script)

    def test_player_maps_ios_seek_controls_to_track_navigation(self):
        script = Path("app/static/app.js").read_text()
        self.assertIn("setActionHandler('seekbackward'", script)
        self.assertIn("setActionHandler('seekforward'", script)

    def test_search_tab_supports_youtube_preview_and_download(self):
        html = Path("app/static/index.html").read_text()
        script = Path("app/static/app.js").read_text()
        self.assertIn('id="search-form"', html)
        self.assertIn('id="search-results"', html)
        self.assertIn('id="preview-frame"', html)
        self.assertIn('id="search-password"', html)
        self.assertIn("/api/search?q=", script)
        self.assertIn("https://www.youtube-nocookie.com/embed/", script)
        self.assertIn("downloadResult", script)

    def test_runtime_configures_the_youtube_searcher(self):
        runtime = Path("run.py").read_text()
        self.assertIn("YouTubeSearcher", runtime)
        self.assertIn("searcher=", runtime)


class HttpServerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.music = root / "music"
        self.static = root / "static"
        self.music.mkdir()
        self.static.mkdir()
        (self.static / "index.html").write_text("<h1>El Más Arrecho</h1>")
        self.import_manager = FakeImportManager()
        self.searcher = FakeSearcher()
        self.search_limiter = FakeRateLimiter()
        self.server = make_server(
            "127.0.0.1",
            0,
            self.music,
            self.static,
            import_password="secret",
            import_manager=self.import_manager,
            searcher=self.searcher,
            search_limiter=self.search_limiter,
        )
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

    def test_search_endpoint_returns_youtube_results(self):
        with urlopen(f"{self.base}/api/search?q=Rels%20B") as response:
            payload = json.load(response)
        self.assertEqual(response.status, 200)
        self.assertEqual(payload["count"], 1)
        self.assertEqual(payload["results"][0]["id"], "abc123")
        self.assertEqual(self.searcher.queries, ["Rels B"])

    def test_search_endpoint_rejects_missing_query(self):
        with self.assertRaises(HTTPError) as caught:
            urlopen(f"{self.base}/api/search")
        self.assertEqual(caught.exception.code, 400)

    def test_search_endpoint_rate_limits_excess_requests(self):
        self.search_limiter.allowed = False
        with self.assertRaises(HTTPError) as caught:
            urlopen(f"{self.base}/api/search?q=Rels%20B")
        self.assertEqual(caught.exception.code, 429)

    def test_search_endpoint_reports_busy_searcher_as_service_unavailable(self):
        class BusySearcher:
            def search(self, query):
                raise SearchBusyError("El buscador está ocupado")

        self.server.RequestHandlerClass.keywords["searcher"] = BusySearcher()
        with self.assertRaises(HTTPError) as caught:
            urlopen(f"{self.base}/api/search?q=Rels%20B")
        self.assertEqual(caught.exception.code, 503)

    def test_search_endpoint_reports_upstream_failure_as_bad_gateway(self):
        class BrokenSearcher:
            def search(self, query):
                raise SearchUpstreamError("No se pudo buscar en YouTube")

        self.server.RequestHandlerClass.keywords["searcher"] = BrokenSearcher()
        with self.assertRaises(HTTPError) as caught:
            urlopen(f"{self.base}/api/search?q=Rels%20B")
        self.assertEqual(caught.exception.code, 502)

    def test_search_endpoint_reports_timeout_as_gateway_timeout(self):
        class SlowSearcher:
            def search(self, query):
                raise SearchTimeoutError("La búsqueda tardó demasiado")

        self.server.RequestHandlerClass.keywords["searcher"] = SlowSearcher()
        with self.assertRaises(HTTPError) as caught:
            urlopen(f"{self.base}/api/search?q=Rels%20B")
        self.assertEqual(caught.exception.code, 504)

    def test_import_endpoint_requires_password(self):
        request = Request(
            f"{self.base}/api/import",
            data=json.dumps({"url": "https://example.com/video"}).encode(),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with self.assertRaises(HTTPError) as caught:
            urlopen(request)
        self.assertEqual(caught.exception.code, 401)

    def test_import_endpoint_queues_valid_url(self):
        request = Request(
            f"{self.base}/api/import",
            data=json.dumps({"url": "https://example.com/video"}).encode(),
            headers={"Content-Type": "application/json", "X-Import-Password": "secret"},
            method="POST",
        )
        with urlopen(request) as response:
            payload = json.load(response)
        self.assertEqual(response.status, 202)
        self.assertEqual(payload, {"id": "job-1", "status": "queued"})
        self.assertEqual(self.import_manager.urls, ["https://example.com/video"])

    def test_import_status_requires_password_and_returns_job(self):
        request = Request(
            f"{self.base}/api/import/job-1",
            headers={"X-Import-Password": "secret"},
        )
        with urlopen(request) as response:
            payload = json.load(response)
        self.assertEqual(response.status, 200)
        self.assertEqual(payload["status"], "done")
        self.assertEqual(payload["track"]["title"], "Tema")

    def test_media_endpoint_supports_audio_byte_ranges(self):
        (self.music / "tema.mp3").write_bytes(b"0123456789")
        request = Request(f"{self.base}/media/tema.mp3", headers={"Range": "bytes=2-5"})
        with urlopen(request) as response:
            self.assertEqual(response.status, 206)
            self.assertEqual(response.headers["Content-Range"], "bytes 2-5/10")
            self.assertEqual(response.read(), b"2345")


if __name__ == "__main__":
    unittest.main()
