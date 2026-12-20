import re
import unittest
from pathlib import Path


def _service_block(compose: str, name: str) -> str:
    match = re.search(rf"\n  {re.escape(name)}:\n(.*?)(?=\n  [A-Za-z0-9_-]+:\n|\Z)", compose, re.DOTALL)
    if not match:
        raise AssertionError(f"service {name!r} not found in docker-compose.yml")
    return match.group(1)


def _top_level_section(compose: str, name: str) -> str:
    match = re.search(rf"\n{re.escape(name)}:\n(.*)\Z", compose, re.DOTALL)
    if not match:
        raise AssertionError(f"top-level section {name!r} not found in docker-compose.yml")
    return match.group(1)


class CobaltComposeContractTests(unittest.TestCase):
    def setUp(self):
        self.compose = Path("docker-compose.yml").read_text()
        self.cobalt = _service_block(self.compose, "cobalt")
        self.web = _service_block(self.compose, "web")
        self.db = _service_block(self.compose, "db")

    def test_cobalt_has_no_published_ports_and_only_exposes_internally(self):
        self.assertNotIn("ports:", self.cobalt)
        self.assertIn("expose:", self.cobalt)
        self.assertIn("9000", self.cobalt)

    def test_cobalt_has_a_real_healthcheck(self):
        self.assertIn("healthcheck:", self.cobalt)

    def test_web_waits_for_cobalt_to_be_healthy(self):
        depends_on = self.web.split("depends_on:", 1)[1]
        self.assertIn("cobalt:", depends_on)
        cobalt_dependency = depends_on.split("cobalt:", 1)[1]
        self.assertIn("condition: service_healthy", cobalt_dependency.split("networks", 1)[0])

    def test_cobalt_control_network_is_internal_and_separate_from_egress(self):
        networks_section = _top_level_section(self.compose, "networks")
        control = networks_section.split("cobalt-control:", 1)[1]
        self.assertIn("internal: true", control.split("cobalt-egress:", 1)[0])
        self.assertIn("cobalt-egress:", networks_section)

    def test_cobalt_is_not_attached_to_the_postgres_network(self):
        self.assertNotIn("elmasarrecho-net", self.cobalt)

    def test_postgres_is_not_attached_to_any_cobalt_network(self):
        self.assertNotIn("cobalt-control", self.db)
        self.assertNotIn("cobalt-egress", self.db)

    def test_cobalt_receives_no_postgres_secrets_or_music_volume(self):
        self.assertNotIn("PGPASSWORD", self.cobalt)
        self.assertNotIn("POSTGRES_PASSWORD", self.cobalt)
        self.assertNotIn("/music", self.cobalt)
        self.assertNotIn("docker.sock", self.cobalt)

    def test_cobalt_image_is_pinned_to_a_version_and_digest(self):
        match = re.search(r"image:\s*ghcr\.io/imputnet/cobalt:\S+@sha256:[0-9a-f]{64}", self.cobalt)
        self.assertIsNotNone(match)
        self.assertNotIn("cobalt:latest", self.cobalt)

    def test_web_does_not_receive_the_entire_env_file(self):
        self.assertNotIn("env_file", self.compose)
        self.assertIn("COBALT_INTERNAL_ENDPOINT", self.web)

    def test_web_is_attached_to_the_cobalt_control_network_only(self):
        networks_block = self.web.split("networks:", 1)[1].split("depends_on:", 1)[0]
        self.assertIn("cobalt-control", networks_block)
        self.assertIn("elmasarrecho-net", networks_block)
        self.assertNotIn("cobalt-egress", networks_block)

    def test_private_cobalt_has_no_application_secret_or_substitute(self):
        self.assertNotIn("COBALT_" + "API_KEY", self.compose)
        self.assertNotIn("API_AUTH", self.compose)
        self.assertNotIn("API_KEY", self.compose)
        self.assertNotIn("secret", self.cobalt.casefold())


if __name__ == "__main__":
    unittest.main()
