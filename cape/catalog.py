from cape.config import STATE
from cape.sqliteio import connection, setup

PATH = STATE / 'catalog.sqlite'
SCHEMA = '''
CREATE TABLE IF NOT EXISTS blob(digest TEXT PRIMARY KEY, body BLOB NOT NULL);
CREATE TABLE IF NOT EXISTS publication(
    receipt INTEGER PRIMARY KEY, family TEXT NOT NULL, edition TEXT NOT NULL,
    digest TEXT NOT NULL REFERENCES blob(digest), bytes INTEGER NOT NULL, ticket TEXT NOT NULL UNIQUE,
    epoch INTEGER NOT NULL DEFAULT 0, retired INTEGER NOT NULL DEFAULT 0, retired_generation INTEGER,
    retired_by TEXT, retired_from TEXT, retired_epoch INTEGER, retired_reason TEXT,
    UNIQUE (family, edition));
CREATE TABLE IF NOT EXISTS retired_ticket(ticket TEXT PRIMARY KEY, receipt INTEGER NOT NULL,
    family TEXT NOT NULL, edition TEXT NOT NULL, digest TEXT NOT NULL,
    generation INTEGER NOT NULL, retired_from TEXT NOT NULL, epoch INTEGER NOT NULL,
    reason TEXT NOT NULL, recorded REAL NOT NULL);
CREATE TABLE IF NOT EXISTS landing(side TEXT NOT NULL, volume TEXT NOT NULL,
    digest TEXT NOT NULL REFERENCES blob(digest), PRIMARY KEY(side, volume, digest));
CREATE TABLE IF NOT EXISTS route(singleton INTEGER PRIMARY KEY CHECK(singleton=1),
    phase TEXT NOT NULL, active TEXT NOT NULL, active_volume TEXT NOT NULL,
    other TEXT, other_volume TEXT, generation INTEGER NOT NULL, paused INTEGER NOT NULL DEFAULT 0,
    clearance INTEGER REFERENCES certificate(id));
CREATE TABLE IF NOT EXISTS certificate(id INTEGER PRIMARY KEY, generation INTEGER NOT NULL,
    side TEXT NOT NULL, volume TEXT NOT NULL, edge INTEGER NOT NULL, missing TEXT NOT NULL,
    mismatch TEXT NOT NULL, checked INTEGER NOT NULL, verified_bytes INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS profile(singleton INTEGER PRIMARY KEY CHECK(singleton=1),
    rev INTEGER NOT NULL, chunk_bytes INTEGER NOT NULL, delay_ms INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS event(id INTEGER PRIMARY KEY, event TEXT NOT NULL,
    generation INTEGER NOT NULL, recorded REAL NOT NULL, details TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS serial(singleton INTEGER PRIMARY KEY CHECK(singleton=1),
    value INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS reclaim(side TEXT NOT NULL, digest TEXT NOT NULL,
    volume TEXT NOT NULL DEFAULT '', epoch INTEGER NOT NULL, generation INTEGER NOT NULL,
    recorded REAL NOT NULL, state TEXT NOT NULL, released_at REAL,
    PRIMARY KEY(side, digest));
'''


def _columns(db, table):
    return {row['name'] for row in db.execute(f'PRAGMA table_info({table})')}


def _migrate(db):
    # A volume mounted before retirement existed keeps its rows; the
    # retirement markers are added in place and every pre-existing receipt
    # stays live (retired=0).
    for name, declaration in (('retired', 'INTEGER NOT NULL DEFAULT 0'),
                              ('retired_generation', 'INTEGER'), ('retired_by', 'TEXT'),
                              ('retired_from', 'TEXT'), ('retired_epoch', 'INTEGER'),
                              ('retired_reason', 'TEXT'), ('epoch', 'INTEGER NOT NULL DEFAULT 0')):
        if name not in _columns(db, 'publication'):
            db.execute(f'ALTER TABLE publication ADD COLUMN {name} {declaration}')
    if not db.execute('SELECT 1 FROM serial').fetchone():
        db.execute('INSERT OR IGNORE INTO serial VALUES(1,0)')


def open_db(write=False):
    return connection(PATH, write=write)


def serial(db):
    return db.execute('SELECT value FROM serial').fetchone()[0]


def bump_serial(db):
    db.execute('UPDATE serial SET value=value+1')
    return serial(db)


def init(active_volume):
    setup(PATH, SCHEMA)
    with open_db(write=True) as db:
        _migrate(db)
        if not db.execute('SELECT 1 FROM route').fetchone():
            db.execute("INSERT INTO route VALUES(1,'solo','headland',?,NULL,NULL,1,0,NULL)",
                       (active_volume(),))
        db.execute('INSERT OR IGNORE INTO profile VALUES(1,1,16384,0)')
