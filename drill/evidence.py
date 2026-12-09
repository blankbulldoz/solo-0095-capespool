import json
import os

from cape.compat import batched
from drill.client import json_call, require

DEPOT_URLS = {
    'headland': os.environ.get('CAPE_DRILL_HEADLAND', 'http://headland:8080'),
    'channel': os.environ.get('CAPE_DRILL_CHANNEL', 'http://channel:8080'),
}


def inventories(expected):
    reports = {}
    for side in ('headland', 'channel'):
        endpoint = DEPOT_URLS[side]
        _, result, _ = json_call('/inventory', origin=endpoint)
        rows = {entry['digest']:entry for entry in result['objects']}
        require(expected.keys() <= rows.keys(), f'{side} inventory missing confirmed bytes')
        for key, size in expected.items():
            require(rows[key]['created'] == 1 and rows[key]['size'] == size,
                    f'{side} duplicate or wrong size: {key}')
        verified = 0
        for keys in batched(sorted(expected), 64):
            _, proof, _ = json_call('/proof','POST',{'keys': keys},origin=endpoint)
            require(proof['identity'] == result['identity'], 'identity changed during independent check')
            for key in keys:
                require(proof['facts'][key] == [key, expected[key]], f'{side} actual bytes do not match')
                verified += expected[key]
        reports[side] = result['identity'] | {'objects_checked':len(expected), 'bytes_verified':verified}
    require(reports['headland']['incarnation'] != reports['channel']['incarnation'], 'the depots share a volume')
    return reports


def write(value):
    print(json.dumps(value, ensure_ascii=False, separators=(',', ':')), flush=True)
