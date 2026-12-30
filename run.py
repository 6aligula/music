#!/usr/bin/env python3
import os
from functools import partial
from pathlib import Path

from app.database import PostgresStore
from app.server import (
    CobaltImporter,
    ImportManager,
    YouTubeSearcher,
    YtDlpFallback,
    download_cobalt_tunnel_with_curl,
    download_with_curl,
    make_server,
    request_cobalt_internal_with_curl,
    validate_cobalt_internal_base,
)


def build_import_manager(
    music_dir: Path,
    database,
    cobalt_internal_endpoint: str,
) -> ImportManager:
    cobalt_internal_endpoint = validate_cobalt_internal_base(cobalt_internal_endpoint)
    importer = CobaltImporter(
        cobalt_internal_endpoint,
        api_requester=partial(
            request_cobalt_internal_with_curl,
            expected_base=cobalt_internal_endpoint,
        ),
        stream_downloader=download_with_curl,
        cobalt_internal_base=cobalt_internal_endpoint,
        internal_stream_downloader=partial(
            download_cobalt_tunnel_with_curl, expected_base=cobalt_internal_endpoint
        ),
        fallback=YtDlpFallback(),
    )
    return ImportManager(importer, music_dir, track_store=database)


if __name__ == "__main__":
    host = os.getenv("HOST", "0.0.0.0")
    port = int(os.getenv("PORT", "8080"))
    music_dir = Path(os.getenv("MUSIC_DIR", "/music"))
    static_dir = Path(os.getenv("STATIC_DIR", "/app/app/static"))
    music_dir.mkdir(parents=True, exist_ok=True)
    database = PostgresStore(
        host=os.getenv("PGHOST", "db"),
        port=int(os.getenv("PGPORT", "5432")),
        dbname=os.getenv("PGDATABASE", "elmasarrecho"),
        user=os.getenv("PGUSER", "elmasarrecho"),
        password=os.environ["PGPASSWORD"],
    )
    database.migrate()
    import_manager = build_import_manager(
        music_dir,
        database,
        os.environ["COBALT_INTERNAL_ENDPOINT"],
    )
    server = make_server(
        host,
        port,
        music_dir,
        static_dir,
        import_password="",
        import_manager=import_manager,
        searcher=YouTubeSearcher(),
        database=database,
        cookie_secure=True,
    )
    print(f"El Más Arrecho escuchando en {host}:{port}", flush=True)
    server.serve_forever()
