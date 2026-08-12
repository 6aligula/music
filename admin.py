import argparse
import os
from pathlib import Path

from app.database import PostgresStore
from app.filesystem import rename_no_replace


DEFAULT_PLAYLISTS = ("Bachata", "Reguetón", "Rock")
def create_store_from_environment():
    return PostgresStore(
        host=os.getenv("PGHOST", "db"),
        port=int(os.getenv("PGPORT", "5432")),
        dbname=os.getenv("PGDATABASE", "elmasarrecho"),
        user=os.getenv("PGUSER", "elmasarrecho"),
        password=os.environ["PGPASSWORD"],
    )


def publish_legacy_no_clobber(source, owner_dir):
    counter = 1
    while True:
        suffix = "" if counter == 1 else f" ({counter})"
        destination = owner_dir / f"{source.stem}{suffix}{source.suffix}"
        try:
            rename_no_replace(source, destination)
        except FileExistsError:
            counter += 1
            continue
        return destination


def rollback_legacy_no_clobber(destination, source):
    rename_no_replace(destination, source)


def create_user(store, email, display_name):
    password = os.environ.get("NEW_USER_PASSWORD", "")
    existing = store.user_by_email(email)
    if existing:
        print(f"El usuario {existing['email']} ya existe (id={existing['id']})")
        user = existing
    else:
        user = store.create_user(email, password, display_name)
        print(f"Usuario creado: {user['email']} (id={user['id']})")
    current = {playlist["name"].casefold() for playlist in store.list_playlists(user["id"])}
    for name in DEFAULT_PLAYLISTS:
        if name.casefold() not in current:
            store.create_playlist(user["id"], name)
    return user


def migrate_legacy_music(store, email, music_dir):
    user = store.user_by_email(email)
    if user is None:
        raise SystemExit(f"No existe el usuario {email}")
    owner_dir = music_dir / str(user["id"])
    owner_dir.mkdir(parents=True, exist_ok=True)
    migrated = 0
    for destination in sorted(owner_dir.glob("*.mp3")):
        store.register_track(user["id"], {
            "filename": destination.name,
            "title": destination.stem,
            "bytes": destination.stat().st_size,
        })
        migrated += 1
    for source in sorted(music_dir.glob("*.mp3")):
        destination = publish_legacy_no_clobber(source, owner_dir)
        try:
            store.register_track(user["id"], {
                "filename": destination.name,
                "title": destination.stem,
                "bytes": destination.stat().st_size,
            })
        except Exception:
            rollback_legacy_no_clobber(destination, source)
            raise
        migrated += 1
    print(f"Canciones migradas a {user['email']}: {migrated}")


def main():
    parser = argparse.ArgumentParser()
    subcommands = parser.add_subparsers(dest="command", required=True)
    create = subcommands.add_parser("create-user")
    create.add_argument("email")
    create.add_argument("display_name")
    migrate = subcommands.add_parser("migrate-legacy-music")
    migrate.add_argument("email")
    migrate.add_argument("--music-dir", default="/music")
    args = parser.parse_args()

    store = create_store_from_environment()
    store.migrate()
    if args.command == "create-user":
        create_user(store, args.email, args.display_name)
    else:
        migrate_legacy_music(store, args.email, Path(args.music_dir))


if __name__ == "__main__":
    main()
