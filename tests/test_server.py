import io
import json
import os
import subprocess
import tempfile
import threading
import time
import unittest
from threading import Event
from unittest.mock import patch
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from app.server import (
    CobaltImporter,
    download_with_curl,
    ImportManager,
    ImportBusyError,
    LoginAttemptLimiter,
    make_server,
    parse_byte_range,
    safe_mp3_filename,
    publish_no_clobber,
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


class LoginAttemptLimiterTests(unittest.TestCase):
    def test_blocks_repeated_failures_and_resets_after_success(self):
        limiter = LoginAttemptLimiter(max_failures=2, window_seconds=60)
        self.assertTrue(limiter.allowed("client"))
        limiter.failed("client")
        limiter.failed("client")
        self.assertFalse(limiter.allowed("client"))
        limiter.succeeded("client")
        self.assertTrue(limiter.allowed("client"))

    def test_fails_closed_for_unknown_keys_when_capacity_is_full(self):
        limiter = LoginAttemptLimiter(max_failures=2, window_seconds=60, max_keys=1)
        limiter.failed("known")
        self.assertFalse(limiter.allowed("unknown"))

    def test_http_client_key_does_not_trust_forwarded_headers(self):
        source = Path("app/server.py").read_text()
        client_key = source.split("def client_key", 1)[1].split("def is_import_authorized", 1)[0]
        self.assertNotIn("X-Forwarded-For", client_key)
        login = source.split('if path == "/api/login":', 1)[1].split('if path == "/api/logout":', 1)[0]
        self.assertIn('self.client_key(str(payload.get("email", "")))', login)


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

    def test_rejects_hostname_that_resolves_to_a_private_address(self):
        private = [(2, 1, 6, "", ("127.0.0.1", 443))]
        with patch("app.server.socket.getaddrinfo", return_value=private), self.assertRaises(ValueError):
            validate_source_url("https://attacker.example/audio")

    def test_rejects_embedded_credentials(self):
        public = [(2, 1, 6, "", ("1.1.1.1", 443))]
        with patch("app.server.socket.getaddrinfo", return_value=public):
            for value in (
                "https://user:pass@example.com/video",
                "https://user@example.com/video",
                "https://:pass@example.com/video",
            ):
                with self.subTest(value=value), self.assertRaises(ValueError):
                    validate_source_url(value)

    def test_rejects_empty_userinfo_and_ascii_controls(self):
        for value in (
            "https://@example.com/video",
            "https://example.com/a\nheader",
            "https://example.com/a\rheader",
            "https://example.com/a\x00b",
            "https://example.com/a\x01b",
            "https://example.com/a\x7fb",
        ):
            with self.subTest(value=repr(value)), self.assertRaises(ValueError):
                validate_source_url(value)

    def test_rejects_unicode_idn_and_trailing_dot_but_accepts_ascii_punycode(self):
        public = [(2, 1, 6, "", ("1.1.1.1", 443))]
        with patch("app.server.socket.getaddrinfo", return_value=public):
            self.assertEqual(
                validate_source_url("https://xn--bcher-kva.de/audio"),
                "https://xn--bcher-kva.de/audio",
            )
        for value in ("https://bücher.de/audio", "https://example.com./audio"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                validate_source_url(value)

    def test_rejects_percent_bearing_hosts_before_dns(self):
        for value in (
            "https://%65xample.com/audio",
            "https://example%2ecom/audio",
            "https://[2606:4700:4700::1111%eth0]/audio",
            "https://[2606:4700:4700::1111%25eth0]/audio",
        ):
            with self.subTest(value=value), patch(
                "app.server._resolve_public_addresses"
            ) as resolve, self.assertRaises(ValueError):
                validate_source_url(value)
            resolve.assert_not_called()

    def test_rejects_noncanonical_ipv4_forms_before_dns(self):
        for host in ("2130706433", "0177.0.0.1", "0x7f.0.0.1", "127.1"):
            value = f"https://{host}/audio"
            with self.subTest(value=value), patch(
                "app.server._resolve_public_addresses", return_value=["1.1.1.1"]
            ) as resolve, self.assertRaises(ValueError):
                validate_source_url(value)
            resolve.assert_not_called()

    def test_rejects_signed_or_whitespace_hosts_before_dns(self):
        unsafe = (
            "https://+2130706433/audio",
            "https://-2130706433/audio",
            "https://+127.0.0.1/audio",
            "https://127.+0.0.1/audio",
            "https://127.-0.0.1/audio",
            "https:// 2130706433/audio",
            "https://2130706433 /audio",
            "https://127. 0.0.1/audio",
        )
        for value in unsafe:
            with self.subTest(value=value), patch(
                "app.server._resolve_public_addresses", return_value=["1.1.1.1"]
            ) as resolve, self.assertRaises(ValueError):
                validate_source_url(value)
            resolve.assert_not_called()

    def test_accepts_legitimate_ascii_dns_hostnames(self):
        public = [(2, 1, 6, "", ("1.1.1.1", 443))]
        for host in (
            "example.com",
            "123.example.com",
            "1.2.example.com",
            "0x7f.example.com",
            "xn--bcher-kva.de",
        ):
            with self.subTest(host=host), patch(
                "app.server.socket.getaddrinfo", return_value=public
            ):
                self.assertEqual(
                    validate_source_url(f"https://{host}/audio"),
                    f"https://{host}/audio",
                )

    def test_noncanonical_ipv4_probe_never_executes_curl(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            marker = root / "curl-ran"
            fake_curl = root / "curl"
            fake_curl.write_text(f"#!/bin/sh\ntouch '{marker}'\nexit 99\n")
            fake_curl.chmod(0o755)
            with patch.dict(os.environ, {"PATH": f"{root}:{os.environ['PATH']}"}), patch(
                "app.server._resolve_public_addresses", return_value=["1.1.1.1"]
            ) as resolve:
                for host in ("2130706433", "0177.0.0.1", "0x7f.0.0.1", "127.1"):
                    with self.subTest(host=host), self.assertRaises(ValueError):
                        download_with_curl(f"https://{host}/audio", root / "audio.part", 100)
            resolve.assert_not_called()
            self.assertFalse(marker.exists(), "curl llegó a ejecutarse para una IPv4 no canónica")

    def test_rejects_invalid_ports_for_hostnames_ipv4_and_ipv6(self):
        hosts = ("example.com", "1.1.1.1", "[2606:4700:4700::1111]")
        for host in hosts:
            for port in ("bad", "0", "65536"):
                value = f"https://{host}:{port}/audio"
                with self.subTest(value=value), self.assertRaises(ValueError):
                    validate_source_url(value)

    def test_percent_hostname_probe_never_executes_the_curl_sentinel(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            marker = root / "curl-ran"
            fake_curl = root / "curl"
            fake_curl.write_text(f"#!/bin/sh\ntouch '{marker}'\nexit 99\n")
            fake_curl.chmod(0o755)
            with patch.dict(os.environ, {"PATH": f"{root}:{os.environ['PATH']}"}), patch(
                "app.server._resolve_public_addresses",
                return_value=["2606:4700:4700::1111"],
            ), self.assertRaises(ValueError):
                download_with_curl(
                    "https://[2606:4700:4700::1111%25eth0]/audio",
                    root / "audio.part",
                    100,
                )
            self.assertFalse(marker.exists(), "curl llegó a ejecutarse para un hostname inseguro")


class FilenameTests(unittest.TestCase):
    def test_sanitizes_remote_filename_and_forces_mp3(self):
        self.assertEqual(safe_mp3_filename("../../Tema\x00 raro.webm"), "Tema raro.mp3")


class CobaltImporterTests(unittest.TestCase):
    def test_importer_requires_an_explicit_api_transport(self):
        with self.assertRaisesRegex(ValueError, "transporte Cobalt"):
            CobaltImporter("https://cobalt.example/")

    def test_curl_download_is_pinned_to_the_validated_public_ip(self):
        public = [(2, 1, 6, "", ("1.1.1.1", 443))]
        commands = []
        configs = []

        def run(command, **kwargs):
            commands.append(command)
            config = Path(command[command.index("--config") + 1]).read_text()
            configs.append(config)
            output_line = next(line for line in config.splitlines() if line.startswith("output = "))
            output = output_line.split("=", 1)[1].strip()[1:-1]
            Path(output).write_bytes(b"audio")
            return type("Result", (), {"returncode": 0, "stderr": ""})()

        with tempfile.TemporaryDirectory() as tmp, \
             patch("app.server.socket.getaddrinfo", return_value=public), \
             patch("app.server.subprocess.run", side_effect=run):
            destination = Path(tmp) / "audio.part"
            self.assertEqual(download_with_curl("https://cdn.example/audio", destination, 100), 5)
        self.assertEqual(commands[0][0:2], ["curl", "--config"])
        self.assertNotIn("https://cdn.example/audio", commands[0])
        self.assertIn('resolve = "cdn.example:443:1.1.1.1"', configs[0])
        self.assertIn('noproxy = "*"', configs[0])

    def test_ipv6_literal_resolve_uses_curl_brackets_for_host_and_address(self):
        public = [(10, 1, 6, "", ("2606:4700:4700::1111", 443, 0, 0))]
        configs = []

        def run(command, **kwargs):
            config = Path(command[command.index("--config") + 1]).read_text()
            configs.append(config)
            output = next(
                line.split("=", 1)[1].strip()[1:-1]
                for line in config.splitlines()
                if line.startswith("output = ")
            )
            Path(output).write_bytes(b"audio")
            return type("Result", (), {"returncode": 0})()

        with tempfile.TemporaryDirectory() as tmp, patch(
            "app.server.subprocess.run", side_effect=run
        ):
            destination = Path(tmp) / "audio.part"
            self.assertEqual(
                download_with_curl(
                    "https://[2606:4700:4700::1111]/audio", destination, 100
                ),
                5,
            )
        self.assertIn(
            'resolve = "[2606:4700:4700::1111]:443:[2606:4700:4700::1111]"',
            configs[0],
        )

    def test_ascii_punycode_hostname_is_identical_in_url_and_resolve_pin(self):
        public = [(2, 1, 6, "", ("1.1.1.1", 443))]
        observed = {}

        def run(command, **kwargs):
            observed.update(kwargs)
            config = Path(command[command.index("--config") + 1]).read_text()
            observed["config"] = config
            output = next(
                line.split("=", 1)[1].strip()[1:-1]
                for line in config.splitlines()
                if line.startswith("output = ")
            )
            Path(output).write_bytes(b"audio")
            return type("Result", (), {"returncode": 0})()

        with tempfile.TemporaryDirectory() as tmp, patch(
            "app.server.socket.getaddrinfo", return_value=public
        ), patch("app.server.subprocess.run", side_effect=run):
            download_with_curl(
                "https://xn--bcher-kva.de/audio", Path(tmp) / "audio.part", 100
            )
        self.assertIn('url = "https://xn--bcher-kva.de/audio"', observed["config"])
        self.assertIn('resolve = "xn--bcher-kva.de:443:1.1.1.1"', observed["config"])
        self.assertIs(observed["stdout"], subprocess.DEVNULL)
        self.assertIs(observed["stderr"], subprocess.DEVNULL)
        self.assertNotIn("capture_output", observed)

    def test_atomic_publish_retries_without_overwriting_a_racing_writer(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            temporary = root / ".incoming.part"
            temporary.write_bytes(b"new")
            (root / "Tema.mp3").write_bytes(b"racer")
            published = publish_no_clobber(temporary, root, "Tema.mp3")
            self.assertEqual((root / "Tema.mp3").read_bytes(), b"racer")
            self.assertEqual(published.read_bytes(), b"new")
            self.assertNotEqual(published.name, "Tema.mp3")

    def test_atomic_publish_has_no_post_publish_unlink_window(self):
        source = Path("temporary.part")
        directory = Path("library")
        with patch("app.server.rename_no_replace") as rename:
            published = publish_no_clobber(source, directory, "Tema.mp3")
        rename.assert_called_once_with(source, directory / "Tema.mp3")
        self.assertEqual(published, directory / "Tema.mp3")
        function = Path("app/server.py").read_text().split("def publish_no_clobber", 1)[1].split("def validate_playlist_name", 1)[0]
        self.assertNotIn("unlink", function)

    def test_failed_stream_removes_its_private_temporary_directory(self):
        def api_requester(endpoint, payload):
            return {
                "status": "tunnel",
                "url": "https://1.1.1.1/file",
                "filename": "Tema.mp3",
            }

        def failing_stream(url, destination, max_bytes):
            destination.write_bytes(b"partial-data")
            raise ValueError("stream failed")

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            importer = CobaltImporter(
                "https://cobalt.example/",
                api_requester=api_requester,
                stream_downloader=failing_stream,
            )
            with self.assertRaises(ValueError):
                importer.download("https://video.example/1", root)
            self.assertEqual(list(root.iterdir()), [])

    def test_rejects_private_download_urls_returned_by_cobalt(self):
        called = []

        def stream_downloader(url, destination, max_bytes):
            called.append(url)
            return 1

        importer = CobaltImporter(
            "https://cobalt.example/",
            api_requester=lambda endpoint, payload: {
                "status": "tunnel",
                "url": "https://127.0.0.1/internal",
                "filename": "tema.mp3",
            },
            stream_downloader=stream_downloader,
            attempts=1,
            retry_delay=0,
        )
        with tempfile.TemporaryDirectory() as tmp, self.assertRaises(ValueError):
            importer.download("https://video.example/1", Path(tmp))
        self.assertEqual(called, [])

    def test_preserves_existing_track_when_cobalt_repeats_a_filename(self):
        def stream_downloader(url, destination, max_bytes):
            destination.write_bytes(b"new")
            return 3

        importer = CobaltImporter(
            "https://cobalt.example/",
            api_requester=lambda endpoint, payload: {
                "status": "tunnel",
                "url": "https://1.1.1.1/audio",
                "filename": "Tema.mp3",
            },
            stream_downloader=stream_downloader,
            attempts=1,
            retry_delay=0,
        )
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "Tema.mp3").write_bytes(b"old")
            track = importer.download("https://video.example/1", root)
            self.assertEqual((root / "Tema.mp3").read_bytes(), b"old")
            self.assertEqual((root / track["filename"]).read_bytes(), b"new")
            self.assertNotEqual(track["filename"], "Tema.mp3")

    def test_downloads_tunnel_result_atomically_as_mp3(self):
        class Response(io.BytesIO):
            def __enter__(self):
                return self

            def __exit__(self, *_):
                self.close()

        calls = []

        def api_requester(endpoint, payload):
            calls.append((endpoint, payload))
            return {
                "status": "tunnel",
                "url": "https://1.1.1.1/file",
                "filename": "Artista - Tema.webm",
            }

        def stream_downloader(url, destination, max_bytes):
            destination.write_bytes(b"mp3-data")
            return 8

        with tempfile.TemporaryDirectory() as tmp:
            result = CobaltImporter(
                "https://cobalt.example/", api_requester=api_requester, stream_downloader=stream_downloader
            ).download(
                "https://video.example/watch/123", Path(tmp)
            )
            self.assertEqual(result["filename"], "Artista - Tema.mp3")
            self.assertEqual((Path(tmp) / result["filename"]).read_bytes(), b"mp3-data")
            self.assertEqual(len(calls), 1)


    def test_falls_back_when_first_instance_fails(self):
        class Response(io.BytesIO):
            def __enter__(self):
                return self

            def __exit__(self, *_):
                self.close()

        def api_requester(endpoint, payload):
            if endpoint == "https://one.example/":
                raise HTTPError(endpoint, 403, "Forbidden", None, None)
            return {
                "status": "tunnel",
                "url": "https://1.1.1.1/file",
                "filename": "Tema.mp3",
            }

        def stream_downloader(url, destination, max_bytes):
            destination.write_bytes(b"mp3")
            return 3

        with tempfile.TemporaryDirectory() as tmp:
            importer = CobaltImporter(
                ["https://one.example/", "https://two.example/"],
                api_requester=api_requester,
                stream_downloader=stream_downloader,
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

        def api_requester(endpoint, payload):
            return {
                "status": "tunnel",
                "url": "https://1.1.1.1/file",
                "filename": "Tema.mp3",
            }

        def stream_downloader(url, destination, max_bytes):
            calls.append((url, max_bytes))
            destination.write_bytes(b"audio")
            return 5

        with tempfile.TemporaryDirectory() as tmp:
            importer = CobaltImporter(
                "https://cobalt.example/",
                api_requester=api_requester,
                stream_downloader=stream_downloader,
            )
            result = importer.download("https://video.example/1", Path(tmp))
            self.assertEqual(result["bytes"], 5)
            self.assertEqual(calls[0][0], "https://1.1.1.1/file")


    def test_uses_injected_api_requester(self):
        calls = []

        def api_requester(endpoint, payload):
            calls.append((endpoint, payload["url"]))
            return {
                "status": "tunnel",
                "url": "https://1.1.1.1/file",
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
                "url": "https://1.1.1.1/file",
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
    def test_submit_returns_an_immutable_queued_snapshot_and_rolls_back_rejection(self):
        class Importer:
            def download(self, url, music_dir):
                return {"filename": "tema.mp3", "title": "tema", "bytes": 1}

        class ImmediateExecutor:
            def submit(self, callback, *args):
                callback(*args)

        class RejectingExecutor:
            def submit(self, callback, *args):
                raise RuntimeError("stopped")

        with tempfile.TemporaryDirectory() as tmp:
            manager = ImportManager(Importer(), Path(tmp))
            manager.executor = ImmediateExecutor()
            self.assertEqual(manager.submit("https://example.com/one")["status"], "queued")

            rejected = ImportManager(Importer(), Path(tmp))
            rejected.executor = RejectingExecutor()
            with self.assertRaisesRegex(RuntimeError, "stopped"):
                rejected.submit("https://example.com/two")
            self.assertEqual(rejected.pending, 0)
            self.assertEqual(rejected.jobs, {})

    def test_rejects_jobs_when_the_bounded_queue_is_full(self):
        started = Event()
        release = Event()

        class BlockingImporter:
            def download(self, source_url, destination):
                started.set()
                release.wait(2)
                return {"filename": "tema.mp3", "title": "tema", "bytes": 1}

        with tempfile.TemporaryDirectory() as tmp:
            manager = ImportManager(BlockingImporter(), Path(tmp), max_pending=1)
            manager.submit("https://example.com/one")
            self.assertTrue(started.wait(1))
            with self.assertRaises(ImportBusyError):
                manager.submit("https://example.com/two")
            release.set()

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

    def test_stores_download_in_the_users_library_and_registers_track(self):
        class Importer:
            def download(self, url, music_dir):
                music_dir.mkdir(parents=True, exist_ok=True)
                (music_dir / "Tema.mp3").write_bytes(b"audio")
                return {"filename": "Tema.mp3", "title": "Tema", "bytes": 5}

        class TrackStore:
            def __init__(self):
                self.calls = []

            def register_track(self, user_id, track):
                self.calls.append((user_id, track))
                return {"id": 22, **track, "url": "/media/22"}

        with tempfile.TemporaryDirectory() as tmp:
            store = TrackStore()
            manager = ImportManager(Importer(), Path(tmp), track_store=store)
            queued = manager.submit("https://example.com/video", user_id=7)
            deadline = time.monotonic() + 2
            job = queued
            while time.monotonic() < deadline:
                job = manager.get(queued["id"], user_id=7)
                if job and job["status"] == "done":
                    break
                time.sleep(0.01)

            self.assertTrue((Path(tmp) / "7" / "Tema.mp3").exists())
            self.assertEqual(store.calls[0][0], 7)
            self.assertEqual(job["track"]["id"], 22)
            self.assertIsNone(manager.get(queued["id"], user_id=8))

    def test_preserves_published_orphan_when_database_registration_fails(self):
        class Importer:
            def download(self, url, music_dir):
                music_dir.mkdir(parents=True, exist_ok=True)
                (music_dir / "Huerfana.mp3").write_bytes(b"audio")
                return {"filename": "Huerfana.mp3", "title": "Huerfana", "bytes": 5}

        class FailingStore:
            def register_track(self, user_id, track):
                raise RuntimeError("database unavailable")

        with tempfile.TemporaryDirectory() as tmp:
            manager = ImportManager(Importer(), Path(tmp), track_store=FailingStore())
            queued = manager.submit("https://example.com/video", user_id=7)
            deadline = time.monotonic() + 2
            while time.monotonic() < deadline:
                job = manager.get(queued["id"], user_id=7)
                if job and job["status"] == "error":
                    break
                time.sleep(0.01)
            self.assertEqual(job["status"], "error")
            self.assertEqual((Path(tmp) / "7" / "Huerfana.mp3").read_bytes(), b"audio")


class StaticAssetTests(unittest.TestCase):
    def test_hidden_player_has_an_explicit_display_rule(self):
        css = Path("app/static/styles.css").read_text()
        self.assertIn(".player[hidden] { display: none; }", css)

    def test_mobile_playlists_keep_names_on_one_line_without_horizontal_scroll(self):
        css = Path("app/static/styles.css").read_text()
        mobile = css.split("@media (max-width: 760px)", 1)[1]
        self.assertIn(".playlist-list { grid-template-columns: repeat(2, minmax(0, 1fr));", mobile)
        self.assertIn(".playlist-card { min-width: 0; padding: 15px 10px; gap: 6px; }", mobile)
        self.assertIn("font-size: clamp(.78rem, 3.6vw, 1rem)", mobile)
        self.assertIn("white-space: nowrap", mobile)
        self.assertIn("text-overflow: ellipsis", mobile)
        self.assertIn(".playlist-card span { flex: 0 0 auto; font-size: .56rem; }", mobile)
        self.assertNotIn("grid-auto-flow: column", mobile)
        self.assertNotIn("overflow-x: auto", mobile)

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
        self.assertNotIn('id="search-password"', html)
        self.assertIn("/api/search?q=", script)
        self.assertIn("https://www.youtube-nocookie.com/embed/", script)
        self.assertIn("downloadResult", script)
        self.assertNotIn("X-Import-Password", script)

    def test_ui_exposes_login_profile_and_personal_playlists(self):
        html = Path("app/static/index.html").read_text()
        script = Path("app/static/app.js").read_text()
        self.assertIn('id="login-form"', html)
        self.assertIn('id="profile-dialog"', html)
        self.assertIn('id="playlists-view"', html)
        self.assertIn("add.className = 'list-action'", script)
        self.assertIn("/api/playlists", script)
        show_login = script.split("function showLogin()", 1)[1].split("function showApp", 1)[0]
        self.assertIn("selectedPlaylist = null", show_login)
        self.assertIn("playlist-tracks", show_login)
        self.assertIn("sessionGeneration += 1", show_login)
        self.assertGreaterEqual(script.count("generation !== sessionGeneration"), 3)
        self.assertIn("requestId !== tracksRequest", script)
        self.assertIn("requestId !== playlistsRequest", script)
        self.assertIn("requestId !== playlistRequest", script)
        self.assertIn("if (addDialog.open) addDialog.close()", show_login)
        self.assertGreaterEqual(script.count("if (!isSessionCurrent(context)) return"), 1)
        self.assertIn("playlistId: playlist.id", script)
        self.assertIn("async function authenticatedJson", script)
        self.assertIn("const requestId = ++identityRequest", script)
        self.assertIn("const dialogId = ++addDialogRequest", script)
        self.assertIn("mutationId !== playlistMutationRequest", script)
        self.assertIn("navigator.locks.request('elmasarrecho-identity'", script)
        self.assertIn("if (!navigator.locks?.request)", script)
        self.assertNotIn("identityFallback", script)
        self.assertIn("function reportAsync", script)
        self.assertGreaterEqual(script.count("reportAsync("), 7)
        self.assertIn("function playAudio", script)
        self.assertNotIn("audio.play()", script.replace("return audio.play().catch", ""))
        self.assertIn("function setAccountControlsDisabled", script)
        self.assertGreaterEqual(script.count("setAccountControlsDisabled(true)"), 3)
        self.assertIn("submit.disabled = true", script.split("#playlist-form", 1)[1])
        self.assertIn("remove.disabled = true", script)
        self.assertIn("button.disabled = true", script.split("async function openAddDialog", 1)[1])
        self.assertIn("deleteButton.disabled = true", script)
        self.assertIn("addEventListener('storage'", script)
        identity_lock = script.split("function withIdentityLock", 1)[1].split("function setMessage", 1)[0]
        self.assertIn("announceIdentityChange('before')", identity_lock)
        self.assertIn("announceIdentityChange('after')", identity_lock)
        self.assertIn("finally", identity_lock)
        self.assertIn("if (payload.phase === 'before') showLogin()", identity_lock)
        self.assertNotIn("catch (_) { /* almacenamiento deshabilitado */ }", identity_lock)
        self.assertIn("mutationId !== accountMutationRequest", script)
        self.assertIn("requestId === downloadRequest", script)
        self.assertIn('id="password-submit"', html)

    def test_successful_identity_mutations_override_earlier_cross_tab_events(self):
        script = Path("app/static/app.js").read_text()
        login = script.split("#login-form", 1)[1].split("#profile-open", 1)[0]
        login_success = login.split("const payload =", 1)[1].split("establishSession", 1)[0]
        self.assertNotIn("requestId !== identityRequest", login_success)
        self.assertIn("establishSession(payload.user)", login)

        password = script.split("document.querySelector('#password-form').addEventListener", 1)[1].split("document.querySelector('#logout').addEventListener", 1)[0]
        password_success = password.split("await withIdentityLock", 1)[1].split("showLogin", 1)[0]
        self.assertNotIn("mutationId !== accountMutationRequest", password_success)
        self.assertIn("showLogin()", password)

        logout = script.split("document.querySelector('#logout').addEventListener", 1)[1].split("if ('mediaSession'", 1)[0]
        logout_success = logout.split("await withIdentityLock", 1)[1].split("showLogin", 1)[0]
        self.assertNotIn("mutationId !== accountMutationRequest", logout_success)
        self.assertIn("showLogin()", logout)

    def test_runtime_configures_the_youtube_searcher(self):
        runtime = Path("run.py").read_text()
        self.assertIn("YouTubeSearcher", runtime)
        self.assertIn("password=os.environ[\"PGPASSWORD\"]", runtime)
        compose = Path("docker-compose.yml").read_text()
        self.assertNotIn("DATABASE_URL: postgresql://elmasarrecho", compose)
        self.assertIn("PGPASSWORD: ${POSTGRES_PASSWORD}", compose)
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

    def test_import_endpoint_rejects_invalid_ports_synchronously(self):
        for host in ("example.com", "1.1.1.1", "[2606:4700:4700::1111]"):
            for port in ("bad", "0", "65536"):
                request = Request(
                    f"{self.base}/api/import",
                    data=json.dumps({"url": f"https://{host}:{port}/video"}).encode(),
                    headers={"Content-Type": "application/json", "X-Import-Password": "secret"},
                    method="POST",
                )
                with self.subTest(host=host, port=port):
                    with self.assertRaises(HTTPError) as caught:
                        urlopen(request)
                    self.assertEqual(caught.exception.code, 400)
        self.assertEqual(self.import_manager.urls, [])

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
