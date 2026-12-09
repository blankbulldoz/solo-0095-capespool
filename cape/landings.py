def confirm(db, side, volume, key):
    db.execute('INSERT OR IGNORE INTO landing VALUES (?, ?, ?)', (side, volume, key))


def forget(db, side, volume, keys):
    """Retire landing facts after candidate bytes were removed out of band."""
    removed = 0
    for key in keys:
        removed += db.execute(
            'DELETE FROM landing WHERE side=? AND volume=? AND digest=?',
            (side, volume, key)).rowcount
    return removed


def missing(db, side, volume, limit=None):
    query = '''SELECT b.digest FROM blob b WHERE NOT EXISTS
        (SELECT 1 FROM landing l WHERE l.side=? AND l.volume=? AND l.digest=b.digest)'''
    if limit is None:
        return db.execute('SELECT COUNT(*) FROM (' + query + ')', (side, volume)).fetchone()[0]
    return [row[0] for row in db.execute(query + ' ORDER BY b.rowid LIMIT ?', (side, volume, limit))]
