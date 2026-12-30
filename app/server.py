import hashlib
import hmac
import ipaddress
import json
import logging
import math
import os
import queue
import re
import secrets
import shutil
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


def _reject_ascii_controls(value: str, message: str) -> str:
    if not isinstance(value, str) or any(ord(character) < 32 or ord(character) == 127 for character in value):
        raise ValueError(message)
    return value


class BoundedDnsResolver:
    """Resolve through fixed daemon workers with bounded total outstanding work."""

    def __init__(self, max_workers=2, max_pending=4, timeout=2.0, lookup=None):
        if max_workers < 1 or max_pending < max_workers or timeout <= 0:
            raise ValueError("Configuración DNS inválida")
        self.timeout = timeout
        self.lookup = lookup
        self.capacity = threading.BoundedSemaphore(max_pending)
        self.tasks = queue.Queue(maxsize=max_pending)
        self.state_lock = threading.Lock()
        self.closed = False
        self.workers = []
        for number in range(max_workers):
            worker = threading.Thread(target=self._worker, name=f"dns-{number}", daemon=True)
            worker.start()
            self.workers.append(worker)

    def _worker(self):
        while True:
            task = self.tasks.get()
            if task is None:
                self.tasks.task_done()
                return
            try:
                lookup = self.lookup or socket.getaddrinfo
                try:
                    result = lookup(task["hostname"], task["port"], type=socket.SOCK_STREAM)
                    error = None
                except Exception as caught:
                    result = None
                    error = caught
                with task["lock"]:
                    if not task["cancelled"]:
                        task["result"] = result
                        task["error"] = error
                        task["done"] = True
                task["event"].set()
            finally:
                self.capacity.release()
                self.tasks.task_done()

    def resolve(self, hostname: str, port: int):
        task = {
            "hostname": hostname, "port": port, "event": threading.Event(),
            "lock": threading.Lock(), "cancelled": False, "done": False,
            "result": None, "error": None,
        }
        with self.state_lock:
            if self.closed:
                raise ValueError("El resolvedor DNS está cerrado")
            if not self.capacity.acquire(blocking=False):
                raise ValueError("El resolvedor DNS está ocupado")
            try:
                self.tasks.put_nowait(task)
            except Exception:
                self.capacity.release()
                raise
        signalled = task["event"].wait(self.timeout)
        with task["lock"]:
            if signalled or task["done"]:
                error = task["error"]
                result = task["result"]
            else:
                task["cancelled"] = True
                raise ValueError("La resolución DNS agotó el tiempo")
        if error is not None:
            if isinstance(error, OSError):
                raise ValueError("La URL debe resolver a una dirección pública") from error
            raise error
        return result

    def shutdown(self, join_timeout=0.2):
        if join_timeout < 0:
            raise ValueError("Timeout de cierre DNS inválido")
        with self.state_lock:
            if self.closed:
                return
            self.closed = True
            while True:
                try:
                    task = self.tasks.get_nowait()
                except queue.Empty:
                    break
                if task is not None:
                    with task["lock"]:
                        task["cancelled"] = True
                        task["error"] = ValueError("El resolvedor DNS está cerrado")
                        task["done"] = True
                    task["event"].set()
                    self.capacity.release()
                self.tasks.task_done()
            for _worker in self.workers:
                self.tasks.put_nowait(None)
        deadline = time.monotonic() + join_timeout
        for worker in self.workers:
            worker.join(max(0, deadline - time.monotonic()))


_dns_resolver = BoundedDnsResolver()


def _resolve_public_addresses(hostname: str, port: int) -> list[str]:
    addresses = _dns_resolver.resolve(hostname, port)
    public = []
    for item in addresses:
        try:
            address = str(ipaddress.ip_address(item[4][0]))
        except (ValueError, TypeError, IndexError) as error:
            raise ValueError("La URL debe resolver únicamente a direcciones públicas") from error
        if not ipaddress.ip_address(address).is_global:
            raise ValueError("La URL debe resolver únicamente a direcciones públicas")
        public.append(address)
    if not public:
        raise ValueError("La URL debe resolver únicamente a direcciones públicas")
    return public


_DNS_LABEL_RE = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?")


def _has_strict_host_syntax(hostname: str) -> bool:
    """Accept only canonical IP literals or RFC-style ASCII DNS labels."""
    try:
        ipaddress.ip_address(hostname)
    except ValueError:
        if not hostname or len(hostname) > 253:
            return False
        return all(_DNS_LABEL_RE.fullmatch(label) for label in hostname.split("."))
    return True


def _looks_like_noncanonical_ipv4(hostname: str) -> bool:
    """Reject legacy inet_aton forms that curl may canonicalize differently."""
    try:
        ipaddress.IPv4Address(hostname)
    except ipaddress.AddressValueError:
        components = hostname.split(".")
        if not 1 <= len(components) <= 4:
            return False
        return all(
            re.fullmatch(r"(?:0[xX][0-9A-Fa-f]+|[0-9]+)", component) is not None
            for component in components
        )
    return False


def validate_source_url(value: str) -> str:
    _reject_ascii_controls(value, "Introduce una URL HTTPS válida")
    value = value.strip()
    parsed = urlsplit(value)
    try:
        port = parsed.port
    except ValueError as error:
        raise ValueError("Introduce una URL HTTPS válida") from error
    if (
        parsed.scheme != "https"
        or not parsed.hostname
        or port == 0
        or len(value) > 2048
        or "@" in parsed.netloc
    ):
        raise ValueError("Introduce una URL HTTPS válida")
    hostname = parsed.hostname.casefold()
    if "%" in hostname or not hostname.isascii() or hostname.endswith("."):
        raise ValueError("Introduce una URL HTTPS válida")
    if not _has_strict_host_syntax(hostname) or _looks_like_noncanonical_ipv4(hostname):
        raise ValueError("Introduce una URL HTTPS válida")
    if hostname == "localhost" or hostname.endswith(".local"):
        raise ValueError("La URL debe ser pública")
    try:
        address = ipaddress.ip_address(hostname)
    except ValueError:
        try:
            _resolve_public_addresses(hostname, port or 443)
        except ValueError as error:
            if "ocupado" in str(error) or "tiempo" in str(error):
                raise
            raise ValueError("La URL debe ser pública") from error
    else:
        if not address.is_global:
            raise ValueError("La URL debe ser pública")
    return value


def validate_cobalt_internal_base(base: str) -> str:
    """Validate an operator-configured Cobalt base as an exact ASCII origin."""
    _reject_ascii_controls(base, "La configuración interna de Cobalt es inválida")
    base = base.strip()
    parsed = urlsplit(base)
    try:
        port = parsed.port
    except ValueError as error:
        raise ValueError("La configuración interna de Cobalt es inválida") from error
    if (
        parsed.scheme not in {"http", "https"} or not parsed.hostname
        or port == 0 or "%" in parsed.hostname
        or not parsed.hostname.isascii() or parsed.hostname.endswith(".")
        or not _has_strict_host_syntax(parsed.hostname.casefold())
        or "@" in parsed.netloc or parsed.path not in {"", "/"}
        or parsed.query or parsed.fragment
    ):
        raise ValueError("La configuración interna de Cobalt es inválida")
    return base


_COBALT_TUNNEL_FIELDS = {
    "id": re.compile(r"[A-Za-z0-9_-]{21}"),
    "exp": re.compile(r"[0-9]{13}"),
    "sig": re.compile(r"[A-Za-z0-9_-]{43}"),
    "sec": re.compile(r"[A-Za-z0-9_-]{43}"),
    "iv": re.compile(r"[A-Za-z0-9_-]{22}"),
}
# Contract verified at image-pinned Cobalt revision a636575b09de1fc55d9b8cd98cac88f5f2f16b42:
# api/src/stream/manage.js:createStream and api/src/core/api.js GET /tunnel.


def _has_valid_cobalt_tunnel_query(query: str) -> bool:
    if not query or "%" in query:
        return False
    values = {}
    for field in query.split("&"):
        if field.count("=") != 1:
            return False
        key, value = field.split("=", 1)
        if key in values or key not in _COBALT_TUNNEL_FIELDS or not value:
            return False
        values[key] = value
    return set(values) == set(_COBALT_TUNNEL_FIELDS) and all(
        pattern.fullmatch(values[key]) for key, pattern in _COBALT_TUNNEL_FIELDS.items()
    )


def validate_cobalt_internal_endpoint(endpoint: str, expected_base: str) -> str:
    """Validate a Cobalt 11.7.1 `/tunnel` URL on the configured origin.

    Never call this with a value derived from an inbound request; `endpoint` and
    `expected_base` must both originate from trusted operator configuration or from
    Cobalt's own server-side response, never from client-supplied input.
    """
    _reject_ascii_controls(endpoint, "El endpoint interno de Cobalt no es válido")
    expected_base = validate_cobalt_internal_base(expected_base)
    endpoint = endpoint.strip()
    expected = urlsplit(expected_base)
    parsed = urlsplit(endpoint)
    try:
        port = parsed.port
    except ValueError as error:
        raise ValueError("El endpoint interno de Cobalt no es válido") from error
    if (
        parsed.scheme != expected.scheme
        or not parsed.hostname
        or port == 0
        or "%" in parsed.hostname
        or not parsed.hostname.isascii()
        or parsed.hostname.endswith(".")
        or parsed.hostname.casefold() != expected.hostname.casefold()
        or port != expected.port
        or "@" in parsed.netloc
        or parsed.fragment
        or parsed.path != "/tunnel"
        or not _has_valid_cobalt_tunnel_query(parsed.query)
    ):
        raise ValueError("El endpoint interno de Cobalt no es válido")
    return endpoint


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


def looks_like_mp3(head: bytes) -> bool:
    """An ID3 tag or an MPEG layer III frame header."""
    if head.startswith(b"ID3"):
        return True
    return len(head) >= 2 and head[0] == 0xFF and head[1] & 0xE0 == 0xE0 and head[1] & 0x06 == 0x02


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


_COBALT_API_MAX_RESPONSE_BYTES = 64 * 1024


def _quote_curl_config_value(value: str) -> str:
    _reject_ascii_controls(value, "Valor inválido para la configuración de curl")
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _write_private_curl_config(lines: list[str]) -> str:
    for line in lines:
        _reject_ascii_controls(line, "Valor inválido para la configuración de curl")
    fd, path = tempfile.mkstemp(prefix=".curl-cfg-")
    try:
        with os.fdopen(fd, "w") as handle:
            handle.write("\n".join(lines) + "\n")
    except Exception:
        os.unlink(path)
        raise
    return path


def _read_bounded_file(path: str, limit: int) -> bytes | None:
    try:
        size = os.path.getsize(path)
    except OSError:
        return None
    if size > limit:
        return None
    with open(path, "rb") as handle:
        return handle.read(limit)


def request_cobalt_internal_with_curl(endpoint: str, payload: dict, expected_base: str) -> dict:
    validated_endpoint = validate_cobalt_internal_base(endpoint)
    validated_base = validate_cobalt_internal_base(expected_base)
    parsed = urlsplit(validated_endpoint)
    expected = urlsplit(validated_base)
    if (
        parsed.scheme != expected.scheme
        or parsed.hostname.casefold() != expected.hostname.casefold()
        or parsed.port != expected.port
    ):
        raise ValueError("El endpoint interno de Cobalt no es válido")

    output_fd, output_path = tempfile.mkstemp(prefix=".curl-out-")
    os.close(output_fd)
    config_path = None
    try:
        config_lines = [
            f"url = {_quote_curl_config_value(validated_endpoint)}",
            "fail-with-body",
            "silent",
            "show-error",
            f"proto = {_quote_curl_config_value('=' + parsed.scheme)}",
            f"noproxy = {_quote_curl_config_value('*')}",
            'connect-timeout = "5"',
            'max-time = "90"',
            f"max-filesize = {_quote_curl_config_value(str(_COBALT_API_MAX_RESPONSE_BYTES))}",
            f"output = {_quote_curl_config_value(output_path)}",
            f"header = {_quote_curl_config_value('Accept: application/json')}",
            f"header = {_quote_curl_config_value('Content-Type: application/json')}",
            'data-binary = "@-"',
        ]
        config_path = _write_private_curl_config(config_lines)
        result = subprocess.run(
            ["curl", "--config", config_path],
            input=json.dumps(payload),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=100,
        )
        response_bytes = _read_bounded_file(output_path, _COBALT_API_MAX_RESPONSE_BYTES)
    finally:
        if config_path is not None:
            os.unlink(config_path)
        Path(output_path).unlink(missing_ok=True)

    try:
        response = json.loads(response_bytes) if response_bytes is not None else None
    except json.JSONDecodeError:
        response = None
    _parse_cobalt_prepare_response(response)
    if result.returncode != 0:
        raise ValueError("El servicio interno de descarga no respondió correctamente")
    return response


MAX_AUDIO_MB = 100
_AUDIO_TOO_LARGE = f"El audio supera el límite de {MAX_AUDIO_MB} MB"
_AUDIO_TIMED_OUT = "La descarga tardó demasiado"


def _raise_for_curl_result(returncode: int, message: str) -> None:
    if returncode == 0:
        return
    # 63: supera max-filesize; 28: supera max-time o connect-timeout
    raise ValueError({63: _AUDIO_TOO_LARGE, 28: _AUDIO_TIMED_OUT}.get(returncode, message))


def download_with_curl(url: str, destination: Path, max_bytes: int) -> int:
    validated_url = validate_source_url(url)
    parsed = urlsplit(validated_url)
    public_addresses = _resolve_public_addresses(parsed.hostname, parsed.port or 443)
    pinned_ip = next((address for address in public_addresses if ":" not in address), public_addresses[0])
    curl_ip = f"[{pinned_ip}]" if ":" in pinned_ip else pinned_ip
    curl_host = f"[{parsed.hostname}]" if ":" in parsed.hostname else parsed.hostname
    config_lines = [
        f"url = {_quote_curl_config_value(validated_url)}",
        "fail",
        "silent",
        "show-error",
        f"proto = {_quote_curl_config_value('=https')}",
        f"proto-redir = {_quote_curl_config_value('=https')}",
        f"noproxy = {_quote_curl_config_value('*')}",
        f"resolve = {_quote_curl_config_value(f'{curl_host}:{parsed.port or 443}:{curl_ip}')}",
        'connect-timeout = "20"',
        'max-time = "300"',
        f"max-filesize = {_quote_curl_config_value(str(max_bytes))}",
        f"output = {_quote_curl_config_value(str(destination))}",
    ]
    config_path = _write_private_curl_config(config_lines)
    try:
        result = subprocess.run(
            ["curl", "--config", config_path], stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL, text=True, timeout=320
        )
    finally:
        os.unlink(config_path)
    _raise_for_curl_result(result.returncode, "Falló la descarga del audio")
    total = destination.stat().st_size
    if total <= 0:
        raise ValueError("La descarga llegó vacía")
    if total > max_bytes:
        raise ValueError(_AUDIO_TOO_LARGE)
    return total


def download_cobalt_tunnel_with_curl(
    url: str, destination: Path, max_bytes: int, expected_base: str
) -> int:
    validated_url = validate_cobalt_internal_endpoint(url, expected_base)
    parsed = urlsplit(validated_url)
    config_lines = [
        f"url = {_quote_curl_config_value(validated_url)}",
        "fail",
        "silent",
        "show-error",
        f"proto = {_quote_curl_config_value('=' + parsed.scheme)}",
        f"noproxy = {_quote_curl_config_value('*')}",
        'connect-timeout = "10"',
        'max-time = "300"',
        f"max-filesize = {_quote_curl_config_value(str(max_bytes))}",
        f"output = {_quote_curl_config_value(str(destination))}",
    ]
    config_path = _write_private_curl_config(config_lines)
    try:
        result = subprocess.run(
            ["curl", "--config", config_path], stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL, text=True, timeout=320
        )
    finally:
        os.unlink(config_path)
    _raise_for_curl_result(result.returncode, "No se pudo descargar el audio del servicio interno")
    total = destination.stat().st_size
    if total <= 0:
        raise ValueError("La descarga llegó vacía")
    if total > max_bytes:
        raise ValueError(_AUDIO_TOO_LARGE)
    return total


def _tag_import_phase(error: Exception, phase: str) -> None:
    if not hasattr(error, "import_phase"):
        error.import_phase = phase


_MAX_COBALT_STATUS_LENGTH = 32
_MAX_COBALT_URL_LENGTH = 4096
_MAX_COBALT_FILENAME_LENGTH = 512
_COBALT_GENERIC_PREPARE_ERROR = "No se pudo preparar el audio"
_SAFE_COBALT_ERROR_CODE = re.compile(r"[A-Za-z0-9._-]{1,200}")


def _prepare_failure(message: str) -> ValueError:
    error = ValueError(message)
    _tag_import_phase(error, "prepare")
    return error


def _parse_cobalt_prepare_response(result) -> tuple[str, str]:
    """Validate Cobalt's response contract defensively against an adversarial peer.

    Returns (media_url, filename_source). Raises a "prepare"-phase ValueError for
    any shape, type, or size that does not match the documented contract.
    """
    if not isinstance(result, dict):
        raise _prepare_failure(_COBALT_GENERIC_PREPARE_ERROR)

    status = result.get("status")
    if not isinstance(status, str) or not status or len(status) > _MAX_COBALT_STATUS_LENGTH:
        raise _prepare_failure(_COBALT_GENERIC_PREPARE_ERROR)

    if status not in {"tunnel", "redirect"}:
        error = result.get("error")
        code = error.get("code") if isinstance(error, dict) else None
        if not isinstance(code, str) or not _SAFE_COBALT_ERROR_CODE.fullmatch(code):
            code = _COBALT_GENERIC_PREPARE_ERROR
        raise _prepare_failure(code)

    raw_url = result.get("url")
    if not isinstance(raw_url, str) or not raw_url or len(raw_url) > _MAX_COBALT_URL_LENGTH:
        raise _prepare_failure(_COBALT_GENERIC_PREPARE_ERROR)

    raw_filename = result.get("filename")
    if isinstance(raw_filename, str) and raw_filename and len(raw_filename) <= _MAX_COBALT_FILENAME_LENGTH:
        filename_source = raw_filename
    else:
        filename_source = "Nueva canción.mp3"

    return raw_url, filename_source


_YOUTUBE_HOSTS = {"youtube.com", "www.youtube.com", "m.youtube.com", "music.youtube.com"}
_YTDLP_ERROR_CODES = (
    ("not a bot", "youtube.login"),
    ("confirm your age", "content.video.age"),
    ("private video", "content.video.private"),
    ("in your country", "content.video.region"),
    ("video unavailable", "content.video.unavailable"),
    ("too many requests", "fetch.rate"),
)


def youtube_video_id(url: str) -> str | None:
    """Return the video id of a YouTube URL, or None for anything else."""
    parsed = urlsplit(url)
    if parsed.hostname == "youtu.be":
        video_id = parsed.path.strip("/")
    elif parsed.hostname in _YOUTUBE_HOSTS and parsed.path == "/watch":
        video_id = parse_qs(parsed.query).get("v", [""])[0]
    elif parsed.hostname in _YOUTUBE_HOSTS and parsed.path.startswith("/shorts/"):
        video_id = parsed.path.removeprefix("/shorts/").strip("/")
    else:
        return None
    return video_id if re.fullmatch(r"[A-Za-z0-9_-]{11}", video_id) else None


class YtDlpFallback:
    """Second attempt for YouTube when Cobalt fails. Only ever receives a video id."""

    def __init__(self, runner=subprocess.run, timeout: int = 300):
        self.runner = runner
        self.timeout = timeout

    def fetch(self, video_id: str, workspace: Path, max_bytes: int) -> tuple[Path, str] | None:
        """Return (mp3, filename source), or None when there is nothing to add to the first error."""
        max_seconds = max_bytes * 8 // 128000
        command = [
            "yt-dlp", "--ignore-config", "--no-cache-dir", "--no-playlist", "--no-warnings", "--no-progress",
            "--match-filters", f"!is_live & duration<{max_seconds}",
            "--max-filesize", str(max_bytes),
            "-f", "bestaudio/best", "-x", "--audio-format", "mp3", "--audio-quality", "128K",
            "-o", str(workspace / "fallback.%(ext)s"),
            "--print", "after_move:%(title)s - %(channel)s",
            "--", f"https://www.youtube.com/watch?v={video_id}",
        ]
        try:
            result = self.runner(command, capture_output=True, text=True, timeout=self.timeout)
        except subprocess.TimeoutExpired as error:
            raise ValueError(_AUDIO_TIMED_OUT) from error
        except OSError:
            return None
        if result.returncode != 0:
            detail = (result.stderr or "").casefold().replace("\u2019", "'")
            for text, code in _YTDLP_ERROR_CODES:
                if text in detail:
                    raise ValueError(f"error.api.{code}")
            return None
        audio = workspace / "fallback.mp3"
        if not audio.is_file():
            return None
        lines = (result.stdout or "").strip().splitlines()
        # safe_mp3_filename quita la extensión: sin ella, un título con puntos quedaría cortado
        return audio, f"{lines[-1].replace('/', '-') if lines else 'Nueva canción'}.mp3"


class CobaltImporter:
    def __init__(
        self,
        endpoints: str | list[str],
        max_bytes: int = MAX_AUDIO_MB * 1024 * 1024,
        stream_downloader=None,
        api_requester=None,
        attempts: int = 1,
        retry_delay: float = 2,
        cobalt_internal_base: str | None = None,
        internal_stream_downloader=None,
        fallback=None,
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
        self.cobalt_internal_base = cobalt_internal_base
        if cobalt_internal_base is not None and internal_stream_downloader is None:
            raise ValueError("Falta un transporte interno seguro para Cobalt")
        self.internal_stream_downloader = internal_stream_downloader
        self.fallback = fallback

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
            error = ValueError("No hay instancias de descarga configuradas")
            _tag_import_phase(error, "prepare")
            raise error
        video_id = youtube_video_id(source_url) if self.fallback is not None else None
        if video_id is not None:
            _import_logger.warning("cobalt failed category=%s, trying fallback", _classify_import_error(last_error))
            track = self._download_fallback(video_id, music_dir)
            if track is not None:
                return track
        raise last_error

    def _download_fallback(self, video_id: str, music_dir: Path) -> dict | None:
        music_dir.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix=".incoming-", dir=music_dir) as workspace:
            fetched = self.fallback.fetch(video_id, Path(workspace), self.max_bytes)
            if fetched is None:
                return None
            audio, filename_source = fetched
            total = audio.stat().st_size
            if total <= 0:
                return None
            if total > self.max_bytes:
                raise ValueError(_AUDIO_TOO_LARGE)
            return self._publish(audio, music_dir, safe_mp3_filename(filename_source), total)

    def _download_from(self, endpoint: str, source_url: str, music_dir: Path) -> dict:
        payload = {
            "url": source_url,
            "downloadMode": "audio",
            "audioFormat": "mp3",
            "audioBitrate": "128",
        }
        try:
            result = self.api_requester(endpoint, payload)
        except (HTTPError, URLError, ValueError) as error:
            _tag_import_phase(error, "prepare")
            raise
        raw_media_url, filename_source = _parse_cobalt_prepare_response(result)

        try:
            downloader, download_url = self._select_downloader(raw_media_url)
        except ValueError as error:
            _tag_import_phase(error, "download")
            raise
        filename = safe_mp3_filename(filename_source)
        music_dir.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix=".incoming-", dir=music_dir) as workspace:
            temporary = Path(workspace) / "audio.part"
            try:
                total = downloader(download_url, temporary, self.max_bytes)
            except (HTTPError, URLError, ValueError) as error:
                _tag_import_phase(error, "download")
                raise
            if total <= 0:
                error = ValueError("La descarga llegó vacía")
                _tag_import_phase(error, "download")
                raise error
            return self._publish(temporary, music_dir, filename, total)

    @staticmethod
    def _publish(temporary: Path, music_dir: Path, filename: str, total: int) -> dict:
        try:
            destination = publish_no_clobber(temporary, music_dir, filename)
        except OSError as error:
            _tag_import_phase(error, "publish")
            raise
        return {"filename": destination.name, "title": destination.stem, "bytes": total}

    def _select_downloader(self, raw_media_url: str):
        if self.cobalt_internal_base is not None:
            try:
                validated_internal = validate_cobalt_internal_endpoint(
                    raw_media_url, self.cobalt_internal_base
                )
            except ValueError:
                validated_internal = None
            if validated_internal is not None:
                return self.internal_stream_downloader, validated_internal
        return self.stream_downloader, validate_source_url(raw_media_url)


_import_logger = logging.getLogger("elmasarrecho.import")

MAX_UPLOAD_BYTES = MAX_AUDIO_MB * 1024 * 1024
MIN_FREE_BYTES = 1024 * 1024 * 1024
UPLOAD_IDLE_SECONDS = 60
_upload_slots = threading.BoundedSemaphore(2)

_SAFE_IMPORT_ERROR_MESSAGES = {
    "La descarga llegó vacía",
    _AUDIO_TOO_LARGE,
    _AUDIO_TIMED_OUT,
    "No se pudo preparar el audio",
    "No hay instancias de descarga configuradas",
    "No se pudo descargar el audio del servicio interno",
    "El servicio interno de descarga no respondió correctamente",
    "El servicio interno devolvió una respuesta inválida",
    "La instancia Cobalt debe resolver únicamente a direcciones públicas",
    "La URL debe resolver únicamente a direcciones públicas",
    "Falló el servicio de descarga",
    "Falló la descarga del audio",
    "El endpoint interno de Cobalt no es válido",
    "La configuración interna de Cobalt es inválida",
    "Introduce una URL HTTPS válida",
    "La URL debe ser pública",
    "La URL debe resolver a una dirección pública",
    "No se pudo publicar el archivo",
}


def _classify_import_error(error: Exception) -> str:
    message = str(error)
    if message in _SAFE_IMPORT_ERROR_MESSAGES or _SAFE_COBALT_ERROR_CODE.fullmatch(message):
        return message
    return "unclassified"


_IMPORT_ERROR_FALLBACK = "No se pudo guardar la canción"
_COBALT_ERROR_REASONS = {
    "youtube.login": "YouTube ha bloqueado al servidor porque cree que es un robot. Prueba más tarde o con otra versión",
    "youtube.token_expired": "YouTube ha rechazado la petición. Prueba más tarde",
    "youtube.decipher": "YouTube ha cambiado algo y el descargador aún no lo entiende",
    "youtube.api_error": "YouTube ha cambiado algo y el descargador aún no lo entiende",
    "youtube.no_matching_format": "YouTube no ofrece un audio compatible para este vídeo",
    "youtube.no_hls_streams": "YouTube no ofrece un audio compatible para este vídeo",
    "content.too_long": "El vídeo dura demasiado",
    "content.video.unavailable": "El vídeo no está disponible o YouTube no deja verlo desde el servidor",
    "content.video.live": "Es una emisión en directo. Espera a que termine",
    "content.video.private": "El vídeo es privado",
    "content.video.age": "El vídeo tiene restricción de edad",
    "content.video.region": "El vídeo no está disponible en el país del servidor",
    "content.region": "El vídeo no está disponible en el país del servidor",
    "content.paid": "El vídeo es de pago",
    "fetch.rate": "Demasiadas descargas seguidas. Espera un rato",
    "rate_exceeded": "Demasiadas descargas seguidas. Espera un rato",
    "fetch.empty": "El enlace no tiene ningún audio",
    "service.unsupported": "Esa página no es compatible",
    "link.invalid": "El enlace no es válido",
    "link.unsupported": "El enlace no es válido",
    "capacity": "El descargador está ocupado. Prueba en unos minutos",
    "timed_out": "El descargador ha tardado demasiado. Prueba otra vez",
}


def _public_import_error(category: str) -> str:
    """Explain a failure to the user, from an already classified (safe) category."""
    if category == "unclassified":
        return _IMPORT_ERROR_FALLBACK
    if category in _SAFE_IMPORT_ERROR_MESSAGES:
        return f"{_IMPORT_ERROR_FALLBACK}: {category}"
    code = category.removeprefix("error.api.")
    reason = _COBALT_ERROR_REASONS.get(code, f"el descargador ha fallado ({code})")
    return f"{_IMPORT_ERROR_FALLBACK}: {reason}"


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
            destination = self.music_dir / str(user_id) if user_id is not None else self.music_dir
            try:
                track = self.importer.download(source_url, destination)
            except Exception as error:
                self._fail(job_id, user_id, getattr(error, "import_phase", "download"), error)
                return
            if user_id is not None and self.track_store is not None:
                try:
                    track = self.track_store.register_track(user_id, track)
                except Exception as error:
                    self._fail(job_id, user_id, "register", error)
                    return
            self._update(job_id, status="done", track=track)
        finally:
            with self.lock:
                self.pending -= 1

    def _fail(self, job_id: str, user_id, phase: str, error: Exception):
        category = _classify_import_error(error)
        _import_logger.error(
            "import failed job=%s user=%s phase=%s category=%s error_type=%s",
            job_id[:8],
            user_id,
            phase,
            category,
            type(error).__name__,
        )
        self._update(job_id, status="error", error=_public_import_error(category))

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

    def receive_track(self):
        """Store an MP3 sent by its owner: POST /api/tracks?title=… with the file as the body."""
        # The body may be left unread on errors, so the connection cannot be reused
        self.close_connection = True
        user = self.require_user()
        if user is None:
            return
        if self.headers.get("Content-Type", "").split(";")[0].strip().casefold() != "audio/mpeg":
            self.send_json(415, {"error": "Solo se admiten archivos MP3"})
            return
        try:
            length = int(self.headers.get("Content-Length", ""))
        except ValueError:
            length = 0
        if length <= 0:
            self.send_json(400, {"error": "Falta el archivo"})
            return
        if length > MAX_UPLOAD_BYTES:
            self.send_json(413, {"error": _AUDIO_TOO_LARGE})
            return
        title = parse_qs(urlsplit(self.path).query).get("title", [""])[0]
        # safe_mp3_filename drops the extension: without one, a title with dots would be cut
        filename = safe_mp3_filename(title.replace("/", "-").replace("\\", "-") + ".mp3")
        if not _upload_slots.acquire(blocking=False):
            self.send_json(503, {"error": "Hay otras subidas en marcha. Prueba en un momento"})
            return
        try:
            owner_root = self.music_dir / str(user["id"])
            owner_root.mkdir(parents=True, exist_ok=True)
            if shutil.disk_usage(owner_root).free < length + MIN_FREE_BYTES:
                self.send_json(507, {"error": "No queda espacio en el servidor"})
                return
            self.connection.settimeout(UPLOAD_IDLE_SECONDS)
            with tempfile.TemporaryDirectory(prefix=".incoming-", dir=owner_root) as workspace:
                temporary = Path(workspace) / "audio.part"
                received, problem, destination = 0, None, None
                with temporary.open("wb") as output:
                    while received < length:
                        chunk = self.rfile.read(min(length - received, 256 * 1024))
                        if not chunk:
                            break
                        if received == 0 and not looks_like_mp3(chunk):
                            problem = (415, "Solo se admiten archivos MP3")
                            break
                        output.write(chunk)
                        received += len(chunk)
                if problem is None and received != length:
                    problem = (400, "La subida se ha cortado")
                if problem is None:
                    destination = publish_no_clobber(temporary, owner_root, filename)
            if problem is not None:
                self.send_json(problem[0], {"error": problem[1]})
                return
            try:
                track = self.database.register_track(
                    user["id"], {"filename": destination.name, "title": destination.stem, "bytes": length}
                )
            except Exception:
                destination.unlink(missing_ok=True)
                raise
        except TimeoutError:
            return
        except Exception as error:
            _import_logger.error("upload failed user=%s error_type=%s", user["id"], type(error).__name__)
            self.send_json(500, {"error": "No se pudo guardar la canción"})
            return
        finally:
            _upload_slots.release()
        self.send_json(201, {"track": track})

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
            # Por trozos: una canción larga entera en memoria tumbaría el servidor
            while length > 0:
                chunk = audio.read(min(length, 256 * 1024))
                if not chunk:
                    break
                self.wfile.write(chunk)
                length -= len(chunk)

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
        if path == "/api/tracks":
            self.receive_track()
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
