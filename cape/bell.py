import socket

from cape.config import BELL

KEY = 'cape:replica-wake'


def command(*args, timeout=2):
    packet = f'*{len(args)}\r\n'.encode()
    for arg in args:
        raw = str(arg).encode()
        packet += f'${len(raw)}\r\n'.encode() + raw + b'\r\n'
    with socket.create_connection((BELL, 6379), timeout=timeout) as conn:
        conn.sendall(packet)
        with conn.makefile('rb') as stream:
            header = stream.readline()
            if not header or header.startswith(b'-'):
                raise OSError('replica bell unavailable')
            return header


def notify():
    # Bounded, ephemeral signaling. The catalog remains the recovery authority.
    try:
        command('EVAL', "redis.call('LPUSH',KEYS[1],'ready'); redis.call('LTRIM',KEYS[1],0,63); return 1", 1, KEY)
    except OSError:
        pass


def status():
    """Probe the bell with a short timeout; the gateway uses this for the
    duty officers' view and never waits for a reply beyond that budget."""
    try:
        header = command('LLEN', KEY, timeout=0.35)
    except (OSError, ValueError):
        return {'reachable': False, 'pending': None}
    raw = header.strip().lstrip(b'+-:')
    try:
        return {'reachable': True, 'pending': int(raw)}
    except (TypeError, ValueError):
        return {'reachable': True, 'pending': None}


def wait():
    # A finite block keeps the loop polling the catalog even when the bell drops
    # notifications: the catalog gap is the recovery authority, not the message.
    command('BLPOP', KEY, 1, timeout=6)
