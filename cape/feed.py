import time

from cape import catalog, landings, route
from cape.failures import Rejected

# Control actions that move the line topology. `effective` marks the commit
# that actually changed which line serves traffic.
CONTROL = {'pair': False, 'switch': True, 'finish': False}
RETAIN = 16384


def control(db, state, action):
    record = db.execute('''INSERT INTO feed(kind,action,effective,generation,active,active_volume,phase,recorded)
        VALUES('line',?,?,?,?,?,?,?) RETURNING seq''', (action, int(CONTROL[action]), state.generation,
        state.active, state.active_volume, state.phase, time.time())).fetchone()
    return record[0]


def announce(db, state, receipt):
    """Record a confirmed receipt as deliverable. A replay of the same receipt
    finds its first entry and appends nothing, so it is never re-announced."""
    if db.execute('SELECT 1 FROM feed WHERE receipt=?', (receipt['receipt'],)).fetchone():
        return None
    position = db.execute('''INSERT INTO feed(kind,action,family,edition,receipt,digest,bytes,generation,
            active,active_volume,phase,recorded) VALUES('edition','edition',?,?,?,?,?,?,?,?,?,?)
        RETURNING seq''', (receipt['family'], receipt['edition'], receipt['receipt'], receipt['digest'],
        receipt['bytes'], state.generation, state.active, state.active_volume, state.phase,
        time.time())).fetchone()[0]
    compact(db)
    return position


def compact(db):
    """Trim the retained tail from the front. The floor only moves forward over
    entries that are already committed facts, so a subscriber that fell behind
    is told where retention now begins instead of being silently resumed."""
    floor = catalog.head(db)['floor']
    edge = db.execute('SELECT COALESCE(MAX(seq),0) FROM feed').fetchone()[0]
    if edge - floor <= RETAIN or edge - RETAIN - 1 <= floor:
        return
    cut = edge - RETAIN
    db.execute('DELETE FROM feed WHERE seq<?', (cut,))
    catalog.advance(db, cut - 1)


def page(value, limit=64):
    limit = max(1, min(limit, 128))
    with catalog.open_db() as db:
        head = catalog.head(db)
        state = route.current(db)
        edge = db.execute('SELECT COALESCE(MAX(seq),0) FROM feed').fetchone()[0]
        epoch, position = catalog.cursor(value, head, edge)
        rows = [dict(row) for row in db.execute(
            'SELECT * FROM feed WHERE seq>? AND seq<=? ORDER BY seq LIMIT ?',
            (position, edge, limit))]
        entries = []
        for row in rows:
            if row['kind'] == 'line':
                entries.append({'position': f"{epoch}:{row['seq']}", 'kind': 'line',
                                'action': row['action'], 'effective': bool(row['effective']),
                                'generation': row['generation'], 'phase': row['phase'],
                                'active': row['active'], 'active_volume': row['active_volume']})
            elif landings.covered(db, row['active'], row['active_volume'], [row['digest']]):
                entries.append({'position': f"{epoch}:{row['seq']}", 'kind': 'edition',
                                'action': 'edition', 'family': row['family'],
                                'edition': row['edition'], 'receipt': row['receipt'],
                                'digest': row['digest'], 'bytes': row['bytes'],
                                'generation': row['generation'], 'phase': row['phase'],
                                'active': row['active'], 'active_volume': row['active_volume'],
                                'url': f"/cape/edition/{row['family']}/{row['edition']}"})
        step = rows[-1]['seq'] if rows else position
    return {'cursor': f'{epoch}:{position}', 'next': f'{epoch}:{step}', 'epoch': epoch, 'edge': edge,
            'retained_from': head['floor'], 'route': snapshot(state), 'entries': entries}


def snapshot(state):
    return {'generation': state.generation, 'phase': state.phase, 'active': state.active,
            'active_volume': state.active_volume, 'other': state.other,
            'other_volume': state.other_volume, 'paused': state.paused}


def deliver(handler):
    """One page of the subscription. `wait_ms` lets a device hold the request
    open until a new fact appears, bounded well inside the socket deadline;
    the answer is always built from committed catalog state, so a wakeup race
    cannot invent or skip an entry."""
    try:
        limit = int(handler.query.get('limit', ['64'])[0])
        wait = int(handler.query.get('wait_ms', ['0'])[0])
    except ValueError as error:
        raise Rejected(400, 'invalid-limit') from error
    wait = max(0, min(wait, 2000))
    deadline = time.monotonic() + wait / 1000
    value = handler.query.get('cursor', [''])[0]
    while True:
        result = page(value, limit)
        if result['entries'] or time.monotonic() >= deadline:
            break
        time.sleep(0.02)
    handler.json(200, result)