import time

from cape import bell, catalog, depotclient, journal, landings, route
from cape.failures import Rejected


def adopt(state):
    volume = depotclient.identity(state.other)
    with catalog.open_db(write=True) as db:
        current = route.current(db)
        if state != current:
            return False
        if volume != current.other_volume:
            if current.phase != 'paired':
                return False
            db.execute('UPDATE route SET other_volume=?,clearance=NULL', (volume,))
            journal.event(db, 'new-volume', current.generation, side=current.other, volume=volume)
    return True


def _epoch(db, key):
    # The control epoch of the newest live life of these bytes.  A key whose
    # last live edition was retired has no epoch and must not be delivered;
    # the depot would fence it anyway, but skipping it keeps the ferry from
    # even attempting to reoccupy released space.
    row = db.execute('SELECT MAX(epoch) FROM publication WHERE digest=? AND retired=0',
                     (key,)).fetchone()
    return row[0]


def work():
    with catalog.open_db() as db:
        state = route.current(db)
    if state.phase == 'solo' or state.paused or not adopt(state):
        return 0
    with catalog.open_db() as db:
        state = route.current(db)
        if state.phase == 'solo' or state.paused:
            return 0
        keys = landings.missing(db, state.other, state.other_volume, 32)
    delivered = []
    for key in keys:
        with catalog.open_db() as db:
            observed = route.current(db)
            if (observed.phase, observed.generation, observed.paused, observed.other_volume) != (
                    state.phase, state.generation, state.paused, state.other_volume):
                break
            epoch = _epoch(db, key)
            if epoch is None:
                continue
            raw = db.execute('SELECT body FROM blob WHERE digest=?', (key,)).fetchone()[0]
        landed = depotclient.put(state.other, key, raw, epoch)
        if landed['identity']['incarnation'] != state.other_volume:
            break
        if not landed['stored']:
            # A released object or a fenced late delivery.  Do not count it
            # as landed: a retired digest must not look replicated.
            continue
        delivered.append(key)
    if delivered:
        with catalog.open_db(write=True) as db:
            for key in delivered:
                landings.confirm(db, state.other, state.other_volume, key)
    return len(delivered)


if __name__ == '__main__':
    while True:
        try:
            if not work():
                bell.wait()
        except (Rejected, OSError) as error:
            print(f'replication retry: {error}', flush=True)
            time.sleep(0.25)
