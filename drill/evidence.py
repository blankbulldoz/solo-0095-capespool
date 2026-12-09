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

from drill.client import CHANNEL_ORIGIN, HEADLAND_ORIGIN, json_call, require


def inventories(expected):
    reports = {}
    for side, endpoint in (('headland', HEADLAND_ORIGIN), ('channel', CHANNEL_ORIGIN)):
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
