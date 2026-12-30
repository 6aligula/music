import hashlib
import hmac
import ipaddress
import json
import math
import os
import re
import secrets
import socket
import subprocess
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from functools import partial
from http.cookies import SimpleCookie
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, quote, unquote, urlsplit

from app.filesystem import rename_no_replace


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
        try:
            addresses = socket.getaddrinfo(hostname, parsed.port or 443, type=socket.SOCK_STREAM)
        except OSError as error:
            raise ValueError("La URL debe resolver a una dirección pública") from error
        if not addresses or any(not ipaddress.ip_address(item[4][0]).is_global for item in addresses):
            raise ValueError("La URL debe ser pública")
    else:
        if not address.is_global:
            raise ValueError("La URL debe ser pública")
    return value


class ImportBusyError(RuntimeError):
    pass


def safe_mp3_filename(value: str) -> str:
    basename = Path(value.replace("\\", "/")).name
    stem = Path(basename).stem
    stem = re.sub(r"[\x00-\x1f\x7f]", "", stem)
    stem = re.sub(r"\s+", " ", stem).strip(" .")
    if not stem:
        stem = "Nueva canción"
    return f"{stem[:180]}.mp3"


def publish_no_clobber(temporary: Path, directory: Path, filename: str) -> Path:
    stem = Path(filename).stem
    counter = 1
    while True:
        candidate = directory / (filename if counter == 1 else f"{stem} ({counter}).mp3")
        try:
            rename_no_replace(temporary, candidate)
        except FileExistsError:
            counter += 1
            continue
        return candidate


def validate_playlist_name(value: str) -> str:
    name = re.sub(r"[\x00-\x1f\x7f]", "", value)
    name = re.sub(r"\s+", " ", name).strip()
    if not name or len(name) > 60:
        raise ValueError("El nombre de la lista debe tener entre 1 y 60 caracteres")
    return name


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


class SlidingWindowRateLimiter:
    def __init__(
        self,
        limit: int = 30,
        window_seconds: int = 60,
        max_keys: int = 1024,
        clock=time.monotonic,
    ):
        self.limit = limit
        self.window_seconds = window_seconds
        self.max_keys = max_keys
        self.clock = clock
        self.hits = {}
        self.lock = threading.Lock()

    def allow(self, key: str) -> bool:
        now = self.clock()
        cutoff = now - self.window_seconds
        with self.lock:
            for existing_key in list(self.hits):
                recent = [timestamp for timestamp in self.hits[existing_key] if timestamp > cutoff]
                if recent:
                    self.hits[existing_key] = recent
                else:
                    self.hits.pop(existing_key, None)
            if key not in self.hits and len(self.hits) >= self.max_keys:
                return False
            recent = self.hits.get(key, [])
            if len(recent) >= self.limit:
                return False
            recent.append(now)
            self.hits[key] = recent
            return True


class LoginAttemptLimiter:
    def __init__(self, max_failures=5, window_seconds=300, max_keys=1024, clock=time.monotonic):
        self.max_failures = max_failures
        self.window_seconds = window_seconds
        self.max_keys = max_keys
        self.clock = clock
        self.failures = {}
        self.lock = threading.Lock()

    def _prune(self, now):
        cutoff = now - self.window_seconds
        for key in list(self.failures):
            recent = [timestamp for timestamp in self.failures[key] if timestamp > cutoff]
            if recent:
                self.failures[key] = recent
            else:
                self.failures.pop(key, None)

    def allowed(self, key: str) -> bool:
        with self.lock:
            self._prune(self.clock())
            if key not in self.failures and len(self.failures) >= self.max_keys:
                return False
            return len(self.failures.get(key, [])) < self.max_failures

    def failed(self, key: str):
        with self.lock:
            now = self.clock()
            self._prune(now)
            if key not in self.failures and len(self.failures) >= self.max_keys:
                return
            self.failures.setdefault(key, []).append(now)

    def succeeded(self, key: str):
        with self.lock:
            self.failures.pop(key, None)


class SearchError(ValueError):
    status_code = 502


class SearchBusyError(SearchError):
    status_code = 503


class SearchTimeoutError(SearchError):
    status_code = 504


class SearchUpstreamError(SearchError):
    status_code = 502


class YouTubeSearcher:
    def __init__(
        self,
        runner=subprocess.run,
        limit: int = 8,
        timeout: int = 35,
        semaphore=None,
        cache_ttl: int = 300,
        clock=time.monotonic,
    ):
        self.runner = runner
        self.limit = limit
        self.timeout = timeout
        self.semaphore = semaphore or threading.BoundedSemaphore(2)
        self.cache_ttl = cache_ttl
        self.clock = clock
        self.cache = {}
        self.cache_lock = threading.Lock()

    def _cached(self, key: str):
        with self.cache_lock:
            cached = self.cache.get(key)
            if cached and self.clock() - cached[0] <= self.cache_ttl:
                return [dict(video) for video in cached[1]]
        return None

    def search(self, query: str) -> list[dict]:
        query = query.strip()
        if not query or len(query) > 120:
            raise ValueError("Escribe una búsqueda de hasta 120 caracteres")
        cache_key = query.casefold()
        cached = self._cached(cache_key)
        if cached is not None:
            return cached
        if not self.semaphore.acquire(blocking=False):
            raise SearchBusyError("El buscador está ocupado. Inténtalo de nuevo en unos segundos")
        try:
            cached = self._cached(cache_key)
            if cached is not None:
                return cached
            command = [
                "yt-dlp",
                "--flat-playlist",
                "--dump-single-json",
                "--no-warnings",
                "--playlist-end",
                str(self.limit),
                f"ytsearch{self.limit}:{query}",
            ]
            try:
                result = self.runner(command, capture_output=True, text=True, timeout=self.timeout)
            except subprocess.TimeoutExpired as error:
                raise SearchTimeoutError("La búsqueda tardó demasiado. Inténtalo otra vez") from error
            except OSError as error:
                raise SearchUpstreamError("El buscador de YouTube no está disponible") from error
            if result.returncode != 0:
                raise SearchUpstreamError("No se pudo buscar en YouTube")
            try:
                payload = json.loads(result.stdout)
                if not isinstance(payload, dict):
                    raise ValueError("invalid payload")
                entries = payload.get("entries", [])
                if not isinstance(entries, list):
                    entries = []
            except (json.JSONDecodeError, ValueError) as error:
                raise SearchUpstreamError("YouTube devolvió una respuesta inválida") from error

            videos = []
            for entry in entries:
                if not isinstance(entry, dict):
                    continue
                raw_id = entry.get("id")
                raw_title = entry.get("title")
                if not isinstance(raw_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{6,20}", raw_id):
                    continue
                if not isinstance(raw_title, str) or not raw_title.strip():
                    continue
                video_id = raw_id
                title = raw_title.strip()
                raw_thumbnails = entry.get("thumbnails")
                if not isinstance(raw_thumbnails, list):
                    raw_thumbnails = []
                thumbnails = [
                    item for item in raw_thumbnails
                    if isinstance(item, dict)
                    and isinstance(item.get("url"), str)
                    and item["url"].startswith("https://")
                ]
                def thumbnail_width(item: dict) -> float:
                    width = item.get("width")
                    return float(width) if isinstance(width, (int, float)) and not isinstance(width, bool) else 0.0

                thumbnail = max(thumbnails, key=thumbnail_width)["url"] if thumbnails else ""
                raw_channel = entry.get("channel") or entry.get("uploader")
                channel = (
                    raw_channel.strip()
                    if isinstance(raw_channel, str) and raw_channel.strip()
                    else "YouTube"
                )
                raw_duration = entry.get("duration")
                duration = (
                    int(raw_duration)
                    if isinstance(raw_duration, (int, float))
                    and not isinstance(raw_duration, bool)
                    and math.isfinite(raw_duration)
                    and raw_duration >= 0
                    else None
                )
                videos.append({
                    "id": video_id,
                    "title": title,
                    "channel": channel,
                    "duration": duration,
                    "thumbnail": thumbnail,
                    "url": f"https://www.youtube.com/watch?v={video_id}",
                })
            with self.cache_lock:
                expired = [key for key, value in self.cache.items() if self.clock() - value[0] > self.cache_ttl]
                for key in expired:
                    self.cache.pop(key, None)
                if len(self.cache) >= 64:
                    self.cache.pop(next(iter(self.cache)))
                self.cache[cache_key] = (self.clock(), videos)
            return [dict(video) for video in videos]
        finally:
            self.semaphore.release()


def request_cobalt_with_curl(endpoint: str, payload: dict) -> dict:
    validated_endpoint = validate_source_url(endpoint)
    parsed = urlsplit(validated_endpoint)
    addresses = socket.getaddrinfo(parsed.hostname, parsed.port or 443, type=socket.SOCK_STREAM)
    public_addresses = [str(item[4][0]) for item in addresses if ipaddress.ip_address(item[4][0]).is_global]
    if not public_addresses or len(public_addresses) != len(addresses):
        raise ValueError("La instancia Cobalt debe resolver únicamente a direcciones públicas")
    pinned_ip = next((address for address in public_addresses if ":" not in address), public_addresses[0])
    curl_ip = f"[{pinned_ip}]" if ":" in pinned_ip else pinned_ip
    command = [
        "curl",
        "--fail-with-body",
        "--silent",
        "--show-error",
        "--proto",
        "=https",
        "--noproxy",
        "*",
        "--resolve",
        f"{parsed.hostname}:{parsed.port or 443}:{curl_ip}",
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
        validated_endpoint,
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
    validated_url = validate_source_url(url)
    parsed = urlsplit(validated_url)
    addresses = socket.getaddrinfo(parsed.hostname, parsed.port or 443, type=socket.SOCK_STREAM)
    public_addresses = [str(item[4][0]) for item in addresses if ipaddress.ip_address(item[4][0]).is_global]
    if not public_addresses or len(public_addresses) != len(addresses):
        raise ValueError("La URL debe resolver únicamente a direcciones públicas")
    pinned_ip = next((address for address in public_addresses if ":" not in address), public_addresses[0])
    curl_ip = f"[{pinned_ip}]" if ":" in pinned_ip else pinned_ip
    command = [
        "curl",
        "--fail",
        "--silent",
        "--show-error",
        "--proto",
        "=https",
        "--noproxy",
        "*",
        "--resolve",
        f"{parsed.hostname}:{parsed.port or 443}:{curl_ip}",
        "--connect-timeout",
        "20",
        "--max-time",
        "300",
        "--max-filesize",
        str(max_bytes),
        "--output",
        str(destination),
        validated_url,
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
        max_bytes: int = 30 * 1024 * 1024,
        stream_downloader=None,
        api_requester=None,
        attempts: int = 1,
        retry_delay: float = 2,
    ):
        if isinstance(endpoints, str):
            endpoints = [endpoints]
        self.endpoints = [endpoint.rstrip("/") + "/" for endpoint in endpoints if endpoint]
        self.max_bytes = max_bytes
        self.stream_downloader = stream_downloader or download_with_curl
        if api_requester is None:
            raise ValueError("Falta un transporte Cobalt seguro")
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
        result = self.api_requester(endpoint, payload)
        if result.get("status") not in {"tunnel", "redirect"} or not result.get("url"):
            error = result.get("error", {}).get("code", "No se pudo preparar el audio")
            raise ValueError(error)

        download_url = validate_source_url(str(result["url"]))
        filename = safe_mp3_filename(result.get("filename", "Nueva canción.mp3"))
        music_dir.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix=".incoming-", dir=music_dir) as workspace:
            temporary = Path(workspace) / "audio.part"
            total = self.stream_downloader(download_url, temporary, self.max_bytes)
            if total <= 0:
                raise ValueError("La descarga llegó vacía")
            destination = publish_no_clobber(temporary, music_dir, filename)
        return {"filename": destination.name, "title": destination.stem, "bytes": total}


class ImportManager:
    def __init__(self, importer: CobaltImporter, music_dir: Path, track_store=None, max_pending=16):
        self.importer = importer
        self.music_dir = music_dir
        self.track_store = track_store
        self.jobs = {}
        self.lock = threading.Lock()
        self.max_pending = max_pending
        self.pending = 0
        self.executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="import")

    @staticmethod
    def _public_job(job: dict) -> dict:
        return {key: value for key, value in job.items() if not key.startswith("_")}

    def submit(self, source_url: str, user_id=None) -> dict:
        job_id = secrets.token_urlsafe(12)
        job = {"id": job_id, "status": "queued", "_user_id": user_id}
        with self.lock:
            if self.pending >= self.max_pending:
                raise ImportBusyError("Hay demasiadas descargas pendientes")
            completed = [key for key, value in self.jobs.items() if value["status"] in {"done", "error"}]
            while len(self.jobs) >= 50 and completed:
                self.jobs.pop(completed.pop(0))
            self.jobs[job_id] = job
            self.pending += 1
            queued = self._public_job(job)
        try:
            self.executor.submit(self._run, job_id, source_url, user_id)
        except Exception:
            with self.lock:
                if self.jobs.pop(job_id, None) is not None:
                    self.pending -= 1
            raise
        return queued

    def _run(self, job_id: str, source_url: str, user_id=None):
        try:
            self._update(job_id, status="downloading")
            try:
                destination = self.music_dir / str(user_id) if user_id is not None else self.music_dir
                track = self.importer.download(source_url, destination)
                if user_id is not None and self.track_store is not None:
                    track = self.track_store.register_track(user_id, track)
            except Exception:
                self._update(job_id, status="error", error="No se pudo guardar la canción")
            else:
                self._update(job_id, status="done", track=track)
        finally:
            with self.lock:
                self.pending -= 1

    def _update(self, job_id: str, **values):
        with self.lock:
            self.jobs[job_id].update(values)

    def get(self, job_id: str, user_id=None):
        with self.lock:
            job = self.jobs.get(job_id)
            if job is None or (user_id is not None and job.get("_user_id") != user_id):
                return None
            return self._public_job(job)


class MusicHandler(SimpleHTTPRequestHandler):
    def __init__(
        self,
        *args,
        music_dir: Path,
        static_dir: Path,
        import_password: str = "",
        import_manager=None,
        searcher=None,
        search_limiter=None,
        database=None,
        cookie_secure=True,
        login_limiter=None,
        **kwargs,
    ):
        self.music_dir = music_dir
        self.import_password = import_password
        self.import_manager = import_manager
        self.searcher = searcher
        self.search_limiter = search_limiter
        self.database = database
        self.cookie_secure = cookie_secure
        self.login_limiter = login_limiter
        super().__init__(*args, directory=str(static_dir), **kwargs)

    def send_json(self, status: int, payload: dict, headers=None, cache_control="no-store"):
        body = json.dumps(payload, ensure_ascii=False).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", cache_control)
        self.send_header("Vary", "Cookie")
        for name, value in (headers or {}).items():
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(body)

    def read_json(self, max_bytes: int = 8192) -> dict:
        length = int(self.headers.get("Content-Length", "0"))
        if length <= 0 or length > max_bytes:
            raise ValueError("Solicitud inválida")
        payload = json.loads(self.rfile.read(length))
        if not isinstance(payload, dict):
            raise ValueError("Solicitud inválida")
        return payload

    def has_allowed_origin(self) -> bool:
        origin = self.headers.get("Origin")
        if not origin:
            return True
        parsed = urlsplit(origin)
        host = self.headers.get("Host", "").casefold()
        return parsed.scheme in {"http", "https"} and parsed.netloc.casefold() == host

    def client_key(self, identity: str = "") -> str:
        normalized = identity.strip().casefold().encode("utf-8")
        identity_hash = hashlib.sha256(normalized).hexdigest()
        return f"{self.client_address[0]}:{identity_hash}"

    def is_import_authorized(self) -> bool:
        supplied = self.headers.get("X-Import-Password", "")
        return bool(self.import_password) and hmac.compare_digest(supplied, self.import_password)

    def current_user(self):
        if self.database is None:
            return None
        token = self.session_token()
        return self.database.user_for_session(token) if token else None

    def session_token(self):
        try:
            cookie = SimpleCookie(self.headers.get("Cookie", ""))
        except Exception:
            return None
        session = cookie.get("ema_session")
        return session.value if session else None

    def require_user(self):
        user = self.current_user()
        if user is None:
            self.send_json(401, {"error": "Inicia sesión para continuar"})
        return user

    def serve_media(self, identifier: str):
        music_root = self.music_dir.resolve()
        if self.database is not None:
            user = self.require_user()
            if user is None:
                return
            try:
                track_id = int(identifier)
            except ValueError:
                self.send_json(404, {"error": "Track not found"}, cache_control="private, no-store")
                return
            track = self.database.get_track(user["id"], track_id)
            if track is None:
                self.send_json(404, {"error": "Track not found"}, cache_control="private, no-store")
                return
            owner_root = (music_root / str(user["id"])).resolve()
            candidate = (owner_root / track["filename"]).resolve()
            valid_parent = candidate.parent == owner_root
        else:
            candidate = (music_root / identifier).resolve()
            valid_parent = candidate.parent == music_root
        if not valid_parent or candidate.suffix.lower() != ".mp3" or not candidate.is_file():
            self.send_json(404, {"error": "Track not found"}, cache_control="private, no-store")
            return

        size = candidate.stat().st_size
        range_header = self.headers.get("Range")
        try:
            start, end = parse_byte_range(range_header, size) if range_header else (0, size - 1)
        except (ValueError, TypeError):
            self.send_response(416)
            self.send_header("Content-Range", f"bytes */{size}")
            self.send_header("Content-Length", "0")
            self.send_header("Cache-Control", "private, no-store")
            self.send_header("Vary", "Cookie")
            self.end_headers()
            return

        length = end - start + 1
        self.send_response(206 if range_header else 200)
        self.send_header("Content-Type", "audio/mpeg")
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(length))
        self.send_header("Cache-Control", "private, no-store")
        self.send_header("Vary", "Cookie")
        if range_header:
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        self.end_headers()
        with candidate.open("rb") as audio:
            audio.seek(start)
            self.wfile.write(audio.read(length))

    def do_POST(self):
        if not self.has_allowed_origin():
            self.send_json(403, {"error": "Origen no permitido"})
            return
        path = urlsplit(self.path).path
        if path == "/api/login":
            if self.database is None:
                self.send_json(503, {"error": "Inicio de sesión no configurado"})
                return
            try:
                payload = self.read_json(4096)
            except (ValueError, TypeError, json.JSONDecodeError):
                payload = {}
            client_key = self.client_key(str(payload.get("email", "")))
            if self.login_limiter is not None and not self.login_limiter.allowed(client_key):
                self.send_json(429, {"error": "Demasiados intentos. Espera cinco minutos"})
                return
            try:
                login = self.database.login(
                    str(payload.get("email", "")),
                    str(payload.get("password", "")),
                )
            except (ValueError, TypeError, json.JSONDecodeError):
                login = None
            if login is None:
                if self.login_limiter is not None:
                    self.login_limiter.failed(client_key)
                self.send_json(401, {"error": "Correo o contraseña incorrectos"})
                return
            user, token = login
            if self.login_limiter is not None:
                self.login_limiter.succeeded(client_key)
            cookie = f"ema_session={token}; Path=/; HttpOnly; SameSite=Lax; Max-Age=2592000"
            if self.cookie_secure:
                cookie += "; Secure"
            self.send_json(200, {"user": user}, {"Set-Cookie": cookie})
            return
        if path == "/api/logout":
            token = self.session_token()
            if token and self.database is not None:
                self.database.delete_session(token)
            cookie = "ema_session=; Path=/; HttpOnly; SameSite=Lax; Max-Age=0"
            if self.cookie_secure:
                cookie += "; Secure"
            self.send_json(200, {"logged_out": True}, {"Set-Cookie": cookie})
            return
        if path == "/api/profile/password":
            user = self.require_user()
            if user is None:
                return
            try:
                payload = self.read_json(4096)
                changed = self.database.change_password(
                    user["id"],
                    str(payload.get("current_password", "")),
                    str(payload.get("new_password", "")),
                )
            except (ValueError, TypeError, json.JSONDecodeError) as error:
                self.send_json(400, {"error": str(error)})
                return
            if not changed:
                self.send_json(403, {"error": "La contraseña actual no es correcta"})
                return
            cookie = "ema_session=; Path=/; HttpOnly; SameSite=Lax; Max-Age=0"
            if self.cookie_secure:
                cookie += "; Secure"
            self.send_json(200, {"password_changed": True}, {"Set-Cookie": cookie})
            return
        if path == "/api/profile":
            user = self.require_user()
            if user is None:
                return
            try:
                payload = self.read_json(4096)
                updated = self.database.update_profile(
                    user["id"], str(payload.get("display_name", ""))
                )
            except (ValueError, TypeError, json.JSONDecodeError) as error:
                self.send_json(400, {"error": str(error)})
                return
            self.send_json(200, {"user": updated})
            return
        if path == "/api/playlists":
            user = self.require_user()
            if user is None:
                return
            try:
                payload = self.read_json(4096)
                name = validate_playlist_name(str(payload.get("name", "")))
                playlist = self.database.create_playlist(user["id"], name)
            except (ValueError, TypeError, json.JSONDecodeError) as error:
                self.send_json(400, {"error": str(error)})
                return
            self.send_json(201, {"playlist": playlist})
            return
        playlist_tracks_match = re.fullmatch(r"/api/playlists/(\d+)/tracks", path)
        if playlist_tracks_match:
            user = self.require_user()
            if user is None:
                return
            try:
                payload = self.read_json(4096)
                track_id = int(payload.get("track_id"))
                if track_id <= 0:
                    raise ValueError("Canción inválida")
                added = self.database.add_track_to_playlist(
                    user["id"], int(playlist_tracks_match.group(1)), track_id
                )
            except (ValueError, TypeError, json.JSONDecodeError) as error:
                self.send_json(400, {"error": str(error)})
                return
            if not added:
                self.send_json(404, {"error": "Lista o canción no encontrada"})
                return
            self.send_json(201, {"added": True})
            return
        if path != "/api/import":
            self.send_error(404)
            return
        user = self.require_user() if self.database is not None else None
        if self.database is not None and user is None:
            return
        if self.database is None and not self.is_import_authorized():
            self.send_json(401, {"error": "Contraseña incorrecta"})
            return
        if self.import_manager is None:
            self.send_json(503, {"error": "Importador no configurado"})
            return
        try:
            payload = self.read_json()
            source_url = validate_source_url(str(payload.get("url", "")))
            job = (
                self.import_manager.submit(source_url, user["id"])
                if user is not None
                else self.import_manager.submit(source_url)
            )
        except (ValueError, TypeError, json.JSONDecodeError) as error:
            self.send_json(400, {"error": str(error)})
            return
        except ImportBusyError as error:
            self.send_json(503, {"error": str(error)})
            return
        self.send_json(202, job)

    def do_DELETE(self):
        if not self.has_allowed_origin():
            self.send_json(403, {"error": "Origen no permitido"})
            return
        path = urlsplit(self.path).path
        user = self.require_user()
        if user is None:
            return
        membership_match = re.fullmatch(r"/api/playlists/(\d+)/tracks/(\d+)", path)
        if membership_match:
            removed = self.database.remove_track_from_playlist(
                user["id"], int(membership_match.group(1)), int(membership_match.group(2))
            )
            if not removed:
                self.send_json(404, {"error": "Canción no encontrada en la lista"})
                return
            self.send_json(200, {"removed": True})
            return
        playlist_match = re.fullmatch(r"/api/playlists/(\d+)", path)
        if playlist_match:
            deleted = self.database.delete_playlist(user["id"], int(playlist_match.group(1)))
            if not deleted:
                self.send_json(404, {"error": "Lista no encontrada"})
                return
            self.send_json(200, {"deleted": True})
            return
        self.send_error(404)

    def do_GET(self):
        parsed_path = urlsplit(self.path)
        path = parsed_path.path
        playlist_tracks_match = re.fullmatch(r"/api/playlists/(\d+)/tracks", path)
        if playlist_tracks_match:
            user = self.require_user()
            if user is None:
                return
            tracks = self.database.playlist_tracks(
                user["id"], int(playlist_tracks_match.group(1))
            )
            if tracks is None:
                self.send_json(404, {"error": "Lista no encontrada"})
                return
            self.send_json(200, {"count": len(tracks), "tracks": tracks})
            return
        if path.startswith("/api/import/"):
            user = self.require_user() if self.database is not None else None
            if self.database is not None and user is None:
                return
            if self.database is None and not self.is_import_authorized():
                self.send_json(401, {"error": "Contraseña incorrecta"})
                return
            if self.import_manager is None:
                self.send_json(503, {"error": "Importador no configurado"})
                return
            job_id = path.removeprefix("/api/import/")
            job = (
                self.import_manager.get(job_id, user["id"])
                if user is not None
                else self.import_manager.get(job_id)
            )
            if job is None:
                self.send_json(404, {"error": "Importación no encontrada"})
                return
            self.send_json(200, job)
            return
        if path.startswith("/media/"):
            self.serve_media(unquote(path.removeprefix("/media/")))
            return
        if path == "/api/search":
            if self.database is not None and self.require_user() is None:
                return
            if self.searcher is None:
                self.send_json(503, {"error": "Buscador no configurado"})
                return
            try:
                query = parse_qs(parsed_path.query).get("q", [""])[0].strip()
                if not query or len(query) > 120:
                    raise ValueError("Escribe una búsqueda de hasta 120 caracteres")
                if self.search_limiter is not None and not self.search_limiter.allow(self.client_key()):
                    self.send_json(429, {"error": "Demasiadas búsquedas. Espera un minuto"})
                    return
                results = self.searcher.search(query)
            except SearchError as error:
                self.send_json(error.status_code, {"error": str(error)})
                return
            except ValueError as error:
                self.send_json(400, {"error": str(error)})
                return
            self.send_json(200, {"count": len(results), "results": results})
            return
        if path == "/health":
            payload = {"status": "ok"}
        elif path == "/api/me":
            user = self.require_user()
            if user is None:
                return
            payload = {"user": user}
        elif path == "/api/playlists":
            user = self.require_user()
            if user is None:
                return
            playlists = self.database.list_playlists(user["id"])
            payload = {"count": len(playlists), "playlists": playlists}
        elif self.path == "/api/tracks":
            if self.database is not None:
                user = self.require_user()
                if user is None:
                    return
                tracks = self.database.list_tracks(user["id"])
            else:
                tracks = scan_tracks(self.music_dir)
            payload = {"count": len(tracks), "tracks": tracks}
        else:
            super().do_GET()
            return
        self.send_json(200, payload)


def make_server(
    host: str,
    port: int,
    music_dir: Path,
    static_dir: Path,
    import_password: str = "",
    import_manager=None,
    searcher=None,
    search_limiter=None,
    database=None,
    cookie_secure=True,
    login_limiter=None,
) -> ThreadingHTTPServer:
    if searcher is not None and search_limiter is None:
        search_limiter = SlidingWindowRateLimiter()
    if database is not None and login_limiter is None:
        login_limiter = LoginAttemptLimiter()
    handler = partial(
        MusicHandler,
        music_dir=music_dir,
        static_dir=static_dir,
        import_password=import_password,
        import_manager=import_manager,
        searcher=searcher,
        search_limiter=search_limiter,
        database=database,
        cookie_secure=cookie_secure,
        login_limiter=login_limiter,
    )
    return ThreadingHTTPServer((host, port), handler)
