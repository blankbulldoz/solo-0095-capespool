import json
import os
import time
from urllib.error import HTTPError
from urllib.request import Request, urlopen

ORIGIN = os.environ.get('CAPE_ORIGIN', 'http://switchboard:8080')
DEPOT_ORIGINS = {
    'headland': os.environ.get('CAPE_HEADLAND_ORIGIN', 'http://headland:8080'),
    'channel': os.environ.get('CAPE_CHANNEL_ORIGIN', 'http://channel:8080'),
}


def call(path, method='GET', raw=None, headers=None, codes=(200,), origin=ORIGIN):
    req = Request(origin + path, data=raw, headers=headers or {}, method=method)
    begin = time.monotonic()
    try:
        response = urlopen(req, timeout=20)
    except HTTPError as error:
        response = error
    with response:
        payload = response.read()
        if response.status not in codes:
            raise RuntimeError(f'{method} {path} returned {response.status}: {payload[:200]!r}')
        return response.status, response.headers, payload, (time.monotonic() - begin) * 1000


def json_call(path, method='GET', value=None, codes=(200,), origin=ORIGIN):
    raw = json.dumps(value).encode() if value is not None else None
    code, _, payload, duration = call(path,method,raw,{'Content-Type':'application/json'},codes,origin)
    return code, json.loads(payload), duration


def state():
    return json_call('/cape/state')[1]


def operation(name, generation=None, codes=(200,)):
    if generation is None:
        generation = state()['route']['generation']
    return json_call(f'/cape/operation/{name}', 'POST', {'generation': generation}, codes)[1]


def settings(chunk, delay):
    rev = state()['profile']['rev']
    return json_call('/cape/profile', 'PUT', {'rev': rev, 'chunk_bytes': chunk, 'delay_ms': delay})[1]


def wait_for(observe, predicate, timeout=16):
    bound = time.monotonic() + timeout
    while time.monotonic() < bound:
        value = observe()
        if predicate(value):
            return value
        time.sleep(.02)
    raise RuntimeError('condition did not become true before the rehearsal deadline')


def require(test, context):
    if not test:
        raise RuntimeError(context)
