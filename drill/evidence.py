import json

from drill.client import DEPOT_ORIGINS, json_call, require

try:
    from itertools import batched
except ImportError:  # Python 3.11 本地直跑演练时的兼容回退；镜像为 3.12
    def batched(iterable, n):
        batch = []
        for item in iterable:
            batch.append(item)
            if len(batch) == n:
                yield batch
                batch = []
        if batch:
            yield batch


def inventories(expected):
    reports = {}
    for side in ('headland', 'channel'):
        endpoint = DEPOT_ORIGINS[side]
        _, result, _ = json_call('/inventory', origin=endpoint)
        rows = {entry['digest']: entry for entry in result['objects']}
        require(expected.keys() <= rows.keys(), f'{side} inventory missing confirmed bytes')
        for key, size in expected.items():
            require(rows[key]['created'] == 1 and rows[key]['size'] == size,
                    f'{side} duplicate or wrong size: {key}')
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


def write(value):
    print(json.dumps(value, ensure_ascii=False, separators=(',', ':')), flush=True)
