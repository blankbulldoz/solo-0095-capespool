import os
from pathlib import Path

STATE = Path(os.environ.get('CAPE_STATE', '/state'))
DEPOTS = {
    'headland': os.environ.get('CAPE_HEADLAND', 'http://headland:8080'),
    'channel': os.environ.get('CAPE_CHANNEL', 'http://channel:8080'),
}
BELL = os.environ.get('CAPE_BELL', 'bell')
BELL_PORT = int(os.environ.get('CAPE_BELL_PORT', '6379'))
MAX_BLOB = 2 * 1024 * 1024
IO_TIMEOUT = 2.0


def opposite(side):
    return 'channel' if side == 'headland' else 'headland'
