SCHEMA = 'CREATE TABLE IF NOT EXISTS contiguous(digest TEXT PRIMARY KEY, raw BLOB NOT NULL);'


def insert(db, key, raw):
    db.execute('INSERT INTO contiguous VALUES (?, ?)', (key, raw))


def read(db, key, begin, end):
    # SQLite substr() with a zero length returns NULL; a valid empty span must
    # still yield b'' so zero-byte objects hash and verify like any other object.
    return db.execute('SELECT substr(raw, ?, ?) FROM contiguous WHERE digest=?',
                      (begin + 1, end - begin, key)).fetchone()[0] or b''
