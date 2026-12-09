"""Focused checks for resumable inspection evidence and depot volume controls.

Runs entirely in-process against temporary SQLite state (no network), so it can
execute in the same Python as the application without the Compose topology.
"""
import os
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from cape import depotdb


def make_depot(tmp, layout):
    return depotdb.Depot(tmp / f'{layout}.sqlite', layout)


def test_depot_evict_and_reset():
    with tempfile.TemporaryDirectory() as raw:
        tmp = Path(raw)
        for layout in ('contiguous', 'segmented'):
            depot = make_depot(tmp, layout)
            body = bytes((i * 7) % 256 for i in range(4096))
            key = depotdb.digest(body)
            assert depot.put(key, body) is True
            assert depot.put(key, body) is False  # dedup, single landing
            assert depot.read(key, 0, None) == body
            assert depot.bytes_read == 4096
            assert depot.evict([key]) == [key]
            try:
                depot.read(key, 0, None)
            except depotdb.Rejected as error:
                assert error.status == 404
            else:
                raise AssertionError('evicted object still readable')
            # A reset mints a fresh incarnation and empties the volume.
            identity = depot.identity['incarnation']
            new_identity = depot.reset_volume()['incarnation']
            assert new_identity != identity
            assert depot.inventory() == []


def test_proof_meters_only_real_reads():
    with tempfile.TemporaryDirectory() as raw:
        tmp = Path(raw)
        depot = make_depot(tmp, 'segmented')
        present = bytes(range(256)) * 128  # 32 KiB
        present_key = depotdb.digest(present)
        depot.put(present_key, present)
        missing_key = depotdb.digest(b'not stored')
        facts, read_bytes = depot.proof([present_key, missing_key])
        assert facts[present_key] == [present_key, len(present)]
        assert facts[missing_key] is None
        # The missing object contributes zero bytes; the present one counts fully.
        assert read_bytes == len(present)
        assert depot.bytes_read == len(present)


def main():
    test_depot_evict_and_reset()
    test_proof_meters_only_real_reads()
    print('lab/verify_units: OK')


if __name__ == '__main__':
    main()
