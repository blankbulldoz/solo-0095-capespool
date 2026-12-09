"""In-process checks for resumable certificate evidence without HTTP.

A stub depot stands in for the candidate volume so the certificate state
machine (frozen edge, parent chain, volume invalidation, byte accounting) can
be exercised deterministically against a temporary catalog.
"""
import json
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from cape import blobkey, catalog, certificates, depotclient, landings, publications, route


class StubDepot:
    def __init__(self, volume):
        self.volume = volume
        self.objects = {}
        self.reads = 0

    def set_volume(self, volume):
        self.volume = volume
        self.objects.clear()

    def add(self, raw):
        key = blobkey.digest(raw)
        self.objects[key] = raw
        return key

    def remove(self, key):
        self.objects.pop(key, None)


STUB = StubDepot('vol-1')


def _identity(side):
    return STUB.volume


def _proof(side, keys):
    facts, read_bytes = {}, 0
    for key in keys:
        raw = STUB.objects.get(key)
        if raw is None:
            facts[key] = None
        else:
            facts[key] = [blobkey.digest(raw), len(raw)]
            read_bytes += len(raw)
    STUB.reads += read_bytes
    return {'identity': {'incarnation': STUB.volume}, 'facts': facts, 'read_bytes': read_bytes}


depotclient.identity = _identity
depotclient.proof = _proof


def _publish(db, family, edition, raw):
    key = blobkey.digest(raw)
    db.execute('INSERT OR IGNORE INTO blob VALUES (?,?)', (key, raw))
    receipt = db.execute('''INSERT INTO publication(family,edition,digest,bytes,ticket)
        VALUES(?,?,?,?,?) RETURNING receipt''',
                         (family, edition, key, len(raw), f'{family}.{edition}')).fetchone()[0]
    landings.confirm(db, 'headland', 'active-vol', key)
    return receipt, key


def main():
    with tempfile.TemporaryDirectory() as raw:
        catalog.PATH = Path(raw) / 'catalog.sqlite'
        catalog.init(lambda: 'active-vol')
        size = 32 * 1024
        bodies = [bytes([i]) * size for i in range(4)]
        with catalog.open_db(write=True) as db:
            db.execute("UPDATE route SET phase='paired',other='channel',other_volume=?,"
                       "active_volume='active-vol',generation=2", (STUB.volume,))
            receipts = []
            keys = []
            for i, body in enumerate(bodies):
                receipt, key = _publish(db, 'fam', f'e{i}', body)
                receipts.append(receipt)
                keys.append(key)
        for key in keys:
            STUB.add(bodies[keys.index(key)])
        edge = max(receipts)

        # Remove two candidate objects, then inspect on the frozen edge.
        STUB.remove(keys[1])
        STUB.remove(keys[3])
        first = certificates.inspect(2, edge=edge)
        assert not first['clear']
        assert set(first['missing']) == {keys[1], keys[3]}
        assert first['reused'] == 0 and first['rechecked'] == 4
        assert first['read_bytes'] == 2 * size and first['attempts'] == 1

        # Backfill only the two gaps and reinspect on the same edge/volume.
        STUB.add(bodies[1])
        STUB.add(bodies[3])
        second = certificates.inspect(2, edge=edge)
        assert second['clear']
        assert second['edge'] == first['edge'] == edge
        assert second['parent'] == first['id'] and second['attempts'] == 2
        assert second['reused'] == 2 and second['rechecked'] == 2
        assert second['read_bytes'] == 2 * size  # well under the 96 KiB budget

        # A swapped, empty volume voids inherited passes and re-reads everything.
        STUB.set_volume('vol-2')
        with catalog.open_db(write=True) as db:
            db.execute('UPDATE route SET other_volume=?', ('vol-2',))
            db.execute('UPDATE route SET clearance=NULL')
        third = certificates.inspect(2, edge=edge)
        assert not third['clear'] and third['reused'] == 0
        assert set(third['missing']) == set(keys) and third['read_bytes'] == 0

        # Refill the new volume; a fresh full inspection yields valid evidence.
        for body in bodies:
            STUB.add(body)
        fourth = certificates.inspect(2, edge=edge)
        assert fourth['clear'] and fourth['reused'] == 0 and fourth['rechecked'] == 4
        assert fourth['read_bytes'] == 4 * size
        print('lab/verify_certificates: OK')


if __name__ == '__main__':
    main()
