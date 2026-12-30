import subprocess
import tempfile
import unittest
from pathlib import Path

from app.server import CobaltImporter, YtDlpFallback, youtube_video_id

VIDEO = "https://www.youtube.com/watch?v=aqz-KE-bpKQ"


def result(returncode=0, stdout="", stderr=""):
    return type("Result", (), {"returncode": returncode, "stdout": stdout, "stderr": stderr})()


class YouTubeVideoIdTests(unittest.TestCase):
    def test_accepts_only_youtube_videos(self):
        for url in (VIDEO, VIDEO + "&list=RD1&t=4", "https://youtu.be/aqz-KE-bpKQ?si=x",
                    "https://music.youtube.com/watch?v=aqz-KE-bpKQ", "https://www.youtube.com/shorts/aqz-KE-bpKQ"):
            with self.subTest(url=url):
                self.assertEqual(youtube_video_id(url), "aqz-KE-bpKQ")
        for url in ("https://youtube.com.evil.example/watch?v=aqz-KE-bpKQ", "https://example.com/watch?v=aqz-KE-bpKQ",
                    "https://www.youtube.com/watch?v=--exec", "https://www.youtube.com/playlist?list=x"):
            with self.subTest(url=url):
                self.assertIsNone(youtube_video_id(url))


class YtDlpFallbackTests(unittest.TestCase):
    def importer(self, runner, prepare=None):
        def failing(endpoint, payload):
            raise ValueError("Falló el servicio de descarga")

        return CobaltImporter(
            "https://cobalt.example/", api_requester=prepare or failing, fallback=YtDlpFallback(runner=runner))

    def run_download(self, runner, url=VIDEO):
        with tempfile.TemporaryDirectory() as tmp, self.assertLogs("elmasarrecho.import", "WARNING"):
            track = self.importer(runner).download(url, Path(tmp))
            self.assertEqual([p.name for p in Path(tmp).iterdir()], [track["filename"]])
        return track

    def test_saves_the_song_when_cobalt_fails(self):
        commands = []

        def runner(command, **kwargs):
            commands.append(command)
            template = command[command.index("-o") + 1]
            Path(template.replace("%(ext)s", "mp3")).write_bytes(b"audio")
            return result(stdout="Tema feat. Otro / Vivo - Canal\n")

        track = self.run_download(runner, VIDEO + "&list=RD1")
        self.assertEqual(track, {
            "filename": "Tema feat. Otro - Vivo - Canal.mp3", "title": "Tema feat. Otro - Vivo - Canal", "bytes": 5})
        self.assertEqual(commands[0][-2:], ["--", VIDEO])

    def test_reports_a_known_youtube_reason(self):
        def runner(command, **kwargs):
            return result(1, stderr="ERROR: Sign in to confirm you\u2019re not a bot")

        with self.assertRaisesRegex(ValueError, "error.api.youtube.login"):
            self.run_download(runner)

    def test_keeps_the_cobalt_error_when_the_fallback_adds_nothing(self):
        def missing(command, **kwargs):
            raise OSError("yt-dlp")

        for runner in (missing, lambda command, **kwargs: result(1, stderr="secret detail"),
                       lambda command, **kwargs: result()):
            with self.assertRaisesRegex(ValueError, "Falló el servicio de descarga"):
                self.run_download(runner)

    def test_reports_a_timeout(self):
        def runner(command, **kwargs):
            raise subprocess.TimeoutExpired(command, 1)

        with self.assertRaisesRegex(ValueError, "tardó demasiado"):
            self.run_download(runner)

    def test_never_runs_for_other_sites(self):
        def runner(command, **kwargs):
            self.fail("yt-dlp no debe ejecutarse")

        with tempfile.TemporaryDirectory() as tmp, self.assertRaisesRegex(ValueError, "Falló el servicio"):
            self.importer(runner).download("https://video.example/1", Path(tmp))


if __name__ == "__main__":
    unittest.main()
