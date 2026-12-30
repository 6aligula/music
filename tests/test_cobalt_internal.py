import http.server
import json
import os
import subprocess
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from app import server as server_module
from app.server import (
    BoundedDnsResolver,
    CobaltImporter,
    ImportManager,
    download_cobalt_tunnel_with_curl,
    download_with_curl,
    request_cobalt_internal_with_curl,
    validate_cobalt_internal_base,
    validate_cobalt_internal_endpoint,
)

_VALID_COBALT_RESPONSE = json.dumps(
    {"status": "tunnel", "url": "http://example.invalid/tunnel", "filename": "a.mp3"}
)

_VALID_TUNNEL_QUERY = (
    "id=Abcdefghijklmnopqrstu&exp=1763900000000&"
    f"sig={'S' * 43}&sec={'E' * 43}&iv={'I' * 22}"
)


def _valid_tunnel_url(base: str) -> str:
    return base.rstrip("/") + "/tunnel?" + _VALID_TUNNEL_QUERY


def _curl_config_value(config_text: str, key: str):
    for line in config_text.splitlines():
        line = line.strip()
        if line.startswith(f"{key} = "):
            value = line.split("=", 1)[1].strip()
            if value.startswith('"') and value.endswith('"'):
                value = value[1:-1].replace('\\"', '"').replace("\\\\", "\\")
            return value
    return None


def _find_curl_cmdlines():
    found = []
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit():
            continue
        try:
            raw = (entry / "cmdline").read_bytes()
        except OSError:
            continue
        parts = raw.split(b"\x00")
        if parts and parts[0].rsplit(b"/", 1)[-1] == b"curl":
            found.append(raw)
    return found


class ValidateCobaltInternalEndpointTests(unittest.TestCase):
    base = "http://cobalt:9000/"

    def test_base_accepts_only_an_exact_ascii_origin(self):
        self.assertEqual(validate_cobalt_internal_base(self.base), self.base)
        for value in (
            "http://cobalt:9000/tunnel",
            "http://cobalt:9000/?x=1",
            "http://user@cobalt:9000/",
            "http://cobalt:9000/#fragment",
            "http://bücher.de:9000/",
            "http://cobalt.:9000/",
            "http://cobalt:not-a-port/",
        ):
            with self.subTest(value=value), self.assertRaises(ValueError):
                validate_cobalt_internal_base(value)

    def test_base_rejects_percent_bearing_hosts_and_invalid_ports(self):
        for value in (
            "http://%63obalt:9000/",
            "http://[2606:4700:4700::1111%25eth0]:9000/",
            "http://cobalt:not-a-port/",
            "http://cobalt:0/",
            "http://cobalt:65536/",
            "http://127.0.0.1:0/",
            "http://[::1]:65536/",
        ):
            with self.subTest(value=value), self.assertRaises(ValueError):
                validate_cobalt_internal_base(value)

    def test_tunnel_validator_does_not_accept_the_origin_as_a_tunnel(self):
        with self.assertRaises(ValueError):
            validate_cobalt_internal_endpoint(self.base, self.base)

    def test_rejects_lookalike_hostname(self):
        with self.assertRaises(ValueError):
            validate_cobalt_internal_endpoint("http://cobalt.evil:9000/", self.base)

    def test_rejects_embedded_credentials(self):
        with self.assertRaises(ValueError):
            validate_cobalt_internal_endpoint("http://user:pass@cobalt:9000/", self.base)

    def test_rejects_even_empty_userinfo(self):
        for value in ("http://@cobalt:9000/", "http://@cobalt:9000/tunnel"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                validate_cobalt_internal_endpoint(value, self.base)

    def test_rejects_all_ascii_controls_before_curl_config(self):
        for control in ("\n", "\r", "\x00", "\x01", "\x1f", "\x7f"):
            value = f"http://cobalt:9000/tunnel?id=a{control}header=Injected"
            with self.subTest(control=repr(control)), self.assertRaises(ValueError):
                validate_cobalt_internal_endpoint(value, self.base)

    def test_rejects_unexpected_port(self):
        with self.assertRaises(ValueError):
            validate_cobalt_internal_endpoint("http://cobalt:1234/", self.base)

    def test_rejects_fragment(self):
        with self.assertRaises(ValueError):
            validate_cobalt_internal_endpoint("http://cobalt:9000/#frag", self.base)

    def test_rejects_unexpected_path(self):
        with self.assertRaises(ValueError):
            validate_cobalt_internal_endpoint("http://cobalt:9000/etc/passwd", self.base)

    def test_accepts_a_real_cobalt_11_7_1_tunnel_url(self):
        endpoint = _valid_tunnel_url(self.base)
        self.assertEqual(
            validate_cobalt_internal_endpoint(endpoint, self.base),
            endpoint,
        )

    def test_accepts_each_required_query_once_in_any_order(self):
        reordered = self.base + "tunnel?" + "&".join(reversed(_VALID_TUNNEL_QUERY.split("&")))
        self.assertEqual(validate_cobalt_internal_endpoint(reordered, self.base), reordered)

    def test_ascii_punycode_is_preserved_for_base_and_tunnel(self):
        base = "http://xn--bcher-kva.de:9000/"
        endpoint = _valid_tunnel_url(base)
        self.assertEqual(validate_cobalt_internal_base(base), base)
        self.assertEqual(validate_cobalt_internal_endpoint(endpoint, base), endpoint)

    def test_tunnel_query_matches_the_exact_cobalt_11_7_1_contract(self):
        valid = _valid_tunnel_url(self.base)
        cases = (
            self.base + "tunnel",
            valid.replace("id=Abcdefghijklmnopqrstu&", ""),
            valid + "&extra=x",
            valid + "&id=Abcdefghijklmnopqrstu",
            valid.replace("id=Abcdefghijklmnopqrstu", "id="),
            valid.replace("Abcdefghijklmnopqrstu", "A" * 20),
            valid.replace("Abcdefghijklmnopqrstu", "A" * 22),
            valid.replace("1763900000000", "176390000000"),
            valid.replace("1763900000000", "17639000000000"),
            valid.replace("S" * 43, "S" * 42),
            valid.replace("E" * 43, "E" * 44),
            valid.replace("I" * 22, "I" * 21),
            valid.replace("Abcdefghijklmnopqrstu", "Abcdefghijklmnopqr%74u"),
            valid.replace("1763900000000", "%31" + "763900000000"),
            valid.replace("S" * 43, "S" * 42 + "."),
            valid.replace("&exp=", "&&exp="),
        )
        for endpoint in cases:
            with self.subTest(endpoint=endpoint), self.assertRaises(ValueError):
                validate_cobalt_internal_endpoint(endpoint, self.base)

    def test_tunnel_rejects_percent_hosts_and_invalid_ports(self):
        for base in (
            "http://%63obalt:9000/",
            "http://[2606:4700:4700::1111%25eth0]:9000/",
            "http://cobalt:0/",
            "http://cobalt:65536/",
        ):
            endpoint = _valid_tunnel_url(base)
            with self.subTest(endpoint=endpoint), self.assertRaises(ValueError):
                validate_cobalt_internal_endpoint(endpoint, base)

    def test_tunnel_rejects_invalid_endpoint_ports_with_a_valid_base(self):
        cases = (
            (self.base, "http://cobalt:{port}/"),
            ("http://1.1.1.1:9000/", "http://1.1.1.1:{port}/"),
            ("http://[2606:4700:4700::1111]:9000/", "http://[2606:4700:4700::1111]:{port}/"),
        )
        for base, template in cases:
            for port in ("bad", "0", "65536"):
                endpoint = _valid_tunnel_url(template.format(port=port))
                with self.subTest(endpoint=endpoint), self.assertRaisesRegex(
                    ValueError, "^El endpoint interno de Cobalt no es válido$"
                ):
                    validate_cobalt_internal_endpoint(endpoint, base)

    def test_rejects_non_ascii_and_trailing_dot_tunnel_hosts(self):
        cases = (
            ("http://bücher.de:9000/tunnel?id=abc", "http://bücher.de:9000/"),
            ("http://cobalt.:9000/tunnel?id=abc", "http://cobalt.:9000/"),
        )
        for value, base in cases:
            with self.subTest(value=value), self.assertRaises(ValueError):
                validate_cobalt_internal_endpoint(value, base)

    def test_rejects_mismatched_scheme(self):
        with self.assertRaises(ValueError):
            validate_cobalt_internal_endpoint("https://cobalt:9000/", self.base)

    def test_import_endpoint_handler_never_feeds_user_input_into_the_internal_validator(self):
        source = Path("app/server.py").read_text()
        import_handler = source.split('if path != "/api/import":', 1)[1].split("def do_DELETE", 1)[0]
        self.assertNotIn("validate_cobalt_internal_endpoint(source_url", import_handler)
        self.assertNotIn("validate_cobalt_internal_endpoint(payload", import_handler)


class RequestCobaltInternalWithCurlTests(unittest.TestCase):
    base = "http://cobalt:9000/"

    def _mock_run(self, response_text, returncode=0, stderr="", captured_configs=None):
        def run(command, **kwargs):
            config_path = command[command.index("--config") + 1]
            config_text = Path(config_path).read_text()
            if captured_configs is not None:
                captured_configs.append(config_text)
            output_path = _curl_config_value(config_text, "output")
            Path(output_path).write_text(response_text)
            return type("Result", (), {"returncode": returncode, "stdout": "", "stderr": stderr})()

        return run

    def test_sends_a_hardened_argument_list_without_a_shell(self):
        configs = []
        run = self._mock_run(_VALID_COBALT_RESPONSE, captured_configs=configs)
        with patch("app.server.subprocess.run", side_effect=run) as mock_run:
            request_cobalt_internal_with_curl(self.base, {"url": "https://video.example/"}, self.base)
        args, kwargs = mock_run.call_args
        command = args[0]
        self.assertEqual(command[0], "curl")
        self.assertIn("--config", command)
        self.assertNotIn("shell", kwargs)
        self.assertIn("timeout", kwargs)
        self.assertIs(kwargs["stdout"], subprocess.DEVNULL)
        self.assertIs(kwargs["stderr"], subprocess.DEVNULL)
        self.assertNotIn("capture_output", kwargs)
        config_text = configs[0]
        self.assertIn("noproxy", config_text)
        self.assertIn("connect-timeout", config_text)
        self.assertIn("max-time", config_text)
        self.assertIn("max-filesize", config_text)
        self.assertIn("Accept: application/json", config_text)
        self.assertIn("Content-Type: application/json", config_text)
        self.assertNotIn("-L", command)
        self.assertNotIn("--location", command)
        self.assertNotIn("location", config_text)


    def test_rejects_an_endpoint_outside_the_configured_base(self):
        with self.assertRaises(ValueError):
            request_cobalt_internal_with_curl("http://cobalt.evil:9000/", {}, self.base)

    def test_raises_a_typed_error_on_non_json_response(self):
        run = self._mock_run("not json")
        with patch("app.server.subprocess.run", side_effect=run):
            with self.assertRaises(ValueError):
                request_cobalt_internal_with_curl(self.base, {}, self.base)


    def test_rejects_an_oversized_response_without_loading_it_fully(self):
        huge = "x" * 200000
        run = self._mock_run(huge)
        with patch("app.server.subprocess.run", side_effect=run):
            with self.assertRaises(ValueError):
                request_cobalt_internal_with_curl(self.base, {}, self.base)

    def test_cleans_up_its_private_temporary_files(self):
        recorded_paths = []

        def run(command, **kwargs):
            config_path = command[command.index("--config") + 1]
            recorded_paths.append(config_path)
            config_text = Path(config_path).read_text()
            output_path = _curl_config_value(config_text, "output")
            recorded_paths.append(output_path)
            Path(output_path).write_text(_VALID_COBALT_RESPONSE)
            return type("Result", (), {"returncode": 0, "stdout": "", "stderr": ""})()

        with patch("app.server.subprocess.run", side_effect=run):
            request_cobalt_internal_with_curl(self.base, {}, self.base)
        self.assertEqual(len(recorded_paths), 2)
        for path in recorded_paths:
            self.assertFalse(Path(path).exists())

    def test_cleans_output_if_config_creation_fails(self):
        created = []
        real_mkstemp = tempfile.mkstemp

        def recording_mkstemp(*args, **kwargs):
            fd, path = real_mkstemp(*args, **kwargs)
            created.append(path)
            return fd, path

        with patch("app.server.tempfile.mkstemp", side_effect=recording_mkstemp), \
                patch("app.server._write_private_curl_config", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                request_cobalt_internal_with_curl(self.base, {}, self.base)
        self.assertEqual(len(created), 1)
        self.assertFalse(Path(created[0]).exists())

    def test_http_error_code_is_validated_before_it_can_escape(self):
        run = self._mock_run(
            json.dumps({"status": "error", "error": {"code": "x" * 201}}),
            returncode=22,
        )
        with patch("app.server.subprocess.run", side_effect=run):
            with self.assertRaises(ValueError) as caught:
                request_cobalt_internal_with_curl(self.base, {}, self.base)
        self.assertNotIn("x" * 201, str(caught.exception))

    def test_unsafe_error_codes_become_generic(self):
        for code in (
            "https://evil.invalid/?sig=SECRET",
            "x INJECTED",
            "x\nINJECTED",
            "á",
            "",
        ):
            run = self._mock_run(
                json.dumps({"status": "error", "error": {"code": code}}), returncode=22
            )
            with self.subTest(code=repr(code)), patch("app.server.subprocess.run", side_effect=run):
                with self.assertRaises(ValueError) as caught:
                    request_cobalt_internal_with_curl(self.base, {}, self.base)
            self.assertEqual(str(caught.exception), "No se pudo preparar el audio")

    def test_timeout_has_no_captured_output_to_retain(self):
        observed = {}

        def timeout(command, **kwargs):
            observed.update(kwargs)
            raise subprocess.TimeoutExpired(command, 100)

        with patch("app.server.subprocess.run", side_effect=timeout):
            with self.assertRaises(subprocess.TimeoutExpired) as caught:
                request_cobalt_internal_with_curl(self.base, {}, self.base)
        self.assertIs(observed["stdout"], subprocess.DEVNULL)
        self.assertIs(observed["stderr"], subprocess.DEVNULL)
        self.assertIsNone(caught.exception.output)
        self.assertIsNone(caught.exception.stderr)


class CurlConfigInjectionRealProbeTests(unittest.TestCase):
    def test_percent_hosts_never_execute_the_curl_sentinel_for_base_or_tunnel(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            marker = root / "curl-ran"
            fake_curl = root / "curl"
            fake_curl.write_text(f"#!/bin/sh\ntouch '{marker}'\nexit 99\n")
            fake_curl.chmod(0o755)
            valid_base = "http://cobalt:9000/"
            unsafe_base = "http://%63obalt:9000/"
            with patch.dict(os.environ, {"PATH": f"{root}:{os.environ['PATH']}"}):
                with self.assertRaises(ValueError):
                    request_cobalt_internal_with_curl(unsafe_base, {}, valid_base)
                with self.assertRaises(ValueError):
                    download_cobalt_tunnel_with_curl(
                        _valid_tunnel_url(unsafe_base), root / "audio.part", 100, valid_base
                    )
            self.assertFalse(marker.exists(), "curl llegó a ejecutarse para un origen inseguro")

    def test_controls_are_rejected_before_curl_and_server_observes_no_request(self):
        observed = []

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                observed.append((self.path, dict(self.headers)))
                self.send_response(200)
                self.end_headers()

            def log_message(self, *args):
                pass

        server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        base = f"http://127.0.0.1:{server.server_port}/"
        try:
            for control in ("\n", "\r", "\x00", "\x01", "\x1f", "\x7f"):
                malicious = f"{base}tunnel?id=a{control}header = X-Injected: yes"
                with self.subTest(control=repr(control)), self.assertRaises(ValueError):
                    request_cobalt_internal_with_curl(malicious, {}, base)
        finally:
            server.shutdown()
            server.server_close()
        self.assertEqual(observed, [])

    def test_quotes_and_backslashes_are_escaped_and_tunnel_target_is_preserved(self):
        observed = []

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                observed.append(self.path)
                body = b"audio"
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        base = f"http://127.0.0.1:{server.server_port}/"
        endpoint = _valid_tunnel_url(base)
        try:
            with tempfile.TemporaryDirectory() as tmp:
                download_cobalt_tunnel_with_curl(
                    endpoint, Path(tmp) / "audio.part", 100, base
                )
        finally:
            server.shutdown()
            server.server_close()
        self.assertEqual(observed, [f'/tunnel?{_VALID_TUNNEL_QUERY}'])


class DownloadCobaltTunnelWithCurlTests(unittest.TestCase):
    base = "http://cobalt:9000/"
    tunnel_url = _valid_tunnel_url(base)

    def _run_with(self, write_bytes, returncode=0, stderr=""):
        commands = []
        configs = []

        def run(command, **kwargs):
            commands.append(command)
            config_path = command[command.index("--config") + 1]
            config_text = Path(config_path).read_text()
            configs.append(config_text)
            output_path = _curl_config_value(config_text, "output")
            Path(output_path).write_bytes(write_bytes)
            return type("Result", (), {"returncode": returncode, "stderr": stderr})()

        return commands, configs, run

    def test_rejects_a_url_outside_the_configured_internal_base(self):
        with tempfile.TemporaryDirectory() as tmp:
            destination = Path(tmp) / "audio.part"
            with self.assertRaises(ValueError):
                download_cobalt_tunnel_with_curl(
                    "http://cobalt.evil:9000/tunnel", destination, 100, self.base
                )

    def test_rejects_control_characters_in_every_config_value_before_curl(self):
        with tempfile.TemporaryDirectory() as tmp, patch("app.server.subprocess.run") as run:
            destination = Path(tmp) / "audio.part"
            with self.assertRaises(ValueError):
                download_cobalt_tunnel_with_curl(
                    self.tunnel_url, destination, "10\nurl = file:///etc/passwd", self.base
                )
        run.assert_not_called()

    def test_empty_download_fails(self):
        commands, configs, run = self._run_with(b"")
        with tempfile.TemporaryDirectory() as tmp, patch("app.server.subprocess.run", side_effect=run):
            destination = Path(tmp) / "audio.part"
            with self.assertRaises(ValueError):
                download_cobalt_tunnel_with_curl(self.tunnel_url, destination, 100, self.base)

    def test_oversized_download_fails(self):
        commands, configs, run = self._run_with(b"x" * 10)
        with tempfile.TemporaryDirectory() as tmp, patch("app.server.subprocess.run", side_effect=run):
            destination = Path(tmp) / "audio.part"
            with self.assertRaises(ValueError):
                download_cobalt_tunnel_with_curl(self.tunnel_url, destination, 5, self.base)

    def test_curl_failure_raises_a_sanitized_error_without_the_signed_url(self):
        commands, configs, run = self._run_with(
            b"", returncode=22, stderr="curl: (22) error fetching http://cobalt:9000/tunnel?sig=SECRETSIG"
        )
        with tempfile.TemporaryDirectory() as tmp, patch("app.server.subprocess.run", side_effect=run):
            destination = Path(tmp) / "audio.part"
            with self.assertRaises(ValueError) as caught:
                download_cobalt_tunnel_with_curl(self.tunnel_url, destination, 100, self.base)
        self.assertNotIn("SECRETSIG", str(caught.exception))

    def test_successful_download_writes_the_expected_bytes_without_resolve_or_redirects(self):
        commands, configs, run = self._run_with(b"mp3-bytes")
        with tempfile.TemporaryDirectory() as tmp, patch("app.server.subprocess.run", side_effect=run):
            destination = Path(tmp) / "audio.part"
            total = download_cobalt_tunnel_with_curl(self.tunnel_url, destination, 100, self.base)
            self.assertEqual(total, 9)
            self.assertEqual(destination.read_bytes(), b"mp3-bytes")
        command = commands[0]
        config_text = configs[0]
        self.assertEqual(command[0], "curl")
        self.assertIn("--config", command)
        self.assertNotIn("--resolve", command)
        self.assertNotIn("-L", command)
        self.assertNotIn("--location", command)
        self.assertNotIn("resolve", config_text)
        self.assertNotIn("location", config_text)
        self.assertIn("noproxy", config_text)
        self.assertIn("max-filesize", config_text)
        self.assertNotIn(self.tunnel_url, " ".join(command))

    def test_discards_curl_output_instead_of_capturing_it(self):
        commands, configs, run = self._run_with(b"mp3-bytes")
        with tempfile.TemporaryDirectory() as tmp, patch(
            "app.server.subprocess.run", side_effect=run
        ) as mocked:
            download_cobalt_tunnel_with_curl(
                self.tunnel_url, Path(tmp) / "audio.part", 100, self.base
            )
        kwargs = mocked.call_args.kwargs
        self.assertIs(kwargs["stdout"], subprocess.DEVNULL)
        self.assertIs(kwargs["stderr"], subprocess.DEVNULL)
        self.assertNotIn("capture_output", kwargs)

    def test_cleans_up_its_private_config_file(self):
        recorded_paths = []

        def run(command, **kwargs):
            config_path = command[command.index("--config") + 1]
            recorded_paths.append(config_path)
            config_text = Path(config_path).read_text()
            output_path = _curl_config_value(config_text, "output")
            Path(output_path).write_bytes(b"mp3-bytes")
            return type("Result", (), {"returncode": 0, "stderr": ""})()

        with tempfile.TemporaryDirectory() as tmp, patch("app.server.subprocess.run", side_effect=run):
            destination = Path(tmp) / "audio.part"
            download_cobalt_tunnel_with_curl(self.tunnel_url, destination, 100, self.base)
        self.assertEqual(len(recorded_paths), 1)
        self.assertFalse(Path(recorded_paths[0]).exists())


class CobaltImporterInternalRoutingTests(unittest.TestCase):
    base = "http://cobalt:9000/"

    def _importer(self, media_url, public_calls, internal_calls):
        def api_requester(endpoint, payload):
            return {"status": "tunnel", "url": media_url, "filename": "Tema.mp3"}

        def public_stream_downloader(url, destination, max_bytes):
            public_calls.append(url)
            destination.write_bytes(b"public-audio")
            return 12

        def internal_stream_downloader(url, destination, max_bytes):
            internal_calls.append(url)
            destination.write_bytes(b"internal-audio")
            return 15

        return CobaltImporter(
            self.base,
            api_requester=api_requester,
            stream_downloader=public_stream_downloader,
            cobalt_internal_base=self.base,
            internal_stream_downloader=internal_stream_downloader,
        )

    def test_construction_fails_closed_without_an_internal_downloader(self):
        with self.assertRaises(ValueError):
            CobaltImporter(
                self.base,
                api_requester=lambda endpoint, payload: {},
                cobalt_internal_base=self.base,
            )

    def test_exact_internal_tunnel_url_uses_the_internal_downloader(self):
        public_calls, internal_calls = [], []
        tunnel_url = _valid_tunnel_url(self.base)
        importer = self._importer(tunnel_url, public_calls, internal_calls)
        with tempfile.TemporaryDirectory() as tmp:
            track = importer.download("https://video.example/1", Path(tmp))
        self.assertEqual(internal_calls, [tunnel_url])
        self.assertEqual(public_calls, [])
        self.assertEqual(track["bytes"], 15)

    def test_public_https_url_uses_the_public_downloader_with_ip_pinning_preserved(self):
        public_calls, internal_calls = [], []
        importer = self._importer("https://cdn.example/file.mp3", public_calls, internal_calls)
        with tempfile.TemporaryDirectory() as tmp, \
                patch("app.server.socket.getaddrinfo", return_value=[(2, 1, 6, "", ("1.1.1.1", 443))]):
            track = importer.download("https://video.example/1", Path(tmp))
        self.assertEqual(public_calls, ["https://cdn.example/file.mp3"])
        self.assertEqual(internal_calls, [])
        self.assertEqual(track["bytes"], 12)

    def test_rejects_a_private_host_that_is_not_the_configured_cobalt_origin(self):
        public_calls, internal_calls = [], []
        importer = self._importer("http://192.168.1.5:9000/tunnel", public_calls, internal_calls)
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(ValueError):
                importer.download("https://video.example/1", Path(tmp))
        self.assertEqual(public_calls, [])
        self.assertEqual(internal_calls, [])

    def test_rejects_a_lookalike_hostname(self):
        public_calls, internal_calls = [], []
        importer = self._importer("http://cobalt.evil:9000/tunnel", public_calls, internal_calls)
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(ValueError):
                importer.download("https://video.example/1", Path(tmp))
        self.assertEqual(public_calls, [])
        self.assertEqual(internal_calls, [])

    def test_rejects_a_url_with_embedded_credentials(self):
        public_calls, internal_calls = [], []
        importer = self._importer("http://user:pass@cobalt:9000/tunnel", public_calls, internal_calls)
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(ValueError):
                importer.download("https://video.example/1", Path(tmp))
        self.assertEqual(public_calls, [])
        self.assertEqual(internal_calls, [])


class ImportManagerObservabilityTests(unittest.TestCase):
    def _wait_for(self, manager, job_id, user_id=None, status="error"):
        deadline = time.monotonic() + 2
        job = None
        while time.monotonic() < deadline:
            job = manager.get(job_id, user_id) if user_id is not None else manager.get(job_id)
            if job and job["status"] == status:
                return job
            time.sleep(0.01)
        return job

    def test_tells_the_user_why_an_import_failed_without_leaking_details(self):
        prefix = "No se pudo guardar la canción"
        cases = {
            "error.api.youtube.login": f"{prefix}: YouTube ha bloqueado al servidor",
            "El audio supera el límite de 100 MB": f"{prefix}: El audio supera el límite de 100 MB",
            "/music/7/secreto.mp3 token=abc": prefix,
        }
        for message, expected in cases.items():
            with self.subTest(message=message), tempfile.TemporaryDirectory() as tmp:
                class Importer:
                    def download(self, url, music_dir):
                        raise ValueError(message)

                manager = ImportManager(Importer(), Path(tmp))
                with self.assertLogs("elmasarrecho.import", level="ERROR"):
                    job = self._wait_for(manager, manager.submit("https://example.com/video")["id"])
                self.assertTrue(job["error"].startswith(expected), job["error"])
                self.assertNotIn("secreto", job["error"])

    def test_curl_exit_codes_have_their_own_message(self):
        for code, text in ((63, "límite de 100 MB"), (28, "tardó demasiado"), (22, "genérico")):
            with self.subTest(code=code), self.assertRaisesRegex(ValueError, text):
                server_module._raise_for_curl_result(code, "genérico")
        server_module._raise_for_curl_result(0, "genérico")

    def test_logs_phase_and_the_allowed_cobalt_error_code(self):
        class Importer:
            def download(self, url, music_dir):
                raise ValueError("error.api.auth.jwt.missing")

        with tempfile.TemporaryDirectory() as tmp:
            manager = ImportManager(Importer(), Path(tmp))
            with self.assertLogs("elmasarrecho.import", level="ERROR") as captured:
                queued = manager.submit("https://example.com/video")
                job = self._wait_for(manager, queued["id"])
        self.assertEqual(job["status"], "error")
        self.assertEqual(
            job["error"], "No se pudo guardar la canción: el descargador ha fallado (auth.jwt.missing)"
        )
        log_text = "\n".join(captured.output)
        self.assertIn("error.api.auth.jwt.missing", log_text)
        self.assertIn("phase=download", log_text)

    def test_never_logs_urls_or_tokens_for_unclassified_errors(self):
        class Importer:
            def download(self, url, music_dir):
                raise ValueError(
                    "connection to https://cobalt:9000/tunnel?sig=SUPERSECRET "
                    "failed with api_key=abc123 cookie=zzz"
                )

        with tempfile.TemporaryDirectory() as tmp:
            manager = ImportManager(Importer(), Path(tmp))
            with self.assertLogs("elmasarrecho.import", level="ERROR") as captured:
                queued = manager.submit("https://example.com/video")
                self._wait_for(manager, queued["id"])
        log_text = "\n".join(captured.output)
        self.assertNotIn("SUPERSECRET", log_text)
        self.assertNotIn("api_key=abc123", log_text)
        self.assertNotIn("https://cobalt:9000", log_text)
        self.assertNotIn("example.com", log_text)
        self.assertIn("category=unclassified", log_text)

    def test_log_code_grammar_accepts_cobalt_characters_only(self):
        class Importer:
            def __init__(self, message):
                self.message = message

            def download(self, url, music_dir):
                raise ValueError(self.message)

        with tempfile.TemporaryDirectory() as tmp:
            for message, expected in (
                ("Error.API_2-retry", "category=Error.API_2-retry"),
                ("error api", "category=unclassified"),
                ("x\nINJECTED", "category=unclassified"),
            ):
                manager = ImportManager(Importer(message), Path(tmp))
                with self.subTest(message=repr(message)), self.assertLogs(
                    "elmasarrecho.import", level="ERROR"
                ) as captured:
                    queued = manager.submit("https://example.com/video")
                    self._wait_for(manager, queued["id"])
                self.assertIn(expected, "\n".join(captured.output))

    def test_tags_registration_failures_with_the_register_phase(self):
        class Importer:
            def download(self, url, music_dir):
                music_dir.mkdir(parents=True, exist_ok=True)
                (music_dir / "Tema.mp3").write_bytes(b"audio")
                return {"filename": "Tema.mp3", "title": "Tema", "bytes": 5}

        class FailingStore:
            def register_track(self, user_id, track):
                raise RuntimeError("database unavailable")

        with tempfile.TemporaryDirectory() as tmp:
            manager = ImportManager(Importer(), Path(tmp), track_store=FailingStore())
            with self.assertLogs("elmasarrecho.import", level="ERROR") as captured:
                queued = manager.submit("https://example.com/video", user_id=7)
                job = self._wait_for(manager, queued["id"], user_id=7)
            self.assertEqual(job["status"], "error")
            log_text = "\n".join(captured.output)
            self.assertIn("phase=register", log_text)
            self.assertTrue((Path(tmp) / "7" / "Tema.mp3").exists())

    def test_successful_jobs_from_a_different_owner_remain_invisible(self):
        class Importer:
            def download(self, url, music_dir):
                music_dir.mkdir(parents=True, exist_ok=True)
                (music_dir / "Tema.mp3").write_bytes(b"audio")
                return {"filename": "Tema.mp3", "title": "Tema", "bytes": 5}

        with tempfile.TemporaryDirectory() as tmp:
            manager = ImportManager(Importer(), Path(tmp))
            queued = manager.submit("https://example.com/video", user_id=1)
            self._wait_for(manager, queued["id"], user_id=1, status="done")
        self.assertIsNone(manager.get(queued["id"], user_id=2))


class TunnelUrlArgvSecretLeakTests(unittest.TestCase):
    """Real curl process, real socket, real /proc probe — no mocked subprocess."""

    def test_signed_tunnel_url_never_appears_in_a_real_curl_processs_argv(self):
        secret_marker = "SUPERSECRETSIGNATURE999"

        class SlowDownloadHandler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(200)
                self.send_header("Content-Type", "audio/mpeg")
                self.end_headers()
                try:
                    for _ in range(4):
                        self.wfile.write(b"x" * 512)
                        self.wfile.flush()
                        time.sleep(0.4)
                except (BrokenPipeError, ConnectionResetError):
                    pass

            def log_message(self, *args):
                pass

        server = http.server.HTTPServer(("127.0.0.1", 0), SlowDownloadHandler)
        port = server.server_port
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        base = f"http://127.0.0.1:{port}/"
        tunnel_url = (
            f"{base}tunnel?id=Abcdefghijklmnopqrstu&exp=1763900000000&"
            f"sig={secret_marker + 'S' * (43 - len(secret_marker))}&"
            f"sec={'E' * 43}&iv={'I' * 22}"
        )
        result = {}
        observed = []
        try:
            with tempfile.TemporaryDirectory() as tmp:
                destination = Path(tmp) / "audio.part"

                def call():
                    try:
                        result["total"] = download_cobalt_tunnel_with_curl(
                            tunnel_url, destination, 1_000_000, base
                        )
                    except Exception as error:
                        result["error"] = error

                caller = threading.Thread(target=call)
                caller.start()

                deadline = time.monotonic() + 1.3
                while time.monotonic() < deadline:
                    observed = _find_curl_cmdlines()
                    if observed:
                        break
                    time.sleep(0.02)
                caller.join(5)
        finally:
            server.shutdown()
            server.server_close()

        self.assertTrue(observed, "no se observó un proceso curl real durante la descarga")
        for cmdline in observed:
            self.assertNotIn(secret_marker.encode(), cmdline)
        self.assertIn("total", result)
        self.assertNotIn("error", result)


class PublicUrlArgvSecretLeakTests(unittest.TestCase):
    def test_signed_public_url_is_absent_from_real_curl_argv_and_errors(self):
        marker = "PUBLICSIGNEDQUERY987654321"
        url = f"https://example.com/?sig={marker}"
        observed = []
        result = {}

        with tempfile.TemporaryDirectory() as tmp:
            destination = Path(tmp) / "audio.part"

            def call():
                try:
                    result["total"] = download_with_curl(url, destination, 1_000_000)
                except Exception as error:
                    result["error"] = error

            caller = threading.Thread(target=call)
            caller.start()
            deadline = time.monotonic() + 2
            while time.monotonic() < deadline and caller.is_alive():
                observed.extend(_find_curl_cmdlines())
                if observed:
                    break
                time.sleep(0.01)
            caller.join(10)

        self.assertTrue(observed, "no se observó curl durante la descarga HTTPS pública")
        for cmdline in observed:
            self.assertNotIn(marker.encode(), cmdline)
            self.assertNotIn(url.encode(), cmdline)
        if "error" in result:
            self.assertNotIn(marker, str(result["error"]))


class BoundedDnsResolverTests(unittest.TestCase):
    def test_blocked_dns_times_out_and_saturation_fails_closed(self):
        release = threading.Event()
        started = threading.Barrier(3)

        def blocked(*args, **kwargs):
            started.wait(1)
            release.wait(2)
            return [(2, 1, 6, "", ("1.1.1.1", 443))]

        resolver = BoundedDnsResolver(max_workers=2, max_pending=2, timeout=0.05, lookup=blocked)
        errors = []

        def resolve():
            try:
                resolver.resolve("example.com", 443)
            except Exception as error:
                errors.append(error)

        callers = [threading.Thread(target=resolve) for _ in range(2)]
        for caller in callers:
            caller.start()
        started.wait(1)
        before = time.monotonic()
        with self.assertRaises(ValueError):
            resolver.resolve("saturated.example", 443)
        self.assertLess(time.monotonic() - before, 0.2)
        for caller in callers:
            caller.join(1)
        self.assertEqual(len(errors), 2)
        release.set()
        resolver.shutdown()

    def test_capacity_is_released_after_success_and_failure(self):
        calls = 0

        def lookup(*args, **kwargs):
            nonlocal calls
            calls += 1
            if calls == 1:
                raise OSError("dns failed")
            return [(2, 1, 6, "", ("1.1.1.1", 443))]

        resolver = BoundedDnsResolver(max_workers=1, max_pending=1, timeout=0.2, lookup=lookup)
        with self.assertRaises(ValueError):
            resolver.resolve("first.example", 443)
        self.assertEqual(len(resolver.resolve("second.example", 443)), 1)
        resolver.shutdown()

    def test_workers_are_daemon_and_shutdown_is_bounded_with_eternal_lookup(self):
        started = threading.Event()
        never = threading.Event()

        def eternal(*args, **kwargs):
            started.set()
            never.wait()

        resolver = BoundedDnsResolver(max_workers=1, max_pending=1, timeout=0.02, lookup=eternal)
        with self.assertRaises(ValueError):
            resolver.resolve("eternal.example", 443)
        self.assertTrue(started.is_set())
        self.assertTrue(resolver.workers)
        self.assertTrue(all(worker.daemon for worker in resolver.workers))
        before = time.monotonic()
        resolver.shutdown(join_timeout=0.1)
        self.assertLess(time.monotonic() - before, 0.3)
        with self.assertRaises(ValueError):
            resolver.resolve("closed.example", 443)

    def test_shutdown_cancels_queued_work_and_never_starts_it(self):
        running = threading.Event()
        release = threading.Event()
        calls = []

        def lookup(host, *args, **kwargs):
            calls.append(host)
            if host == "running.example":
                running.set()
                release.wait(1)
            return [(2, 1, 6, "", ("1.1.1.1", 443))]

        resolver = BoundedDnsResolver(max_workers=1, max_pending=2, timeout=0.03, lookup=lookup)
        with self.assertRaises(ValueError):
            resolver.resolve("running.example", 443)
        self.assertTrue(running.is_set())
        with self.assertRaises(ValueError):
            resolver.resolve("queued.example", 443)
        resolver.shutdown(join_timeout=0.02)
        release.set()
        time.sleep(0.05)
        self.assertEqual(calls, ["running.example"])

    def test_completion_timeout_race_releases_capacity_exactly_once(self):
        release = threading.Event()

        def lookup(*args, **kwargs):
            release.wait(1)
            return [(2, 1, 6, "", ("1.1.1.1", 443))]

        resolver = BoundedDnsResolver(max_workers=1, max_pending=1, timeout=0.03, lookup=lookup)
        timer = threading.Timer(0.025, release.set)
        timer.start()
        try:
            try:
                resolver.resolve("race.example", 443)
            except ValueError:
                pass
            deadline = time.monotonic() + 0.5
            while time.monotonic() < deadline:
                try:
                    result = resolver.resolve("after.example", 443)
                    self.assertEqual(len(result), 1)
                    break
                except ValueError as error:
                    if "ocupado" not in str(error):
                        raise
                    time.sleep(0.005)
            else:
                self.fail("capacity was not released after lookup completion")
        finally:
            timer.cancel()
            resolver.shutdown()


class RequestCobaltInternalRealChunkedLimitTests(unittest.TestCase):
    """Real curl process against a real chunked, oversized response — no mocked subprocess."""

    def test_real_curl_enforces_the_response_size_limit_on_chunked_output(self):
        # A syntactically valid (but oversized) JSON document: if the response size
        # were unbounded, an unbounded implementation would happily parse this and
        # return a normal-looking result. Only an effective size cap rejects it.
        padding = "A" * (256 * 1024)
        valid_oversized_json = (
            '{"status":"tunnel","url":"http://example.invalid/tunnel",'
            f'"filename":"a.mp3","padding":"{padding}"}}'
        ).encode()

        class ChunkedOversizedHandler(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Transfer-Encoding", "chunked")
                self.end_headers()
                chunk_size = 4096
                try:
                    for offset in range(0, len(valid_oversized_json), chunk_size):
                        chunk = valid_oversized_json[offset:offset + chunk_size]
                        self.wfile.write(b"%x\r\n" % len(chunk))
                        self.wfile.write(chunk + b"\r\n")
                        self.wfile.flush()
                    self.wfile.write(b"0\r\n\r\n")
                except (BrokenPipeError, ConnectionResetError):
                    pass

            def log_message(self, *args):
                pass

        server = http.server.HTTPServer(("127.0.0.1", 0), ChunkedOversizedHandler)
        port = server.server_port
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        base = f"http://127.0.0.1:{port}/"
        try:
            with self.assertRaises(ValueError):
                request_cobalt_internal_with_curl(base, {"url": "https://video.example/"}, base)
        finally:
            server.shutdown()
            server.server_close()


class CobaltAdversarialResponseContractTests(unittest.TestCase):
    base = "http://cobalt:9000/"

    def _assert_prepare_failure(self, api_response):
        importer = CobaltImporter(
            self.base,
            api_requester=lambda endpoint, payload: api_response,
            stream_downloader=lambda *a, **k: (_ for _ in ()).throw(AssertionError("should not download")),
        )
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(ValueError) as caught:
                importer.download("https://video.example/1", Path(tmp))
        self.assertEqual(getattr(caught.exception, "import_phase", None), "prepare")

    def test_rejects_a_non_object_top_level_response(self):
        for bad in ("just a string", ["a", "list"], 42, None):
            with self.subTest(bad=bad):
                self._assert_prepare_failure(bad)

    def test_rejects_a_non_string_status(self):
        self._assert_prepare_failure({"status": 123, "url": "https://x.example/"})

    def test_rejects_an_excessively_long_status(self):
        self._assert_prepare_failure({"status": "tunnel" * 100, "url": "https://x.example/"})

    def test_rejects_a_non_string_url(self):
        self._assert_prepare_failure({"status": "tunnel", "url": ["not", "a", "string"]})

    def test_rejects_an_excessively_long_url(self):
        self._assert_prepare_failure({"status": "tunnel", "url": "https://x.example/" + "a" * 5000})

    def test_rejects_a_non_object_error_field_without_crashing(self):
        self._assert_prepare_failure({"status": "error", "error": "not an object"})

    def test_rejects_a_non_string_error_code_without_crashing(self):
        self._assert_prepare_failure({"status": "error", "error": {"code": 12345}})

    def test_rejects_an_excessively_long_error_code(self):
        self._assert_prepare_failure({"status": "error", "error": {"code": "x" * 5000}})

    def test_accepts_a_short_valid_error_code_as_the_message(self):
        importer = CobaltImporter(
            self.base,
            api_requester=lambda endpoint, payload: {
                "status": "error",
                "error": {"code": "error.api.auth.jwt.missing"},
            },
        )
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaisesRegex(ValueError, "error.api.auth.jwt.missing"):
                importer.download("https://video.example/1", Path(tmp))

    def test_treats_a_non_string_filename_as_missing_without_crashing(self):
        downloader_calls = []

        def stream_downloader(url, destination, max_bytes):
            downloader_calls.append(url)
            destination.write_bytes(b"audio")
            return 5

        importer = CobaltImporter(
            self.base,
            api_requester=lambda endpoint, payload: {
                "status": "tunnel",
                "url": "https://cdn.example/audio",
                "filename": {"bad": True},
            },
            stream_downloader=stream_downloader,
        )
        with tempfile.TemporaryDirectory() as tmp, \
                patch("app.server.socket.getaddrinfo", return_value=[(2, 1, 6, "", ("1.1.1.1", 443))]):
            track = importer.download("https://video.example/1", Path(tmp))
        self.assertEqual(track["title"], "Nueva canción")
        self.assertEqual(downloader_calls, ["https://cdn.example/audio"])


if __name__ == "__main__":
    unittest.main()
