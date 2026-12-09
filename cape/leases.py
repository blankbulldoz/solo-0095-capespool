from collections import Counter
from contextlib import contextmanager
from threading import RLock

from cape import catalog, ledger, profile, publications, route

GATE = RLock()
ACTIVE = Counter()


@contextmanager
def lease(locator, select, transfer_id=None):
    with GATE, catalog.open_db() as db:
        state = route.current(db)
        policy = profile.read(db)
        key, size = publications.resolve(db, locator)
        selection = select(key, size)
        transfer_id = ledger.accept_id(transfer_id)
        record = ledger.open_record(
            transfer_id, key, selection.end - selection.begin,
            state.active, state.generation, policy['rev'])
        ACTIVE[state.active] += 1
    try:
        yield state, policy, key, size, selection, record
    finally:
        with GATE:
            ACTIVE[state.active] -= 1
