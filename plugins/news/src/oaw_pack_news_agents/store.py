"""Each card has a separate SQLite ledger in its host-selected storage directory."""
from contextlib import contextmanager
from datetime import datetime, timezone
import json
import sqlite3
from uuid import uuid4

FILE = "news-v1.sqlite3"


def uid():
    return uuid4().hex


def now():
    return datetime.now(timezone.utc).isoformat()


def dumps(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def initialize(path):
    path.mkdir(parents=True, exist_ok=True)
    with connect(path, create=True) as db:
        db.executescript("""
        PRAGMA journal_mode=WAL;
        CREATE TABLE IF NOT EXISTS records (
            kind TEXT NOT NULL, id TEXT NOT NULL, value TEXT NOT NULL,
            PRIMARY KEY(kind,id));
        PRAGMA user_version=1;
        """)


@contextmanager
def connect(path, *, create=False, readonly=False):
    mode = 'ro' if readonly else 'rwc' if create else 'rw'
    db = sqlite3.connect((path / FILE).resolve().as_uri() + '?mode=' + mode, uri=True, timeout=5)
    try:
        with db:
            yield db
    finally:
        db.close()


def validate(path):
    """Inspect existing storage without creating or upgrading any schema."""
    with connect(path, readonly=True) as db:
        if db.execute('PRAGMA user_version').fetchone()[0] != 1:
            raise ValueError('Unsupported news storage version')
        db.execute('SELECT kind,id,value FROM records LIMIT 0')
        if db.execute('PRAGMA quick_check').fetchone()[0] != 'ok':
            raise ValueError('Invalid news storage')


def get(db, kind, key):
    row = db.execute("SELECT value FROM records WHERE kind=? AND id=?", (kind, key)).fetchone()
    if row is None:
        raise ValueError(f"找不到 {kind}: {key}")
    return json.loads(row[0])


def put(db, kind, value):
    db.execute("INSERT INTO records VALUES (?,?,?) ON CONFLICT(kind,id) DO UPDATE SET value=excluded.value",
               (kind, value["id"], dumps(value)))
    return value


def all_records(db, kind):
    return [json.loads(row[0]) for row in db.execute("SELECT value FROM records WHERE kind=? ORDER BY rowid DESC", (kind,))]


def remove_files(path):
    for suffix in ("", "-wal", "-shm", "-journal"):
        (path / (FILE + suffix)).unlink(missing_ok=True)
    (path / "smtp.dpapi").unlink(missing_ok=True)
    (path / "smtp.dpapi.tmp").unlink(missing_ok=True)
    if path.is_dir() and not any(path.iterdir()):
        path.rmdir()
