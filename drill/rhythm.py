"""Raw HTTP/1.0-style stream probes for the r006 demonstration.

The gateway speaks a small HTTP server whose writes are unbuffered socket
writes aligned to the active chunk setting.  Reading the socket directly lets
the rehearsal timestamp body arrivals, so the slow/fast pacing difference is
observable from the client side instead of being inferred from total time.
The same stream handle supports an immediate client-side disconnect.
"""

import socket
import time
from urllib.parse import urlsplit


class RawStream:
    def __init__(self, sock, status, headers, prefix, t_send, t_header):
        self.sock = sock
        self.status = status
        self.headers = headers
        self.t_send = t_send
        self.t_header = t_header
        self._buf = bytearray(prefix)
        self.events = []
        self.first_body_at = None
        self.end_at = None
        self.body_bytes = 0
        if prefix:
            self.first_body_at = t_header
            self.events.append((t_header, len(prefix)))
            self.body_bytes += len(prefix)

    def _recv(self, size):
        data = self.sock.recv(size)
        if not data:
            return b''
        now = time.monotonic()
        if self.first_body_at is None:
            self.first_body_at = now
        self.events.append((now, len(data)))
        self.body_bytes += len(data)
        return data

    def read_exact(self, count):
        out = bytearray()
        while len(out) < count:
            if self._buf:
                take = bytes(self._buf[:count - len(out)])
                del self._buf[:len(take)]
                out.extend(take)
                continue
            chunk = self._recv(min(65536, count - len(out)))
            if not chunk:
                break
            out.extend(chunk)
        return bytes(out)

    def read_to_end(self):
        out = bytearray(self._buf)
        self._buf.clear()
        while True:
            chunk = self._recv(65536)
            if not chunk:
                break
            out.extend(chunk)
        self.end_at = time.monotonic()
        return bytes(out)

    def close(self):
        try:
            self.sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        try:
            self.sock.close()
        except OSError:
            pass


def open_get(origin, path, headers=None, timeout=15):
    target = urlsplit(origin)
    port = target.port or (443 if target.scheme == 'https' else 80)
    sock = socket.create_connection((target.hostname, port), timeout=timeout)
    sock.settimeout(timeout)
    host = target.hostname or ''
    if target.port and target.port not in (80, 443):
        host = f'{host}:{target.port}'
    request = [f'GET {path} HTTP/1.1', f'Host: {host}', 'Connection: close']
    for name, value in (headers or {}).items():
        request.append(f'{name}: {value}')
    t_send = time.monotonic()
    sock.sendall(('\r\n'.join(request) + '\r\n\r\n').encode('ascii'))

    raw = bytearray()
    t_header = None
    while b'\r\n\r\n' not in raw:
        chunk = sock.recv(4096)
        if not chunk:
            raise RuntimeError('connection closed before response headers')
        if t_header is None:
            t_header = time.monotonic()
        raw.extend(chunk)
    head, _, prefix = bytes(raw).partition(b'\r\n\r\n')
    text = head.decode('iso-8859-1')
    lines = text.split('\r\n')
    status = int(lines[0].split()[1])
    parsed = {}
    for line in lines[1:]:
        if ':' in line:
            name, value = line.split(':', 1)
            parsed[name.strip()] = value.strip()
    return RawStream(sock, status, parsed, prefix, t_send, t_header)


def arrival_report(stream):
    events = [{'at_ms': round((at - stream.t_send) * 1000, 3), 'bytes': size}
              for at, size in stream.events]
    gaps = [round((stream.events[i + 1][0] - stream.events[i][0]) * 1000, 2)
            for i in range(len(stream.events) - 1)]
    ordered = sorted(gaps)
    median = ordered[len(ordered) // 2] if ordered else 0.0
    return {
        'arrival_batches': len(events),
        'body_bytes': stream.body_bytes,
        'first_body_ms': round((stream.first_body_at - stream.t_send) * 1000, 3)
                         if stream.first_body_at else None,
        'total_ms': round((stream.end_at - stream.t_send) * 1000, 3)
                   if stream.end_at else None,
        'gap_max_ms': max(gaps, default=0.0),
        'gap_median_ms': median,
        'arrivals': events[:64],
    }


def probe(origin, path, headers=None):
    stream = open_get(origin, path, headers)
    body = stream.read_to_end()
    report = arrival_report(stream)
    report['status'] = stream.status
    report['headers'] = dict(stream.headers)
    report['bytes_match_body'] = len(body) == stream.body_bytes
    stream.close()
    return report
