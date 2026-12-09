from dataclasses import asdict

from cape import catalog, certificates, journal, landings, leases, ledger, profile, publications, route
from cape.config import DEPOTS


def overview():
    with leases.GATE, catalog.open_db() as db:
        db.execute('BEGIN')
        state = route.current(db)
        return {
            'route': asdict(state), 'profile': profile.read(db),
            'active_downloads': {side: leases.ACTIVE[side] for side in DEPOTS},
            'open_transfers': ledger.listing(outcome='open'),
            'backlog': landings.missing(db, state.other, state.other_volume) if state.other else 0,
            'certificate': certificates.read(db, state.clearance), 'recent': publications.latest(db),
            'events': journal.recent(db),
        }
