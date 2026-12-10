import json
import os
from itertools import batched

from drill.client import call, json_call, require


def inventories(expected, absent=()):
    reports = {}
    for side in ('headland', 'channel'):
        endpoint = os.environ.get(f'CAPE_DEPOT_{side.upper()}', f'http://{side}:8080')
        _, result, _ = json_call('/inventory', origin=endpoint)
        rows = {entry['digest']: entry for entry in result['objects']}
        missing = sorted(expected.keys() - rows.keys())
        require(not missing, f'{side} inventory missing confirmed bytes: {missing[:4]}')
        for key, size in expected.items():
            require(rows[key]['created'] == 1 and rows[key]['size'] == size,
                    f'{side} duplicate or wrong size: {key}')
        for key in absent:
            require(key not in rows, f'{side} retained a released object: {key}')
        verified = 0
        for keys in batched(sorted(expected), 64):
            _, proof, _ = json_call('/proof', 'POST', {'keys': keys}, origin=endpoint)
            require(proof['identity'] == result['identity'], 'identity changed during independent check')
            for key in keys:
                require(proof['facts'][key] == [key, expected[key]], f'{side} actual bytes do not match')
                verified += expected[key]
        reports[side] = result['identity'] | {'objects_checked': len(expected), 'bytes_verified': verified}
    require(reports['headland']['incarnation'] != reports['channel']['incarnation'], 'the depots share a volume')
    return reports


def archive(side, keys):
    # The depot's own release ledger is the physical witness: a digest
    # appears here once its slot was physically reclaimed, independent of the
    # catalog's logical retirement marker.  The ledger row carries the depot
    # state name, so 'removed'/'absent' mean the slot is free.
    endpoint = os.environ.get(f'CAPE_DEPOT_{side.upper()}', f'http://{side}:8080')
    _, result, _ = json_call('/archive', origin=endpoint)
    entries = {row['digest']: dict(row, state='removed' if row['digest'] else None)
               for row in result['released']}
    return {key: entries.get(key) for key in keys}


def released_both(keys):
    return {side: archive(side, keys) for side in ('headland', 'channel')}


def late_delivery(side, edition, epoch, expected=(200, 503)):
    # A delivery arriving after the release still carries the old control
    # serial.  The depot must refuse to store it, so a freed slot never
    # becomes occupied again by a straggler.
    endpoint = os.environ.get(f'CAPE_DEPOT_{side.upper()}', f'http://{side}:8080')
    code, _, raw, _ = call(f'/object/{edition.digest}?epoch={max(epoch - 1, 1)}', 'PUT', edition.raw,
                           origin=endpoint, codes=expected)
    result = json.loads(raw)
    require(not result['created'] and result['stored'] is False, 'late delivery occupied a released slot')
    return result['state']


def write(value):
    print(json.dumps(value, ensure_ascii=False, separators=(',', ':')), flush=True)
