import os
import secrets
import threading
import unittest
from unittest.mock import patch

import app.database as database_module
from app.database import PostgresStore


@unittest.skipUnless(os.getenv("TEST_DATABASE_URL"), "requiere PostgreSQL de integración")
class PostgresStoreIntegrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.store = PostgresStore(os.environ["TEST_DATABASE_URL"])
        cls.store.migrate()

    def setUp(self):
        suffix = secrets.token_hex(4)
        self.first_email = f"primero-{suffix}@example.com"
        self.second_email = f"segundo-{suffix}@example.com"
        self.first = self.store.create_user(self.first_email, "Password-Segura-1", "Primero")
        self.second = self.store.create_user(self.second_email, "Password-Segura-2", "Segundo")

    def tearDown(self):
        self.store.delete_user_by_email(self.first_email)
        self.store.delete_user_by_email(self.second_email)

    def test_authenticates_sessions_and_isolates_playlist_membership(self):
        authenticated = self.store.authenticate(self.first_email.upper(), "Password-Segura-1")
        self.assertEqual(authenticated["id"], self.first["id"])
        self.assertIsNone(self.store.authenticate(self.first_email, "incorrecta"))

        logged_in, token = self.store.login(self.first_email, "Password-Segura-1")
        self.assertEqual(logged_in["id"], self.first["id"])
        self.assertEqual(self.store.user_for_session(token)["id"], self.first["id"])

        first_track = self.store.register_track(self.first["id"], {
            "filename": "Tema.mp3", "title": "Tema", "bytes": 5,
        })
        second_track = self.store.register_track(self.second["id"], {
            "filename": "Ajena.mp3", "title": "Ajena", "bytes": 6,
        })
        playlist = self.store.create_playlist(self.first["id"], "Bachata")

        self.assertTrue(self.store.add_track_to_playlist(
            self.first["id"], playlist["id"], first_track["id"],
        ))
        self.assertFalse(self.store.add_track_to_playlist(
            self.first["id"], playlist["id"], second_track["id"],
        ))
        tracks = self.store.playlist_tracks(self.first["id"], playlist["id"])
        self.assertEqual([track["id"] for track in tracks], [first_track["id"]])
        self.assertIsNone(self.store.playlist_tracks(self.second["id"], playlist["id"]))

    def test_login_cannot_create_a_session_after_password_revocation(self):
        entered_verify = threading.Event()
        release_verify = threading.Event()
        outcome = {}
        original_verify = database_module.verify_password

        def delayed_verify(password, encoded):
            if threading.current_thread().name == "stale-login":
                entered_verify.set()
                self.assertTrue(release_verify.wait(5))
            return original_verify(password, encoded)

        def login():
            outcome["login"] = self.store.login(self.first_email, "Password-Segura-1")

        def change():
            outcome["changed"] = self.store.change_password(
                self.first["id"], "Password-Segura-1", "Password-Nueva-1"
            )

        with patch("app.database.verify_password", side_effect=delayed_verify):
            login_thread = threading.Thread(target=login, name="stale-login")
            login_thread.start()
            self.assertTrue(entered_verify.wait(5))
            change_thread = threading.Thread(target=change, name="password-change")
            change_thread.start()
            release_verify.set()
            login_thread.join(10)
            change_thread.join(10)

        self.assertFalse(login_thread.is_alive())
        self.assertFalse(change_thread.is_alive())
        self.assertTrue(outcome["changed"])
        user, token = outcome["login"]
        self.assertEqual(user["id"], self.first["id"])
        self.assertIsNone(self.store.user_for_session(token))

    def test_only_one_concurrent_password_change_can_use_the_old_password(self):
        entered_hash = threading.Event()
        release_hash = threading.Event()
        results = {}
        original_hash = database_module.hash_password

        def delayed_hash(password):
            if threading.current_thread().name == "first-change":
                entered_hash.set()
                self.assertTrue(release_hash.wait(5))
            return original_hash(password)

        def change(label, new_password):
            results[label] = self.store.change_password(
                self.first["id"], "Password-Segura-1", new_password
            )

        with patch("app.database.hash_password", side_effect=delayed_hash):
            first = threading.Thread(
                target=change, args=("first", "Password-Nueva-1"), name="first-change"
            )
            first.start()
            self.assertTrue(entered_hash.wait(5))
            second = threading.Thread(
                target=change, args=("second", "Password-Nueva-2"), name="second-change"
            )
            second.start()
            release_hash.set()
            first.join(10)
            second.join(10)

        self.assertFalse(first.is_alive())
        self.assertFalse(second.is_alive())
        self.assertEqual(results, {"first": True, "second": False})


if __name__ == "__main__":
    unittest.main()
