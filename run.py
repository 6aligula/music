#!/usr/bin/env python3
import os
from pathlib import Path

from app.database import PostgresStore
from app.server import (
    CobaltImporter,
    ImportManager,
    YouTubeSearcher,
    download_with_curl,
    make_server,
    request_cobalt_with_curl,
)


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
    cobalt_endpoints = os.getenv(
        "COBALT_ENDPOINTS",
        os.getenv("COBALT_ENDPOINT", "https://dog.kittycat.boo/"),
    ).split(",")
    import_manager = ImportManager(
        CobaltImporter(
            cobalt_endpoints,
            api_requester=request_cobalt_with_curl,
            stream_downloader=download_with_curl,
            attempts=5,
            retry_delay=2,
        ),
        music_dir,
        track_store=database,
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
