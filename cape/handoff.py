from cape import catalog, certificates, depotclient, feed, journal, landings, leases, route
from cape.config import opposite
from cape.failures import Rejected


def start(db, state):
    side = opposite(state.active)
    volume = depotclient.identity(side)
    db.execute("UPDATE route SET phase='paired',other=?,other_volume=?,generation=generation+1 WHERE singleton=1",
               (side, volume))


def switch(db, state):
    certificate = certificates.read(db, state.clearance)
    if not certificate or not certificate['clear'] or certificate['generation'] != state.generation or certificate['side'] != state.other or certificate['volume'] != state.other_volume:
        raise Rejected(409, 'inspection-required')
    if landings.missing(db, state.other, state.other_volume):
        raise Rejected(409, 'candidate-has-backlog')
    if depotclient.identity(state.other) != state.other_volume:
        raise Rejected(409, 'candidate-volume-changed')
    db.execute("""UPDATE route SET phase='draining',active=other,active_volume=other_volume,
        other=active,other_volume=active_volume,generation=generation+1,paused=0,clearance=NULL""")


def finish(db, state):
    if leases.ACTIVE[state.other]:
        raise Rejected(409, 'previous-line-busy')
    if landings.missing(db, state.other, state.other_volume):
        raise Rejected(409, 'previous-line-has-backlog')
    db.execute("UPDATE route SET phase='solo',other=NULL,other_volume=NULL,generation=generation+1,paused=0,clearance=NULL")


def pause(db, state):
    db.execute('UPDATE route SET paused=1')


def resume(db, state):
    db.execute('UPDATE route SET paused=0')


ACTIONS = {'pair': (('solo',), start), 'switch': (('paired',), switch),
           'finish': (('draining',), finish), 'pause': (('paired', 'draining'), pause),
           'resume': (('paired', 'draining'), resume)}


def public(state):
    return {'phase': state.phase, 'active': state.active, 'active_volume': state.active_volume,
            'other': state.other, 'other_volume': state.other_volume, 'generation': state.generation,
            'paused': state.paused, 'clearance': state.clearance}


def execute(action, expected):
    if action not in ACTIONS:
        raise Rejected(404, 'operation-missing')
    phases, operation = ACTIONS[action]
    with leases.GATE, catalog.open_db(write=True) as db:
        before = route.current(db)
        before.check(expected, *phases)
        operation(db, before)
        now = route.current(db)
        journal.event(db, action, now.generation, from_side=before.active, to_side=now.active,
                      phase=now.phase, other=now.other, volume=now.other_volume)
        result = public(now)
        if action in feed.CONTROL:
            result['position'] = feed.control(db, now, action)
        return result
