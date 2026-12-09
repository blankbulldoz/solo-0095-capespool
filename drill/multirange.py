"""Multi-range acceptance drill for CapeSpool (r007).

Verifies the one-request discrete-fragment contract entirely through the
public HTTP entry point:

1. A deterministic 1 MiB calibration package is checked on BOTH storage
   layouts: headland (continuous SQLite BLOB) while it is the active line and
   channel (4 KiB persistent shards) after a real pair/inspect/switch.
2. The six-spec matrix covers a 4 KiB-boundary crossing, an overlap pair, an
   exact duplicate, a suffix and one wholly out-of-range item. Merged
   overlap/duplicate parts are mapped back to every original request item
   using the absolute ranges carried by the response.
3. An all-out-of-range set yields 416 with ``Content-Range: bytes */<total>``.
4. A valid strong ``If-Range`` returns the multipart 206; a stale/expired
   strong validator falls back to the existing whole-package 200 semantics.
5. While six first-publish lanes are running, 30 consecutive six-segment
   requests (every legal segment <= 64 bytes) are timed from dispatch to
   the last body byte; the P99 (for 30 samples the slowest sample under the
   project percentile convention) must be <= 100 ms.
6. One paced six-part response is consumed across a genuine line switch.
   The response headers and every part stay pinned to the request's line,
   generation and immutable version; new requests after the switch land on
   the new line.

Exit code is non-zero on any failed invariant.

Usage:
  python -m drill.multirange [--origin http://switchboard:8080]
                             [--lanes 6] [--requests 30] [--p99-limit-ms 100]
                             [--details]
"""

import argparse
import hashlib
import http.client
import json
import os
import random
import re
import threading
import time
import uuid
from urllib.parse import urlsplit

from drill.client import require
from drill.traffic import percentile

SIZE = 1024 * 1024
DEFAULT_ORIGIN = os.environ.get('CAPE_ORIGIN', 'http://switchboard:8080')
STALE_VALIDATOR = '"' + hashlib.sha256(b'cape-stale-strong-validator').hexdigest() + '"'

# Six requested items for the functional matrix. The sixth is wholly beyond
# the 1 MiB object; items two/three overlap and item four duplicates item two.
MATRIX_SPECS = [
    '4064-4127',            # 64 B, straddles the 4096 boundary ([4064,4128))
    '1000-1063',            # overlap cluster A (64 B)
    '1032-1095',            # overlap cluster B (64 B, shares [1032,1064))
    '1000-1063',            # exact duplicate of A
    '-64',                  # suffix: last 64 B
    '2000000-2000063',      # wholly out of range for a 1 MiB package
]

# Performance set: six legal items, every requested segment exactly 64 B;
# still exercises the overlap/duplicate merge path.
PERF_SPECS = [
    '0-63',
    '4064-4127',
    '1000-1063',
    '1032-1095',
    '1000-1063',
    '-64',
]

# Crossing set: six disjoint ~8 KiB segments spread over the package, each
# (except the aligned first) crossing a 4 KiB shard boundary, used with a
# slow transmission profile so consumption genuinely spans the switch.
CROSS_SPECS = [
    '0-8191',
    '40900-49091',
    '100000-108191',
    '500000-508191',
    '900000-908191',
    '1040000-1048575',
]

SPEC_RE = re.compile(r'^([0-9]{0,20})-([0-9]{0,20})$', re.ASCII)
CONTENT_RANGE_RE = re.compile(r'^bytes (\d+)-(\d+)/(\d+)$', re.ASCII)


# --------------------------------------------------------------------------- #
# HTTP helpers (stdlib only, like the rest of the drill)
# --------------------------------------------------------------------------- #

def endpoint(origin):
    parts = urlsplit(origin)
    return parts.hostname, parts.port or (443 if parts.scheme == 'https' else 80)


def http_call(origin, method, path, headers=None, body=None, timeout=30):
    host, port = endpoint(origin)
    conn = http.client.HTTPConnection(host, port, timeout=timeout)
    started = time.monotonic()
    try:
        conn.request(method, path, body=body, headers=headers or {})
        reply = conn.getresponse()
        payload = reply.read()
        elapsed = (time.monotonic() - started) * 1000
        reply_headers = {key.lower(): value for key, value in reply.getheaders()}
        return reply.status, reply_headers, payload, elapsed
    finally:
        conn.close()


def publish(origin, family, edition, raw, ticket=None):
    path = f'/cape/edition/{family}/{edition}'
    status, _headers, body, _ms = http_call(
        origin, 'PUT', path,
        {'Idempotency-Key': ticket or f'{family}.{edition}',
         'Content-Type': 'application/octet-stream'}, raw, timeout=60)
    return status, json.loads(body)


def get_state(origin):
    status, _headers, body, _ms = http_call(origin, 'GET', '/cape/state')
    require(status == 200, f'/cape/state returned {status}')
    return json.loads(body)


def operate(origin, name, generation):
    status, _headers, body, _ms = http_call(
        origin, 'POST', f'/cape/operation/{name}',
        {'Content-Type': 'application/json'},
        json.dumps({'generation': generation}).encode())
    data = json.loads(body)
    require(status == 200, f'operation {name} gen={generation} failed {status}: {body[:240]!r}')
    return data


def update_profile(origin, rev, chunk_bytes, delay_ms):
    status, _headers, body, _ms = http_call(
        origin, 'PUT', '/cape/profile', {'Content-Type': 'application/json'},
        json.dumps({'rev': rev, 'chunk_bytes': chunk_bytes, 'delay_ms': delay_ms}).encode())
    require(status == 200, f'profile update failed {status}: {body[:240]!r}')
    return json.loads(body)


def wait_backlog_clear(origin, timeout=40):
    deadline = time.monotonic() + timeout
    last = None
    while time.monotonic() < deadline:
        last = get_state(origin)
        if last['backlog'] == 0:
            return last
        time.sleep(0.05)
    raise RuntimeError(f'candidate backlog did not clear: {last["backlog"] if last else None}')


# --------------------------------------------------------------------------- #
# Client-side range knowledge and multipart parsing (a device's perspective)
# --------------------------------------------------------------------------- #

def normalize_token(token, size):
    """Independent mirror of the server's absolute interval normalization."""
    match = SPEC_RE.fullmatch(token.strip())
    require(match is not None, f'bad range spec {token!r}')
    first, last = match.groups()
    require(first or last, f'empty range spec {token!r}')
    if first:
        begin = int(first)
        end = min(size, int(last) + 1) if last else size
        if begin >= size or end <= begin:
            return None
        return begin, end
    length = int(last)
    if length <= 0:
        return None
    begin = max(0, size - length)
    return (begin, size) if begin < size else None


def parse_multipart(body, content_type):
    match = re.search(r'boundary=(?:"([^"]+)"|([^;]+))', content_type or '')
    require(match, f'multipart response without boundary: {content_type!r}')
    boundary = (match.group(1) or match.group(2)).strip().encode('ascii')
    marker = b'--' + boundary

    positions = []
    cursor = 0
    while True:
        pos = body.find(marker, cursor)
        if pos < 0:
            break
        positions.append(pos)
        cursor = pos + len(marker)
    require(positions and positions[0] == 0, 'multipart body does not begin with its boundary')

    parts = []
    for index, pos in enumerate(positions):
        after = pos + len(marker)
        if body[after:after + 2] == b'--':
            break  # closing delimiter
        require(body[after:after + 2] == b'\r\n', 'boundary not followed by CRLF')
        segment_start = after + 2
        next_pos = positions[index + 1] if index + 1 < len(positions) else len(body)
        segment = body[segment_start:next_pos]
        separator = segment.find(b'\r\n\r\n')
        require(separator >= 0, 'part header/body separator missing')
        header_block = segment[:separator].decode('ascii')
        payload = segment[separator + 4:]
        if payload.endswith(b'\r\n'):
            payload = payload[:-2]  # CRLF preceding the next boundary
        headers = {}
        for line in header_block.split('\r\n'):
            if ':' in line:
                key, value = line.split(':', 1)
                headers[key.strip().lower()] = value.strip()
        range_match = CONTENT_RANGE_RE.fullmatch(headers.get('content-range', ''))
        require(range_match is not None, f'part lacks absolute Content-Range: {headers!r}')
        start, last_inclusive, total = (int(value) for value in range_match.groups())
        parts.append({'headers': headers, 'begin': start, 'end': last_inclusive + 1,
                      'total': total, 'data': payload})
    require(parts, 'multipart response contained no parts')
    return parts


def verify_multi_body(parts, specs, raw, label):
    """Check part bytes and reconstruct every legal original request item."""
    size = len(raw)
    for part in parts:
        require(part['total'] == size, f'[{label}] Content-Range total {part["total"]} != {size}')
        require(0 <= part['begin'] < part['end'] <= size,
                f'[{label}] part interval out of bounds {part["begin"]}-{part["end"]}')
        require(part['headers'].get('content-type') == 'application/octet-stream',
                f'[{label}] part Content-Type missing')
        require(part['data'] == raw[part['begin']:part['end']],
                f'[{label}] part bytes do not match source at {part["begin"]}-{part["end"]}')
        require(len(part['data']) == part['end'] - part['begin'], f'[{label}] part length mismatch')

    reconstruction = []
    for token in specs:
        interval = normalize_token(token, size)
        if interval is None:
            reconstruction.append({'spec': token, 'state': 'out-of-range'})
            continue
        begin, end = interval
        containing = [part for part in parts
                      if part['begin'] <= begin and end <= part['end']]
        require(containing,
                f'[{label}] requested {token} ({begin}-{end}) cannot be recovered from '
                f'response intervals {[(p["begin"], p["end"]) for p in parts]}')
        part = containing[0]
        fragment = part['data'][begin - part['begin']:end - part['begin']]
        require(fragment == raw[begin:end],
                f'[{label}] reconstructed fragment differs for original item {token}')
        reconstruction.append({'spec': token, 'requested': [begin, end],
                               'part': [part['begin'], part['end']], 'bytes': end - begin})
    return reconstruction


def multi_request(origin, url, specs, validator=None, timeout=20):
    headers = {'Range': 'bytes=' + ','.join(specs)}
    if validator is not None:
        headers['If-Range'] = validator
    status, reply_headers, body, elapsed = http_call(origin, 'GET', url, headers, timeout=timeout)
    return status, reply_headers, body, elapsed


# --------------------------------------------------------------------------- #
# Acceptance phases
# --------------------------------------------------------------------------- #

def matrix_phase(origin, edition, expect_line, label):
    digest = edition.digest

    status, headers, body, elapsed = multi_request(origin, edition.url, MATRIX_SPECS)
    require(status == 206, f'[{label}] matrix expected 206, got {status}: {body[:200]!r}')
    content_type = headers.get('content-type', '')
    require('multipart/byteranges' in content_type.lower(),
            f'[{label}] expected multipart/byteranges, got {content_type!r}')
    require(headers.get('etag') == f'"{digest}"', f'[{label}] response ETag wrong')
    line = headers.get('x-cape-line')
    require(line == expect_line, f'[{label}] served by line {line!r}, expected {expect_line!r}')
    parts = parse_multipart(body, content_type)
    reconstructed = verify_multi_body(parts, MATRIX_SPECS, edition.raw, label)
    matrix = {
        'status': status, 'latency_ms': round(elapsed, 3), 'line': line,
        'generation': int(headers.get('x-cape-generation', '0')),
        'profile_rev': int(headers.get('x-cape-profile', '0')),
        'content_type': content_type, 'body_bytes': len(body),
        'merged_intervals': [[p['begin'], p['end']] for p in parts],
        'part_count': len(parts), 'reconstruction': reconstructed,
    }

    # Valid strong validator: the discrete set is still served as multipart.
    v_status, v_headers, v_body, v_ms = multi_request(
        origin, edition.url, MATRIX_SPECS, validator=f'"{digest}"')
    require(v_status == 206, f'[{label}] valid If-Range expected 206, got {v_status}')
    v_ctype = v_headers.get('content-type', '')
    require('multipart/byteranges' in v_ctype.lower(), f'[{label}] valid If-Range lost multipart')
    v_parts = parse_multipart(v_body, v_ctype)
    verify_multi_body(v_parts, MATRIX_SPECS, edition.raw, f'{label}/if-range-valid')
    valid_run = {'status': v_status, 'latency_ms': round(v_ms, 3),
                 'line': v_headers.get('x-cape-line'),
                 'generation': int(v_headers.get('x-cape-generation', '0')),
                 'part_count': len(v_parts),
                 'intervals': [[p['begin'], p['end']] for p in v_parts]}

    # Stale/expired strong validator: existing whole-package 200 semantics.
    s_status, s_headers, s_body, s_ms = multi_request(
        origin, edition.url, MATRIX_SPECS, validator=STALE_VALIDATOR)
    require(s_status == 200, f'[{label}] stale If-Range expected 200, got {s_status}')
    s_ctype = s_headers.get('content-type', '').split(';', 1)[0].strip().lower()
    require(s_ctype == 'application/octet-stream',
            f'[{label}] stale If-Range content-type {s_headers.get("content-type")!r}')
    require('multipart' not in s_headers.get('content-type', '').lower(),
            f'[{label}] stale If-Range must not return multipart')
    require(len(s_body) == SIZE and s_body == edition.raw,
            f'[{label}] stale If-Range fallback is not the complete 1 MiB package')
    require(s_headers.get('etag') == f'"{digest}"', f'[{label}] fallback ETag wrong')
    stale_run = {'status': s_status, 'latency_ms': round(s_ms, 3), 'bytes': len(s_body),
                 'line': s_headers.get('x-cape-line'),
                 'generation': int(s_headers.get('x-cape-generation', '0'))}

    # Every item out of bounds -> 416 carrying the original package total.
    oob_specs = ['2000000-2000063', '3000000-3000010']
    o_status, o_headers, o_body, o_ms = multi_request(origin, edition.url, oob_specs)
    require(o_status == 416, f'[{label}] all-out-of-range expected 416, got {o_status}')
    require(o_headers.get('content-range') == f'bytes */{SIZE}',
            f'[{label}] 416 must carry bytes */{SIZE}, got {o_headers.get("content-range")!r}')
    reason = None
    try:
        reason = json.loads(o_body).get('reason')
    except (ValueError, UnicodeDecodeError):
        pass
    oob_run = {'status': o_status, 'reason': reason,
               'content_range': o_headers.get('content-range'), 'latency_ms': round(o_ms, 3)}

    return {'matrix': matrix, 'if_range_valid': valid_run,
            'if_range_stale_full': stale_run, 'all_out_of_range': oob_run}


def publisher_lane(origin, family, number, stop, ready, counts, errors):
    index = 0
    while not stop.is_set():
        name = f'perf-{number}-{index}'
        raw = random.Random(f'{family}:{number}:{index}').randbytes(2048)
        # A bounded retry keeps a single transient SQLite busy/connection
        # spike from dropping one of the six first-publish lanes.
        last_error = None
        for attempt in range(4):
            try:
                status, receipt = publish(origin, family, name, raw, ticket=f'{family}.{name}')
                if status in (200, 201) and receipt.get('digest') == hashlib.sha256(raw).hexdigest():
                    counts[number] += 1
                    ready.set()
                    last_error = None
                    break
                last_error = f'bad response {status}: {str(receipt)[:120]}'
            except Exception as error:  # noqa: BLE001 - reported back to the orchestrator
                last_error = repr(error)
            time.sleep(0.02 * (attempt + 1))
        if last_error is not None:
            errors.append(f'lane {number} item {name}: {last_error}')
            break
        index += 1
        time.sleep(0.005)


def performance_phase(origin, edition, lanes, requests, limit_ms, details):
    family = f'perf-{uuid.uuid4().hex[:10]}'
    stop = threading.Event()
    ready = [threading.Event() for _ in range(lanes)]
    counts = [0] * lanes
    errors = []
    workers = [threading.Thread(target=publisher_lane,
                                args=(origin, family, number, stop, ready[number], counts, errors),
                                daemon=True)
               for number in range(lanes)]
    for worker in workers:
        worker.start()
    require(all(event.wait(8) for event in ready), 'six publish lanes did not complete their first release')
    # Settle into the sustained first-publish burst before the measured
    # window so thread start-up / first-write stalls are not charged to the
    # acceptance samples. The 30 measured requests below are exactly the
    # acceptance set; warm-up requests are not counted.
    time.sleep(0.25)

    host, port = endpoint(origin)
    range_header = {'Range': 'bytes=' + ','.join(PERF_SPECS)}

    def timed_request():
        started = time.monotonic()
        conn = http.client.HTTPConnection(host, port, timeout=15)
        try:
            conn.request('GET', edition.url, headers=range_header)
            reply = conn.getresponse()
            status = reply.status
            content_type = reply.getheader('Content-Type') or ''
            line = reply.getheader('X-Cape-Line')
            body = reply.read()
        finally:
            conn.close()
        return (time.monotonic() - started) * 1000, status, content_type, line, body

    for warm in range(5):
        _ms, status, content_type, _line, body = timed_request()
        require(status == 206 and 'multipart/byteranges' in content_type.lower(),
                f'warm-up request {warm} failed: {status} {body[:120]!r}')

    latencies = []
    records = []
    for index in range(requests):
        elapsed_ms, status, content_type, line, body = timed_request()
        latencies.append(elapsed_ms)

        require(status == 206, f'perf request {index}: expected 206 got {status}: {body[:160]!r}')
        require('multipart/byteranges' in content_type.lower(),
                f'perf request {index}: bad content-type {content_type!r}')
        parts = parse_multipart(body, content_type)
        verify_multi_body(parts, PERF_SPECS, edition.raw, f'perf-{index}')
        for token in PERF_SPECS:
            interval = normalize_token(token, SIZE)
            require(interval is not None and interval[1] - interval[0] <= 64,
                    f'perf segment {token} exceeds 64 bytes')
        records.append({'index': index, 'ms': round(elapsed_ms, 3), 'line': line,
                        'intervals': [[p['begin'], p['end']] for p in parts]})

    stop.set()
    for worker in workers:
        worker.join(timeout=15)
    require(not errors, f'publisher lanes reported errors: {errors[:3]}')
    require(all(not worker.is_alive() for worker in workers), 'publisher lanes did not stop')

    p99 = percentile(latencies, 0.99)
    result = {
        'lanes': lanes, 'requests': requests, 'warmup_requests': 5,
        'segments_per_request': len(PERF_SPECS),
        'max_segment_bytes': 64, 'p99_ms': p99, 'limit_ms': limit_ms,
        'max_ms': round(max(latencies), 3), 'min_ms': round(min(latencies), 3),
        'mean_ms': round(sum(latencies) / len(latencies), 3),
        'lane_publications': sum(counts), 'lane_counts': counts,
        'pass': p99 <= limit_ms,
    }
    if details:
        result['samples'] = records
    require(result['pass'],
            f'six-segment P99 {p99} ms exceeds the {limit_ms} ms budget '
            f'(max {result["max_ms"]} ms)')
    return result


def crossing_phase(origin, edition, paired_generation, pinned_line):
    """Consume one paced multi-part response across a real switch."""
    host, port = endpoint(origin)
    stamps = {}
    box = {}

    conn = http.client.HTTPConnection(host, port, timeout=30)
    stamps['request_start'] = time.monotonic()
    conn.request('GET', edition.url, headers={'Range': 'bytes=' + ','.join(CROSS_SPECS)})
    reply = conn.getresponse()
    stamps['headers_received'] = time.monotonic()
    status = reply.status
    content_type = reply.getheader('Content-Type') or ''
    pinned = {'line': reply.getheader('X-Cape-Line'),
              'generation': int(reply.getheader('X-Cape-Generation') or '0'),
              'profile_rev': int(reply.getheader('X-Cape-Profile') or '0'),
              'etag': reply.getheader('ETag')}
    require(status == 206, f'crossing request expected 206 got {status}')
    require('multipart/byteranges' in content_type.lower(), 'crossing response is not multipart')
    require(pinned['line'] == pinned_line,
            f'crossing pinned line {pinned["line"]!r} != {pinned_line!r}')
    require(pinned['generation'] == paired_generation,
            f'crossing pinned generation {pinned["generation"]} != paired {paired_generation}')
    require(pinned['etag'] == f'"{edition.digest}"', 'crossing ETag is not the calibration version')

    # Pull the first body bytes so the response is unambiguously being consumed.
    first_chunk = reply.read(128)
    stamps['first_body_byte'] = time.monotonic()
    require(first_chunk, 'crossing response delivered no body bytes')

    def switch_during_consumption():
        # Let the paced stream enter its first parts, then perform the real
        # topology change on an independent connection.
        time.sleep(0.30)
        box['switch'] = operate(origin, 'switch', paired_generation)
        box['route_after_switch'] = get_state(origin)['route']
        box['downloads_after_switch'] = get_state(origin)['active_downloads']
        box['switch_completed'] = time.monotonic()

    switcher = threading.Thread(target=switch_during_consumption, daemon=True)
    switcher.start()

    rest = reply.read()
    stamps['body_complete'] = time.monotonic()
    switcher.join(timeout=20)
    conn.close()
    require('switch' in box, 'switch thread did not complete')

    body = first_chunk + rest
    parts = parse_multipart(body, content_type)
    require(len(parts) == len(CROSS_SPECS),
            f'crossing expected {len(CROSS_SPECS)} disjoint parts, got {len(parts)}')
    reconstruction = verify_multi_body(parts, CROSS_SPECS, edition.raw, 'crossing')

    switched = box['switch']
    require(switched['phase'] == 'draining' and switched['active'] != pinned_line,
            f'switch did not move off {pinned_line}: {switched}')
    require(switched['generation'] == paired_generation + 1, 'switch generation did not advance')
    route_after = box['route_after_switch']
    require(route_after['active'] == switched['active']
            and route_after['generation'] == paired_generation + 1,
            'state did not observe the switched route')
    require(box['downloads_after_switch'].get(pinned_line, 0) >= 1,
            'the crossing response was not still counted as in-flight on the pinned line')
    require(stamps['first_body_byte'] < box['switch_completed'] < stamps['body_complete'],
            'the switch did not happen while the multi-part response was being consumed')
    base = stamps['request_start']

    # A brand-new request after the switch must be served by the new line.
    probe_status, probe_headers, probe_body, _ = multi_request(origin, edition.url, ['0-31'])
    require(probe_status == 206 and probe_headers.get('x-cape-line') == switched['active'],
            'post-switch probe did not use the new line')
    # Single-range probe is the classic 206 with a plain octet-stream body.
    require(probe_body == edition.raw[0:32], 'post-switch probe bytes mismatch')

    return {
        'pinned': pinned,
        'switch_response': {key: switched[key] for key in ('phase', 'active', 'generation', 'other')},
        'route_observed_after_switch': {key: route_after[key] for key in
                                        ('phase', 'active', 'generation')},
        'active_downloads_during_crossing': box['downloads_after_switch'],
        'timing_ms': {
            'request_to_headers': round((stamps['headers_received'] - base) * 1000, 3),
            'request_to_first_body_byte': round((stamps['first_body_byte'] - base) * 1000, 3),
            'switch_completed_relative': round((box['switch_completed'] - base) * 1000, 3),
            'body_complete_relative': round((stamps['body_complete'] - base) * 1000, 3),
        },
        'intervals': [[part['begin'], part['end']] for part in parts],
        'reconstruction': reconstruction,
        'post_switch_probe_line': probe_headers.get('x-cape-line'),
        'post_switch_probe_generation': int(probe_headers.get('x-cape-generation', '0')),
    }


def wait_phase(origin, phase, timeout=30):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        route = get_state(origin)['route']
        if route['phase'] == phase:
            return route
        time.sleep(0.05)
    raise RuntimeError(f'route did not reach phase {phase}')


def restore_home(origin, home):
    """Drive another handoff so the stack ends solo on its original line."""
    route = get_state(origin)['route']
    if route['phase'] == 'solo' and route['active'] == home:
        return route
    if route['phase'] == 'draining':
        operate(origin, 'finish', route['generation'])
        route = wait_phase(origin, 'solo')
    require(route['phase'] == 'solo', f'cannot restore home from phase {route["phase"]}')
    pair = operate(origin, 'pair', route['generation'])
    wait_backlog_clear(origin)
    inspect = operate(origin, 'inspect', pair['generation'])
    require(inspect['clear'], f'restore inspection not clear: missing={inspect["missing"]}')
    switched = operate(origin, 'switch', pair['generation'])
    wait_phase(origin, 'draining')
    operate(origin, 'finish', switched['generation'])
    final = wait_phase(origin, 'solo')
    require(final['active'] == home, f'home restored as {final["active"]}, expected {home}')
    return final


# --------------------------------------------------------------------------- #
# Orchestration
# --------------------------------------------------------------------------- #

def run(origin=DEFAULT_ORIGIN, lanes=6, requests=30, p99_limit_ms=100.0, details=False):
    started_at = time.monotonic()
    initial = get_state(origin)['route']
    require(initial['phase'] == 'solo',
            f'multi-range acceptance must start in solo phase (got {initial["phase"]})')
    home = initial['active']
    require(home in ('headland', 'channel'), f'unknown initial line {home}')

    family = f'mr-{uuid.uuid4().hex[:10]}'
    raw = random.Random(20261209).randbytes(SIZE)
    edition = type('Edition', (), {
        'family': family, 'edition': 'cal1m', 'ticket': f'{family}.cal1m',
        'raw': raw, 'url': f'/cape/edition/{family}/cal1m',
        'digest': hashlib.sha256(raw).hexdigest()})()

    status, receipt = publish(origin, family, 'cal1m', raw, ticket=edition.ticket)
    require(status == 201, f'1 MiB calibration publish expected 201 got {status}: {receipt}')
    require(receipt['digest'] == edition.digest and receipt['bytes'] == SIZE,
            'calibration receipt does not match the 1 MiB source')

    report = {'task': 'cape-multirange-acceptance', 'origin': origin, 'size_bytes': SIZE,
              'family': family, 'digest': edition.digest, 'home_line': home,
              'started_unix': time.time()}

    # Phase 1+2: functional matrix + valid/stale validators + all-OOB on the
    # initial (contiguous headland in the standard compose layout) layout.
    report['matrix_initial_line'] = matrix_phase(origin, edition, home, f'layout:{home}')

    # Phase 3: 30 six-segment requests under six concurrent first-publish lanes.
    report['performance'] = performance_phase(
        origin, edition, lanes=lanes, requests=requests, limit_ms=p99_limit_ms, details=details)

    # Phase 4: open dual delivery, wait for the candidate to actually hold the
    # 1 MiB package and every lane object, then inspect with real byte reads.
    generation = get_state(origin)['route']['generation']
    pair = operate(origin, 'pair', generation)
    paired_generation = pair['generation']
    candidate = pair['other']
    wait_backlog_clear(origin)
    inspection = operate(origin, 'inspect', paired_generation)
    require(inspection['clear'],
            f'candidate inspection not clear: missing={inspection["missing"]} '
            f'mismatch={inspection["mismatch"]}')
    require(inspection['side'] == candidate and inspection['volume'] == pair['other_volume'],
            'inspection certificate does not name the paired candidate volume')
    report['pair'] = {'generation': paired_generation, 'active': pair['active'],
                      'candidate': candidate, 'candidate_volume': pair['other_volume'],
                      'inspect_checked': inspection['checked'],
                      'inspect_verified_bytes': inspection['verified_bytes'],
                      'inspect_edge': inspection['edge']}

    # Slow, chunked profile widens the consumption window for the crossing.
    profile = get_state(origin)['profile']
    slow = update_profile(origin, profile['rev'], 1024, 45)
    report['crossing_profile'] = slow

    # Phase 5: one multi-part response spans the real switch home -> candidate.
    report['crossing'] = crossing_phase(origin, edition, paired_generation, home)

    # Restore a fast profile before checking the new (segmented channel in the
    # standard layout) line with the full matrix and validator pair.
    profile = get_state(origin)['profile']
    update_profile(origin, profile['rev'], 16384, 0)
    new_active = get_state(origin)['route']['active']
    report['matrix_candidate_line'] = matrix_phase(
        origin, edition, new_active, f'layout:{new_active}')

    # Finish the draining handoff and restore the original routing line.
    route = get_state(origin)['route']
    if route['phase'] == 'draining':
        operate(origin, 'finish', route['generation'])
        wait_phase(origin, 'solo')
    report['restored_route'] = restore_home(origin, home)

    report['elapsed_ms'] = round((time.monotonic() - started_at) * 1000, 3)
    report['verdict'] = 'PASS'
    return report


def main(argv=None):
    parser = argparse.ArgumentParser(description='CapeSpool discrete multi-range acceptance')
    parser.add_argument('--origin', default=DEFAULT_ORIGIN,
                        help='gateway origin (default: CAPE_ORIGIN or http://switchboard:8080)')
    parser.add_argument('--lanes', type=int, default=6, choices=range(2, 13))
    parser.add_argument('--requests', type=int, default=30)
    parser.add_argument('--p99-limit-ms', type=float, default=100.0)
    parser.add_argument('--details', action='store_true')
    args = parser.parse_args(argv)
    report = run(args.origin, args.lanes, args.requests, args.p99_limit_ms, args.details)
    print(json.dumps(report, ensure_ascii=False, indent=2 if args.details else None,
                     separators=(',', ':') if not args.details else None), flush=True)
    print(f"[multirange] PASS: {args.requests} six-segment requests, "
          f"P99={report['performance']['p99_ms']}ms "
          f"(limit {args.p99_limit_ms}ms), matrices on "
          f"{report['home_line']} and {report['matrix_candidate_line']['matrix']['line']}, "
          f"crossing pinned {report['crossing']['pinned']['line']} gen "
          f"{report['crossing']['pinned']['generation']}", flush=True)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
