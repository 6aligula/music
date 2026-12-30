import hashlib
import io
import json
import os
import re
import shutil
import struct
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


def _luminance(hex_color):
    channels = [int(hex_color[i:i + 2], 16) / 255 for i in (1, 3, 5)]
    lin = [c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4 for c in channels]
    return 0.2126 * lin[0] + 0.7152 * lin[1] + 0.0722 * lin[2]


def _contrast(a, b):
    hi, lo = sorted((_luminance(a), _luminance(b)), reverse=True)
    return (hi + 0.05) / (lo + 0.05)


LEGACY_ICON_SHA256 = {
    "b962e76735d5157d1258886562807fabde003f5a893fe16d95656fefb3ea9c56",
    "614f6c04087a2eb4e4a4e021362009353114711c4602cea62294069b55755192",
    "9793ce8673e0eb871b2668142ca2255d5cdfd531f1c67e4abbc861d786ff5cc4",
}


class SpotifyOliveUiTests(unittest.TestCase):
    def setUp(self):
        self.html = Path("app/static/index.html").read_text()
        self.css = Path("app/static/styles.css").read_text()

    def token(self, name):
        match = re.search(rf"--{name}:\s*(#[0-9a-fA-F]{{6}})\s*;", self.css)
        self.assertIsNotNone(match, f"falta el token --{name}")
        return match.group(1).lower()

    def test_design_tokens_are_dark_with_an_olive_accent(self):
        self.assertEqual(self.token("bg"), "#000000")
        self.assertEqual(self.token("surface"), "#121212")
        accent = self.token("accent")
        self.assertEqual(accent, "#8faf5a")
        red, green, blue = (int(accent[i:i + 2], 16) for i in (1, 3, 5))
        self.assertTrue(green > red > blue, "el acento debe ser verde oliva (G > R > B)")
        self.assertNotIn("1db954", self.css.lower())
        self.assertNotIn("1ed760", self.css.lower())
        for surface in ("#000000", self.token("surface"), self.token("elevated")):
            self.assertGreaterEqual(_contrast(accent, surface), 4.5)
        self.assertGreaterEqual(_contrast(self.token("on-accent"), accent), 4.5)
        self.assertGreaterEqual(_contrast(self.token("text-muted"), self.token("elevated")), 4.5)

    def test_legacy_paper_palette_is_gone(self):
        for legacy in ("#e8dbc0", "#d67b42", "#551b14", "Impact"):
            self.assertNotIn(legacy, self.css)
        self.assertNotIn("#551b14", self.html)

    def test_pwa_icons_use_the_black_and_olive_brand(self):
        icons = Path("app/static/icons")
        svg = (icons / "icon-source.svg").read_text().lower()
        self.assertIn('viewbox="0 0 512 512"', svg)
        self.assertIn("#000000", svg)
        self.assertIn("#8faf5a", svg)
        for legacy in ("#551b14", "#d67b42", "#241915", "#e8dbc0"):
            self.assertNotIn(legacy, svg)
        self.assertNotRegex(svg, r"<text|ema")
        manifest = json.loads(Path("app/static/manifest.json").read_text())
        declared = {Path(icon["src"]).name: icon["sizes"] for icon in manifest["icons"]}
        self.assertEqual(
            declared,
            {"icon-192.png": "192x192", "icon-512.png": "512x512", "icon-512-maskable.png": "512x512"},
        )
        expected = {
            "apple-touch-icon.png": (180, 180),
            "icon-192.png": (192, 192),
            "icon-512.png": (512, 512),
            "icon-512-maskable.png": (512, 512),
        }
        for name, size in expected.items():
            data = (icons / name).read_bytes()
            self.assertEqual(data[:8], b"\x89PNG\r\n\x1a\n", name)
            self.assertEqual(struct.unpack(">II", data[16:24]), size, name)
            self.assertNotIn(hashlib.sha256(data).hexdigest(), LEGACY_ICON_SHA256, name)

    def test_brand_is_elmasarrecho(self):
        self.assertIn("<title>elmasarrecho", self.html)
        self.assertIn('aria-label="elmasarrecho, inicio"', self.html)
        self.assertIn('class="brand-name">elmasarrecho<', self.html)
        self.assertNotIn("EL MÁS", self.html)
        self.assertNotIn("EL MÁS", self.css)

    def test_shell_uses_one_navigation_for_sidebar_and_bottom_bar(self):
        self.assertIn("viewport-fit=cover", self.html)
        nav = self.html.split('<nav class="tabs"', 1)[1].split("</nav>", 1)[0]
        for view in ("library", "search", "playlists"):
            self.assertEqual(nav.count(f'data-view="{view}"'), 1)
        self.assertEqual(nav.count('class="tab-icon"'), 3)
        self.assertEqual(nav.count('<span class="tab-label">'), 3)
        self.assertEqual(self.html.count("data-view="), 3)
        ids = re.findall(r'\bid="([^"]+)"', self.html)
        self.assertEqual(len(ids), len(set(ids)), "ids duplicados")

    def test_every_id_used_by_the_script_still_exists(self):
        script = Path("app/static/app.js").read_text()
        used = set(re.findall(r"querySelector\('#([\w-]+)", script))
        self.assertGreater(len(used), 30)
        for element_id in used:
            self.assertIn(f'id="{element_id}"', self.html, element_id)

    def test_mobile_layout_has_fixed_bottom_nav_and_compact_player_above_it(self):
        mobile = self.css.split("@media (max-width: 760px)", 1)[1]
        self.assertRegex(mobile, r"\.tabs \{[^}]*position: fixed[^}]*bottom: 0")
        self.assertIn("env(safe-area-inset-bottom)", mobile)
        self.assertRegex(mobile, r"\.player \{[^}]*bottom: calc\(var\(--nav-height\)")
        self.assertIn("--nav-height", self.css)
        self.assertRegex(mobile, r"\.tab \{[^}]*flex-direction: column")

    def test_desktop_layout_has_fixed_sidebar_and_bottom_player(self):
        self.assertIn("@media (min-width: 761px)", self.css)
        desktop = self.css.split("@media (min-width: 761px)", 1)[1].split("@media (max-width: 760px)", 1)[0]
        self.assertRegex(desktop, r"\.tabs \{[^}]*position: fixed[^}]*width: var\(--sidebar-width\)")
        self.assertRegex(desktop, r"#app-shell > main \{[^}]*margin-left: var\(--sidebar-width\)")

    def test_shell_layout_rules_never_target_a_bare_main_element(self):
        selectors = [s for s in re.findall(r"([^{}]+)\{", self.css) if not s.strip().startswith("@")]
        for selector in selectors:
            leftover = re.sub(r"#app-shell(?::has\(#player\[hidden\]\))? > main\b", "", selector)
            self.assertNotRegex(leftover, r"\bmain\b", f"selector global de main: {selector.strip()!r}")
        self.assertRegex(self.css, r"(?m)^#app-shell > main \{ min-width: 0; \}")
        desktop = self.css.split("@media (min-width: 761px)", 1)[1].split("@media (max-width: 760px)", 1)[0]
        mobile = self.css.split("@media (max-width: 760px)", 1)[1]
        self.assertRegex(desktop, r"(?m)^\s*#app-shell > main \{")
        self.assertRegex(mobile, r"(?m)^\s*#app-shell > main \{")
        self.assertRegex(mobile, r"(?m)^\s*#app-shell:has\(#player\[hidden\]\) > main \{")

    def test_desktop_main_is_a_bounded_scroll_viewport_above_the_player(self):
        desktop = self.css.split("@media (min-width: 761px)", 1)[1].split("@media (max-width: 760px)", 1)[0]
        main_rule = re.search(r"(?m)^\s*#app-shell > main \{([^}]*)\}", desktop)
        self.assertIsNotNone(main_rule, "desktop must define a main rule")
        rule = main_rule.group(1)
        self.assertRegex(
            rule,
            r"(?<!min-)(?:height|max-height): calc\(100dvh - var\(--masthead-height\) - var\(--player-height\)",
        )
        self.assertRegex(rule, r"overflow-y: auto")
        self.assertRegex(rule, r"overflow-x: hidden")
        self.assertNotRegex(rule, r"overflow: clip")

    def test_switch_view_resets_the_desktop_main_scroll_and_the_window_scroll(self):
        script = Path("app/static/app.js").read_text()
        self.assertRegex(script, r"const appMain = appShell\.querySelector\(':scope > main'\)")
        body = re.search(r"function switchView\(name\) \{(.*?)\n\}\n", script, re.S)
        self.assertIsNotNone(body, "switchView must exist")
        body = body.group(1)
        self.assertRegex(body, r"appMain\??\.scrollTo\(\{ top: 0, behavior: 'smooth' \}\)")
        self.assertIn("window.scrollTo({ top: 0, behavior: 'smooth' })", body)

    def test_layout_cannot_overflow_horizontally(self):
        self.assertRegex(self.css, r"html, body \{[^}]*overflow-x: hidden")
        self.assertIn(".track-title { min-width: 0;", self.css)
        self.assertIn("overflow-wrap: anywhere", self.css)
        self.assertIn("100dvh", self.css)

    def test_accessibility_basics_are_preserved(self):
        self.assertIn("--tap: 44px", self.css)
        self.assertIn(":focus-visible", self.css)
        self.assertIn("@media (prefers-reduced-motion: reduce)", self.css)
        self.assertNotRegex(self.css, r"input[^{]*\{[^}]*outline: 0")
        self.assertIn('aria-label="Secciones"', self.html)
        self.assertIn('class="grain" aria-hidden="true"', self.html)
        self.assertRegex(self.css, r"\.grain \{[^}]*display: none")


class MobileUsabilityTests(unittest.TestCase):
    def setUp(self):
        self.html = Path("app/static/index.html").read_text()
        self.css = Path("app/static/styles.css").read_text()
        self.script = Path("app/static/app.js").read_text()
        self.worker = Path("app/static/service-worker.js").read_text()

    def test_service_worker_ships_v11_and_keeps_api_and_media_network_only(self):
        self.assertIn("el-mas-arrecho-shell-v11", self.worker)
        self.assertNotIn("shell-v10", self.worker)
        fetch_guard = self.worker.split("self.addEventListener('fetch'", 1)[1].split("request.mode === 'navigate'", 1)[0]
        self.assertIn("url.pathname.startsWith('/media/')", fetch_guard)
        self.assertIn("url.pathname.startsWith('/api/')", fetch_guard)
        self.assertIn("event.respondWith(fetch(request))", fetch_guard)


    def js_function(self, name):
        match = re.search(rf"(?:async )?function {name}\(.*?\n\}}\n", self.script, re.S)
        self.assertIsNotNone(match, f"falta la funcion {name}")
        return match.group(0)

    def test_mini_player_info_area_opens_the_full_player(self):
        self.assertEqual(len(re.findall(r"<audio\b", self.html)), 1)
        self.assertNotRegex(self.script, r"new Audio\(|createElement\('audio'\)")
        mini = self.html.split('<footer class="player"', 1)[1].split("</footer>", 1)[0]
        self.assertRegex(mini, r'<button id="now-open" class="now" type="button"[^>]*aria-controls="full-player"')
        self.assertIn('aria-label="Abrir reproductor completo"', mini)
        opener = mini.split('id="now-open"', 1)[1].split("</button>", 1)[0]
        self.assertIn('id="now-title"', opener)
        self.assertIn('<audio id="audio"', mini)

    def test_full_player_is_an_accessible_dialog_without_its_own_audio(self):
        full = self.html.split('id="full-player"', 1)[1].split("</section>", 1)[0]
        self.assertNotIn("<audio", full)
        head = re.search(r'<section[^>]*id="full-player"[^>]*>', self.html).group(0)
        self.assertIn('role="dialog"', head)
        self.assertIn('aria-modal="true"', head)
        self.assertIn("hidden", head)
        for element_id in ("full-close", "full-art", "full-title", "full-subtitle", "full-progress",
                           "full-current", "full-remaining", "full-previous", "full-toggle",
                           "full-next", "full-up-next", "full-add", "full-volume-row", "full-volume"):
            self.assertIn(f'id="{element_id}"', full, element_id)
        for label in ("Cerrar reproductor completo", "Canción anterior", "Canción siguiente",
                      "Progreso de reproducción", "Volumen"):
            self.assertIn(f'aria-label="{label}"', full, label)
        self.assertIn("A continuación", full)
        self.assertNotRegex(full.lower(), r"letra|lyrics")

    def test_full_player_controls_reuse_the_existing_playback_logic(self):
        self.assertRegex(self.script, r"fullPrevious\.addEventListener\('click', \(\) => playRelative\(-1\)\)")
        self.assertRegex(self.script, r"fullNext\.addEventListener\('click', \(\) => playRelative\(1\)\)")
        self.assertRegex(self.script, r"fullToggle\.addEventListener\('click', \(\) => audio\.paused \? playAudio\(\) : audio\.pause\(\)\)")
        self.assertIn("function syncPlaying", self.script)
        sync = self.js_function("syncPlaying")
        self.assertIn("fullToggle", sync)
        for event_name in ("timeupdate", "loadedmetadata", "durationchange", "volumechange"):
            self.assertIn(f"audio.addEventListener('{event_name}'", self.script)
        self.assertIn("function syncProgress", self.script)
        self.assertIn("fullProgress", self.js_function("syncProgress"))

    def test_opening_and_closing_never_touch_the_audio_element(self):
        for name in ("openFullPlayer", "closeFullPlayer"):
            body = self.js_function(name)
            self.assertNotRegex(body, r"audio\.(src|load|pause|play|currentTime)|playAudio|removeAttribute")
        close = self.js_function("closeFullPlayer")
        self.assertIn("fullPlayer.hidden = true", close)
        self.assertIn(".focus()", close)
        self.assertIn("inert", self.js_function("setShellInert"))

    def test_full_player_closes_with_escape_and_on_logout(self):
        self.assertRegex(self.script, r"event\.key === 'Escape'[\s\S]{0,80}closeFullPlayer\(\)")
        show_login = self.script.split("function showLogin()", 1)[1].split("function showApp", 1)[0]
        self.assertIn("closeFullPlayer()", show_login)
        self.assertIn("event.key === 'Tab'", self.script)

    def test_up_next_comes_from_the_real_queue_and_not_from_invented_data(self):
        body = self.js_function("renderUpNext")
        self.assertIn("playbackTracks", body)
        self.assertIn("activeIndex", body)
        self.assertIn("playTrack(", body)
        self.assertNotRegex(self.script.lower(), r"lyrics|letra")

    def test_volume_control_only_appears_when_the_browser_honours_it(self):
        self.assertIn("volumeSupported", self.script)
        self.assertRegex(self.script, r"fullVolumeRow\.hidden = !volumeSupported")

    def test_full_player_css_is_a_safe_area_overlay_with_large_targets(self):
        self.assertRegex(self.css, r"\.full-player \{[^}]*position: fixed[^}]*inset: 0")
        self.assertRegex(self.css, r"\.full-player\[hidden\] \{ display: none; \}")
        self.assertIn("env(safe-area-inset-top", self.css.split(".full-player {", 1)[1])
        self.assertRegex(self.css, r"\.full-play \{[^}]*width: 72px[^}]*height: 72px")
        self.assertRegex(self.css, r"\.full-skip \{[^}]*width: 56px[^}]*height: 56px")
        self.assertRegex(self.css, r"\.full-close \{[^}]*width: var\(--tap\)[^}]*height: var\(--tap\)")
        self.assertIn(".full-player :focus-visible", self.css)
        self.assertRegex(self.css, r"\.now \{[^}]*min-height: var\(--tap\)")

    def test_single_track_queue_restarts_instead_of_toggling_pause(self):
        body = self.js_function("playRelative")
        self.assertRegex(body, r"playbackTracks\.length === 1[\s\S]*audio\.currentTime = 0[\s\S]*playAudio\(\)")
        self.assertIn("return;", body.split("playbackTracks.length === 1", 1)[1].split("const target", 1)[0])

    def test_home_has_filter_chips_and_quick_access_to_existing_playlists(self):
        library = self.html.split('id="library-view"', 1)[1].split('id="search-view"', 1)[0]
        group = library.split('id="home-filters"', 1)[1].split("</div>", 1)[0]
        self.assertIn('role="group"', library.split('id="home-filters"', 1)[0].rsplit("<div", 1)[1] + group)
        for name, label in (("all", "Todos"), ("tracks", "Canciones"), ("lists", "Listas")):
            self.assertRegex(group, rf'<button[^>]*class="chip"[^>]*data-filter="{name}"[^>]*aria-pressed="(true|false)"[^>]*>{label}</button>')
        for element_id in ("home-lists-section", "home-lists", "home-lists-empty", "library-section"):
            self.assertIn(f'id="{element_id}"', library, element_id)
        self.assertIn('id="library-title"', library)
        self.assertLess(library.index('id="home-filters"'), library.index('id="home-lists"'))
        self.assertLess(library.index('id="home-lists"'), library.index('id="tracks"'))
        loader = self.js_function("loadPlaylists")
        self.assertIn("renderHomeLists()", loader)
        tiles = self.js_function("renderHomeLists")
        self.assertIn("home-tile", tiles)
        self.assertIn("makeCollage(", tiles)
        self.assertIn("openPlaylistFromHome", tiles)
        opener = self.js_function("openPlaylistFromHome")
        self.assertIn("switchView('playlists')", opener)
        self.assertIn("openPlaylist(", opener)
        self.assertIn("function applyHomeFilter", self.script)
        show_login = self.script.split("function showLogin()", 1)[1].split("function showApp", 1)[0]
        self.assertIn("homeFilter = 'all'", show_login)

    def test_home_filter_visibility_rules_are_correct(self):
        node = shutil.which("node")
        if node is None:
            self.skipTest("node no disponible")
        helper = re.search(r"const homeVisibility = .*?;\n", self.script, re.S).group(0)
        program = helper + "console.log(JSON.stringify(['all', 'tracks', 'lists'].map(homeVisibility)));"
        result = subprocess.run([node, "-e", program], capture_output=True, text=True, check=True)
        self.assertEqual(json.loads(result.stdout), [
            {"lists": True, "tracks": True},
            {"lists": False, "tracks": True},
            {"lists": True, "tracks": False},
        ])

    def test_home_css_wraps_tiles_instead_of_forcing_carousels(self):
        self.assertRegex(self.css, r"\.chip \{[^}]*min-height: var\(--tap\)")
        self.assertRegex(self.css, r"\.chip\[aria-pressed=\"true\"\] \{[^}]*background: var\(--accent\)")
        self.assertRegex(self.css, r"\.home-tiles \{[^}]*display: grid[^}]*grid-template-columns: repeat\(2, minmax\(0, 1fr\)\)")
        self.assertRegex(self.css, r"\.home-tile \{[^}]*min-height: 56px")
        self.assertRegex(self.css, r"\.home-tile strong \{[^}]*white-space: nowrap")
        for forbidden in ("scroll-snap", "overflow-x: auto", "overflow-x: scroll", "grid-auto-flow: column"):
            self.assertNotIn(forbidden, self.css)
        self.assertIn(".home-lists[hidden], .library[hidden], .home-lists-empty[hidden] { display: none; }", self.css)

    def run_node(self, program):
        node = shutil.which("node")
        if node is None:
            self.skipTest("node no disponible")
        result = subprocess.run([node, "-e", program], capture_output=True, text=True, check=True)
        return json.loads(result.stdout)

    def const_helper(self, name):
        match = re.search(rf"const {name} = .*?;\n", self.script, re.S)
        self.assertIsNotNone(match, f"falta {name}")
        return match.group(0)

    def test_playlist_detail_is_a_dedicated_mobile_screen_with_real_actions_only(self):
        detail = self.html.split('id="playlists-view"', 1)[1].split("</main>", 1)[0]
        for element_id in ("playlist-back", "playlist-cover", "playlist-meta", "playlist-play",
                           "playlist-shuffle", "playlist-delete", "playlist-tracks", "playlist-empty"):
            self.assertIn(f'id="{element_id}"', detail, element_id)
        self.assertIn('aria-label="Volver a Mis listas"', detail)
        self.assertIn('aria-label="Reproducir lista"', detail)
        self.assertIn('aria-label="Reproducir esta lista en orden aleatorio"', detail)
        for unsupported in ("Editar", "Ordenar", "Renombrar", "Descargar", "Compartir"):
            self.assertNotIn(unsupported, self.html)
            self.assertNotIn(unsupported, self.script)
        self.assertIn("detail-open", self.js_function("openPlaylist"))
        self.assertIn("setDetailChrome(true)", self.js_function("openPlaylist"))
        self.assertIn("function closePlaylistDetail", self.script)
        self.assertRegex(self.script, r"playlistBack\.addEventListener\('click', closePlaylistDetail\)")
        self.assertRegex(self.script, r"event\.key === 'Escape' && isPlaylistDetailScreen\(\)")
        show_login = self.script.split("function showLogin()", 1)[1].split("function showApp", 1)[0]
        self.assertIn("setDetailChrome(false)", show_login)
        self.assertIn("detail-open", show_login)

    def test_playlist_play_and_shuffle_reuse_the_playback_queue(self):
        body = self.js_function("playPlaylist")
        self.assertIn("playTrack(", body)
        self.assertIn("shuffledOrder(", body)
        self.assertIn("selectedPlaylist.name", body)
        self.assertRegex(self.script, r"playlistShuffle\.addEventListener\('click', \(\) => playPlaylist\(true\)\)")
        self.assertRegex(self.script, r"playlistPlay\.addEventListener\('click', \(\) => playPlaylist\(false\)\)")
        self.assertNotRegex(body, r"audio\.src|new Audio")

    def test_shuffle_order_is_a_real_permutation(self):
        helper = re.search(r"function shuffledOrder\(.*?\n\}\n", self.script, re.S)
        self.assertIsNotNone(helper)
        program = helper.group(0) + (
            "const sorted = order => [...order].sort((a, b) => a - b);"
            "const out = [shuffledOrder(4, () => 0), sorted(shuffledOrder(25)), shuffledOrder(0), shuffledOrder(1)];"
            "console.log(JSON.stringify(out));"
        )
        out = self.run_node(program)
        self.assertEqual(out[0], [1, 2, 3, 0])
        self.assertEqual(out[1], list(range(25)))
        self.assertEqual(out[2], [])
        self.assertEqual(out[3], [0])

    def test_playlist_meta_only_reports_countable_facts(self):
        program = self.const_helper("pluralTracks") + self.const_helper("formatPlaylistMeta") + (
            "console.log(JSON.stringify([formatPlaylistMeta(0, 0), formatPlaylistMeta(1, 1048576), formatPlaylistMeta(2, 3145728)]));"
        )
        self.assertEqual(self.run_node(program), ["0 pistas", "1 pista · 1.0 MB", "2 pistas · 3.0 MB"])
        self.assertNotRegex(self.js_function("openPlaylist"), r"duration|\.duration")

    def test_playlist_detail_css_has_gradient_header_collage_and_big_play(self):
        mobile = self.css.split("@media (max-width: 760px)", 1)[1]
        self.assertRegex(mobile, r"\.playlists-view\.detail-open \.playlist-hero, \.playlists-view\.detail-open \.playlist-index \{ display: none; \}")
        self.assertRegex(self.css, r"\.detail-head \{[^}]*linear-gradient\(180deg, hsl\(var\(--detail-hue")
        self.assertRegex(self.css, r"\.back-button \{[^}]*width: var\(--tap\)[^}]*height: var\(--tap\)")
        self.assertRegex(self.css, r"\.detail-cover \{[^}]*aspect-ratio: 1")
        self.assertRegex(self.css, r"\.big-play \{[^}]*width: 56px[^}]*height: 56px[^}]*background: var\(--accent\)")
        self.assertRegex(self.css, r"\.detail-action \{[^}]*min-height: var\(--tap\)")
        desktop = self.css.split("@media (min-width: 761px)", 1)[1].split("@media (max-width: 760px)", 1)[0]
        self.assertIn(".back-button { display: none; }", desktop)

    def test_track_rows_are_recognisable_and_have_an_accessible_context_menu(self):
        row = self.js_function("makeTrackRow")
        self.assertIn("makeArt(track.title, track.title)", row)
        self.assertIn("track-meta", row)
        self.assertIn("track-more", row)
        self.assertIn("`Más acciones para ${track.title}`", row)
        self.assertIn("aria-haspopup', 'dialog'", row)
        self.assertIn("add.className = 'list-action'", row)
        self.assertIn("remove.disabled = true", row)
        self.assertRegex(row, r"mobileQuery\.matches[^\n]*closest\('button'\)")
        self.assertNotRegex(row, r"artist|album|duration|cover")
        dialog = re.search(r'<dialog id="track-dialog"[^>]*>.*?</dialog>', self.html, re.S)
        self.assertIsNotNone(dialog)
        dialog = dialog.group(0)
        self.assertIn('aria-labelledby="track-dialog-title"', dialog)
        self.assertIn('aria-label="Cerrar"', dialog)
        for element_id in ("track-dialog-title", "track-dialog-play", "track-dialog-add", "track-dialog-remove"):
            self.assertIn(f'id="{element_id}"', dialog, element_id)
        menu = self.js_function("openTrackMenu")
        self.assertIn("trackDialog.showModal()", menu)
        self.assertIn("trackDialogRemove.hidden = !", menu)
        self.assertIn("trackDialog.open", self.script.split("function showLogin()", 1)[1].split("function showApp", 1)[0])

    def test_row_glyph_state_is_kept_in_a_dedicated_element(self):
        self.assertIn("function setRowState", self.script)
        self.assertNotIn("activeButton.textContent", self.script)
        self.assertIn("track-glyph", self.js_function("makeTrackRow"))

    def test_track_row_css_swaps_inline_buttons_for_the_menu_on_mobile(self):
        self.assertRegex(self.css, r"\.track-more \{[^}]*width: var\(--tap\)[^}]*height: var\(--tap\)")
        self.assertRegex(self.css, r"\.track-play \{[^}]*width: 48px[^}]*height: 48px")
        self.assertRegex(self.css, r"\.track-glyph \{[^}]*position: absolute")
        desktop = self.css.split("@media (min-width: 761px)", 1)[1].split("@media (max-width: 760px)", 1)[0]
        mobile = self.css.split("@media (max-width: 760px)", 1)[1]
        self.assertIn(".track-more { display: none; }", desktop)
        self.assertIn(".track .list-action { display: none; }", mobile)
        self.assertRegex(mobile, r"\.track \{[^}]*grid-template-columns: 48px minmax\(0, 1fr\) var\(--tap\)")

    def test_pure_time_helpers_format_remaining_time_honestly(self):
        node = shutil.which("node")
        if node is None:
            self.skipTest("node no disponible")
        helper = re.search(r"const formatTime = .*?;\n", self.script, re.S).group(0)
        remaining = re.search(r"const formatRemaining = .*?;\n", self.script, re.S).group(0)
        program = helper + remaining + "\nconsole.log(JSON.stringify([formatRemaining(10, 255), formatRemaining(0, 0), formatRemaining(5, NaN), formatRemaining(300, 255), formatRemaining(1, Infinity)]));"
        result = subprocess.run([node, "-e", program], capture_output=True, text=True, check=True)
        self.assertEqual(json.loads(result.stdout), ["-4:05", "--:--", "--:--", "-0:00", "--:--"])

    def test_new_surfaces_keep_a11y_and_layout_guards(self):
        css = self.css
        self.assertRegex(css, r'@media \(prefers-reduced-motion: reduce\)[^}]*animation: none')
        self.assertIn('env(safe-area-inset-bottom', css.split('.full-player {', 1)[1].split('}', 1)[0])
        self.assertRegex(css, r'\.home-tile[^{]*:focus-visible|:focus-visible \{ outline')
        for selector in ('.chip', '.back-button', '.track-more', '.detail-action', '.big-play'):
            rule = re.search(re.escape(selector) + r' \{([^}]*)\}', css)
            self.assertIsNotNone(rule, selector)
        self.assertRegex(css, r'\.big-play \{[^}]*width: (5[6-9]|[6-9]\d)px')
        self.assertRegex(css, r'\.home-tiles \{[^}]*minmax\(0, 1fr\)')
        self.assertRegex(css, r'\.home-tile \{[^}]*min-width: 0')
        self.assertRegex(css, r'\.track-copy \{[^}]*min-width: 0')
        self.assertRegex(css, r'\.chip:focus-visible|:focus-visible \{ outline: 2px')
        self.assertIn('aria-label="Cerrar reproductor completo"', self.html)
        self.assertIn('aria-label="Volver a Mis listas"', self.html)
        self.assertNotRegex(self.html, r'(?i)(https?:)?//(?!www\.w3\.org)[a-z0-9.-]+\.(com|net|io|org)/')
        self.assertNotRegex(css, r'url\(\s*[\'"]?(https?:)?//')
        self.assertNotIn('@import', css)


class ReviewFixTests(unittest.TestCase):
    def setUp(self):
        self.html = Path("app/static/index.html").read_text()
        self.css = Path("app/static/styles.css").read_text()
        self.script = Path("app/static/app.js").read_text()
        self.worker = Path("app/static/service-worker.js").read_text()

    def js_function(self, name):
        match = re.search(rf"(?:async )?function {name}\(.*?\n\}}\n", self.script, re.S)
        self.assertIsNotNone(match, f"falta la funcion {name}")
        return match.group(0)

    def run_node(self, program):
        node = shutil.which("node")
        if node is None:
            self.skipTest("node no disponible")
        result = subprocess.run([node, "-e", program], capture_output=True, text=True, check=True)
        return json.loads(result.stdout)

    def test_detail_actions_report_into_a_status_that_stays_visible_on_mobile(self):
        detail = self.html.split('<section class="playlist-detail"', 1)[1].split("</section>", 1)[0]
        self.assertRegex(detail, r'<p id="playlist-detail-status"[^>]*role="status"[^>]*hidden>')
        hero = self.html.split('<header class="playlist-hero">', 1)[1].split("</header>", 1)[0]
        self.assertNotIn("playlist-detail-status", hero)
        self.assertIn("playlist-message", hero)
        self.assertIn("const playlistDetailStatus = document.querySelector('#playlist-detail-status')", self.script)
        self.assertIn("function reportDetail", self.script)
        self.assertIn("playlistDetailStatus", self.js_function("reportDetail"))
        remove = self.js_function("makeTrackRow").split("remove.addEventListener('click'", 1)[1].split("actions.append(remove)", 1)[0]
        self.assertIn("reportDetail(", remove)
        delete = self.script.split("deleteButton.addEventListener('click'", 1)[1].split("document.querySelector('#login-form')", 1)[0]
        self.assertIn("reportDetail(", delete)
        self.assertIn("reportDetail(openPlaylist", self.js_function("openPlaylistFromHome"))
        self.assertIn("reportDetail(openPlaylist", self.js_function("loadPlaylists"))
        self.assertIn("reportDetail(loadPlaylists", self.js_function("openPlaylist"))
        self.assertIn("playlistDetailStatus", self.js_function("openPlaylist").split("await authenticatedJson", 1)[0])
        self.assertIn("playlistDetailStatus", self.js_function("closePlaylistDetail"))
        show_login = self.script.split("function showLogin()", 1)[1].split("function showApp", 1)[0]
        self.assertIn("playlistDetailStatus", show_login)

    def test_open_playlist_drops_old_rows_and_blocks_actions_while_loading(self):
        body = self.js_function("openPlaylist")
        before_wait = body.split("await authenticatedJson", 1)[0]
        self.assertIn("#playlist-tracks').replaceChildren()", before_wait)
        self.assertIn("detailTracks = []", before_wait)
        self.assertIn("detailButtons = []", before_wait)
        self.assertIn("playlistPlay.disabled = true", before_wait)
        self.assertIn("playlistShuffle.disabled = true", before_wait)
        self.assertIn("Cargando", before_wait)
        failure = body.split("catch (error)", 1)[1].split("const list", 1)[0]
        self.assertIn("requestId !== playlistRequest", failure)
        self.assertIn("No se pudo cargar", failure)
        self.assertIn("throw error", failure)
        self.assertIn("playlistPlay.disabled", self.js_function("playPlaylist"))

    def test_focus_survives_up_next_taps_and_closing_with_unfocusable_openers(self):
        up_next = self.js_function("renderUpNext")
        self.assertIn("fullToggle.focus()", up_next.split("addEventListener('click'", 1)[1])
        close = self.js_function("closeFullPlayer")
        self.assertIn("canFocus(fullPlayerOpener)", close)
        self.assertIn("nowOpen", close)
        helper = self.js_function("canFocus")
        program = "class HTMLElement {}\nconst document = { body: { tag: 'body' } };\n" + helper + """
const make = (overrides = {}) => Object.assign(new HTMLElement(), {
  isConnected: true, disabled: false, closest: () => null, getClientRects: () => [1],
}, overrides);
const body = document.body;
console.log(JSON.stringify([
  canFocus(make()),
  canFocus(null),
  canFocus(body),
  canFocus({ isConnected: true }),
  canFocus(make({ isConnected: false })),
  canFocus(make({ disabled: true })),
  canFocus(make({ closest: () => ({}) })),
  canFocus(make({ getClientRects: () => [] })),
]));
"""
        self.assertEqual(self.run_node(program), [True, False, False, False, False, False, False, False])

    def test_open_button_label_names_the_real_track(self):
        self.assertIn("nowOpen.setAttribute('aria-label'", self.js_function("updateNowPlaying"))
        self.assertIn("track.title", self.js_function("updateNowPlaying").split("nowOpen.setAttribute('aria-label'", 1)[1].split(";", 1)[0])
        show_login = self.script.split("function showLogin()", 1)[1].split("function showApp", 1)[0]
        self.assertIn("nowOpen.setAttribute('aria-label', 'Abrir reproductor completo')", show_login)

    def test_reconcile_queue_keeps_the_current_track_or_a_cursor_where_it_was(self):
        program = self.js_function("reconcileQueue") + """
const tracks = ids => ids.map(id => ({ id, title: `t${id}` }));
const ids = result => ({ queue: result.queue.map(track => track.id), index: result.index, detached: result.detached });
console.log(JSON.stringify([
  ids(reconcileQueue(tracks([1, 2, 3, 4]), 2, false, tracks([1, 3, 4]))),
  ids(reconcileQueue(tracks([1, 2, 3, 4]), 2, false, tracks([1, 2, 4]))),
  ids(reconcileQueue(tracks([1, 2, 3, 4]), 0, false, tracks([2, 3, 4]))),
  ids(reconcileQueue(tracks([3, 1, 2]), 1, false, tracks([1, 2, 3, 9]))),
  ids(reconcileQueue(tracks([1, 2]), 1, false, tracks([1]))),
  ids(reconcileQueue(tracks([1]), 0, false, tracks([]))),
  ids(reconcileQueue(tracks([1, 2, 4]), 1, true, tracks([1, 4]))),
]));
"""
        out = self.run_node(program)
        self.assertEqual(out[0], {"queue": [1, 3, 4], "index": 1, "detached": False})
        self.assertEqual(out[1], {"queue": [1, 2, 4], "index": 1, "detached": True})
        self.assertEqual(out[2], {"queue": [2, 3, 4], "index": -1, "detached": True})
        self.assertEqual(out[3], {"queue": [3, 1, 2, 9], "index": 1, "detached": False})
        self.assertEqual(out[4], {"queue": [1], "index": 0, "detached": True})
        self.assertEqual(out[5], {"queue": [], "index": -1, "detached": True})
        self.assertEqual(out[6], {"queue": [1, 4], "index": 0, "detached": True})

    def test_playback_follows_the_reloaded_playlist_without_stale_buttons(self):
        reload_ = self.js_function("openPlaylist")
        self.assertIn("playbackListId === playlist.id", reload_)
        self.assertIn("reconcilePlayback(", reload_)
        body = self.js_function("reconcilePlayback")
        self.assertIn("reconcileQueue(", body)
        self.assertIn("activeButton = ", body)
        self.assertIn("currentDetached", body)
        self.assertIn("classList.add('active')", body)
        play_track = self.js_function("playTrack")
        self.assertIn("currentDetached = false", play_track)
        self.assertIn("playbackListId", play_track)
        relative = self.js_function("playRelative")
        self.assertIn("currentDetached", relative)
        self.assertRegex(relative, r"!currentDetached && playbackTracks\.length === 1")
        now = self.js_function("updateNowPlaying")
        self.assertIn("currentDetached", now)
        self.assertIn("fullAdd.disabled", now)
        self.assertIn("currentDetached", self.js_function("renderUpNext"))
        show_login = self.script.split("function showLogin()", 1)[1].split("function showApp", 1)[0]
        self.assertIn("currentDetached = false", show_login)
        self.assertIn("playbackListId = null", show_login)
        self.assertIn("selectedPlaylist.name, selectedPlaylist.id)", self.js_function("playPlaylist"))

    def test_playback_errors_have_a_visible_status_in_both_players(self):
        mini = self.html.split('<footer class="player"', 1)[1].split("</footer>", 1)[0]
        self.assertRegex(mini, r'<p id="player-status" class="player-status"[^>]*role="status"[^>]*hidden>')
        full = self.html.split('id="full-player"', 1)[1].split("</section>", 1)[0]
        self.assertRegex(full, r'<p id="full-status" class="full-status"[^>]*role="status"[^>]*hidden>')
        self.assertIn("function setPlayerStatus", self.script)
        status = self.js_function("setPlayerStatus")
        self.assertIn("playerStatus", status)
        self.assertIn("fullStatus", status)
        play_audio = self.js_function("playAudio")
        self.assertIn("setPlayerStatus(", play_audio)
        self.assertNotIn("searchStatus", play_audio)
        self.assertIn("audio.addEventListener('playing', () => setPlayerStatus(''))", self.script)
        self.assertIn("setPlayerStatus('')", self.js_function("playTrack"))
        show_login = self.script.split("function showLogin()", 1)[1].split("function showApp", 1)[0]
        self.assertIn("setPlayerStatus('')", show_login)
        self.assertRegex(self.css, r"\.player-status \{[^}]*position: absolute[^}]*bottom: 100%")
        self.assertRegex(self.css, r"\.full-status \{")

    def test_small_navigation_and_input_details(self):
        self.assertRegex(self.html, r'<input id="full-progress" type="range" min="0" max="100" step="1"')
        tab = self.script.split("tab.addEventListener('click', () => {", 1)[1].split("switchView(tab.dataset.view);", 1)[0]
        self.assertIn("isPlaylistDetailScreen()", tab)
        self.assertIn("closePlaylistDetail()", tab)
        close = self.js_function("closePlaylistDetail")
        self.assertNotIn("if (mobileQuery.matches) document.querySelector('#playlists-title')", close)
        self.assertIn("document.querySelector('#playlists-title').focus", close)
        row = self.js_function("makeTrackRow")
        dbl = row.split("addEventListener('dblclick'", 1)[1].split("return row", 1)[0]
        self.assertIn("mobileQuery.matches", dbl)
        self.assertIn("closest('button')", dbl)
        self.assertIn("options.playlistId ?? null", dbl)
        detail_open = self.html.split('<section class="playlist-detail"', 1)[1].split(">", 1)[0]
        self.assertNotIn("aria-live", detail_open)
        self.assertEqual(len(re.findall(r'<section class="playlist-detail"[^>]*aria-live', self.html)), 0)

    def test_row_glyph_never_competes_with_the_art_letter(self):
        glyph = re.search(r"^\.track-glyph \{([^}]*)\}", self.css, re.M).group(1)
        self.assertIn("opacity: 0", glyph)
        self.assertRegex(self.css, r"\.track\.active \.track-glyph[^{]*\{[^}]*opacity: 1")
        self.assertRegex(self.css, r"\.track-play:focus-visible \.track-glyph[^{]*\{[^}]*opacity: 1")
        hover = re.search(r"@media \(hover: hover\) \{[^@]*?\.track-play:hover \.track-glyph[^{]*\{[^}]*opacity: 1", self.css)
        self.assertIsNotNone(hover)
        self.assertRegex(self.css, r"\.track\.active \.track-play \.art[^{]*\{[^}]*color: transparent")
        self.assertRegex(self.css, r"\.track-play:focus-visible \.art[^{]*\{[^}]*color: transparent")

    def test_first_load_after_deploy_cannot_mix_new_html_with_old_assets(self):
        self.assertIn('<link rel="stylesheet" href="/styles.css?v=11">', self.html)
        self.assertIn('<script src="/app.js?v=11"></script>', self.html)
        shell = self.worker.split("const APP_SHELL = [", 1)[1].split("];", 1)[0]
        self.assertIn("'/styles.css?v=11'", shell)
        self.assertIn("'/app.js?v=11'", shell)
        self.assertNotIn("'/styles.css'", shell)
        self.assertNotIn("'/app.js'", shell)
        guard = self.worker.split("self.addEventListener('fetch'", 1)[1].split("request.mode === 'navigate'", 1)[0]
        self.assertIn("url.pathname.startsWith('/media/')", guard)
        self.assertIn("url.pathname.startsWith('/api/')", guard)

    def test_add_dialog_opens_at_once_and_reports_errors_inside_itself(self):
        dialog = self.html.split('<dialog id="add-dialog"', 1)[1].split("</dialog>", 1)[0]
        self.assertRegex(dialog, r'<p id="add-dialog-status" class="form-message"[^>]*role="status"[^>]*hidden>')
        self.assertIn("const addDialogStatus = document.querySelector('#add-dialog-status')", self.script)
        body = self.js_function("openAddDialog")
        self.assertNotIn("playlist-message", body)
        before_wait = body.split("await loadPlaylists", 1)[0]
        self.assertIn("addDialog.showModal()", before_wait)
        self.assertIn("Cargando", before_wait)
        close = self.script.split("addDialog.addEventListener('close'", 1)[1].split("});", 1)[0]
        self.assertIn("setMessage(addDialogStatus, '')", close)
        program = "\n".join([
            self.js_function("setMessage"), self.js_function("reportAsync"), self.js_function("openAddDialog"),
        ]) + r"""
const makeEl = () => ({ hidden: true, dataset: {}, textContent: '', children: [], handlers: {}, disabled: false, isConnected: true,
  replaceChildren() { this.children = []; }, append(...nodes) { this.children.push(...nodes); },
  addEventListener(name, handler) { this.handlers[name] = handler; } });
const els = {};
const document = { querySelector: selector => (els[selector] ??= makeEl()), createElement: () => makeEl() };
const addDialogStatus = els['#add-dialog-status'] = makeEl();
const addDialog = { open: false, showModal() { this.open = true; }, close() { this.open = false; } };
let addDialogRequest = 0;
let pendingTrack = null;
let playlists = [];
let alive = true;
let loadBehaviour;
let postBehaviour;
const captureSession = () => 1;
const isSessionCurrent = () => alive;
const loadPlaylists = () => loadBehaviour();
const authenticatedJson = () => postBehaviour();
const track = { id: 7, title: 'Tema' };
const tick = () => new Promise(resolve => setTimeout(resolve, 0));
const snapshot = () => ({ text: addDialogStatus.textContent, kind: addDialogStatus.dataset.kind, hidden: addDialogStatus.hidden });
(async () => {
  const out = {};
  loadBehaviour = async () => { throw new Error('sin red'); };
  let pending = openAddDialog(track);
  out.loading = { open: addDialog.open, ...snapshot() };
  await pending;
  out.loadError = snapshot();
  out.touchedHiddenMessage = '#playlist-message' in els;

  addDialog.open = false;
  loadBehaviour = async () => { addDialogRequest += 1; throw new Error('tarde'); };
  await openAddDialog(track);
  out.staleError = snapshot();

  addDialog.open = false;
  loadBehaviour = async () => { const error = new Error('Sesión'); error.status = 401; throw error; };
  await openAddDialog(track);
  out.unauthorised = snapshot();

  addDialog.open = false;
  loadBehaviour = async () => { playlists = [{ id: 3, name: 'Lista', track_count: 0 }]; return true; };
  await openAddDialog(track);
  out.ready = snapshot();
  const button = els['#add-dialog-lists'].children[0];
  postBehaviour = async () => { throw new Error('no se pudo añadir'); };
  button.handlers.click();
  await tick();
  out.postError = snapshot();
  out.buttonReenabled = button.disabled === false;

  postBehaviour = async () => { addDialogRequest += 1; throw new Error('de otra apertura'); };
  setMessage(addDialogStatus, '');
  button.handlers.click();
  await tick();
  out.stalePostError = snapshot();
  console.log(JSON.stringify(out));
})();
"""
        out = self.run_node(program)
        self.assertTrue(out["loading"]["open"])
        self.assertIn("Cargando", out["loading"]["text"])
        self.assertFalse(out["loading"]["hidden"])
        self.assertEqual((out["loadError"]["text"], out["loadError"]["kind"], out["loadError"]["hidden"]), ("sin red", "error", False))
        self.assertFalse(out["touchedHiddenMessage"])
        self.assertTrue(out["staleError"]["hidden"] or "tarde" not in out["staleError"]["text"])
        self.assertNotIn("Sesión", out["unauthorised"]["text"])
        self.assertTrue(out["ready"]["hidden"])
        self.assertEqual((out["postError"]["text"], out["postError"]["kind"]), ("no se pudo añadir", "error"))
        self.assertTrue(out["buttonReenabled"])
        self.assertNotIn("de otra apertura", out["stalePostError"]["text"])

    def test_new_playlist_open_failure_goes_to_the_detail_status(self):
        submit = self.script.split("document.querySelector('#playlist-form').addEventListener('submit', ", 1)[1].split("\n});\n", 1)[0]
        self.assertIn("playlistDetailStatus", submit)
        program = self.js_function("setMessage") + "\nconst handler = " + submit + "\n};\n" + r"""
const makeEl = () => ({ hidden: true, dataset: {}, textContent: '', value: '' });
const els = { '#playlist-name': makeEl(), '#playlist-message': makeEl() };
const document = { querySelector: selector => els[selector] };
const playlistDetailStatus = makeEl();
let playlistMutationRequest = 0;
let playlistRequest = 0;
let alive = true;
const captureSession = () => 1;
const isSessionCurrent = () => alive;
let post, load, open;
const authenticatedJson = () => post();
const loadPlaylists = () => load();
const openPlaylist = () => open();
const view = el => ({ text: el.textContent, kind: el.dataset.kind, hidden: el.hidden });
const run = async () => {
  els['#playlist-message'] = makeEl();
  playlistDetailStatus.hidden = true;
  playlistDetailStatus.textContent = '';
  const submitter = { disabled: false };
  await handler({ preventDefault() {}, submitter });
  return { message: view(els['#playlist-message']), detail: view(playlistDetailStatus), submitter: submitter.disabled };
};
(async () => {
  const created = async () => ({ playlist: { id: 1, name: 'Nueva' } });
  const out = {};
  post = created; load = async () => true; open = async () => { throw new Error('no abre'); };
  out.openFails = await run();
  post = created; load = async () => { throw new Error('no recarga'); }; open = async () => {};
  out.loadFails = await run();
  post = async () => { throw new Error('no crea'); }; load = async () => true; open = async () => {};
  out.postFails = await run();
  post = created; load = async () => true; open = async () => {};
  out.allGood = await run();
  console.log(JSON.stringify(out));
})();
"""
        out = self.run_node(program)
        self.assertEqual(out["openFails"]["detail"]["text"], "no abre")
        self.assertEqual(out["openFails"]["detail"]["kind"], "error")
        self.assertNotEqual(out["openFails"]["message"]["kind"], "error")
        self.assertNotIn("no abre", out["openFails"]["message"]["text"])
        self.assertEqual((out["loadFails"]["message"]["text"], out["loadFails"]["message"]["kind"]), ("no recarga", "error"))
        self.assertTrue(out["loadFails"]["detail"]["hidden"])
        self.assertEqual((out["postFails"]["message"]["text"], out["postFails"]["message"]["kind"]), ("no crea", "error"))
        self.assertTrue(out["postFails"]["detail"]["hidden"])
        self.assertTrue(out["allGood"]["detail"]["hidden"])
        self.assertIn("creada", out["allGood"]["message"]["text"])
        for case in out.values():
            self.assertFalse(case["submitter"])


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
