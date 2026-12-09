import json
from itertools import islice

try:
    from itertools import batched
except ImportError:  # Python < 3.12（目标镜像为 3.12，此处仅为本地直跑兼容）
    def batched(iterable, n):
        iterator = iter(iterable)
        while True:
            batch = list(islice(iterator, n))
            if not batch:
                return
            yield batch

from cape import catalog, depotclient, journal, publications, route
from cape.failures import Rejected


def inspect(expected):
    with catalog.open_db() as db:
        state = route.current(db)
        state.check(expected, 'paired')
        edge = db.execute('SELECT COALESCE(MAX(receipt),0) FROM publication').fetchone()[0]
        facts = publications.prefix(db, edge)
    missing, mismatch, checked_bytes = [], [], 0
    for batch in batched(sorted(facts), 64):
        actual = depotclient.proof(state.other, list(batch))
        if actual['identity']['incarnation'] != state.other_volume:
            raise Rejected(409, 'candidate-volume-changed')
        for key in batch:
            evidence = actual['facts'][key]
            if evidence is None:
                missing.append(key)
            else:
                checked_bytes += evidence[1]
                if evidence != [key, facts[key]]:
                    mismatch.append(key)
    if not facts and depotclient.identity(state.other) != state.other_volume:
        raise Rejected(409, 'candidate-volume-changed')
    with catalog.open_db(write=True) as db:
        latest = route.current(db)
        latest.check(expected, 'paired')
        if latest.other_volume != state.other_volume:
            raise Rejected(409, 'candidate-volume-changed')
        certificate = db.execute('''INSERT INTO certificate(generation,side,volume,edge,missing,mismatch,checked,verified_bytes)
            VALUES(?,?,?,?,?,?,?,?) RETURNING id''', (expected, state.other, state.other_volume, edge,
                json.dumps(missing), json.dumps(mismatch), len(facts), checked_bytes)).fetchone()[0]
        db.execute('UPDATE route SET clearance=?', (certificate,))
        journal.event(db, 'inspection', expected, certificate=certificate, edge=edge,
                      missing=len(missing), mismatch=len(mismatch), verified_bytes=checked_bytes)
        return read(db, certificate)


def read(db, certificate):
    if certificate is None:
        return None
    result = dict(db.execute('SELECT * FROM certificate WHERE id=?', (certificate,)).fetchone())
    for field in ('missing', 'mismatch'):
        result[field] = json.loads(result[field])
    result['clear'] = not (result['missing'] or result['mismatch'])
    return result
