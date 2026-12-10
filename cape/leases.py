from collections import Counter
from contextlib import contextmanager
from threading import RLock

from cape import catalog, profile, publications, route
from cape.pins import acquire, release

GATE = RLock()
ACTIVE = Counter()


@contextmanager
def lease(locator, select):
    # Acquiring the pin and reading the retirement marker happen under one
    # lock.  A retirement writes its marker under this lock too, so there is
    # no gap between "this request is accepted" and "the object may be
    # released": either the marker is visible and the request is refused, or
    # the pin exists and the release worker must wait for it.
    with GATE, catalog.open_db() as db:
        state = route.current(db)
        policy = profile.read(db)
        key, size = publications.resolve(db, locator)
        selection = select(key, size)
        ACTIVE[state.active] += 1
        acquire(state.active, key)
    try:
        yield state, policy, key, size, selection
    finally:
        with GATE:
            release(state.active, key)
            ACTIVE[state.active] -= 1
