"""Separate SQLite registry with immutable originals and version history."""
import hashlib
import json
import sqlite3
from pathlib import Path
from datetime import datetime, timezone
from contextlib import contextmanager


def now():
    return datetime.now(timezone.utc).isoformat(timespec='seconds')

SCHEMA = '''
CREATE TABLE IF NOT EXISTS blobs(sha TEXT PRIMARY KEY, mime TEXT NOT NULL, data BLOB NOT NULL);
CREATE TABLE IF NOT EXISTS versions(id INTEGER PRIMARY KEY, source TEXT NOT NULL, url TEXT NOT NULL, final_url TEXT NOT NULL, sha TEXT NOT NULL REFERENCES blobs(sha), observed TEXT NOT NULL, origin TEXT NOT NULL, title TEXT NOT NULL, publication_date TEXT, effective_date TEXT, previous_id INTEGER REFERENCES versions(id));
CREATE INDEX IF NOT EXISTS versions_lookup ON versions(source,url,id);
CREATE TABLE IF NOT EXISTS packs(id INTEGER PRIMARY KEY, version_id INTEGER UNIQUE NOT NULL REFERENCES versions(id), status TEXT NOT NULL, analysis TEXT, legal_ref TEXT, publication_date TEXT, effective_date TEXT, reviewer TEXT, review_note TEXT, release_ref TEXT);
CREATE TABLE IF NOT EXISTS events(id INTEGER PRIMARY KEY, at TEXT NOT NULL, kind TEXT NOT NULL, detail TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS runs(id INTEGER PRIMARY KEY, started TEXT NOT NULL, finished TEXT NOT NULL, status TEXT NOT NULL, detail TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS queue(source TEXT NOT NULL, url TEXT NOT NULL, last_attempt TEXT, last_ok TEXT, PRIMARY KEY(source,url));
CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT NOT NULL);
'''


def connect(root):
    root = Path(root).resolve()
    root.mkdir(parents=True,exist_ok=True)
    path = root/'registry.sqlite3'
    if path.is_symlink():
        raise ValueError('Lien symbolique SQLite interdit')
    existed = path.exists()
    c = sqlite3.connect(path, timeout=1, isolation_level=None)
    c.row_factory = sqlite3.Row
    c.execute('PRAGMA foreign_keys=ON')
    c.execute('PRAGMA busy_timeout=1000')
    try:
        app_id = c.execute('PRAGMA application_id').fetchone()[0]
        if existed and app_id != 0x4C414352:
            raise ValueError('Registre externe non reconnu; aucun changement de schema')
        if not existed:
            c.execute('PRAGMA application_id=1279345490')
        c.executescript(SCHEMA)
        return c
    except BaseException:
        c.close()
        raise


@contextmanager
def transaction(c):
    c.execute('BEGIN IMMEDIATE')
    try:
        yield
        c.execute('COMMIT')
    except BaseException:
        c.execute('ROLLBACK')
        raise


def event(c,kind,detail):
    c.execute('INSERT INTO events(at,kind,detail) VALUES(?,?,?)',(now(),kind,json.dumps(detail,ensure_ascii=False)))


def record(c,source,url,final_url,mime,data,origin,title='',publication_date=None):
    sha = hashlib.sha256(data).hexdigest()
    old = c.execute('SELECT id,sha FROM versions WHERE source=? AND url=? ORDER BY id DESC LIMIT 1',(source,url)).fetchone()
    if old and old['sha']==sha:
        return 'UNCHANGED',old['id'],sha
    c.execute('INSERT OR IGNORE INTO blobs VALUES(?,?,?)',(sha,mime,data))
    v = c.execute('INSERT INTO versions(source,url,final_url,sha,observed,origin,title,publication_date,previous_id) VALUES(?,?,?,?,?,?,?,?,?)',(source,url,final_url,sha,now(),origin,title,publication_date,old['id'] if old else None)).lastrowid
    status = 'CHANGED' if old else 'NEW'
    if origin=='ONLINE':
        c.execute('INSERT INTO packs(version_id,status) VALUES(?,?)',(v,'DETECTED'))
        event(c,status,{'source':source,'version':v,'sha256':sha,'url':url})
    return status,v,sha
