import sqlite3
from contextlib import contextmanager


def setup(path, schema):
    path.parent.mkdir(parents=True, exist_ok=True)
    with connection(path) as db:
        db.execute('PRAGMA journal_mode=WAL')
        db.executescript(schema)


@contextmanager
def connection(path, write=False):
    db = sqlite3.connect(path, isolation_level=None, timeout=4)
    db.row_factory = sqlite3.Row
    db.execute('PRAGMA foreign_keys=ON')
    db.execute('PRAGMA synchronous=FULL')
    try:
        if write:
            db.execute('BEGIN IMMEDIATE')
        yield db
        if write:
            db.commit()
    except BaseException:
        if db.in_transaction:
            db.rollback()
        raise
    finally:
        db.close()
