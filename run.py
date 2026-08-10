#!/usr/bin/env python3
import os
from pathlib import Path

from app.server import make_server


if __name__ == "__main__":
    host = os.getenv("HOST", "0.0.0.0")
    port = int(os.getenv("PORT", "8080"))
    music_dir = Path(os.getenv("MUSIC_DIR", "/music"))
    static_dir = Path(os.getenv("STATIC_DIR", "/app/app/static"))
    music_dir.mkdir(parents=True, exist_ok=True)
    server = make_server(host, port, music_dir, static_dir)
    print(f"El Más Arrecho escuchando en {host}:{port}", flush=True)
    server.serve_forever()
