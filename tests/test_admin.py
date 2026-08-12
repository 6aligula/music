import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from admin import DEFAULT_PLAYLISTS, create_store_from_environment, create_user, migrate_legacy_music


class FakeStore:
    def __init__(self):
        self.user = {"id": 7, "email": "existing@example.com"}
        self.playlists = [{"name": "Bachata"}]
        self.registered = []

    def user_by_email(self, email):
        return self.user if email == self.user["email"] else None

    def create_user(self, email, password, display_name):
        self.user = {"id": 8, "email": email}
        return self.user

    def list_playlists(self, user_id):
        return list(self.playlists)

    def create_playlist(self, user_id, name):
        self.playlists.append({"name": name})

    def register_track(self, user_id, track):
        self.registered.append((user_id, track))
        return track


class AdminTests(unittest.TestCase):
    def test_cli_uses_the_same_minimal_pg_environment_as_compose(self):
        environment = {
            "PGHOST": "db",
            "PGPORT": "5432",
            "PGDATABASE": "elmasarrecho",
            "PGUSER": "elmasarrecho",
            "PGPASSWORD": "opaque-value",
        }
        with patch.dict(os.environ, environment, clear=True), patch("admin.PostgresStore") as store:
            create_store_from_environment()
        store.assert_called_once_with(
            host="db",
            port=5432,
            dbname="elmasarrecho",
            user="elmasarrecho",
            password="opaque-value",
        )

    def test_existing_user_gets_any_missing_default_playlists(self):
        store = FakeStore()
        with patch.dict(os.environ, {}, clear=True):
            create_user(store, "existing@example.com", "Existing")
        self.assertEqual({item["name"] for item in store.playlists}, set(DEFAULT_PLAYLISTS))

    def test_migration_recovers_unregistered_files_already_in_owner_directory(self):
        store = FakeStore()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            owner = root / "7"
            owner.mkdir()
            (owner / "orphan.mp3").write_bytes(b"orphan")
            (root / "legacy.mp3").write_bytes(b"legacy")
            migrate_legacy_music(store, "existing@example.com", root)
            self.assertEqual({track["filename"] for _, track in store.registered}, {"orphan.mp3", "legacy.mp3"})
            self.assertTrue((owner / "legacy.mp3").exists())

    def test_failed_registration_moves_legacy_file_back(self):
        class BrokenStore(FakeStore):
            def register_track(self, user_id, track):
                raise RuntimeError("database unavailable")

        store = BrokenStore()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "legacy.mp3"
            source.write_bytes(b"legacy")
            with self.assertRaises(RuntimeError):
                migrate_legacy_music(store, "existing@example.com", root)
            self.assertTrue(source.exists())
            self.assertFalse((root / "7" / "legacy.mp3").exists())

    def test_migration_never_overwrites_a_concurrent_publication(self):
        store = FakeStore()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            owner = root / "7"
            owner.mkdir()
            source = root / "legacy.mp3"
            source.write_bytes(b"legacy")
            (owner / "legacy.mp3").write_bytes(b"concurrent")
            migrate_legacy_music(store, "existing@example.com", root)

            self.assertEqual((owner / "legacy.mp3").read_bytes(), b"concurrent")
            self.assertEqual((owner / "legacy (2).mp3").read_bytes(), b"legacy")
            self.assertFalse(source.exists())
            self.assertEqual(store.registered[-1][1]["filename"], "legacy (2).mp3")

    def test_migration_and_rollback_use_single_atomic_no_replace_moves(self):
        source = Path("source.mp3")
        destination = Path("destination.mp3")
        with patch("admin.rename_no_replace") as rename:
            from admin import publish_legacy_no_clobber, rollback_legacy_no_clobber
            self.assertEqual(publish_legacy_no_clobber(source, Path(".")), source)
            rollback_legacy_no_clobber(destination, source)
        self.assertEqual(rename.call_count, 2)
        self.assertNotIn("unlink", Path("admin.py").read_text().split("def publish_legacy_no_clobber", 1)[1].split("def create_user", 1)[0])


if __name__ == "__main__":
    unittest.main()
