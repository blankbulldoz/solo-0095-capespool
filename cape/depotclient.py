import json
from urllib.error import URLError
from urllib.request import Request, urlopen

from cape.config import DEPOTS, IO_TIMEOUT
from cape.failures import Rejected


def request(side, path, method='GET', data=None):
    try:
        with urlopen(Request(DEPOTS[side] + path, method=method, data=data), timeout=IO_TIMEOUT) as reply:
            return reply.headers, reply.read()
    except (URLError, OSError) as error:
        raise Rejected(503, 'depot-unavailable', **{'Retry-After': '1'}) from error


def identity(side):
    return json.loads(request(side, '/health')[1])['incarnation']


def put(side, key, data):
    return json.loads(request(side, '/object/' + key, 'PUT', data)[1])


def read(side, volume, key, begin, end):
    headers, raw = request(side, f'/object/{key}?begin={begin}&end={end}')
    if headers.get('X-Cape-Volume') != volume or len(raw) != end - begin:
        raise Rejected(503, 'depot-span-unverified')
    return raw


def proof(side, keys):
    return json.loads(request(side, '/proof', 'POST', json.dumps({'keys': keys}).encode())[1])


def evict(side, keys):
    return json.loads(request(side, '/control/evict', 'POST',
                              json.dumps({'keys': keys}).encode())[1])


def reset_volume(side):
    return json.loads(request(side, '/control/reset-volume', 'POST', b'')[1])


def metrics(side):
    return json.loads(request(side, '/metrics')[1])
