from cape.config import STATE
from cape.sqliteio import connection, setup

PATH = STATE / 'catalog.sqlite'
SCHEMA = '''
CREATE TABLE IF NOT EXISTS blob(digest TEXT PRIMARY KEY, body BLOB NOT NULL);
CREATE TABLE IF NOT EXISTS publication(
    receipt INTEGER PRIMARY KEY, family TEXT NOT NULL, edition TEXT NOT NULL,
    digest TEXT NOT NULL REFERENCES blob(digest), bytes INTEGER NOT NULL, ticket TEXT NOT NULL UNIQUE,
    UNIQUE (family, edition));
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
CREATE TABLE IF NOT EXISTS suite(
    id TEXT PRIMARY KEY,
    status TEXT NOT NULL CHECK(status IN ('pending','confirmed')),
    spec TEXT NOT NULL,
    spec_digest TEXT NOT NULL,
    suite_digest TEXT,
    receipt INTEGER,
    created REAL NOT NULL,
    confirmed REAL);
CREATE TABLE IF NOT EXISTS suite_member(
    suite_id TEXT NOT NULL REFERENCES suite(id) ON DELETE CASCADE,
    position INTEGER NOT NULL,
    role TEXT NOT NULL,
    family TEXT,
    edition TEXT,
    digest TEXT,
    bytes INTEGER,
    PRIMARY KEY(suite_id, position));
CREATE TABLE IF NOT EXISTS suite_pointer(singleton INTEGER PRIMARY KEY CHECK(singleton=1),
    suite_id TEXT NOT NULL REFERENCES suite(id));
CREATE TABLE IF NOT EXISTS event(id INTEGER PRIMARY KEY, event TEXT NOT NULL,
    generation INTEGER NOT NULL, recorded REAL NOT NULL, details TEXT NOT NULL);
'''


def open_db(write=False):
    return connection(PATH, write=write)


def init(active_volume):
    setup(PATH, SCHEMA)
    with open_db(write=True) as db:
        if not db.execute('SELECT 1 FROM route').fetchone():
            db.execute("INSERT INTO route VALUES(1,'solo','headland',?,NULL,NULL,1,0,NULL)",
                       (active_volume(),))
        db.execute('INSERT OR IGNORE INTO profile VALUES(1,1,16384,0)')
