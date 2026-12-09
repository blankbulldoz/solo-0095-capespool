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


def work():
    with catalog.open_db() as db:
        state = route.current(db)
    if state.phase == 'solo':
        return 0
    # Volume adoption must keep working while replication itself is held:
    # a swapped candidate invalidates standing evidence even when paused.
    if not adopt(state):
        return 0
    with catalog.open_db() as db:
        state = route.current(db)
        live_volume = depotclient.identity(state.other)
        if live_volume != state.other_volume:
            return 0
    if state.paused:
        return 0
    with catalog.open_db() as db:
        keys = landings.missing(db, state.other, state.other_volume, 32)
    delivered = []
    for key in keys:
        with catalog.open_db() as db:
            observed = route.current(db)
            if (observed.phase, observed.generation, observed.paused, observed.other_volume) != (
                    state.phase, state.generation, state.paused, state.other_volume):
                break
            raw = db.execute('SELECT body FROM blob WHERE digest=?', (key,)).fetchone()[0]
        landed = depotclient.put(state.other, key, raw)
        if landed['identity']['incarnation'] != state.other_volume:
            break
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
            # Do not spin when the bell itself is unavailable.
            try:
                bell.wait()
            except OSError:
                time.sleep(0.5)
