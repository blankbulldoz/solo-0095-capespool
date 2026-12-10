import time

from cape import bell, catalog, depotclient, journal, landings, route
from cape.failures import Rejected

# Wall time between catalog checks while the bell cannot wake us. Bounded so a
# lost message never turns into an unbounded stall; the catalog gap is the
# authority either way.
RECOVERY_INTERVAL = 0.3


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


def wait():
    # BLPOP on a live bell, a short sleep when it is unreachable. Either way the
    # next call re-reads the catalog and picks up any gap left by a lost wake.
    try:
        bell.wait()
    except OSError:
        time.sleep(RECOVERY_INTERVAL)


if __name__ == '__main__':
    while True:
        try:
            if not work():
                wait()
        except (Rejected, OSError) as error:
            print(f'replication retry: {error}', flush=True)
            time.sleep(0.25)
