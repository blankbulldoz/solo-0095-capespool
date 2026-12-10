import time

from cape import catalog, depotclient, journal, pins, route
from cape.failures import Rejected
from cape.leases import GATE

SIDES = ('headland', 'channel')
# Reclaim states.  pending means the object may still sit on the volume.
# removed/absent mean the slot is free.  sharing means a live edition still
# owns the digest, so nothing may be removed there.


def live_digests(db):
    return {row[0] for row in db.execute('SELECT digest FROM publication WHERE retired=0')}


def _shared(db, digest, receipt):
    # The row being retired still counts as live inside its own transaction,
    # so a digest is shared only when another live edition owns it.
    return db.execute('SELECT COUNT(*) FROM publication WHERE digest=? AND retired=0 AND receipt<>?',
                      (digest, receipt)).fetchone()[0] > 0


def _summary(row):
    return {'family': row['family'], 'edition': row['edition'], 'receipt': row['receipt'],
            'digest': row['digest'], 'bytes': row['bytes'],
            'retired_generation': row['retired_generation'], 'retired_from': row['retired_from'],
            'reason': row['retired_reason'], 'epoch': row['retired_epoch']}


def _physical(db, digest):
    rows = [dict(row) for row in db.execute('SELECT * FROM reclaim WHERE digest=? ORDER BY side', (digest,))]
    return {side: next((row['state'] for row in rows if row['side'] == side), 'none') for side in SIDES}


def retire_list(generation, entries):
    # A retirement request is a whole manifest: the list is applied in one
    # write transaction together with the terminal ticket tombstones, the
    # release plans for both volumes and the new control serials.  A delivery
    # re-checks the serial after acceptance (its epoch travels with the
    # depot write), so a physical release can never race a stream accepted
    # before this commit.
    if not isinstance(entries, list) or not 1 <= len(entries) <= 64:
        raise Rejected(400, 'invalid-retirement-list')
    with GATE, catalog.open_db(write=True) as db:
        state = route.current(db)
        if generation != state.generation:
            raise Rejected(409, 'stale-generation')
        prepared = []
        for entry in entries:
            family, edition, ticket = entry
            row = db.execute('SELECT * FROM publication WHERE family=? AND edition=?',
                             (family, edition)).fetchone()
            if row is None:
                raise Rejected(404, 'edition-missing')
            if row['ticket'] != ticket:
                raise Rejected(409, 'ticket-conflict')
            prepared.append(row)
        retired = []
        for row in prepared:
            family, edition, ticket = row['family'], row['edition'], row['ticket']
            if row['retired']:
                # A repeat of the same manifest is a replay, not a conflict:
                # report the original decision unchanged.
                retired.append(_summary(row) | {'replayed': True,
                                                'physical': _physical(db, row['digest'])})
                continue
            shared = _shared(db, row['digest'], row['receipt'])
            reason = 'retired-shared' if shared else 'retired-exclusive'
            epoch = catalog.bump_serial(db)
            db.execute('''UPDATE publication SET retired=1, retired_generation=?, retired_by=?,
                retired_from=?, retired_epoch=?, retired_reason=? WHERE receipt=?''',
                       (state.generation, ticket, state.active, epoch, reason, row['receipt']))
            db.execute('INSERT OR REPLACE INTO retired_ticket VALUES(?,?,?,?,?,?,?,?,?,?)',
                       (ticket, row['receipt'], family, edition, row['digest'], state.generation,
                        state.active, epoch, reason, time.time()))
            for side in SIDES:
                db.execute('INSERT OR REPLACE INTO reclaim VALUES(?,?,?,?,?,?,?,?)',
                           (side, row['digest'], '', epoch, state.generation, time.time(),
                            'sharing' if shared else 'pending', None))
            journal.event(db, 'retire', state.generation, family=family, edition=edition,
                          receipt=row['receipt'], digest=row['digest'], reason=reason,
                          epoch=epoch, shared=shared, manifest=len(entries))
            fresh = db.execute('SELECT * FROM publication WHERE receipt=?', (row['receipt'],)).fetchone()
            retired.append(_summary(fresh) | {'replayed': False, 'physical': _physical(db, row['digest'])})
        return {'generation': state.generation, 'manifest': len(entries),
                'replayed': all(item['replayed'] for item in retired), 'retired': retired}


def restore_blocked(db, ticket, family=None, edition=None, quiet=False):
    # The original retry ticket of a retired edition is a terminal
    # tombstone, whether it arrives before or after the logical marker.  The
    # edition locator is equally final: a retired edition can never be
    # re-published under its old name, nor restored by its original request.
    by_ticket = db.execute('SELECT 1 FROM retired_ticket WHERE ticket=?', (ticket,)).fetchone() is not None
    by_locator = False
    if family is not None:
        row = db.execute('SELECT retired FROM publication WHERE family=? AND edition=?',
                         (family, edition)).fetchone()
        by_locator = row is not None and row['retired']
    if quiet:
        return by_ticket or by_locator
    if by_ticket or by_locator:
        raise Rejected(409, 'edition-retired')


def candidates(db):
    live = live_digests(db)
    return [dict(row) for row in db.execute(
        "SELECT * FROM reclaim WHERE state='pending' ORDER BY digest, side")
        if row['digest'] not in live]


def sweep():
    # Only the gateway owns the in-flight pins, so only it may conclude that
    # a side has settled.  The whole sweep, including the depot calls, holds
    # the lease lock: no new stream can be accepted and a pause that commits
    # meanwhile is observed before anything is removed.  A side is released
    # only when replication is running and nothing connected there still
    # reads the object; the depot keeps the epoch as its own fence.
    done = []
    with GATE:
        with catalog.open_db() as db:
            if route.current(db).paused:
                return done
            items = [dict(row) for row in candidates(db)]
        for item in items:
            if pins.busy(item['side'], item['digest']):
                continue
            with catalog.open_db() as db:
                if bool(route.current(db).paused):
                    break
            try:
                result = depotclient.retire(item['side'], item['digest'], item['epoch'])
            except Rejected:
                continue
            # The depot's epoch fence is the authority: it can only remove the
            # life that this plan was written for, so a replaced volume or a
            # newer life of the same bytes cannot be damaged.
            state_name = {'removed': 'removed', 'absent': 'absent', 'fenced': 'sharing'}[result['state']]
            with catalog.open_db(write=True) as db:
                db.execute("UPDATE reclaim SET state=?,released_at=? WHERE side=? AND digest=?",
                           (state_name, time.time(), item['side'], item['digest']))
                journal.event(db, 'reclaim', route.current(db).generation, side=item['side'],
                              volume=item['volume'], digest=item['digest'], epoch=item['epoch'],
                              depot=result['state'], state=state_name)
            done.append(item | {'state': state_name, 'depot': result['state']})
    return done


def status(db, state):
    live = live_digests(db)
    rows = [dict(row) for row in db.execute('SELECT * FROM publication WHERE retired=1 ORDER BY receipt')]
    claims = [dict(row) for row in db.execute('SELECT * FROM reclaim ORDER BY digest, side')]
    sides = {side: {'retired': [], 'released': [], 'unreleased': []} for side in SIDES}
    for row in rows:
        sides[row['retired_from']]['retired'].append({'digest': row['digest'], 'family': row['family'],
                                                      'edition': row['edition']})
    for claim in claims:
        bucket = 'released' if claim['state'] in ('removed', 'absent') else 'unreleased'
        sides[claim['side']][bucket].append({'digest': claim['digest'], 'state': claim['state'],
                                             'volume': claim['volume'], 'epoch': claim['epoch']})
    logical = []
    for row in rows:
        plan = {side: next((c['state'] for c in claims if c['digest'] == row['digest'] and c['side'] == side),
                           'none') for side in SIDES}
        logical.append({'family': row['family'], 'edition': row['edition'], 'receipt': row['receipt'],
                        'digest': row['digest'], 'retired_generation': row['retired_generation'],
                        'logical': True, 'logically_released': True, 'shared': row['digest'] in live,
                        'physical': plan})
    return {'logical': logical, 'reclaims': claims, 'sides': sides,
            'route': {'active': state.active, 'other': state.other, 'phase': state.phase,
                      'paused': bool(state.paused)}}


def begin():
    from threading import Thread

    def loop():
        while True:
            try:
                sweep()
            except Exception as error:  # the release loop must stay alive
                print(f'retirement sweep: {error}', flush=True)
            time.sleep(0.2)

    Thread(target=loop, daemon=True, name='retirement-sweeper').start()
