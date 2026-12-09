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
        # Logical bytes actually read from candidate objects through this depot.
        # Every proof read is counted, including operating-system cache hits.
        self.bytes_read = 0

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
            raw = self.layout.read(db, key, begin, end)
            self.bytes_read += end - begin
            return raw

    def proof(self, keys):
        facts = {}
        read_bytes = 0
        for key in keys:
            try:
                raw = self.read(key, 0, None)
            except Rejected as error:
                if error.status != 404:
                    raise
                facts[key] = None
            else:
                facts[key] = [digest(raw), len(raw)]
                read_bytes += len(raw)
        return facts, read_bytes

    def evict(self, keys):
        removed = []
        with connection(self.path, write=True) as db:
            for key in keys:
                if db.execute('SELECT 1 FROM inventory WHERE digest=?', (key,)).fetchone():
                    self.layout.delete(db, key)
                    db.execute('DELETE FROM inventory WHERE digest=?', (key,))
                    removed.append(key)
        return removed

    def reset_volume(self):
        """Return an empty replacement volume carrying a fresh incarnation.

        The persisted bytes are discarded the way a swapped-in empty volume would
        be: the old incarnation can never be served again from this mount.
        """
        with connection(self.path, write=True) as db:
            for table in self.layout.TABLES:
                db.execute(f'DELETE FROM {table}')
            db.execute('DELETE FROM inventory')
            incarnation = uuid.uuid4().hex
            db.execute('UPDATE identity SET incarnation=?', (incarnation,))
        self.identity = {'incarnation': incarnation, 'layout': self.identity['layout']}
        return dict(self.identity)

    def metrics(self):
        return {'identity': dict(self.identity), 'bytes_read': self.bytes_read}

    def inventory(self):
        with connection(self.path) as db:
            return [dict(row) for row in db.execute('SELECT * FROM inventory ORDER BY digest')]
