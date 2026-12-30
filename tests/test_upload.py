import json
import socket
import unittest
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.parse import quote
from urllib.request import Request, urlopen

from app import server as server_module
from app.server import looks_like_mp3
from tests import test_auth_http

MP3 = b"ID3\x04" + b"\0" * 600_000
SMALL = b"ID3" + b"\0" * 20


class UploadTests(unittest.TestCase):
    setUpServer = test_auth_http.AuthHttpTests.setUp
    tearDown = test_auth_http.AuthHttpTests.tearDown

    def setUp(self):
        self.setUpServer()
        self.registered = []
        self.database.register_track = self.register

    def register(self, user_id, track):
        self.registered.append((user_id, track))
        return {"id": 50, "title": track["title"], "bytes": track["bytes"], "url": "/media/50"}

    def send(self, body=MP3, title="Tema", headers=None, cookie="ema_session=session-token"):
        self.database.create_session(7)
        request = Request(f"{self.base}/api/tracks?title={quote(title)}", data=body,
                          headers={"Content-Type": "audio/mpeg", "Cookie": cookie, **(headers or {})}, method="POST")
        try:
            with urlopen(request, timeout=10) as response:
                return response.status, json.loads(response.read())
        except HTTPError as error:
            with error:
                return error.code, json.loads(error.read())

    def files(self):
        return sorted(p.relative_to(self.music).as_posix() for p in self.music.rglob("*") if p.is_file())

    def test_stores_and_registers_for_the_owner(self):
        status, payload = self.send(title="Mr. X vs. Y/Z ñ")
        self.assertEqual((status, payload["track"]["id"]), (201, 50))
        self.assertEqual(self.files(), ["7/Mr. X vs. Y-Z ñ.mp3"])
        self.assertEqual((self.music / "7/Mr. X vs. Y-Z ñ.mp3").read_bytes(), MP3)
        self.assertEqual(self.registered, [(7, {"filename": "Mr. X vs. Y-Z ñ.mp3", "title": "Mr. X vs. Y-Z ñ", "bytes": len(MP3)})])

    def test_same_title_does_not_overwrite(self):
        self.send()
        self.send()
        self.assertEqual(self.files(), ["7/Tema (2).mp3", "7/Tema.mp3"])

    def test_title_cannot_leave_the_owner_folder(self):
        self.assertEqual(self.send(title="../../fuera")[0], 201)
        self.assertEqual(len(self.files()), 1)
        self.assertTrue(self.files()[0].startswith("7/"))

    def test_rejections_leave_nothing(self):
        self.assertEqual(self.send(body=SMALL, cookie="ema_session=otra")[0], 401)
        self.assertEqual(self.send(body=SMALL, headers={"Origin": "https://malo.example"})[0], 403)
        self.assertEqual(self.send(body=SMALL, headers={"Content-Type": "text/html"})[0], 415)
        self.assertEqual(self.send(body=b"<html>" + b"x" * 100)[0], 415)
        with patch.object(server_module, "MAX_UPLOAD_BYTES", 10):
            self.assertEqual(self.send(body=b"ID3" + b"\0" * 20)[0], 413)
        with patch.object(server_module, "MIN_FREE_BYTES", 10**18):
            self.assertEqual(self.send(body=b"ID3" + b"\0" * 20)[0], 507)
        self.assertEqual((self.files(), self.registered), ([], []))

    def test_cut_upload_is_discarded(self):
        self.database.create_session(7)
        with socket.create_connection(("127.0.0.1", self.server.server_port), timeout=10) as client:
            client.sendall(b"POST /api/tracks?title=x HTTP/1.1\r\nHost: x\r\nCookie: ema_session=session-token\r\n"
                           b"Content-Type: audio/mpeg\r\nContent-Length: 1000\r\n\r\nID3abc")
            client.shutdown(socket.SHUT_WR)
            self.assertIn(b"400", client.recv(200))
        self.assertEqual((self.files(), self.registered), ([], []))

    def test_register_failure_removes_the_file(self):
        def fail(*_):
            raise RuntimeError("db")
        self.database.register_track = fail
        self.assertEqual(self.send()[0], 500)
        self.assertEqual(self.files(), [])

    def test_looks_like_mp3(self):
        self.assertTrue(looks_like_mp3(b"\xff\xfb\x90\x00"))
        self.assertFalse(looks_like_mp3(b"\xff\xd8\xff\xe0"))
        self.assertFalse(looks_like_mp3(b""))


if __name__ == "__main__":
    unittest.main()
