import time
from dataclasses import asdict
from threading import Lock

from cape import bell, catalog, certificates, depotclient, journal, landings, leases, profile, publications, route
from cape.config import DEPOTS
from cape.failures import Rejected

# /cape/state is polled by the console and the drill drill every second, so it
# stays exactly as before: catalog reads only, no network. Occupancy and bell
# reachability live on a separate endpoint (/cape/probe) with a short shared
# cache, so a stopped standby depot or a stopped Redis never slows publishing
# or a download.
VOLUME_TTL = 1.5
_volume_lock = Lock()
_volume_cache = [0.0, None]


def probe_side(side):
    try:
        listing = depotclient.inventory(side)
        objects = listing['objects']
        return {'identity': listing['identity']['incarnation'],
                'layout': listing['identity']['layout'],
                'objects': len(objects),
                'bytes': sum(entry['size'] for entry in objects),
                'reachable': True}
    except (Rejected, OSError) as error:
        return {'identity': None, 'layout': None, 'objects': None, 'bytes': None,
                'reachable': False, 'reason': getattr(error, 'reason', 'depot-unavailable')}


def probe():
    """Volume identity/occupancy and bell reachability for the duty officer.
    Not a handoff decision input: switch and finish re-identify volumes
    directly, against the record they are about to change."""
    global _volume_cache
    now = time.monotonic()
    with _volume_lock:
        stamp, cached = _volume_cache
        if cached is None or now - stamp >= VOLUME_TTL:
            cached = {side: probe_side(side) for side in DEPOTS}
            _volume_cache[:] = [now, cached]
        return {'volumes': cached, 'bell': bell.status()}


def overview():
    with leases.GATE, catalog.open_db() as db:
        db.execute('BEGIN')
        state = route.current(db)
        return {
            'route': asdict(state), 'profile': profile.read(db),
            'active_downloads': {side: leases.ACTIVE[side] for side in DEPOTS},
            'backlog': landings.missing(db, state.other, state.other_volume) if state.other else 0,
            'certificate': certificates.read(db, state.clearance), 'recent': publications.latest(db),
            'events': journal.recent(db),
        }
