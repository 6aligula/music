import hmac
import ipaddress
import json
import os
import re
import secrets
import subprocess
import threading
import time
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import quote, unquote, urlsplit
from urllib.request import Request, urlopen


def validate_source_url(value: str) -> str:
    value = value.strip()
    parsed = urlsplit(value)
    if parsed.scheme != "https" or not parsed.hostname or len(value) > 2048:
        raise ValueError("Introduce una URL HTTPS válida")
    hostname = parsed.hostname.casefold().rstrip(".")
    if hostname == "localhost" or hostname.endswith(".local"):
        raise ValueError("La URL debe ser pública")
    try:
        address = ipaddress.ip_address(hostname)
    except ValueError:
        pass
    else:
        if not address.is_global:
            raise ValueError("La URL debe ser pública")
    return value


def safe_mp3_filename(value: str) -> str:
    basename = Path(value.replace("\\", "/")).name
    stem = Path(basename).stem
    stem = re.sub(r"[\x00-\x1f\x7f]", "", stem)
    stem = re.sub(r"\s+", " ", stem).strip(" .")
    if not stem:
        stem = "Nueva canción"
    return f"{stem[:180]}.mp3"


def parse_byte_range(value: str, size: int) -> tuple[int, int]:
    if not value.startswith("bytes=") or "," in value or size <= 0:
        raise ValueError("invalid range")
    start_text, end_text = value[6:].split("-", 1)
    if not start_text:
        length = int(end_text)
        if length <= 0:
            raise ValueError("invalid range")
        return max(0, size - length), size - 1
    start = int(start_text)
    end = int(end_text) if end_text else size - 1
    if start < 0 or start >= size or end < start:
        raise ValueError("invalid range")
    return start, min(end, size - 1)


def scan_tracks(music_dir: Path) -> list[dict]:
    tracks = []
    for path in music_dir.iterdir():
        if path.is_file() and path.suffix.lower() == ".mp3":
            tracks.append(
                {
                    "title": path.stem,
                    "filename": path.name,
                    "url": f"/media/{quote(path.name)}",
                    "bytes": path.stat().st_size,
                }
            )
    return sorted(tracks, key=lambda track: track["title"].casefold())


def request_cobalt_with_curl(endpoint: str, payload: dict) -> dict:
    command = [
        "curl",
        "--fail-with-body",
        "--silent",
        "--show-error",
        "--connect-timeout",
        "20",
        "--max-time",
        "90",
        "--header",
        "Accept: application/json",
        "--header",
        "Content-Type: application/json",
        "--data-binary",
        "@-",
        endpoint,
    ]
    result = subprocess.run(
        command,
        input=json.dumps(payload),
        capture_output=True,
        text=True,
        timeout=100,
    )
    try:
        response = json.loads(result.stdout)
    except json.JSONDecodeError:
        response = None
    if result.returncode != 0:
        if response:
            code = response.get("error", {}).get("code")
            if code:
                raise ValueError(code)
        raise ValueError(result.stderr.strip() or "Falló el servicio de descarga")
    if not isinstance(response, dict):
        raise ValueError("El servicio devolvió una respuesta inválida")
    return response


def download_with_curl(url: str, destination: Path, max_bytes: int) -> int:
    command = [
        "curl",
        "--fail",
        "--location",
        "--silent",
        "--show-error",
        "--proto",
        "=https",
        "--max-redirs",
        "5",
        "--connect-timeout",
        "20",
        "--max-time",
        "300",
        "--max-filesize",
        str(max_bytes),
        "--output",
        str(destination),
        url,
    ]
    result = subprocess.run(command, capture_output=True, text=True, timeout=320)
    if result.returncode != 0:
        raise ValueError(result.stderr.strip() or "Falló la descarga del audio")
    total = destination.stat().st_size
    if total <= 0:
        raise ValueError("La descarga llegó vacía")
    if total > max_bytes:
        raise ValueError("El audio supera el límite de 30 MB")
    return total


class CobaltImporter:
    def __init__(
        self,
        endpoints: str | list[str],
        opener=urlopen,
        max_bytes: int = 30 * 1024 * 1024,
        stream_downloader=None,
        api_requester=None,
        attempts: int = 1,
        retry_delay: float = 2,
    ):
        if isinstance(endpoints, str):
            endpoints = [endpoints]
        self.endpoints = [endpoint.rstrip("/") + "/" for endpoint in endpoints if endpoint]
        self.opener = opener
        self.max_bytes = max_bytes
        self.stream_downloader = stream_downloader
        self.api_requester = api_requester
        self.attempts = max(1, attempts)
        self.retry_delay = max(0, retry_delay)

    def download(self, source_url: str, music_dir: Path) -> dict:
        last_error = None
        for attempt in range(self.attempts):
            for endpoint in self.endpoints:
                try:
                    return self._download_from(endpoint, source_url, music_dir)
                except (HTTPError, URLError, ValueError) as error:
                    last_error = error
            if attempt + 1 < self.attempts:
                time.sleep(self.retry_delay * (attempt + 1))
        if last_error is None:
            raise ValueError("No hay instancias de descarga configuradas")
        raise ValueError(f"No se pudo obtener el audio: {last_error}")

    def _download_from(self, endpoint: str, source_url: str, music_dir: Path) -> dict:
        payload = {
            "url": source_url,
            "downloadMode": "audio",
            "audioFormat": "mp3",
            "audioBitrate": "128",
        }
        if self.api_requester is not None:
            result = self.api_requester(endpoint, payload)
        else:
            request = Request(
                endpoint,
                data=json.dumps(payload).encode(),
                headers={"Accept": "application/json", "Content-Type": "application/json"},
            )
            with self.opener(request, timeout=90) as response:
                result = json.load(response)
        if result.get("status") not in {"tunnel", "redirect"} or not result.get("url"):
            error = result.get("error", {}).get("code", "No se pudo preparar el audio")
            raise ValueError(error)

        filename = safe_mp3_filename(result.get("filename", "Nueva canción.mp3"))
        music_dir.mkdir(parents=True, exist_ok=True)
        destination = music_dir / filename
        temporary = music_dir / f".{filename}.part"
        total = 0
        try:
            if self.stream_downloader is not None:
                total = self.stream_downloader(result["url"], temporary, self.max_bytes)
            else:
                download_request = Request(result["url"], headers={"Accept": "audio/*"})
                with self.opener(download_request, timeout=300) as response, temporary.open("wb") as output:
                    while chunk := response.read(64 * 1024):
                        total += len(chunk)
                        if total > self.max_bytes:
                            raise ValueError("El audio supera el límite de 30 MB")
                        output.write(chunk)
            if total == 0:
                raise ValueError("La descarga llegó vacía")
            os.replace(temporary, destination)
        finally:
            temporary.unlink(missing_ok=True)
        return {"filename": filename, "title": destination.stem, "bytes": total}


class ImportManager:
    def __init__(self, importer: CobaltImporter, music_dir: Path):
        self.importer = importer
        self.music_dir = music_dir
        self.jobs = {}
        self.lock = threading.Lock()
        self.slot = threading.Semaphore(1)

    def submit(self, source_url: str) -> dict:
        job_id = secrets.token_urlsafe(12)
        job = {"id": job_id, "status": "queued"}
        with self.lock:
            while len(self.jobs) >= 50:
                self.jobs.pop(next(iter(self.jobs)))
            self.jobs[job_id] = job
        thread = threading.Thread(
            target=self._run, args=(job_id, source_url), daemon=True, name=f"import-{job_id}"
        )
        thread.start()
        return dict(job)

    def _run(self, job_id: str, source_url: str):
        with self.slot:
            self._update(job_id, status="downloading")
            try:
                track = self.importer.download(source_url, self.music_dir)
            except Exception as error:
                self._update(job_id, status="error", error=str(error)[:240])
            else:
                self._update(job_id, status="done", track=track)

    def _update(self, job_id: str, **values):
        with self.lock:
            self.jobs[job_id].update(values)

    def get(self, job_id: str):
        with self.lock:
            job = self.jobs.get(job_id)
            return dict(job) if job else None


class MusicHandler(SimpleHTTPRequestHandler):
    def __init__(
        self,
        *args,
        music_dir: Path,
        static_dir: Path,
        import_password: str = "",
        import_manager=None,
        **kwargs,
    ):
        self.music_dir = music_dir
        self.import_password = import_password
        self.import_manager = import_manager
        super().__init__(*args, directory=str(static_dir), **kwargs)

    def send_json(self, status: int, payload: dict):
        body = json.dumps(payload, ensure_ascii=False).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def is_import_authorized(self) -> bool:
        supplied = self.headers.get("X-Import-Password", "")
        return bool(self.import_password) and hmac.compare_digest(supplied, self.import_password)

    def serve_media(self, filename: str):
        music_root = self.music_dir.resolve()
        candidate = (music_root / filename).resolve()
        if candidate.parent != music_root or candidate.suffix.lower() != ".mp3" or not candidate.is_file():
            self.send_error(404, "Track not found")
            return

        size = candidate.stat().st_size
        range_header = self.headers.get("Range")
        try:
            start, end = parse_byte_range(range_header, size) if range_header else (0, size - 1)
        except (ValueError, TypeError):
            self.send_response(416)
            self.send_header("Content-Range", f"bytes */{size}")
            self.end_headers()
            return

        length = end - start + 1
        self.send_response(206 if range_header else 200)
        self.send_header("Content-Type", "audio/mpeg")
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(length))
        if range_header:
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        self.end_headers()
        with candidate.open("rb") as audio:
            audio.seek(start)
            self.wfile.write(audio.read(length))

    def do_POST(self):
        path = urlsplit(self.path).path
        if path != "/api/import":
            self.send_error(404)
            return
        if not self.is_import_authorized():
            self.send_json(401, {"error": "Contraseña incorrecta"})
            return
        if self.import_manager is None:
            self.send_json(503, {"error": "Importador no configurado"})
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if length <= 0 or length > 8192:
                raise ValueError("Solicitud inválida")
            payload = json.loads(self.rfile.read(length))
            source_url = validate_source_url(str(payload.get("url", "")))
            job = self.import_manager.submit(source_url)
        except (ValueError, TypeError, json.JSONDecodeError) as error:
            self.send_json(400, {"error": str(error)})
            return
        self.send_json(202, job)

    def do_GET(self):
        path = urlsplit(self.path).path
        if path.startswith("/api/import/"):
            if not self.is_import_authorized():
                self.send_json(401, {"error": "Contraseña incorrecta"})
                return
            if self.import_manager is None:
                self.send_json(503, {"error": "Importador no configurado"})
                return
            job_id = path.removeprefix("/api/import/")
            job = self.import_manager.get(job_id)
            if job is None:
                self.send_json(404, {"error": "Importación no encontrada"})
                return
            self.send_json(200, job)
            return
        if path.startswith("/media/"):
            self.serve_media(unquote(path.removeprefix("/media/")))
            return
        if path == "/health":
            payload = {"status": "ok"}
        elif self.path == "/api/tracks":
            tracks = scan_tracks(self.music_dir)
            payload = {"count": len(tracks), "tracks": tracks}
        else:
            super().do_GET()
            return
        body = json.dumps(payload, ensure_ascii=False).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def make_server(
    host: str,
    port: int,
    music_dir: Path,
    static_dir: Path,
    import_password: str = "",
    import_manager=None,
) -> ThreadingHTTPServer:
    handler = partial(
        MusicHandler,
        music_dir=music_dir,
        static_dir=static_dir,
        import_password=import_password,
        import_manager=import_manager,
    )
    return ThreadingHTTPServer((host, port), handler)
