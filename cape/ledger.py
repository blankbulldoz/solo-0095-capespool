import itertools
import re
import threading
import time
from collections import deque

# 网关进程内的传输账本。每次全包下载接单时生成一个传输标识，
# 设备把同一标识写进自己的签收记录，离线复查只按该标识对账。
TRANSFER_ID = re.compile(r'[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}', re.ASCII)
LIMIT = 4096

_LOCK = threading.RLock()
_SERIAL = itertools.count(1)
_ROWS = {}
_ORDER = deque()


def new_id():
    return f'tx-{time.strftime("%Y%m%d%H%M%S")}-{next(_SERIAL):08d}'


def accept_id(value):
    # 设备可用 X-Cape-Transfer-Id 携带自己生成的标识；不合法时由网关重发。
    if isinstance(value, str) and TRANSFER_ID.fullmatch(value):
        with _LOCK:
            if value not in _ROWS:
                return value
    return new_id()


def parse_id(value):
    if not isinstance(value, str) or not TRANSFER_ID.fullmatch(value):
        from cape.failures import Rejected
        raise Rejected(400, 'invalid-transfer-id')
    return value


def open_record(transfer_id, digest, length, line, generation, profile_rev):
    now = time.time()
    row = {
        'transfer_id': transfer_id,
        'digest': digest,
        'expected_bytes': length,
        'line': line,
        'generation': generation,
        'profile_rev': profile_rev,
        'accepted_at': now,
        'ended_at': None,
        'sent_bytes': 0,
        'outcome': 'open',
        'abort_reason': None,
    }
    with _LOCK:
        _ROWS[transfer_id] = row
        _ORDER.append(transfer_id)
        while len(_ORDER) > LIMIT:
            _ROWS.pop(_ORDER.popleft(), None)
    return dict(row)


def progress(transfer_id, sent_bytes):
    with _LOCK:
        row = _ROWS.get(transfer_id)
        if row is not None and row['outcome'] == 'open':
            row['sent_bytes'] = sent_bytes


def close(transfer_id, outcome, sent_bytes=None, abort_reason=None):
    # outcome: sent（发送完成）或 aborted（设备断开等提前结束）
    with _LOCK:
        row = _ROWS.get(transfer_id)
        if row is None or row['outcome'] != 'open':
            return None
        row['outcome'] = outcome
        row['ended_at'] = time.time()
        if sent_bytes is not None:
            row['sent_bytes'] = sent_bytes
        row['abort_reason'] = abort_reason
        return dict(row)


def get(transfer_id):
    with _LOCK:
        row = _ROWS.get(transfer_id)
        return dict(row) if row else None


def listing(limit=200, outcome=None):
    with _LOCK:
        ids = list(_ORDER)
    rows = [get(transfer_id) for transfer_id in reversed(ids)]
    if outcome:
        rows = [row for row in rows if row and row['outcome'] in set(outcome.split(','))]
    return rows[: max(1, min(int(limit), LIMIT))]
