import json

from cape import catalog, compat, depotclient, journal, publications, route
from cape.failures import Rejected


def read(db, certificate):
    if certificate is None:
        return None
    result = dict(db.execute('SELECT * FROM certificate WHERE id=?', (certificate,)).fetchone())
    for field in ('missing', 'mismatch', 'passed'):
        result[field] = json.loads(result[field])
    result['clear'] = not (result['missing'] or result['mismatch'])
    return result


def _reusable(previous, expected, side, volume, edge):
    """Pass evidence only carries over on the same boundary and candidate volume."""
    if not previous:
        return None
    if (previous['generation'], previous['side'], previous['volume'], previous['edge']) != (
            expected, side, volume, edge):
        return None
    return previous


def inspect(expected, edge=None):
    if edge is not None and (type(edge) is not int or edge < 0):
        raise Rejected(400, 'invalid-edge')
    with catalog.open_db() as db:
        state = route.current(db)
        state.check(expected, 'paired')
        max_receipt = db.execute('SELECT COALESCE(MAX(receipt),0) FROM publication').fetchone()[0]
        if edge is not None and edge > max_receipt:
            raise Rejected(400, 'invalid-edge')
        previous = read(db, state.clearance)
        if edge is None:
            # Continue the standing verification session on its frozen boundary;
            # otherwise snap the boundary to the latest confirmed publication.
            edge = previous['edge'] if previous else max_receipt
        elif previous and edge != previous['edge']:
            # An explicit new boundary starts a fresh session: earlier pass
            # evidence is scoped to a different edge and cannot be inherited.
            previous = None
        facts = publications.prefix(db, edge)
    carried = _reusable(previous, expected, state.other, state.other_volume, edge)
    inherited = set(carried['passed']) if carried else set()
    # Only ever trust standing evidence that still belongs to the frozen boundary.
    inherited &= set(facts)
    targets = sorted(set(facts) - inherited)

    missing, mismatch, newly_passed = [], [], []
    read_bytes = 0
    for batch in compat.batched(targets, 64):
        actual = depotclient.proof(state.other, list(batch))
        if actual['identity']['incarnation'] != state.other_volume:
            raise Rejected(409, 'candidate-volume-changed')
        read_bytes += actual.get('read_bytes', 0)
        for key in batch:
            evidence = actual['facts'][key]
            if evidence is None:
                missing.append(key)
            elif evidence != [key, facts[key]]:
                mismatch.append(key)
            else:
                newly_passed.append(key)
    if not targets and depotclient.identity(state.other) != state.other_volume:
        # Even a zero-read confirmation must fail once the candidate volume moved.
        raise Rejected(409, 'candidate-volume-changed')

    passed = sorted(inherited | set(newly_passed))
    verified_bytes = sum(facts[key] for key in passed)
    with catalog.open_db(write=True) as db:
        latest = route.current(db)
        latest.check(expected, 'paired')
        if latest.other_volume != state.other_volume:
            raise Rejected(409, 'candidate-volume-changed')
        certificate = db.execute('''INSERT INTO certificate(generation,side,volume,edge,missing,mismatch,
            checked,verified_bytes,parent,passed,read_bytes,attempts)
            VALUES(?,?,?,?,?,?,?,?,?,?,?,?) RETURNING id''', (
                expected, state.other, state.other_volume, edge,
                json.dumps(missing), json.dumps(mismatch), len(facts), verified_bytes,
                carried['id'] if carried else None, json.dumps(passed), read_bytes,
                carried['attempts'] + 1 if carried else 1)).fetchone()[0]
        db.execute('UPDATE route SET clearance=?', (certificate,))
        journal.event(db, 'inspection', expected, certificate=certificate, edge=edge,
                      missing=len(missing), mismatch=len(mismatch), verified_bytes=verified_bytes,
                      read_bytes=read_bytes, reused=len(inherited), rechecked=len(targets),
                      attempts=carried['attempts'] + 1 if carried else 1)
        result = read(db, certificate)
    result['reused'] = len(inherited)
    result['rechecked'] = len(targets)
    return result
