import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from run import build_import_manager

_VALID_COBALT_RESPONSE = (
    '{"status":"tunnel","url":"http://example.invalid/tunnel","filename":"a.mp3"}'
)


class BuildImportManagerTests(unittest.TestCase):
    def test_fails_closed_on_a_malformed_internal_endpoint(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(ValueError):
                build_import_manager(Path(tmp), database=None, cobalt_internal_endpoint="not-a-url")

    def test_rejects_non_origin_internal_base(self):
        with tempfile.TemporaryDirectory() as tmp:
            for value in ("http://cobalt:9000/tunnel", "http://cobalt:9000/?x=1"):
                with self.subTest(value=value), self.assertRaises(ValueError):
                    build_import_manager(Path(tmp), database=None, cobalt_internal_endpoint=value)

    def test_wires_the_importer_to_use_the_internal_cobalt_origin(self):
        with tempfile.TemporaryDirectory() as tmp:
            manager = build_import_manager(
                Path(tmp), database=None, cobalt_internal_endpoint="http://cobalt:9000/"
            )
        self.assertEqual(manager.importer.cobalt_internal_base, "http://cobalt:9000/")
        self.assertIsNotNone(manager.importer.internal_stream_downloader)
        self.assertEqual(manager.importer.endpoints, ["http://cobalt:9000/"])

    @staticmethod
    def _config_value(config_text, key):
        for line in config_text.splitlines():
            line = line.strip()
            if line.startswith(f"{key} = "):
                value = line.split("=", 1)[1].strip()
                if value.startswith('"') and value.endswith('"'):
                    value = value[1:-1].replace('\\"', '"').replace("\\\\", "\\")
                return value
        return None

    def _mock_run(self, captured_configs):
        def run(command, **kwargs):
            config_path = command[command.index("--config") + 1]
            config_text = Path(config_path).read_text()
            captured_configs.append(config_text)
            output_path = self._config_value(config_text, "output")
            Path(output_path).write_text(_VALID_COBALT_RESPONSE)
            return type("Result", (), {"returncode": 0, "stdout": "", "stderr": ""})()

        return run


class RuntimeStartupFailsClosedTests(unittest.TestCase):
    def test_main_block_reads_the_internal_cobalt_endpoint_without_an_insecure_default(self):
        source = Path("run.py").read_text()
        main_block = source.split('if __name__ == "__main__":', 1)[1]
        self.assertIn('os.environ["COBALT_INTERNAL_ENDPOINT"]', main_block)
        self.assertNotIn("COBALT_ENDPOINTS", source)
        self.assertNotIn("dog.kittycat.boo", source)
        self.assertNotIn('os.getenv("COBALT_INTERNAL_ENDPOINT"', main_block)

    def test_cobalt_has_no_application_secret_feature(self):
        forbidden = "COBALT_" + "API_KEY"
        for path in ("app/server.py", "run.py", "README.md", "docker-compose.yml"):
            with self.subTest(path=path):
                self.assertNotIn(forbidden, Path(path).read_text())


if __name__ == "__main__":
    unittest.main()
