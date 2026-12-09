import uuid

from cape import contiguous, segmented
from cape.blobkey import digest
from cape.failures import Rejected
from cape.sqliteio import connection, setup

SCHEMA = '''
CREATE TABLE IF NOT EXISTS identity(singleton INTEGER PRIMARY KEY CHECK(singleton=1),
    incarnation TEXT NOT NULL, layout TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS inventory(digest TEXT PRIMARY KEY, size INTEGER NOT NULL,
    created INTEGER NOT NULL DEFAULT 1);
'''


class Depot:
    def __init__(self, path, layout):
        self.path = path
        self.layout = {'contiguous': contiguous, 'segmented': segmented}[layout]
        setup(path, SCHEMA + self.layout.SCHEMA)
        with connection(path, write=True) as db:
            db.execute('INSERT OR IGNORE INTO identity VALUES (1,?,?)', (uuid.uuid4().hex, layout))
            self.identity = dict(db.execute('SELECT incarnation,layout FROM identity').fetchone())
            if self.identity['layout'] != layout:
                raise ValueError('depot layout differs from mounted volume')

    def put(self, key, raw):
        if digest(raw) != key:
            raise Rejected(422, 'digest-mismatch')
        with connection(self.path, write=True) as db:
            existing = db.execute('SELECT 1 FROM inventory WHERE digest=?', (key,)).fetchone()
            if existing:
                return False
            self.layout.insert(db, key, raw)
            db.execute('INSERT INTO inventory(digest,size) VALUES (?,?)', (key, len(raw)))
            return True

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
