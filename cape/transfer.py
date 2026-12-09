import time
import uuid

from cape import depotclient, leases, span
from cape.failures import Rejected

BOUNDARY_PREFIX = 'CapeSpoolRange-'
PART_CONTENT_TYPE = 'application/octet-stream'


def _headers(state, policy, key):
    # One snapshot backs the whole response: headers, route generation and
    # every segment are pinned to the same line/volume/version.
    return {'ETag': f'"{key}"', 'Accept-Ranges': 'bytes', 'X-Cape-Line': state.active,
            'X-Cape-Generation': state.generation, 'X-Cape-Profile': policy['rev']}


def _write_span(handler, state, policy, key, begin, end, initial=None):
    """Write [begin, end) from the pinned depot in profile-sized chunks.

    Pacing matches the legacy single-range path: the delay elapses only
    between chunks, never before the first byte of a span. ``initial`` is an
    already-read first chunk (used for the response's first part so a depot
    failure can still surface before response headers are sent).
    Returns False (and marks the connection closed) on mid-response failure.
    """
    wfile = handler.wfile
    chunk = policy['chunk_bytes']
    start = begin
    if initial is not None:
        wfile.write(initial)
        start = begin + len(initial)
    else:
        stop = min(begin + chunk, end)
        try:
            raw = depotclient.read(state.active, state.active_volume, key, begin, stop)
        except Rejected:
            handler.close_connection = True
            return False
        try:
            wfile.write(raw)
        except (BrokenPipeError, ConnectionResetError):
            handler.close_connection = True
            return False
        start = stop
    while start < end:
        if policy['delay_ms']:
            time.sleep(policy['delay_ms'] / 1000)
        stop = min(start + chunk, end)
        try:
            raw = depotclient.read(state.active, state.active_volume, key, start, stop)
        except Rejected:
            handler.close_connection = True
            return False
        try:
            wfile.write(raw)
        except (BrokenPipeError, ConnectionResetError):
            handler.close_connection = True
            return False
        start = stop
    return True


def _deliver_multi(handler, state, policy, key, size, parts, headers):
    boundary = BOUNDARY_PREFIX + uuid.uuid4().hex
    content_type = f'multipart/byteranges; boundary={boundary}'

    framed = []
    total = 0
    for part in parts:
        head = (
            f'--{boundary}\r\n'
            f'Content-Type: {PART_CONTENT_TYPE}\r\n'
            f'Content-Range: bytes {part.begin}-{part.end - 1}/{size}\r\n\r\n'
        ).encode('ascii')
        # Each payload is followed by CRLF that precedes the next boundary.
        total += len(head) + (part.end - part.begin) + 2
        framed.append((head, part))
    closing = f'--{boundary}--\r\n'.encode('ascii')
    total += len(closing)

    # Read the first chunk of the first part before sending response headers so
    # a failing depot still produces the normal JSON error envelope.
    first_part = framed[0][1]
    first_stop = min(first_part.begin + policy['chunk_bytes'], first_part.end)
    first_raw = depotclient.read(state.active, state.active_volume, key,
                                 first_part.begin, first_stop)

    handler.start(206, total, content_type, headers)
    wfile = handler.wfile
    for index, (head, part) in enumerate(framed):
        wfile.write(head)
        if index == 0:
            if not _write_span(handler, state, policy, key, part.begin, part.end,
                               initial=first_raw):
                return
        elif not _write_span(handler, state, policy, key, part.begin, part.end):
            return
        wfile.write(b'\r\n')
    wfile.write(closing)


def deliver(handler, locator):
    def select(key, size):
        return span.select(handler.headers.get('Range'), handler.headers.get('If-Range'), key, size)

    with leases.lease(locator, select) as (state, policy, key, size, plan):
        headers = _headers(state, policy, key)
        if plan.mode == 'multi':
            _deliver_multi(handler, state, policy, key, size, plan.parts, headers)
            return

        selection = plan.span
        begin, end = selection.begin, selection.end
        chunk = policy['chunk_bytes']
        stop = min(begin + chunk, end)
        # First read happens before headers so an early depot failure is
        # reported as the usual JSON Rejected envelope.
        raw = depotclient.read(state.active, state.active_volume, key, begin, stop)
        if selection.partial:
            headers['Content-Range'] = f'bytes {begin}-{end - 1}/{size}'
        handler.start(206 if selection.partial else 200, end - begin,
                      'application/octet-stream', headers)
        handler.wfile.write(raw)
        while stop < end:
            if policy['delay_ms']:
                time.sleep(policy['delay_ms'] / 1000)
            start, stop = stop, min(stop + chunk, end)
            try:
                raw = depotclient.read(state.active, state.active_volume, key, start, stop)
            except Rejected:
                handler.close_connection = True
                break
            handler.wfile.write(raw)
