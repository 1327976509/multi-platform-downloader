"""Incomplete desktop batches. A committed input is replaced by only its retry URLs."""
from contextlib import closing
import json
from pathlib import Path
import sqlite3
import time


DATABASE = 'pending.sqlite3'


def _open(path):
    return sqlite3.connect(path, timeout=5)


def begin(session_dir, links, options):
    """Persist a batch before starting its worker, all or nothing."""
    links = list(links)
    if not links:
        return
    session = Path(session_dir)
    session.parent.mkdir(parents=True, exist_ok=True)
    path = session.parent / DATABASE
    encoded = json.dumps(options, ensure_ascii=False, separators=(',', ':'))
    with closing(_open(path)) as db:
        db.execute('PRAGMA auto_vacuum=INCREMENTAL')
        db.execute('PRAGMA journal_mode=WAL')
        with db:
            db.execute('BEGIN IMMEDIATE')
            db.execute('''CREATE TABLE IF NOT EXISTS batches(
                          id TEXT PRIMARY KEY, created REAL NOT NULL, options TEXT NOT NULL)''')
            db.execute('''CREATE TABLE IF NOT EXISTS items(
                          batch TEXT NOT NULL, pos INTEGER NOT NULL, part INTEGER NOT NULL,
                          url TEXT NOT NULL, PRIMARY KEY(batch, pos, part)) WITHOUT ROWID''')
            db.execute('CREATE INDEX IF NOT EXISTS item_urls ON items(batch, url)')
            db.execute('INSERT INTO batches VALUES(?,?,?)', (session.name, time.time(), encoded))
            db.executemany('INSERT INTO items VALUES(?,?,0,?)',
                           ((session.name, i, url) for i, url in enumerate(links)))


def _prune(db, batch):
    removed = db.execute('''DELETE FROM batches WHERE id=?
                            AND NOT EXISTS (SELECT 1 FROM items WHERE batch=?)''', (batch, batch))
    if removed.rowcount:
        db.execute('PRAGMA incremental_vacuum(64)').fetchall()


class Writer:
    """One WAL connection for the lifetime of a desktop worker."""
    def __init__(self, session_dir):
        self.db = None
        if session_dir:
            session = Path(session_dir)
            self.batch = session.name
            path = session.parent / DATABASE
            if path.is_file():
                self.db = _open(path)
                self.db.execute('PRAGMA synchronous=NORMAL')

    def close(self):
        if self.db is not None:
            self.db.close()
            self.db = None

    def finish_item(self, index, retry_urls):
        """part=0 is unfinished. Positive parts are failures, ordered as reported."""
        if self.db is None:
            return
        key = (self.batch, index)
        retries = list(dict.fromkeys(retry_urls))
        with self.db as db:
            db.execute('BEGIN IMMEDIATE')
            item = db.execute('SELECT url FROM items WHERE batch=? AND pos=? AND part=0', key).fetchone()
            if not item:
                return
            db.execute('DELETE FROM items WHERE batch=? AND pos=?', key)
            if retries:
                db.executemany('INSERT INTO items VALUES(?,?,?,?)',
                               ((*key, part, link) for part, link in enumerate(retries, 1)))
            else:
                # A direct input can also resolve a failure from a previous homepage.
                db.execute('DELETE FROM items WHERE batch=? AND url=? AND part>0', (self.batch, item[0]))
                _prune(db, self.batch)


def consume(state_dir, session_ids, links):
    """Transfer only the links actually started by a retry or a resumed batch."""
    path = Path(state_dir) / DATABASE
    links = list(dict.fromkeys(links))
    if not path.is_file() or not links:
        return
    with closing(_open(path)) as db, db:
        for batch in dict.fromkeys(session_ids):
            db.executemany('DELETE FROM items WHERE batch=? AND url=?',
                           ((batch, link) for link in links))
            _prune(db, batch)


def pending_count(state_dir):
    path = Path(state_dir) / DATABASE
    if not path.is_file():
        return 0
    with closing(_open(path)) as db:
        return db.execute('SELECT count(*) FROM batches').fetchone()[0]


def list_pending(state_dir):
    path = Path(state_dir) / DATABASE
    if not path.is_file():
        return []
    with closing(_open(path)) as db:
        rows = db.execute('''SELECT b.id, b.created, b.options, count(DISTINCT i.url),
                             count(DISTINCT CASE WHEN i.part>0 THEN i.url END)
                             FROM batches b JOIN items i ON i.batch=b.id
                             GROUP BY b.id ORDER BY b.created DESC''')
        return [dict(id=batch, created=created, options=json.loads(options), count=count, failed=failed)
                for batch, created, options, count, failed in rows]


def load(state_dir, session_id):
    path = Path(state_dir) / DATABASE
    if not path.is_file():
        return [], {}
    with closing(_open(path)) as db:
        db.execute('BEGIN')
        row = db.execute('SELECT options FROM batches WHERE id=?', (session_id,)).fetchone()
        if not row:
            return [], {}
        rows = db.execute('SELECT url FROM items WHERE batch=? ORDER BY pos, part', (session_id,))
        return list(dict.fromkeys(url for url, in rows)), json.loads(row[0])
