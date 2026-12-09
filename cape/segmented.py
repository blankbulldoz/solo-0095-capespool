WIDTH = 4096
SCHEMA = '''CREATE TABLE IF NOT EXISTS segment(
    digest TEXT NOT NULL, ordinal INTEGER NOT NULL, data BLOB NOT NULL,
    PRIMARY KEY(digest, ordinal)) WITHOUT ROWID;'''
TABLES = ('segment',)


def insert(db, key, raw):
    db.executemany('INSERT INTO segment VALUES (?, ?, ?)',
                   ((key, i // WIDTH, raw[i:i + WIDTH]) for i in range(0, len(raw), WIDTH)))


def read(db, key, begin, end):
    if begin == end:
        return b''
    first, last = begin // WIDTH, (end - 1) // WIDTH
    rows = db.execute('SELECT data FROM segment WHERE digest=? AND ordinal BETWEEN ? AND ? ORDER BY ordinal',
                      (key, first, last))
    contents = b''.join(row[0] for row in rows)
    base = first * WIDTH
    return contents[begin - base:end - base]


def delete(db, key):
    db.execute('DELETE FROM segment WHERE digest=?', (key,))
