from cape import blobkey, catalog, depotclient, landings, retirement, route
from cape.failures import Rejected


def publish(family, edition, ticket, raw):
    # The control serial is read before the depot write and travels with it.
    # A delivery accepted before a retirement can therefore never occupy a
    # released slot afterwards.
    key = blobkey.digest(raw)
    with catalog.open_db(write=True) as db:
        prior = db.execute('SELECT * FROM publication WHERE ticket=?', (ticket,)).fetchone()
        if prior is not None:
            if (prior['family'], prior['edition'], prior['digest']) != (family, edition, key):
                raise Rejected(409, 'ticket-conflict')
            if prior['retired'] or retirement.restore_blocked(db, ticket, family, edition, quiet=True):
                raise Rejected(409, 'edition-retired')
            return False, dict(prior)
        retirement.restore_blocked(db, ticket, family, edition)
        if db.execute('SELECT 1 FROM publication WHERE family=? AND edition=? AND retired=0',
                      (family, edition)).fetchone():
            raise Rejected(409, 'edition-conflict')
        state = route.current(db)
        epoch = catalog.bump_serial(db)
        landed = depotclient.put(state.active, key, raw, epoch)
        if landed['identity']['incarnation'] != state.active_volume:
            raise Rejected(503, 'active-volume-changed')
        if not landed['stored']:
            raise Rejected(409, 'edition-retired')
        db.execute('INSERT OR IGNORE INTO blob VALUES (?,?)', (key, raw))
        receipt = db.execute('''INSERT INTO publication(family,edition,digest,bytes,ticket,epoch)
            VALUES(?,?,?,?,?,?) RETURNING receipt''',
            (family, edition, key, len(raw), ticket, epoch)).fetchone()[0]
        landings.confirm(db, state.active, state.active_volume, key)
        return True, {'receipt': receipt, 'family': family, 'edition': edition,
                      'digest': key, 'bytes': len(raw), 'ticket': ticket}


def resolve(db, locator):
    if len(locator) == 1:
        # Content addressing follows a live edition.  Retired-only bytes are
        # no longer deliverable, while a digest shared with a live edition
        # remains fully readable.
        row = db.execute('SELECT digest,bytes FROM publication WHERE digest=? AND retired=0 LIMIT 1',
                         locator).fetchone()
        if not row:
            raise Rejected(404, 'edition-missing')
        return row['digest'], row['bytes']
    row = db.execute('SELECT digest,bytes,retired FROM publication WHERE family=? AND edition=?',
                     locator).fetchone()
    if not row:
        raise Rejected(404, 'edition-missing')
    if row['retired']:
        raise Rejected(410, 'edition-retired')
    return row['digest'], row['bytes']


def latest(db):
    return [dict(row) for row in db.execute(
        'SELECT * FROM publication WHERE retired=0 ORDER BY receipt DESC LIMIT 24')]


def prefix(db, edge):
    return dict(db.execute('SELECT digest, bytes FROM publication WHERE receipt<=? AND retired=0 '
                           'GROUP BY digest', (edge,)))
