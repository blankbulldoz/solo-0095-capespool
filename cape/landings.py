def confirm(db, side, volume, key):
    db.execute('INSERT OR IGNORE INTO landing VALUES (?, ?, ?)', (side, volume, key))


def _gap(side, volume):
    # Retired editions no longer need a replica; only live editions define
    # the replication gap.  Digest dedup survives because the query groups
    # over publications.
    return '''SELECT DISTINCT p.digest FROM publication p WHERE p.retired=0 AND NOT EXISTS
        (SELECT 1 FROM landing l WHERE l.side=? AND l.volume=? AND l.digest=p.digest)'''


def missing(db, side, volume, limit=None):
    query = _gap(side, volume)
    if limit is None:
        return db.execute('SELECT COUNT(*) FROM (' + query + ')', (side, volume)).fetchone()[0]
    return [row[0] for row in db.execute(query + ' ORDER BY p.digest LIMIT ?', (side, volume, limit))]
