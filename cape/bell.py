import socket

from cape.config import BELL

KEY = 'cape:replica-wake'


def command(*args):
    packet = f'*{len(args)}\r\n'.encode()
    for arg in args:
        raw = str(arg).encode()
        packet += f'${len(raw)}\r\n'.encode() + raw + b'\r\n'
    with socket.create_connection((BELL, 6379), timeout=2) as conn:
        conn.sendall(packet)
        with conn.makefile('rb') as stream:
            header = stream.readline()
            if not header or header.startswith(b'-'):
                raise OSError('replica bell unavailable')


def notify():
    # Bounded, ephemeral signaling. The catalog remains the recovery authority.
    try:
        command('EVAL', "redis.call('LPUSH',KEYS[1],'ready'); redis.call('LTRIM',KEYS[1],0,63); return 1", 1, KEY)
    except OSError:
        pass


def wait():
    # A missing or quiet bell is a wake-timeout path, not a delivery failure:
    # the catalog remains the authority and the caller recomputes its backlog.
    try:
        command('BLPOP', KEY, 1)
    except OSError:
        pass
