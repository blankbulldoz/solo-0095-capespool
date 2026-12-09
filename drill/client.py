import json
import time
from urllib.error import HTTPError
from urllib.request import Request, urlopen

ORIGIN = 'http://switchboard:8080'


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


def subscribe(cursor=None, wait_ms=0, limit=64, origin=ORIGIN, codes=(200,)):
    query = f'?limit={limit}'
    if cursor:
        query += f'&cursor={cursor}'
    if wait_ms:
        query += f'&wait_ms={wait_ms}'
    req = Request(origin + '/cape/feed' + query, method='GET')
    begin = time.monotonic()
    try:
        response = urlopen(req, timeout=20)
    except HTTPError as error:
        response = error
    with response:
        payload = response.read()
        if response.status not in codes:
            raise RuntimeError(f'feed returned {response.status}: {payload[:200]!r}')
        return json.loads(payload), response.headers, (time.monotonic() - begin) * 1000


class Subscription:
    """A device-side position in the delivery feed. It resumes from the last
    entry it processed and refuses to move past a reported gap."""

    def __init__(self, origin=ORIGIN, cursor=None):
        self.origin = origin
        head, _, _ = subscribe(origin=origin)
        self.cursor = cursor or head['next']
        self.epoch = head['epoch']
        self.editions, self.lines = [], []

    def pull(self, wait_ms=0, limit=64):
        body, headers, _ = subscribe(self.cursor, wait_ms, limit, self.origin)
        self._absorb(body)
        self.cursor = body['next']
        body['headers'] = headers
        return body

    def _absorb(self, body):
        for entry in body['entries']:
            target = self.editions if entry['kind'] == 'edition' else self.lines
            target.append(entry)

    def resume(self, cursor):
        """Point at an arbitrary position. A retained-position failure is
        surfaced as `position-superseded` with the resync boundary, never
        silently papered over."""
        body, headers, _ = subscribe(cursor, origin=self.origin, codes=(200, 410))
        if 'entries' in body:
            self._absorb(body)
            self.cursor = body['next']
            body['headers'] = headers
            return body
        epoch = headers.get('X-Cape-Epoch')
        boundary = headers.get('X-Cape-Resync')
        return {'resync': True, 'reason': body['reason'], 'cursor': cursor, 'epoch': epoch,
                'position': f'{epoch}:{boundary}', 'edge': int(headers.get('X-Cape-Edge', boundary)),
                'retained_from': int(headers.get('X-Cape-Retained-From', boundary))}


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
