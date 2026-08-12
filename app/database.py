import base64
import hashlib
import hmac
import re
import secrets
from datetime import datetime, timedelta, timezone
from pathlib import Path


_SCRYPT_N = 2**14
_SCRYPT_R = 8
_SCRYPT_P = 1
_EMAIL_PATTERN = re.compile(r"^[^\s@]+@[^\s@]+\.[^\s@]+$")


def normalize_email(value: str) -> str:
    email = value.strip().casefold()
    if len(email) > 254 or not _EMAIL_PATTERN.fullmatch(email):
        raise ValueError("Introduce un correo electrónico válido")
    return email


def validate_new_password(value: str) -> str:
    if len(value) < 10 or len(value) > 128 or not value.strip():
        raise ValueError("La contraseña debe tener entre 10 y 128 caracteres")
    return value


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    derived = hashlib.scrypt(
        password.encode("utf-8"),
        salt=salt,
        n=_SCRYPT_N,
        r=_SCRYPT_R,
        p=_SCRYPT_P,
        dklen=32,
        maxmem=64 * 1024 * 1024,
    )
    return "scrypt${}${}${}${}${}".format(
        _SCRYPT_N,
        _SCRYPT_R,
        _SCRYPT_P,
        base64.urlsafe_b64encode(salt).decode("ascii"),
        base64.urlsafe_b64encode(derived).decode("ascii"),
    )


def verify_password(password: str, encoded: str) -> bool:
    try:
        algorithm, n_text, r_text, p_text, salt_text, hash_text = encoded.split("$", 5)
        if algorithm != "scrypt":
            return False
        salt = base64.urlsafe_b64decode(salt_text.encode("ascii"))
        expected = base64.urlsafe_b64decode(hash_text.encode("ascii"))
        actual = hashlib.scrypt(
            password.encode("utf-8"),
            salt=salt,
            n=int(n_text),
            r=int(r_text),
            p=int(p_text),
            dklen=len(expected),
            maxmem=64 * 1024 * 1024,
        )
    except (ValueError, TypeError):
        return False
    return hmac.compare_digest(actual, expected)


class PostgresStore:
    def __init__(self, database_url: str | None = None, **connect_kwargs):
        if not database_url and not connect_kwargs:
            raise ValueError("Falta la configuración de PostgreSQL")
        self.database_url = database_url
        self.connect_kwargs = connect_kwargs
        self.dummy_password_hash = hash_password(secrets.token_urlsafe(24))

    def _connect(self):
        import psycopg
        from psycopg.rows import dict_row

        return psycopg.connect(self.database_url or "", row_factory=dict_row, **self.connect_kwargs)

    def migrate(self):
        statements = [
            """
            CREATE TABLE IF NOT EXISTS users (
                id BIGSERIAL PRIMARY KEY,
                email TEXT NOT NULL,
                password_hash TEXT NOT NULL,
                display_name TEXT NOT NULL,
                created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
            )
            """,
            "CREATE UNIQUE INDEX IF NOT EXISTS users_email_lower_idx ON users (LOWER(email))",
            """
            CREATE TABLE IF NOT EXISTS sessions (
                token_hash CHAR(64) PRIMARY KEY,
                user_id BIGINT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                expires_at TIMESTAMPTZ NOT NULL,
                created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
            )
            """,
            "CREATE INDEX IF NOT EXISTS sessions_user_idx ON sessions(user_id)",
            """
            CREATE TABLE IF NOT EXISTS tracks (
                id BIGSERIAL PRIMARY KEY,
                user_id BIGINT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                filename TEXT NOT NULL,
                title TEXT NOT NULL,
                bytes BIGINT NOT NULL CHECK (bytes >= 0),
                created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                UNIQUE(user_id, filename)
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS playlists (
                id BIGSERIAL PRIMARY KEY,
                user_id BIGINT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                name TEXT NOT NULL,
                created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
            )
            """,
            "CREATE INDEX IF NOT EXISTS playlists_user_idx ON playlists(user_id)",
            """
            CREATE TABLE IF NOT EXISTS playlist_tracks (
                playlist_id BIGINT NOT NULL REFERENCES playlists(id) ON DELETE CASCADE,
                track_id BIGINT NOT NULL REFERENCES tracks(id) ON DELETE CASCADE,
                added_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                PRIMARY KEY(playlist_id, track_id)
            )
            """,
        ]
        with self._connect() as connection:
            with connection.cursor() as cursor:
                for statement in statements:
                    cursor.execute(statement)

    @staticmethod
    def _public_user(row):
        if row is None:
            return None
        return {
            "id": row["id"],
            "email": row["email"],
            "display_name": row["display_name"],
        }

    def create_user(self, email: str, password: str, display_name: str):
        email = normalize_email(email)
        password = validate_new_password(password)
        display_name = re.sub(r"[\x00-\x1f\x7f]", "", display_name).strip()
        if not display_name or len(display_name) > 60:
            raise ValueError("El nombre debe tener entre 1 y 60 caracteres")
        with self._connect() as connection:
            row = connection.execute(
                """
                INSERT INTO users (email, password_hash, display_name)
                VALUES (%s, %s, %s)
                RETURNING id, email, display_name
                """,
                (email, hash_password(password), display_name),
            ).fetchone()
        return self._public_user(row)

    def authenticate(self, email: str, password: str):
        try:
            email = normalize_email(email)
        except ValueError:
            return None
        with self._connect() as connection:
            row = connection.execute(
                "SELECT id, email, display_name, password_hash FROM users WHERE LOWER(email) = %s",
                (email,),
            ).fetchone()
        if row is None:
            verify_password(password, self.dummy_password_hash)
            return None
        if not verify_password(password, row["password_hash"]):
            return None
        return self._public_user(row)

    def login(self, email: str, password: str, days: int = 30):
        """Validate credentials and create their session in one locked transaction."""
        try:
            email = normalize_email(email)
        except ValueError:
            verify_password(password, self.dummy_password_hash)
            return None
        token = secrets.token_urlsafe(32)
        expires_at = datetime.now(timezone.utc) + timedelta(days=days)
        with self._connect() as connection:
            row = connection.execute(
                """
                SELECT id, email, display_name, password_hash
                FROM users
                WHERE LOWER(email) = %s
                FOR UPDATE
                """,
                (email,),
            ).fetchone()
            if row is None:
                verify_password(password, self.dummy_password_hash)
                return None
            if not verify_password(password, row["password_hash"]):
                return None
            connection.execute(
                "INSERT INTO sessions (token_hash, user_id, expires_at) VALUES (%s, %s, %s)",
                (self._token_hash(token), row["id"], expires_at),
            )
        return self._public_user(row), token

    def user_by_email(self, email: str):
        email = normalize_email(email)
        with self._connect() as connection:
            row = connection.execute(
                "SELECT id, email, display_name FROM users WHERE LOWER(email) = %s",
                (email,),
            ).fetchone()
        return self._public_user(row)

    @staticmethod
    def _token_hash(token: str) -> str:
        return hashlib.sha256(token.encode("ascii")).hexdigest()

    def user_for_session(self, token: str):
        if not token or len(token) > 256:
            return None
        with self._connect() as connection:
            connection.execute("DELETE FROM sessions WHERE expires_at <= NOW()")
            row = connection.execute(
                """
                SELECT users.id, users.email, users.display_name
                FROM sessions JOIN users ON users.id = sessions.user_id
                WHERE sessions.token_hash = %s AND sessions.expires_at > NOW()
                """,
                (self._token_hash(token),),
            ).fetchone()
        return self._public_user(row)

    def delete_session(self, token: str):
        if not token:
            return
        with self._connect() as connection:
            connection.execute(
                "DELETE FROM sessions WHERE token_hash = %s",
                (self._token_hash(token),),
            )

    def change_password(self, user_id: int, current_password: str, new_password: str) -> bool:
        new_password = validate_new_password(new_password)
        with self._connect() as connection:
            row = connection.execute(
                "SELECT password_hash FROM users WHERE id = %s FOR UPDATE", (user_id,)
            ).fetchone()
            if row is None or not verify_password(current_password, row["password_hash"]):
                return False
            connection.execute(
                "UPDATE users SET password_hash = %s WHERE id = %s",
                (hash_password(new_password), user_id),
            )
            connection.execute("DELETE FROM sessions WHERE user_id = %s", (user_id,))
        return True

    def update_profile(self, user_id: int, display_name: str):
        display_name = re.sub(r"[\x00-\x1f\x7f]", "", display_name).strip()
        if not display_name or len(display_name) > 60:
            raise ValueError("El nombre debe tener entre 1 y 60 caracteres")
        with self._connect() as connection:
            row = connection.execute(
                "UPDATE users SET display_name = %s WHERE id = %s RETURNING id, email, display_name",
                (display_name, user_id),
            ).fetchone()
        return self._public_user(row)

    @staticmethod
    def _public_track(row):
        if row is None:
            return None
        return {
            "id": row["id"],
            "title": row["title"],
            "filename": row["filename"],
            "bytes": row["bytes"],
            "url": f"/media/{row['id']}",
        }

    def register_track(self, user_id: int, track: dict):
        filename = str(track.get("filename", ""))
        if Path(filename).name != filename or not filename.lower().endswith(".mp3"):
            raise ValueError("Nombre de archivo inválido")
        title = re.sub(r"[\x00-\x1f\x7f]", "", str(track.get("title", ""))).strip()
        if not title or len(title) > 240:
            raise ValueError("Título inválido")
        byte_count = int(track.get("bytes", -1))
        if byte_count < 0:
            raise ValueError("Tamaño de archivo inválido")
        with self._connect() as connection:
            row = connection.execute(
                """
                INSERT INTO tracks (user_id, filename, title, bytes)
                VALUES (%s, %s, %s, %s)
                ON CONFLICT (user_id, filename) DO UPDATE
                SET title = EXCLUDED.title, bytes = EXCLUDED.bytes
                RETURNING id, filename, title, bytes
                """,
                (user_id, filename, title, byte_count),
            ).fetchone()
        return self._public_track(row)

    def list_tracks(self, user_id: int):
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT id, filename, title, bytes FROM tracks WHERE user_id = %s ORDER BY LOWER(title)",
                (user_id,),
            ).fetchall()
        return [self._public_track(row) for row in rows]

    def get_track(self, user_id: int, track_id: int):
        with self._connect() as connection:
            row = connection.execute(
                "SELECT id, filename, title, bytes FROM tracks WHERE user_id = %s AND id = %s",
                (user_id, track_id),
            ).fetchone()
        return self._public_track(row)

    def create_playlist(self, user_id: int, name: str):
        with self._connect() as connection:
            row = connection.execute(
                "INSERT INTO playlists (user_id, name) VALUES (%s, %s) RETURNING id, name",
                (user_id, name),
            ).fetchone()
        return {"id": row["id"], "name": row["name"], "track_count": 0}

    def list_playlists(self, user_id: int):
        with self._connect() as connection:
            rows = connection.execute(
                """
                SELECT playlists.id, playlists.name, COUNT(playlist_tracks.track_id)::int AS track_count
                FROM playlists
                LEFT JOIN playlist_tracks ON playlist_tracks.playlist_id = playlists.id
                WHERE playlists.user_id = %s
                GROUP BY playlists.id, playlists.name
                ORDER BY LOWER(playlists.name)
                """,
                (user_id,),
            ).fetchall()
        return [dict(row) for row in rows]

    def add_track_to_playlist(self, user_id: int, playlist_id: int, track_id: int) -> bool:
        with self._connect() as connection:
            owned = connection.execute(
                """
                SELECT 1
                FROM playlists, tracks
                WHERE playlists.id = %s AND playlists.user_id = %s
                  AND tracks.id = %s AND tracks.user_id = %s
                """,
                (playlist_id, user_id, track_id, user_id),
            ).fetchone()
            if owned is None:
                return False
            connection.execute(
                """
                INSERT INTO playlist_tracks (playlist_id, track_id)
                VALUES (%s, %s) ON CONFLICT DO NOTHING
                """,
                (playlist_id, track_id),
            )
        return True

    def playlist_tracks(self, user_id: int, playlist_id: int):
        with self._connect() as connection:
            playlist = connection.execute(
                "SELECT 1 FROM playlists WHERE id = %s AND user_id = %s",
                (playlist_id, user_id),
            ).fetchone()
            if playlist is None:
                return None
            rows = connection.execute(
                """
                SELECT tracks.id, tracks.filename, tracks.title, tracks.bytes
                FROM playlist_tracks
                JOIN tracks ON tracks.id = playlist_tracks.track_id
                WHERE playlist_tracks.playlist_id = %s
                ORDER BY playlist_tracks.added_at, tracks.id
                """,
                (playlist_id,),
            ).fetchall()
        return [self._public_track(row) for row in rows]

    def remove_track_from_playlist(self, user_id: int, playlist_id: int, track_id: int) -> bool:
        with self._connect() as connection:
            result = connection.execute(
                """
                DELETE FROM playlist_tracks
                USING playlists
                WHERE playlist_tracks.playlist_id = playlists.id
                  AND playlists.id = %s AND playlists.user_id = %s
                  AND playlist_tracks.track_id = %s
                """,
                (playlist_id, user_id, track_id),
            )
        return result.rowcount > 0

    def delete_playlist(self, user_id: int, playlist_id: int) -> bool:
        with self._connect() as connection:
            result = connection.execute(
                "DELETE FROM playlists WHERE id = %s AND user_id = %s",
                (playlist_id, user_id),
            )
        return result.rowcount > 0

    def delete_user_by_email(self, email: str):
        email = normalize_email(email)
        with self._connect() as connection:
            connection.execute("DELETE FROM users WHERE LOWER(email) = %s", (email,))
