from cape import catalog, journal, route
from cape.failures import Rejected


def read(db):
    return dict(db.execute('SELECT rev,chunk_bytes,delay_ms FROM profile').fetchone())


def latest():
    """Read the currently committed transmission revision in a fresh connection."""
    with catalog.open_db() as db:
        return read(db)


def replace(settings):
    rev, chunk, delay = [settings.get(field) for field in ('rev', 'chunk_bytes', 'delay_ms')]
    if type(rev) is not int or type(chunk) is not int or not 1024 <= chunk <= 65536 or type(delay) is not int or not 0 <= delay <= 60:
        raise Rejected(400, 'invalid-transmission-profile')
    with catalog.open_db(write=True) as db:
        if db.execute('UPDATE profile SET rev=rev+1,chunk_bytes=?,delay_ms=? WHERE rev=?', (chunk, delay, rev)).rowcount != 1:
            raise Rejected(409, 'stale-profile')
        journal.event(db, 'profile', route.current(db).generation, rev=rev + 1, chunk_bytes=chunk, delay_ms=delay)
        return read(db)
