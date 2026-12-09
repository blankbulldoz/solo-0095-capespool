SCHEMA = 'CREATE TABLE IF NOT EXISTS contiguous(digest TEXT PRIMARY KEY, raw BLOB NOT NULL);'
TABLES = ('contiguous',)


def insert(db, key, raw):
    db.execute('INSERT INTO contiguous VALUES (?, ?)', (key, raw))


def read(db, key, begin, end):
    return db.execute('SELECT substr(raw, ?, ?) FROM contiguous WHERE digest=?',
                      (begin + 1, end - begin, key)).fetchone()[0]


def delete(db, key):
    db.execute('DELETE FROM contiguous WHERE digest=?', (key,))
