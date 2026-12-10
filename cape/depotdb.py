import time
import uuid

from cape import contiguous, segmented
from cape.blobkey import digest
from cape.failures import Rejected
from cape.sqliteio import connection, setup

SCHEMA = '''
CREATE TABLE IF NOT EXISTS identity(singleton INTEGER PRIMARY KEY CHECK(singleton=1),
    incarnation TEXT NOT NULL, layout TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS inventory(digest TEXT PRIMARY KEY, size INTEGER NOT NULL,
    created INTEGER NOT NULL DEFAULT 1, epoch INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS tombstone(digest TEXT PRIMARY KEY, epoch INTEGER NOT NULL,
    recorded REAL NOT NULL, state TEXT NOT NULL DEFAULT 'removed');
'''


def _columns(db, table):
    return {row['name'] for row in db.execute(f'PRAGMA table_info({table})')}


class Depot:
    def __init__(self, path, layout):
        self.path = path
        self.layout = {'contiguous': contiguous, 'segmented': segmented}[layout]
        setup(path, SCHEMA + self.layout.SCHEMA)
        with connection(path, write=True) as db:
            db.execute('INSERT OR IGNORE INTO identity VALUES (1,?,?)', (uuid.uuid4().hex, layout))
            if 'epoch' not in _columns(db, 'inventory'):
                db.execute('ALTER TABLE inventory ADD COLUMN epoch INTEGER NOT NULL DEFAULT 0')
            if 'state' not in _columns(db, 'tombstone'):
                db.execute("ALTER TABLE tombstone ADD COLUMN state TEXT NOT NULL DEFAULT 'removed'")
            self.identity = dict(db.execute('SELECT incarnation,layout FROM identity').fetchone())
            if self.identity['layout'] != layout:
                raise ValueError('depot layout differs from mounted volume')

    def put(self, key, raw, epoch=0):
        if digest(raw) != key:
            raise Rejected(422, 'digest-mismatch')
        with connection(self.path, write=True) as db:
            # A tombstone is the physical fence: a write carrying an epoch no
            # newer than the release can never occupy space again, even when
            # it arrives after the object was removed.
            blocked = db.execute('SELECT MAX(epoch) FROM tombstone WHERE digest=?', (key,)).fetchone()[0]
            # A newer control epoch is a later life of the same bytes and may
            # create the object again.  An older one is a late delivery that
            # must not reoccupy the released slot.
            if blocked is not None and epoch <= blocked:
                return {'state': 'released', 'created': False, 'stored': False, 'epoch': blocked}
            existing = db.execute('SELECT epoch FROM inventory WHERE digest=?', (key,)).fetchone()
            if existing:
                if epoch > existing['epoch']:
                    db.execute('UPDATE inventory SET epoch=? WHERE digest=?', (epoch, key))
                return {'state': 'present', 'created': False, 'stored': True, 'epoch': max(epoch, existing['epoch'])}
            self.layout.insert(db, key, raw)
            db.execute('INSERT INTO inventory(digest,size,epoch) VALUES (?,?,?)', (key, len(raw), epoch))
            return {'state': 'created', 'created': True, 'stored': True, 'epoch': epoch}

    def retire(self, key, epoch):
        with connection(self.path, write=True) as db:
            held = db.execute('SELECT epoch FROM inventory WHERE digest=?', (key,)).fetchone()
            if held is not None and held['epoch'] > epoch:
                # A newer life of the same bytes owns the slot; the release
                # token is stale and must not remove it.
                return {'state': 'fenced', 'released': False, 'epoch': held['epoch']}
            if held is not None:
                self.layout.delete(db, key)
                db.execute('DELETE FROM inventory WHERE digest=?', (key,))
                state = 'removed'
            else:
                state = 'absent'
            db.execute("INSERT INTO tombstone(digest,epoch,recorded,state) VALUES (?,?,?,?) "
                       "ON CONFLICT(digest) DO UPDATE SET epoch=MAX(tombstone.epoch,excluded.epoch),"
                       "state=CASE WHEN excluded.epoch>=tombstone.epoch THEN excluded.state ELSE tombstone.state END",
                       (key, epoch, time.time(), state))
            return {'state': state, 'released': held is not None, 'epoch': epoch}

    def read(self, key, begin, end):
        with connection(self.path) as db:
            record = db.execute('SELECT size FROM inventory WHERE digest=?', (key,)).fetchone()
            if record is None:
                raise Rejected(404, 'object-missing')
            size = record['size']
            if end is None:
                end = size
            if not 0 <= begin <= end <= size:
                raise Rejected(416, 'depot-span-invalid')
            return self.layout.read(db, key, begin, end)

    def proof(self, keys):
        facts = {}
        for key in keys:
            try:
                raw = self.read(key, 0, None)
            except Rejected as error:
                if error.status != 404:
                    raise
                facts[key] = None
            else:
                facts[key] = [digest(raw), len(raw)]
        return facts

    def inventory(self):
        with connection(self.path) as db:
            return [dict(row) for row in db.execute('SELECT * FROM inventory ORDER BY digest')]

    def archive(self):
        # Every tombstone was written by a retire call; it records whether the
        # slot was removed, was already absent, or was fenced by a newer life.
        with connection(self.path) as db:
            return [dict(row) for row in db.execute('SELECT * FROM tombstone ORDER BY digest')]
