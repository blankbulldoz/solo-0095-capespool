from cape.config import STATE
from cape.failures import Rejected
from cape.sqliteio import connection, setup

import re
import uuid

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
CREATE TABLE IF NOT EXISTS event(id INTEGER PRIMARY KEY, event TEXT NOT NULL,
    generation INTEGER NOT NULL, recorded REAL NOT NULL, details TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS feed(seq INTEGER PRIMARY KEY AUTOINCREMENT, kind TEXT NOT NULL,
    family TEXT, edition TEXT, receipt INTEGER UNIQUE, digest TEXT, bytes INTEGER, action TEXT,
    effective INTEGER NOT NULL DEFAULT 0, generation INTEGER NOT NULL, active TEXT NOT NULL,
    active_volume TEXT NOT NULL, phase TEXT NOT NULL, recorded REAL NOT NULL);
CREATE TABLE IF NOT EXISTS feedpos(singleton INTEGER PRIMARY KEY CHECK(singleton=1),
    epoch TEXT NOT NULL, floor INTEGER NOT NULL DEFAULT 0);
'''


def open_db(write=False):
    return connection(PATH, write=write)


def head(db):
    return dict(db.execute('SELECT epoch,floor FROM feedpos').fetchone())


def advance(db, floor):
    db.execute('UPDATE feedpos SET floor=?', (floor,))


POSITION = re.compile(r'([a-f0-9]{32}):([0-9]{1,18})', re.ASCII)


def cursor(value, head, edge):
    """A cursor is <epoch>:<seq>. Empty means "start at the current commit
    boundary, so nothing before subscribing is replayed"; an unknown epoch or a
    position that retention has already trimmed is answered with a
    distinguishable resync boundary, never with a silently continue-anyway
    page."""
    if not value:
        return head['epoch'], edge
    match = POSITION.fullmatch(value)
    if not match:
        raise Rejected(400, 'invalid-cursor')
    epoch, position = match.group(1), int(match.group(2))
    if epoch != head['epoch']:
        raise Rejected(410, 'position-superseded',
                       **{'X-Cape-Epoch': head['epoch'], 'X-Cape-Resync': head['floor'],
                          'X-Cape-Retained-From': head['floor'], 'X-Cape-Edge': edge})
    if position < head['floor']:
        raise Rejected(410, 'position-superseded',
                       **{'X-Cape-Epoch': epoch, 'X-Cape-Resync': head['floor'],
                          'X-Cape-Retained-From': head['floor'], 'X-Cape-Edge': edge})
    if position > edge:
        raise Rejected(400, 'cursor-ahead')
    return epoch, position


def init(active_volume):
    setup(PATH, SCHEMA)
    with open_db(write=True) as db:
        if not db.execute('SELECT 1 FROM route').fetchone():
            db.execute("INSERT INTO route VALUES(1,'solo','headland',?,NULL,NULL,1,0,NULL)",
                       (active_volume(),))
        db.execute('INSERT OR IGNORE INTO profile VALUES(1,1,16384,0)')
        db.execute('INSERT OR IGNORE INTO feedpos VALUES(1,?,0)', (uuid.uuid4().hex,))
