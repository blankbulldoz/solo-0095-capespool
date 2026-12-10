import json
import math
import time

from drill.client import call, json_call, require


def publish(edition, expected=201, ticket=None):
    _, _, data, ms = call(edition.url, 'PUT', edition.raw,
                         {'Idempotency-Key': ticket or edition.ticket}, (expected,))
    record = json.loads(data)
    if expected in (200, 201):
        require(record['digest'] == edition.digest and record['bytes'] == len(edition.raw), 'bad receipt')
    return record, ms


def retire(entries, generation=None, expected=200):
    from drill.client import state
    if generation is None:
        generation = state()['route']['generation']
    body = {'generation': generation,
            'entries': [{'family': item.family, 'edition': item.edition, 'ticket': item.ticket}
                        for item in entries]}
    _, _, data, ms = call('/cape/retire', 'POST', json.dumps(body).encode(),
                          {'Content-Type': 'application/json'}, (expected,))
    record = json.loads(data)
    if expected == 200:
        require(record['manifest'] == len(entries), 'retirement manifest length differs')
    return record, ms


def device(edition, start, end, expected=206, validator=None):
    headers = {'Range': f'bytes={start}-{end}'}
    if validator:
        headers['If-Range'] = validator
    _, reply, body, ms = call(edition.url, headers=headers, codes=(expected,))
    expected_bytes = edition.raw if expected == 200 else edition.raw[start:end + 1]
    require(body == expected_bytes, 'range or full fallback differs from source')
    require(reply['ETag'] == f'"{edition.digest}"', 'validator differs from source')
    if expected == 206:
        require(reply['Content-Range'] == f'bytes {start}-{end}/{len(edition.raw)}', 'invalid range metadata')
    return dict(line=reply['X-Cape-Line'], profile=int(reply['X-Cape-Profile']), millis=round(ms, 3),
                generation=int(reply['X-Cape-Generation']), begin=start, end=end)


def lane(inputs, number, halt, ready):
    timings = []
    for n in range(250):
        if halt.is_set():
            break
        item = inputs.edition(f'live-{number}-{n}', 3072)
        started = time.monotonic()
        receipt, latency = publish(item)
        finished = time.monotonic()
        read = device(item, 301, 431)
        timings.append({'begin': started, 'end': finished, 'ms': latency, 'receipt': receipt, 'read': read})
        ready[number].set()
        time.sleep(.11)
    return timings


def percentile(values, p):
    ordered = sorted(values)
    return round(ordered[math.ceil(len(ordered) * p) - 1], 3)
