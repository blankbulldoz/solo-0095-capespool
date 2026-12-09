from cape import blobkey, catalog, depotclient, feed, landings, route
from cape.failures import Rejected


def publish(family, edition, ticket, raw):
    key = blobkey.digest(raw)
    with catalog.open_db(write=True) as db:
        prior = db.execute('SELECT * FROM publication WHERE ticket=?', (ticket,)).fetchone()
        if prior is not None:
            if (prior['family'], prior['edition'], prior['digest']) != (family, edition, key):
                raise Rejected(409, 'ticket-conflict')
            return False, dict(prior)
        if db.execute('SELECT 1 FROM publication WHERE family=? AND edition=?', (family, edition)).fetchone():
            raise Rejected(409, 'edition-conflict')
        state = route.current(db)
        landed = depotclient.put(state.active, key, raw)
        if landed['identity']['incarnation'] != state.active_volume:
            raise Rejected(503, 'active-volume-changed')
        db.execute('INSERT OR IGNORE INTO blob VALUES (?,?)', (key, raw))
        receipt = db.execute('''INSERT INTO publication(family,edition,digest,bytes,ticket)
            VALUES(?,?,?,?,?) RETURNING receipt''', (family, edition, key, len(raw), ticket)).fetchone()[0]
        landings.confirm(db, state.active, state.active_volume, key)
        result = {'receipt': receipt, 'family': family, 'edition': edition,
                  'digest': key, 'bytes': len(raw), 'ticket': ticket}
        feed.announce(db, state, result)
        feed.compact(db)
        return True, result


def resolve(db, locator):
    if len(locator) == 1:
        row = db.execute('SELECT digest,bytes FROM publication WHERE digest=? LIMIT 1', locator).fetchone()
    else:
        row = db.execute('SELECT digest,bytes FROM publication WHERE family=? AND edition=?', locator).fetchone()
    if not row:
        raise Rejected(404, 'edition-missing')
    return row['digest'], row['bytes']


def latest(db):
    return [dict(row) for row in db.execute('SELECT * FROM publication ORDER BY receipt DESC LIMIT 24')]


def prefix(db, edge):
    return dict(db.execute('SELECT digest, bytes FROM publication WHERE receipt<=? GROUP BY digest', (edge,)))
