from collections import Counter
from contextlib import contextmanager
from threading import RLock

from cape import catalog, profile, publications, route

GATE = RLock()
ACTIVE = Counter()


@contextmanager
def lease(locator, select):
    with GATE, catalog.open_db() as db:
        state = route.current(db)
        policy = profile.read(db)
        key, size = publications.resolve(db, locator)
        selection = select(key, size)
        leased = state.active
        ACTIVE[leased] += 1
    try:
        yield state, policy, key, size, selection
    finally:
        with GATE:
            # Release the side the transfer was pinned to, not whatever side is
            # active now: a switch during the stream must leave the old line's
            # in-flight count for finish to check.
            ACTIVE[leased] -= 1
