import json
import tempfile
import threading
import unittest
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, build_opener, HTTPCookieProcessor, urlopen
from http.cookiejar import CookieJar

from app.server import make_server


class FakeDatabase:
    def __init__(self):
        self.user = {"id": 7, "email": "elmascapo@gmail.com", "display_name": "El Más Capo"}
        self.sessions = {}
        self.playlists = []
        self.memberships = []

    def authenticate(self, email, password):
        return self.user if email.casefold() == self.user["email"] and password == "correcta-segura" else None

    def login(self, email, password):
        user = self.authenticate(email, password)
        if user is None:
            return None
        token = self.create_session(user["id"])
        return user, token

    def create_session(self, user_id):
        self.sessions["session-token"] = self.user
        return "session-token"

    def user_for_session(self, token):
        return self.sessions.get(token)

    def delete_session(self, token):
        self.sessions.pop(token, None)

    def update_profile(self, user_id, display_name):
        self.user["display_name"] = display_name
        return dict(self.user)

    def change_password(self, user_id, current_password, new_password):
        changed = current_password == "correcta-segura"
        if changed:
            self.sessions.clear()
        return changed

    def list_tracks(self, user_id):
        return []

    def get_track(self, user_id, track_id):
        if user_id == 7 and track_id == 9:
            return {"id": 9, "filename": "Tema.mp3", "title": "Tema", "bytes": 5}
        return None

    def list_playlists(self, user_id):
        return list(self.playlists)

    def create_playlist(self, user_id, name):
        playlist = {"id": 31, "name": name, "track_count": 0}
        self.playlists.append(playlist)
        return playlist

    def add_track_to_playlist(self, user_id, playlist_id, track_id):
        self.memberships.append((user_id, playlist_id, track_id))
        return True

    def playlist_tracks(self, user_id, playlist_id):
        return [{"id": 9, "title": "Tema", "bytes": 5, "url": "/media/9"}]

    def remove_track_from_playlist(self, user_id, playlist_id, track_id):
        return True

    def delete_playlist(self, user_id, playlist_id):
        return True


class FakeSearcher:
    def search(self, query):
        return []


class FakeImportManager:
    def __init__(self):
        self.submissions = []

    def submit(self, url, user_id):
        self.submissions.append((url, user_id))
        return {"id": "job-1", "status": "queued"}

    def get(self, job_id, user_id):
        return {"id": job_id, "status": "done", "track": {"id": 9, "title": "Tema"}}


class AuthHttpTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.music = root / "music"
        self.static = root / "static"
        self.music.mkdir()
        self.static.mkdir()
        (self.static / "index.html").write_text("login")
        self.database = FakeDatabase()
        self.import_manager = FakeImportManager()
        self.server = make_server(
            "127.0.0.1",
            0,
            self.music,
            self.static,
            database=self.database,
            cookie_secure=False,
            searcher=FakeSearcher(),
            import_manager=self.import_manager,
        )
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.base = f"http://127.0.0.1:{self.server.server_port}"

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.tmp.cleanup()

    def login(self):
        jar = CookieJar()
        opener = build_opener(HTTPCookieProcessor(jar))
        request = Request(
            f"{self.base}/api/login",
            data=json.dumps({"email": "elmascapo@gmail.com", "password": "correcta-segura"}).encode(),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        opener.open(request).close()
        return opener

    def test_protects_library_without_a_session(self):
        with self.assertRaises(HTTPError) as caught:
            urlopen(f"{self.base}/api/tracks")
        self.assertEqual(caught.exception.code, 401)
        self.assertEqual(json.load(caught.exception)["error"], "Inicia sesión para continuar")

    def test_login_sets_session_cookie_and_returns_profile(self):
        jar = CookieJar()
        opener = build_opener(HTTPCookieProcessor(jar))
        request = Request(
            f"{self.base}/api/login",
            data=json.dumps({
                "email": "ElMasCapo@gmail.com",
                "password": "correcta-segura",
            }).encode(),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with opener.open(request) as response:
            payload = json.load(response)

        self.assertEqual(response.status, 200)
        self.assertEqual(payload["user"]["email"], "elmascapo@gmail.com")
        self.assertTrue(any(cookie.name == "ema_session" for cookie in jar))
        with opener.open(f"{self.base}/api/me") as response:
            self.assertEqual(json.load(response)["user"]["id"], 7)
            self.assertEqual(response.headers["Cache-Control"], "no-store")
            self.assertEqual(response.headers["Vary"], "Cookie")

    def test_logout_invalidates_the_server_session(self):
        opener = self.login()
        request = Request(f"{self.base}/api/logout", data=b"{}", method="POST")
        with opener.open(request) as response:
            self.assertEqual(response.status, 200)
        with self.assertRaises(HTTPError) as caught:
            opener.open(f"{self.base}/api/me")
        self.assertEqual(caught.exception.code, 401)

    def test_user_can_update_profile_name(self):
        opener = self.login()
        request = Request(
            f"{self.base}/api/profile",
            data=json.dumps({"display_name": "El Capo Mayor"}).encode(),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with opener.open(request) as response:
            payload = json.load(response)
        self.assertEqual(payload["user"]["display_name"], "El Capo Mayor")

    def test_user_can_change_password_and_all_sessions_are_closed(self):
        opener = self.login()
        request = Request(
            f"{self.base}/api/profile/password",
            data=json.dumps({
                "current_password": "correcta-segura",
                "new_password": "Nueva-password-segura",
            }).encode(),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with opener.open(request) as response:
            self.assertEqual(response.status, 200)
        with self.assertRaises(HTTPError) as caught:
            opener.open(f"{self.base}/api/me")
        self.assertEqual(caught.exception.code, 401)

    def test_protects_search_without_a_session(self):
        with self.assertRaises(HTTPError) as caught:
            urlopen(f"{self.base}/api/search?q=bachata")
        self.assertEqual(caught.exception.code, 401)

    def test_authenticated_user_can_import_without_download_password(self):
        opener = self.login()
        request = Request(
            f"{self.base}/api/import",
            data=json.dumps({"url": "https://www.youtube.com/watch?v=abc123"}).encode(),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with opener.open(request) as response:
            payload = json.load(response)

        self.assertEqual(response.status, 202)
        self.assertEqual(payload["id"], "job-1")
        self.assertEqual(self.import_manager.submissions, [
            ("https://www.youtube.com/watch?v=abc123", 7),
        ])

    def test_authenticated_user_can_create_and_list_a_playlist(self):
        opener = self.login()
        request = Request(
            f"{self.base}/api/playlists",
            data=json.dumps({"name": "Bachata"}).encode(),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with opener.open(request) as response:
            created = json.load(response)

        self.assertEqual(response.status, 201)
        self.assertEqual(created["playlist"]["name"], "Bachata")
        with opener.open(f"{self.base}/api/playlists") as response:
            payload = json.load(response)
        self.assertEqual(payload["playlists"], [created["playlist"]])

    def test_authenticated_user_can_add_a_downloaded_track_to_a_playlist(self):
        opener = self.login()
        request = Request(
            f"{self.base}/api/playlists/31/tracks",
            data=json.dumps({"track_id": 9}).encode(),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with opener.open(request) as response:
            payload = json.load(response)

        self.assertEqual(response.status, 201)
        self.assertEqual(payload, {"added": True})
        self.assertEqual(self.database.memberships, [(7, 31, 9)])

    def test_rejects_cross_site_state_changes(self):
        opener = self.login()
        request = Request(
            f"{self.base}/api/playlists",
            data=json.dumps({"name": "Robada"}).encode(),
            headers={"Content-Type": "application/json", "Origin": "https://evil.example"},
            method="POST",
        )
        with self.assertRaises(HTTPError) as caught:
            opener.open(request)
        self.assertEqual(caught.exception.code, 403)

    def test_authenticated_user_can_open_a_playlist(self):
        opener = self.login()
        with opener.open(f"{self.base}/api/playlists/31/tracks") as response:
            payload = json.load(response)

        self.assertEqual(payload["tracks"][0]["id"], 9)
        self.assertEqual(payload["tracks"][0]["url"], "/media/9")

    def test_authenticated_user_can_remove_a_track_from_a_playlist(self):
        opener = self.login()
        request = Request(
            f"{self.base}/api/playlists/31/tracks/9",
            method="DELETE",
        )
        with opener.open(request) as response:
            self.assertEqual(json.load(response), {"removed": True})

    def test_media_is_served_only_from_the_logged_users_library(self):
        owner_dir = self.music / "7"
        owner_dir.mkdir()
        (owner_dir / "Tema.mp3").write_bytes(b"audio")
        opener = self.login()

        with opener.open(f"{self.base}/media/9") as response:
            self.assertEqual(response.read(), b"audio")
            self.assertEqual(response.headers["Cache-Control"], "private, no-store")
            self.assertEqual(response.headers["Vary"], "Cookie")
        with self.assertRaises(HTTPError) as caught:
            urlopen(f"{self.base}/media/9")
        self.assertEqual(caught.exception.code, 401)

    def test_private_media_errors_are_not_cacheable_across_users(self):
        owner_dir = self.music / "7"
        owner_dir.mkdir()
        (owner_dir / "Tema.mp3").write_bytes(b"audio")
        opener = self.login()

        for request, status in (
            (Request(f"{self.base}/media/999"), 404),
            (Request(f"{self.base}/media/9", headers={"Range": "bytes=999-"}), 416),
        ):
            with self.subTest(status=status), self.assertRaises(HTTPError) as caught:
                opener.open(request)
            self.assertEqual(caught.exception.code, status)
            self.assertEqual(caught.exception.headers["Cache-Control"], "private, no-store")
            self.assertEqual(caught.exception.headers["Vary"], "Cookie")


if __name__ == "__main__":
    unittest.main()
