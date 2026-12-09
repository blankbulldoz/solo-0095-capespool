import hashlib
import http.client
import time
from urllib.parse import urlsplit

from drill.client import ORIGIN, json_call, require


def _target(origin):
    parsed = urlsplit(origin)
    return parsed.hostname, parsed.port


def full_download(edition, abort_after=None, origin=ORIGIN, accept_timeout=12):
    """整包下载；abort_after 给定时读到该字节数即主动断开。

    设备侧规则：只有读满约定长度且 sha256 摘要与 ETag 一致，才记为完整。
    中途断开一律记 incomplete，绝不自行补成完整。
    """
    host, port = _target(origin)
    conn = http.client.HTTPConnection(host, port, timeout=accept_timeout)
    began = time.monotonic()
    record = {
        'transfer_id': None, 'family': edition.family, 'edition': edition.edition,
        'digest': edition.digest, 'expected_bytes': len(edition.raw),
        'received_bytes': 0, 'line': None, 'generation': None, 'profile_rev': None,
        'requested_at': time.time(), 'completed_at': None, 'complete': False,
        'digest_ok': False, 'aborted': abort_after is not None, 'abort_reason': None,
        'millis': None,
    }
    chunks = []
    try:
        conn.request('GET', edition.url, headers={'Accept': 'application/octet-stream'})
        reply = conn.getresponse()
        require(reply.status == 200, f'full download expected 200, got {reply.status}')
        record['transfer_id'] = reply.getheader('X-Cape-Transfer-Id')
        record['line'] = reply.getheader('X-Cape-Line')
        record['generation'] = int(reply.getheader('X-Cape-Generation'))
        record['profile_rev'] = int(reply.getheader('X-Cape-Profile'))
        require(reply.getheader('ETag') == f'"{edition.digest}"', 'ETag does not match source digest')
        require(reply.getheader('X-Cape-Transfer-Scope') == 'full', 'full download was not scoped full')
        require(int(reply.getheader('X-Cape-Expected-Bytes')) == len(edition.raw), 'expected length mismatch')
        while True:
            chunk = reply.read(4096)
            if not chunk:
                break
            chunks.append(chunk)
            record['received_bytes'] += len(chunk)
            if abort_after is not None and record['received_bytes'] >= abort_after:
                # 客户端主动断连，模拟现场链路中断：直接关闭底层套接字，
                # 不发送 TCP 正常收尾，让网关后续写出时观察到重置。
                reply.fp.raw._sock.close()
                break
    except (OSError, http.client.HTTPException) as error:
        record['abort_reason'] = type(error).__name__
        if not record['aborted']:
            record['aborted'] = True
    finally:
        record['millis'] = round((time.monotonic() - began) * 1000, 3)
        conn.close()
    body = b''.join(chunks)
    record['digest_ok'] = hashlib.sha256(body).hexdigest() == edition.digest
    if not record['aborted'] and record['received_bytes'] == record['expected_bytes'] and record['digest_ok']:
        record['complete'] = True
        record['completed_at'] = time.time()
    else:
        record['aborted'] = True
        record['abort_reason'] = record['abort_reason'] or 'client-closed'
    return record


def fetch_transfers(origin=ORIGIN):
    _, result, _ = json_call('/cape/transfers?limit=2048', origin=origin)
    return result['transfers']


def fetch_transfer(transfer_id, origin=ORIGIN):
    _, result, _ = json_call(f'/cape/transfer/{transfer_id}', origin=origin)
    return result
