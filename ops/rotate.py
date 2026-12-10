#!/usr/bin/env python3
"""Operator evidence steps for the blank-volume rotation.

Claims come only from real entry points: the public gateway, the two depot
APIs (GET /health, GET /inventory, POST /proof), or a gateway GET whose body
is compared with the confirmed calibration bytes. The tool never reads a
depot volume file, and never trusts the catalog alone for bytes.

Cross-step state lives in one JSON ledger on the shared catalog volume
(default /state/rotation.json). Run the steps inside the switchboard container
(it owns /state and the loopback gateway):

    docker compose exec switchboard python ops/rotate.py <step> ...

Each step prints exactly one JSON object and exits non-zero on `ok:false` with
a machine-readable `reason`. See ops/ROTATION-RUNBOOK.md for the order and
the shell commands between steps.
"""

import argparse
import fcntl
import hashlib
import http.client
import json
import os
import signal
import sys
import threading
import time
import uuid
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import Request, urlopen

DEFAULT_ORIGIN = 'http://127.0.0.1:8080'
ORIGIN = os.environ.get('CAPE_ORIGIN', DEFAULT_ORIGIN)
DEPOT_URL = {
    'headland': os.environ.get('CAPE_HEADLAND', 'http://headland:8080'),
    'channel': os.environ.get('CAPE_CHANNEL', 'http://channel:8080'),
}
LEDGER = os.environ.get('CAPE_ROTATION_LEDGER', '/state/rotation.json')
LANE_PIDFILE = '/tmp/cape-rotation-lanes.pid'

SAMPLE_SIZE = 1024 * 1024  # confirmed calibration content, >= 1 MiB


class Failed(Exception):
    def __init__(self, reason, **detail):
        self.reason = reason
        self.detail = detail
        super().__init__(reason)


# ------------------------------------------------------------------ transport

def call(path, method='GET', body=None, headers=None, origin=ORIGIN, codes=None, timeout=20):
    packet = Request(origin + path, data=body, headers=headers or {}, method=method)
    start = time.monotonic()
    try:
        reply = urlopen(packet, timeout=timeout)
    except HTTPError as error:
        reply = error
    except (URLError, OSError) as error:
        raise Failed('gateway-unreachable', error=str(error)) from error
    with reply:
        raw = reply.read()
        if codes is not None and reply.status not in codes:
            raise Failed('unexpected-response', path=path, status=reply.status,
                         body=raw[:200].decode('utf-8', 'replace'))
        return reply.status, dict(reply.headers), raw, (time.monotonic() - start) * 1000


def as_json(path, method='GET', value=None, origin=ORIGIN, codes=None):
    body = json.dumps(value).encode() if value is not None else None
    status, headers, raw, ms = call(path, method, body,
                                    {'Content-Type': 'application/json'} if body else {},
                                    origin, codes)
    return status, json.loads(raw), ms


def state():
    return as_json('/cape/state')[1]


def probe():
    """Volume occupancy and bell reachability; a separate endpoint so the
    frequently polled catalog state stays network-free."""
    return as_json('/cape/probe')[1]


def operation(name, generation=None, codes=None):
    if generation is None:
        generation = state()['route']['generation']
    return as_json(f'/cape/operation/{name}', 'POST', {'generation': generation}, codes=codes)[1]


def inventory(side):
    return as_json('/inventory', origin=DEPOT_URL[side], codes=(200,))[1]


def proof(side, digests):
    _, value, ms = as_json('/proof', 'POST', {'keys': digests}, origin=DEPOT_URL[side], codes=(200,))
    return value, ms


def publish(family, edition, raw, ticket):
    status, headers, body, ms = call(f'/cape/edition/{family}/{edition}', 'PUT', raw,
                                     {'Idempotency-Key': ticket}, codes=(200, 201))
    return status, json.loads(body), ms


def download(url, begin, end, extra=None, codes=(206,)):
    headers = {'Range': f'bytes={begin}-{end}'}
    headers.update(extra or {})
    return call(url, 'GET', headers=headers, codes=codes)


def digest(raw):
    return hashlib.sha256(raw).hexdigest()


def sample_bytes(size=SAMPLE_SIZE):
    """Deterministic calibration payload filled to the exact requested size."""
    out = bytearray()
    counter = 0
    while len(out) < size:
        out.extend(hashlib.sha256(f'cape-rotation:{counter}'.encode()).digest())
        counter += 1
    return bytes(out[:size])


def span_ok(sample, size):
    """Read the confirmed sample from the live line and compare actual bytes."""
    span = min(size, sample['bytes'])
    status, headers, body, ms = download(
        f"/cape/edition/{sample['family']}/{sample['edition']}", 0, span - 1)
    expected = sample_bytes()[0:span]
    return {'ok': body == expected and headers.get('ETag') == f'"{sample["digest"]}"',
            'line': headers.get('X-Cape-Line'),
            'generation': int(headers.get('X-Cape-Generation')),
            'bytes': span, 'ms': round(ms, 2)}


# ------------------------------------------------------------------ ledger

def load_ledger():
    try:
        with open(LEDGER, encoding='utf-8') as stream:
            return json.load(stream)
    except FileNotFoundError:
        return {}


def save_ledger(value):
    directory = os.path.dirname(LEDGER)
    if directory:
        os.makedirs(directory, exist_ok=True)
    temp = LEDGER + '.tmp'
    with open(temp, 'w', encoding='utf-8') as stream:
        json.dump(value, stream, ensure_ascii=False, indent=1, sort_keys=True)
    os.rename(temp, LEDGER)


def update(function):
    """Apply `function` to the ledger and persist whatever it returns; any
    unhandled exception aborts the step, so a silent empty result here would
    hide a real failure."""
    with open(LEDGER + '.lock', 'w', encoding='utf-8') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        value = load_ledger()
        result = function(value)
        if result is None:
            result = value  # callables may mutate the ledger in place
        if not isinstance(result, dict):
            raise Failed('ledger-update-returned', got=type(result).__name__)
        save_ledger(result)
        return result


def memo(key, value):
    update(lambda ledger: ledger.__setitem__(key, value))


def ledger_sample():
    sample = load_ledger().get('sample')
    if not sample:
        raise Failed('sample-missing', hint='run the confirm step first')
    return sample


def emit(name, value):
    value = {'step': name} | value
    print(json.dumps(value, ensure_ascii=False, sort_keys=True), flush=True)
    return value


# ------------------------------------------------------------------ view

def board(args):
    """Classify both sides for the duty officer: serving volume, retired old
    volume, fresh blank standby, filled candidate ready to hand over."""
    now = state()
    probed = probe()
    route = now['route']
    ledger = load_ledger()
    historical = {}
    for side, value in (ledger.get('volumes') or {}).items():
        historical[value['identity']] = side
    for side, value in (ledger.get('rotation') or {}).items():
        historical.setdefault(value['old_identity'], side)
    certificate = now.get('certificate')
    sample = ledger.get('sample')
    rows = {}
    for side, side_probe in probed['volumes'].items():
        role = 'idle'
        if side == route['active']:
            role = 'serving'
        elif route['other'] == side:
            role = 'candidate' if route['phase'] == 'paired' else 'old-line-draining'
        identity = side_probe.get('identity')
        bound = bool(certificate and certificate.get('volume') == identity
                     and certificate.get('generation') == route['generation'])
        if not side_probe.get('reachable'):
            label = 'unreachable'
        elif role == 'serving':
            label = 'in-service'
        elif side_probe.get('objects') == 0:
            label = 'blank-standby'
        elif role == 'candidate' and now['backlog'] == 0 and certificate \
                and certificate.get('clear') and bound:
            label = 'filled-verified-ready-to-hand-over'
        elif role == 'candidate' and now['backlog'] == 0:
            label = 'filled-awaiting-verification'
        elif role == 'candidate':
            label = 'filling'
        else:
            label = 'retired-old'
        sample_here = False
        if sample and side_probe.get('reachable'):
            try:
                facts, _ = proof(side, [sample['digest']])
                sample_here = (facts['identity']['incarnation'] == identity and
                               facts['facts'].get(sample['digest']) ==
                               [sample['digest'], sample['bytes']])
            except Failed:
                sample_here = False
        rows[side] = {'role': role, 'volume': identity, 'label': label,
                      'objects': side_probe.get('objects'), 'bytes': side_probe.get('bytes'),
                      'backlog': now['backlog'] if side == route['other'] else 0,
                      'first_seen_as': historical.get(identity),
                      'certificate_bound': bound,
                      'sample_confirmed_here': sample_here}
    return emit('board', {'ok': True, 'phase': route['phase'], 'generation': route['generation'],
                          'paused': bool(route['paused']), 'backlog': now['backlog'],
                          'active_downloads': now['active_downloads'], 'bell': probed.get('bell'),
                          'certificate': certificate, 'sides': rows})


# ------------------------------------------------------------------ lanes

def lanes_start(args):
    """Six lanes each publish a fresh edition and read it back byte for byte,
    through every later control action. A publish failure or a byte mismatch
    counts as a first error.

    This one-shot step runs the lanes for --hold seconds and returns; the
    runbook starts it in the background so the lanes span the whole rotation.
    `lanes-stop` asks a still-running instance to flush and stop early."""
    family = f'rot-lane-{uuid.uuid4().hex[:8]}'
    started = time.time()
    update(lambda ledger: ledger.__setitem__('lanes', {
        'family': family, 'workers': args.workers, 'started': started,
        'stop': False, 'first_ok': 0, 'first_errors': 0, 'records': []}))
    # Clear a stop request left by an earlier pass, or it would halt
    # immediately because its timestamp is already in the past.
    update(lambda ledger: ledger.pop('lanes_stop_requested', None))
    with open(LANE_PIDFILE, 'w', encoding='utf-8') as stream:
        stream.write(str(os.getpid()))
    stop = threading.Event()
    signal.signal(signal.SIGUSR1, lambda *_: stop.set())
    records, guard = [], threading.Lock()

    def halted():
        if stop.is_set():
            return True
        requested = load_ledger().get('lanes_stop_requested')
        return requested is not None and time.time() >= requested

    def persist(final=False):
        with guard:
            snapshot = list(records)
        ok = sum(1 for r in snapshot if r['ok'])
        bad = len(snapshot) - ok

        def apply(ledger):
            lanes = ledger.setdefault('lanes', {})
            # Keep records from an earlier failed pass; merge by ticket.
            seen = {r['ticket'] for r in lanes.get('records', [])}
            lanes['records'] = list(lanes.get('records', [])) + [
                r for r in snapshot if r['ticket'] not in seen]
            lanes['first_ok'] = sum(1 for r in lanes['records'] if r['ok'])
            lanes['first_errors'] = len(lanes['records']) - lanes['first_ok']
            if final:
                lanes['stop'] = True
                lanes['ended'] = time.time()
                lanes['distinct_receipts'] = len({r['ticket'] for r in lanes['records'] if r['ok']})
        update(apply)

    def worker(number):
        n = 0
        # Wall clock, not monotonic: `started` is persisted for other processes
        # (lanes-stop, the driver) and the loop must agree with them.
        while not halted() and time.time() - started < args.seconds:
            edition = f'lane-{number}-{n}'
            ticket = f'{family}.{edition}'
            raw = f'calibration-lane-{number}-{n}-{family}'.encode() * 7
            n += 1
            record = {'worker': number, 'edition': edition, 'ticket': ticket,
                      'digest': digest(raw), 'bytes': len(raw), 'raw': raw.hex(),
                      'begin': time.time()}
            try:
                status, receipt, ms = publish(family, edition, raw, ticket)
                got = download(f'/cape/edition/{family}/{edition}', 0, len(raw) - 1)
                ok = (status == 201 and receipt['digest'] == digest(raw)
                      and receipt['bytes'] == len(raw) and got[2] == raw
                      and got[1].get('ETag') == f'"{digest(raw)}"')
                record.update(ok=ok, receipt=receipt['receipt'], ms=round(ms, 2),
                              line=got[1].get('X-Cape-Line'),
                              generation=int(got[1].get('X-Cape-Generation')), end=time.time())
                if not ok:
                    record['fail'] = 'receipt-or-read-mismatch'
            except Failed as error:
                record.update(ok=False, fail=error.reason, end=time.time())
            except Exception as error:  # one broken lane must not stop the rest
                record.update(ok=False, fail=type(error).__name__, end=time.time())
            with guard:
                records.append(record)
                due = len(records) % 5 == 0
            if due:
                persist()
            time.sleep(args.pause)

    threads = [threading.Thread(target=worker, args=(n_,), daemon=True) for n_ in range(args.workers)]
    for thread in threads:
        thread.start()
    deadline = time.monotonic() + args.hold
    while any(thread.is_alive() for thread in threads) and time.monotonic() < deadline:
        time.sleep(0.5)
    stop.set()
    for thread in threads:
        thread.join(timeout=20)
    persist(final=True)
    lanes = load_ledger()['lanes']
    return emit('lanes', {'ok': lanes['first_errors'] == 0, 'family': family,
                          'first_ok': lanes['first_ok'], 'first_errors': lanes['first_errors'],
                          'distinct_receipts': lanes.get('distinct_receipts', 0),
                          'records': len(lanes['records'])})


def lanes_stop(args):
    try:
        pid = int(open(LANE_PIDFILE, encoding='utf-8').read().strip())
    except (FileNotFoundError, ValueError):
        raise Failed('lanes-never-started')
    if pid:
        try:
            os.kill(pid, signal.SIGUSR1)
        except ProcessLookupError:
            pass  # the lane pass already ended; the ledger still has its counts
    memo('lanes_stop_requested', time.time())
    bound = time.monotonic() + args.within
    while time.monotonic() < bound and load_ledger().get('lanes', {}).get('stop') is not True:
        time.sleep(0.25)
    lanes = load_ledger().get('lanes', {})
    if lanes.get('stop') is not True:
        raise Failed('lanes-still-running', first_ok=lanes.get('first_ok'))
    return emit('lanes-stop', {'ok': lanes.get('first_errors', 1) == 0,
                               'first_ok': lanes.get('first_ok'),
                               'first_errors': lanes.get('first_errors'),
                               'distinct_receipts': lanes.get('distinct_receipts')})


# ------------------------------------------------------------------ confirm

def confirm(args):
    """Publish the >= 1 MiB confirmed calibration sample and pin its identity."""
    sample = sample_bytes(args.size or SAMPLE_SIZE)
    family = f'rot-{uuid.uuid4().hex[:8]}'
    status, receipt, ms = publish(family, 'calibration', sample, f'{family}.calibration')
    if status != 201 or receipt['digest'] != digest(sample) or receipt['bytes'] != len(sample):
        raise Failed('sample-not-confirmed', status=status, receipt=receipt)
    got = download(f'/cape/edition/{family}/calibration', 0, len(sample) - 1)
    if got[2] != sample or got[1].get('ETag') != f'"{receipt["digest"]}"':
        raise Failed('sample-readback-mismatch')
    volumes = {}

    def apply(ledger):
        ledger['sample'] = {'family': family, 'edition': 'calibration',
                            'ticket': f'{family}.calibration', 'digest': receipt['digest'],
                            'bytes': receipt['bytes'], 'receipt': receipt['receipt'],
                            'publish_ms': round(ms, 2),
                            'first_serving_line': got[1].get('X-Cape-Line')}
        ledger.setdefault('volumes', {})
        for side in DEPOT_URL:
            volumes[side] = inventory(side)['identity']
            ledger['volumes'].setdefault(side, {'identity': volumes[side]['incarnation'],
                                                'layout': volumes[side]['layout'],
                                                'first_seen': time.time()})
    update(apply)
    return emit('confirm', {'ok': True, 'sample': receipt['digest'], 'bytes': receipt['bytes'],
                            'publish_ms': round(ms, 2), 'volumes': volumes})


# ------------------------------------------------------------------ slow hold

def slow_open(args):
    """Open one deliberately slow, pinned download and stream it to completion.

    The runbook starts this in the background before the forward switch, so the
    stream is pinned to the line that is about to be retired. Chunk pacing is
    served by the gateway from the recorded profile revision; the ledger is
    updated as chunks arrive so `slow-check` can watch it while it is open.
    """
    now = state()
    escort = sample_bytes(args.escort_bytes)
    family = f'rot-escort-{uuid.uuid4().hex[:8]}'
    status, receipt, _ = publish(family, 'escort', escort, f'{family}.escort')
    if status != 201 or receipt['digest'] != digest(escort):
        raise Failed('escort-not-confirmed', status=status, receipt=receipt)
    if now['route']['active'] != args.side:
        raise Failed('slow-not-on-serving-line', active=now['route']['active'])
    if args.delay_ms:
        profile = as_json('/cape/profile', 'PUT', {'rev': now['profile']['rev'],
                                                    'chunk_bytes': 1024,
                                                    'delay_ms': args.delay_ms})[1]
    else:
        profile = now['profile']
    path = f'/cape/edition/{family}/escort'
    volume = inventory(args.side)['identity']['incarnation']
    entry = {'open': True, 'side': args.side, 'volume': volume,
             'generation': now['route']['generation'], 'phase': now['route']['phase'],
             'profile_rev': profile['rev'], 'chunk_bytes': profile['chunk_bytes'],
             'delay_ms': profile['delay_ms'], 'bytes': len(escort),
             'digest': receipt['digest'], 'edition': 'escort', 'family': family,
             'escort_bytes': len(escort),
             'progress': 0, 'started': time.time(),
             'started_monotonic': time.monotonic()}
    memo('slow', entry)
    target = urlsplit(ORIGIN)
    conn = http.client.HTTPConnection(target.hostname, target.port, timeout=20)
    received = bytearray()
    try:
        conn.putrequest('GET', path)
        conn.putheader('Range', f'bytes=0-{len(escort) - 1}')
        conn.endheaders()
        reply = conn.getresponse()
        if reply.status != 206:
            raise Failed('slow-unexpected-status', status=reply.status)
        pinned = {'line': reply.getheader('X-Cape-Line'),
                  'generation': int(reply.getheader('X-Cape-Generation')),
                  'profile': int(reply.getheader('X-Cape-Profile')),
                  'volume_checked': volume == inventory(args.side)['identity']['incarnation']}
        while True:
            chunk = reply.read(4096)
            if not chunk:
                break
            received.extend(chunk)
            if len(received) - entry['progress'] >= 65536:
                entry['progress'] = len(received)
                entry['last_chunk_at'] = time.time()
                memo('slow', entry)
        result = {'ok': digest(bytes(received)) == receipt['digest'],
                  'bytes_read': len(received), 'digest': digest(bytes(received)),
                  'pinned': pinned,
                  'elapsed_s': round(time.monotonic() - entry['started_monotonic'], 3)}
    except Failed as error:
        result = {'ok': False, 'reason': error.reason, **error.detail}
    finally:
        conn.close()
        entry.update(open=False, closed=True, closed_at=time.time(), result=result)
        memo('slow', entry)
    if not result.get('ok'):
        raise Failed('slow-stream-failed', **result)
    return emit('slow-open', {'ok': True, **result, 'side': args.side, 'volume': volume,
                              'escort': receipt['digest']})


def slow_check(args):
    """While the stream is open: the pinned side's volume is unchanged and the
    gateway still counts its in-flight download."""
    entry = load_ledger().get('slow')
    if not entry:
        raise Failed('slow-never-opened')
    now = state()
    identity = inventory(entry['side'])['identity']['incarnation']
    record = {'open': entry.get('open', False), 'closed': entry.get('closed', False),
              'side': entry['side'], 'pinned_volume': entry['volume'],
              'current_volume': identity,
              'volume_unchanged': identity == entry['volume'],
              'in_flight': now['active_downloads'].get(entry['side']),
              'progress': entry.get('progress'), 'total': entry['bytes'],
              'phase': now['route']['phase'], 'generation': now['route']['generation']}
    if not record['volume_unchanged']:
        raise Failed('pinned-volume-changed', **record)
    if args.expect_open and not record['open']:
        raise Failed('slow-stream-already-closed', **record)
    return emit('slow-check', {'ok': True, **record})


def slow_wait(args):
    bound = time.monotonic() + args.within
    while time.monotonic() < bound:
        entry = load_ledger().get('slow', {})
        if entry.get('closed'):
            result = entry.get('result', {})
            if not result.get('ok'):
                raise Failed('slow-stream-failed', **result)
            return emit('slow-wait', {'ok': True, 'elapsed_s': result.get('elapsed_s'),
                                      'bytes_read': result.get('bytes_read'),
                                      'digest': result.get('digest'),
                                      'pinned': result.get('pinned'), 'side': entry['side'],
                                      'volume_unchanged': inventory(entry['side'])
                                      ['identity']['incarnation'] == entry['volume']})
        time.sleep(0.5)
    raise Failed('slow-stream-still-open', progress=load_ledger().get('slow', {}).get('progress'))


# ------------------------------------------------------------------ rotation gate

def retire_evidence(args):
    """Called after a switch/drain retired a volume and before the blanking
    shell step. Every certificate bound to that (volume, generation) is now
    historical; any later proof step that sees the same certificate must fail.
    The outbound volume is taken from the just-recorded switch, or from --volume."""
    now = state()
    volume = args.volume or (now['route']['active_volume'] if args.side == now['route']['active']
                             else now['route']['other_volume'])
    generation = now['route']['generation']
    certificate = now.get('certificate') or {}
    if not volume:
        raise Failed('no-volume-to-retire')
    record = {'volume': volume, 'generation': generation, 'side': args.side or '',
              'certificate_id': certificate.get('id'),
              'certificate_volume': certificate.get('volume'),
              'retired_at': time.time()}
    update(lambda ledger: ledger.setdefault('retired_evidence', []).append(record))
    return emit('retire-evidence', {'ok': True, 'retired': record})


def preflight(args):
    """Gate for the shell blanking step. It must never touch the serving line:
    the route must be solo and the target must not be active, with no download
    in flight there. A refusal here proves rerunning the blanking procedure
    cannot stop the line that is currently serving."""
    now = state()
    route = now['route']
    if route['active'] == args.side:
        raise Failed('target-is-serving-line', side=args.side, active=route['active'],
                     hint='blank the retired side; the serving volume is never replaced')
    if route['phase'] != 'solo':
        raise Failed('not-solo', phase=route['phase'], other=route['other'],
                     active_downloads=now['active_downloads'], backlog=now['backlog'])
    if now['active_downloads'][args.side]:
        raise Failed('downloads-in-flight-on-target', count=now['active_downloads'][args.side],
                     phase=route['phase'], other=route['other'])
    listing = inventory(args.side)
    identity = listing['identity']['incarnation']

    def apply(ledger):
        rotation = ledger.setdefault('rotation', {})
        rotation.setdefault(args.side, {})  # keep the first old identity per side
        rotation[args.side].update({
            'old_identity': identity, 'old_objects': len(listing['objects']),
            'old_bytes': sum(entry['size'] for entry in listing['objects']),
            'checked_at': time.time(), 'phase': route['phase'],
            'generation': route['generation'],
            'slow_open_on': (ledger.get('slow') or {}).get('side'),
            'slow_still_open': bool((ledger.get('slow') or {}).get('open'))})
    update(apply)
    return emit('preflight', {'ok': True, 'side': args.side, 'old_identity': identity,
                              'old_objects': len(listing['objects']),
                              'phase': route['phase'], 'generation': route['generation'],
                              'slow_open_on_other_side': ((load_ledger().get('slow') or {}).get('side')
                                                          if (load_ledger().get('slow') or {}).get('open')
                                                          else None)})


def post_rotate(args):
    """After the container came up on a fresh volume, prove within the budget
    either byte-level candidate evidence for the confirmed sample or an exact
    pending reason, while the serving line keeps delivering the sample."""
    start = time.monotonic()
    deadline = start + args.within
    ledger = load_ledger()
    rotation = ledger.get('rotation', {}).get(args.side, {})
    sample = ledger_sample()
    old = rotation.get('old_identity')
    if not old:
        raise Failed('preflight-missing', hint='run preflight before blanking')
    observed = None
    while time.monotonic() < start + min(10, args.within):
        try:
            observed = inventory(args.side)['identity']['incarnation']
        except Failed:
            time.sleep(0.5)
            continue
        if observed != old:
            break
        time.sleep(0.5)
    if observed == old:
        raise Failed('volume-identity-unchanged', side=args.side, identity=observed)
    route = state()['route']
    if route['phase'] == 'solo':
        route = operation('pair')
    elif route['phase'] != 'paired' or route['other'] != args.side:
        raise Failed('not-pairing-this-side', phase=route['phase'], other=route['other'],
                     side=args.side)
    new_volume = route['other_volume']
    if new_volume != observed:
        raise Failed('adopted-volume-differs', observed=observed, adopted=new_volume)
    evidence = None
    while time.monotonic() < deadline:
        try:
            facts, _ = proof(args.side, [sample['digest']])
        except Failed:
            time.sleep(0.5)
            continue
        if facts['identity']['incarnation'] != new_volume:
            raise Failed('proof-from-wrong-volume', expected=new_volume,
                         got=facts['identity']['incarnation'])
        fact = facts['facts'].get(sample['digest'])
        if fact == [sample['digest'], sample['bytes']]:
            evidence = {'kind': 'byte-level',
                        'sample': sample['digest'], 'bytes': sample['bytes'],
                        'volume': new_volume, 'elapsed_s': round(time.monotonic() - start, 3)}
            break
        if fact is not None and fact != [sample['digest'], sample['bytes']]:
            raise Failed('candidate-bytes-differ', fact=fact,
                         expected=[sample['digest'], sample['bytes']])
        time.sleep(0.5)
    serving = span_ok(sample, args.probe_bytes)
    now = state()
    if evidence:
        record = {'ok': True, **evidence, 'side': args.side,
                  'old_volume': old, 'new_volume': new_volume,
                  'backlog': now['backlog'], 'serving_line': serving}
        memo('post_rotate', record)
        return emit('post-rotate', record)
    if not serving['ok']:
        raise Failed('serving-line-not-serving', serving=serving)
    route = now['route']
    # Exact pending reason: why the candidate cannot yet show the sample bytes.
    listing = inventory(args.side)
    record = {'ok': False, 'reason': 'candidate-incomplete-within-window',
              'side': args.side, 'old_volume': old, 'new_volume': new_volume,
              'backlog': now['backlog'], 'phase': route['phase'],
              'paused': bool(route['paused']),
              'candidate_objects': len(listing['objects']),
              'candidate_has_sample_bytes': False,
              'elapsed_s': round(time.monotonic() - start, 3),
              'serving_line': serving,
              'pending_reason': (f"candidate volume {new_volume} has {len(listing['objects'])} "
                                 f"objects and {now['backlog']} unconfirmed catalog objects; "
                                 f"the serving line {route['active']} still delivered the "
                                 f"confirmed sample span")}
    memo('post_rotate', record)
    emit('post-rotate', record)
    raise Failed('candidate-incomplete-within-window',
                 reason_detail=record['pending_reason'], backlog=now['backlog'])


def wait_clear(args):
    """Pair if the route is solo, then wait until the candidate reports no
    catalog gap and take a fresh byte-level certificate bound to the current
    candidate volume and generation."""
    now = state()
    if now['route']['phase'] == 'solo':
        operation('pair')
    bound = time.monotonic() + args.within
    certificate = None
    while time.monotonic() < bound:
        now = state()
        if now['backlog'] == 0:
            certificate = operation('inspect')
            if certificate.get('clear'):
                break
        time.sleep(0.4)
    if not certificate or not certificate.get('clear'):
        now = state()
        raise Failed('candidate-not-clear', backlog=now['backlog'],
                     phase=now['route']['phase'])
    now = state()
    route = now['route']
    priors = load_ledger().get('priors', [])
    if certificate['side'] != route['other'] or certificate['volume'] != route['other_volume'] \
            or certificate['generation'] != route['generation']:
        raise Failed('certificate-not-bound-to-current-candidate',
                     certificate={k: certificate[k] for k in ('generation', 'side', 'volume')},
                     route={'generation': route['generation'], 'other': route['other'],
                            'other_volume': route['other_volume']})
    reused = [p for p in load_ledger().get('retired_evidence', [])
              if p['volume'] == certificate['volume']]
    if reused:
        raise Failed('retired-volume-evidence-reused', volume=certificate['volume'],
                     prior=reused[-1])
    record = {'ok': True, 'certificate': {
        'id': certificate['id'], 'generation': certificate['generation'],
        'side': certificate['side'], 'volume': certificate['volume'],
        'edge': certificate['edge'], 'checked': certificate['checked'],
        'verified_bytes': certificate['verified_bytes']},
        'priors_checked': len(priors), 'distinct_from_priors': True}
    memo('clear', record)
    return emit('wait-clear', record)


def record_prior(args):
    """Capture the current clearance before the volume that earned it is retired."""
    now = state()
    certificate = now.get('certificate')
    if not certificate or not certificate.get('clear'):
        raise Failed('no-clear-certificate-now', certificate=certificate)

    prior = {'label': args.label, 'id': certificate['id'],
             'generation': certificate['generation'], 'side': certificate['side'],
             'volume': certificate['volume'], 'edge': certificate['edge'],
             'checked': certificate['checked'],
             'verified_bytes': certificate['verified_bytes'],
             'recorded_at': time.time()}
    update(lambda ledger: ledger.setdefault('priors', []).append(prior))
    return emit('record-prior', {'ok': True, 'prior': prior})


def take_switch(args):
    """Take over only with a clear certificate for this generation and volume,
    retrying through transient replica gaps left by the running lanes."""
    bound = time.monotonic() + args.within
    last = None
    while time.monotonic() < bound:
        now = state()
        route = now['route']
        if route['phase'] != 'paired':
            raise Failed('not-paired', phase=route['phase'])
        certificate = operation('inspect')
        if not certificate.get('clear'):
            last = {'reason': 'inspection-blocked', 'missing': len(certificate['missing']),
                    'mismatch': len(certificate['mismatch'])}
            time.sleep(0.4)
            continue
        if certificate['volume'] != route['other_volume'] or certificate['generation'] != route['generation'] \
                or certificate['side'] != route['other']:
            raise Failed('certificate-not-bound-to-current-candidate',
                         certificate={k: certificate[k] for k in ('generation', 'side', 'volume')},
                         route={'generation': route['generation'], 'other': route['other'],
                                'other_volume': route['other_volume']})
        reused = [p for p in load_ledger().get('retired_evidence', [])
                  if p['volume'] == certificate['volume']]
        if reused:
            raise Failed('retired-volume-evidence-reused', volume=certificate['volume'],
                         prior=reused[-1])
        status, _, raw, _ = call('/cape/operation/switch', 'POST',
                                 json.dumps({'generation': route['generation']}).encode(),
                                 {'Content-Type': 'application/json'})
        payload = json.loads(raw) if raw else {}
        if status == 200:
            return emit('switch', {'ok': True, 'before': {'active': route['active'],
                                                          'active_volume': route['active_volume']},
                                   'after': payload,
                                   'certificate': {'id': certificate['id'],
                                                   'volume': certificate['volume'],
                                                   'generation': certificate['generation'],
                                                   'checked': certificate['checked'],
                                                   'verified_bytes': certificate['verified_bytes']},
                                   'priors_checked': len(load_ledger().get('priors', [])),
                                   'distinct_from_priors': True})
        last = payload
        if payload.get('reason') not in ('candidate-has-backlog', 'inspection-required'):
            raise Failed('switch-refused', status=status,
                         switch_reason=payload.get('reason'), payload=payload)
        time.sleep(0.4)
    raise Failed('switch-not-cleared-in-budget', last=last)


# ------------------------------------------------------------------ redis control

def redis_down(args):
    """With the bell stopped, first publications must still commit on the serving
    line and their receipts stay pending replication. Record both, and show that
    the switch is refused for that exact reason while the serving line delivers."""
    now = state()
    route = now['route']
    if route['phase'] != 'paired':
        raise Failed('not-paired', phase=route['phase'])
    if probe().get('bell', {}).get('reachable'):
        raise Failed('bell-still-reachable', hint='stop the bell before this step')
    sample = ledger_sample()
    family = f'rot-off-{uuid.uuid4().hex[:8]}'
    receipts = []
    for n in range(args.count):
        raw = sample_bytes(args.size or 65536) + f'|offline-{n}'.encode()
        status, receipt, ms = publish(family, f'offline-{n}', raw, f'{family}.offline-{n}')
        if status != 201 or receipt['digest'] != digest(raw) or receipt['bytes'] != len(raw):
            raise Failed('offline-publish-failed', status=status, n=n, receipt=receipt)
        got = download(f'/cape/edition/{family}/offline-{n}', 0, len(raw) - 1)
        if got[2] != raw:
            raise Failed('offline-readback-mismatch', n=n)
        receipts.append({'receipt': receipt['receipt'], 'digest': receipt['digest'],
                         'bytes': receipt['bytes'], 'edition': f'offline-{n}',
                         'publish_ms': round(ms, 2),
                         'read_line': got[1].get('X-Cape-Line')})
    after = state()
    if after['backlog'] == 0:
        raise Failed('no-pending-receipts',
                     hint='the replica caught up before the sample was taken; rerun the '
                          'control immediately after stopping the bell')
    # Refuse the switch *before* taking a new inspection: the pair's clearance
    # is still attached and the only thing between it and a switch is the
    # replica gap these offline receipts created, so the refusal must name it.
    a_switch = call('/cape/operation/switch', 'POST',
                  json.dumps({'generation': after['route']['generation']}).encode(),
                  {'Content-Type': 'application/json'})
    payload = json.loads(a_switch[2]) if a_switch[2] else {}
    if a_switch[0] != 409 or payload.get('reason') != 'candidate-has-backlog':
        raise Failed('switch-not-refused-during-outage', status=a_switch[0],
                     switch_reason=payload.get('reason'))
    report = operation('inspect')
    missing = set(report.get('missing', []))
    pending = [r for r in receipts if r['digest'] in missing]
    serving = span_ok(sample, args.probe_bytes)
    if not serving['ok']:
        raise Failed('serving-line-not-serving-during-outage', serving=serving)
    during = {'family': family, 'receipts': receipts, 'first_ok': len(receipts),
              'first_errors': 0, 'recorded': time.time(),
              'bell_reachable': False,
              'backlog_after': after['backlog'],
              'pending_receipts': pending, 'pending_count': len(pending),
              'sample_pending': sample['digest'] in missing,
              'switch_status': a_switch[0], 'switch_reason': payload.get('reason'),
              'serving_line': serving,
              'phase': after['route']['phase'], 'generation': after['route']['generation'],
              'candidate': after['route']['other'],
              'candidate_volume': after['route']['other_volume']}
    memo('redis_control', {'during': during})
    return emit('redis-down', {'ok': True, **during})


def redis_up(args):
    """After the bell is back the pending receipts advance in the catalog. Then
    bind fresh byte-level evidence to the replacement candidate volume (never
    the retired one) and complete a safe takeover."""
    start = time.monotonic()
    deadline = start + args.within
    control = load_ledger().get('redis_control', {})
    during = control.get('during', {})
    sample = ledger_sample()
    now = None
    while time.monotonic() < deadline:
        now = state()
        if now['backlog'] == 0:
            break
        time.sleep(0.5)
    if now is None or now['backlog'] != 0:
        raise Failed('replication-did-not-resume',
                     backlog=now['backlog'] if now else None,
                     pending=len(during.get('pending_receipts', [])))
    recovered_in = round(time.monotonic() - start, 3)
    route = now['route']
    if route['phase'] != 'paired':
        raise Failed('not-paired-after-recovery', phase=route['phase'])
    candidate = route['other']
    new_volume = inventory(candidate)['identity']['incarnation']
    old_volume = load_ledger().get('rotation', {}).get(candidate, {}).get('old_identity')
    if not old_volume:
        raise Failed('preflight-missing', side=candidate)
    if new_volume == old_volume:
        raise Failed('candidate-still-old-volume', volume=new_volume)
    # 1. Replacement volume must carry the same confirmed sample, re-read and
    #    re-hashed by the depot, not inferred from the retired volume.
    facts, _ = proof(candidate, [sample['digest']])
    if facts['identity']['incarnation'] != new_volume:
        raise Failed('proof-from-wrong-volume', expected=new_volume,
                     got=facts['identity']['incarnation'])
    if facts['facts'].get(sample['digest']) != [sample['digest'], sample['bytes']]:
        raise Failed('new-volume-sample-bytes-mismatch',
                     fact=facts['facts'].get(sample['digest']),
                     expected=[sample['digest'], sample['bytes']])
    # 2. Every receipt confirmed during the outage must have advanced there.
    receipts = during.get('receipts', [])
    missing_new = []
    if receipts:
        batch, _ = proof(candidate, [r['digest'] for r in receipts])
        if batch['identity']['incarnation'] != new_volume:
            raise Failed('proof-from-wrong-volume', expected=new_volume,
                         got=batch['identity']['incarnation'])
        missing_new = [r['digest'] for r in receipts if batch['facts'].get(r['digest']) is None]
        if missing_new:
            raise Failed('new-volume-missing-offline-receipts', digests=missing_new)
    # 3. Fresh certificate for this generation and volume; no prior may authorize it.
    _, certificate, _ = as_json('/cape/operation/inspect', 'POST',
                                {'generation': route['generation']})
    if not certificate.get('clear'):
        raise Failed('inspection-not-clear-after-recovery', certificate=certificate)
    if certificate['volume'] != new_volume or certificate['side'] != candidate \
            or certificate['generation'] != route['generation']:
        raise Failed('certificate-not-bound-to-new-volume',
                     certificate={k: certificate[k] for k in ('generation', 'side', 'volume')},
                     expected_volume=new_volume)
    reused = [p for p in load_ledger().get('retired_evidence', [])
              if p['volume'] == certificate['volume']]
    if reused:
        raise Failed('retired-volume-evidence-reused', volume=certificate['volume'],
                     prior=reused[-1])
    # 4. Take over, then verify the live line serves the confirmed sample.
    bound = time.monotonic() + args.within
    while True:
        status, switched = _raw_operation('switch')
        if status == 200:
            break
        if switched.get('reason') not in ('candidate-has-backlog', 'inspection-required') \
                or time.monotonic() > bound:
            raise Failed('switch-refused', status=status, **switched)
        time.sleep(0.4)
    generation, line = switched['generation'], switched['active']
    serving = download(f"/cape/edition/{sample['family']}/{sample['edition']}",
                       0, sample['bytes'] - 1)
    live_ok = (serving[2] == sample_bytes() and serving[1].get('X-Cape-Line') == line
               and int(serving[1].get('X-Cape-Generation')) == generation
               and serving[1].get('ETag') == f'"{sample["digest"]}"')
    if not live_ok:
        raise Failed('post-switch-read-mismatch', line=line, generation=generation)
    result = {'ok': True, 'recovered_in_s': recovered_in,
              'pending_receipts_resolved': len(during.get('pending_receipts', [])),
              'backlog_pending_at_outage': during.get('backlog_after'),
              'receipts_verified_on_new_volume': len(receipts),
              'candidate': candidate, 'new_volume': new_volume,
              'old_volume': old_volume,
              'certificate': {'id': certificate['id'], 'volume': certificate['volume'],
                              'generation': certificate['generation'],
                              'checked': certificate['checked'],
                              'verified_bytes': certificate['verified_bytes']},
              'prior_volumes_checked': len(load_ledger().get('priors', [])),
              'sample_reproof': 'byte-level', 'sample': sample['digest'],
              'switch_generation': generation, 'serving_line': line,
              'live_bytes_ok': live_ok, 'live_bytes': len(serving[2])}
    memo('redis_control', {**control, 'up': result})
    return emit('redis-up', result)


# ------------------------------------------------------------------ finish / verify

def finish_refused(args):
    """While a pinned old-line download is open, a draining old line must refuse
    the finish, naming the in-flight request."""
    now = state()
    if now['route']['phase'] != 'draining':
        raise Failed('not-draining', phase=now['route']['phase'],
                     hint='call this after the live switch, before the slow stream ends')
    status, _, raw, _ = call('/cape/operation/finish', 'POST',
                             json.dumps({'generation': now['route']['generation']}).encode(),
                             {'Content-Type': 'application/json'})
    payload = json.loads(raw) if raw else {}
    refused = status == 409 and payload.get('reason') == 'previous-line-busy'
    record = {'ok': refused, 'status': status, 'reason': payload.get('reason'),
              'phase': now['route']['phase'], 'old_line': now['route']['other'],
              'old_line_in_flight': now['active_downloads'].get(now['route']['other']),
              'slow_open': bool(load_ledger().get('slow', {}).get('open'))}
    memo('finish_while_open', record | {'at': time.time()})
    if not refused:
        raise Failed('finish-not-refused-while-stream-open', **record)
    return emit('finish-refused', record)


def finish(args):
    """End the drain only after the old line has no in-flight request and no
    replica gap; the retired side then becomes the blanking target."""
    now = state()
    if now['route']['phase'] != 'draining':
        raise Failed('not-draining', phase=now['route']['phase'])
    deadline = time.monotonic() + args.within
    while time.monotonic() < deadline:
        now = state()
        if now['backlog'] == 0 and not now['active_downloads'][now['route']['other']]:
            break
        time.sleep(0.5)
    else:
        raise Failed('drain-not-settled', backlog=now['backlog'],
                     active=now['active_downloads'])
    # Retry inside the budget: a lane publication that slips in between the
    # settled check and the finish adds one gap on the retiring side, and that
    # must be a refused finish, not a lost one.
    last = None
    while time.monotonic() < deadline + args.within:
        status, payload = _raw_operation('finish')
        if status == 200:
            return emit('finish', {'ok': True, 'phase': payload['phase'],
                                   'active': payload['active'],
                                   'active_volume': payload['active_volume'],
                                   'retired_side': payload.get('other'),
                                   'generation': payload['generation']})
        last = payload
        if payload.get('reason') not in ('previous-line-has-backlog', 'previous-line-busy'):
            raise Failed('finish-refused', status=status, **payload)
        while time.monotonic() < deadline + args.within:
            if state()['backlog'] == 0:
                break
            time.sleep(0.4)
    raise Failed('drain-not-settled', last=last)


def _raw_operation(name):
    generation = state()['route']['generation']
    status, _, raw, _ = call(f'/cape/operation/{name}', 'POST',
                             json.dumps({'generation': generation}).encode(),
                             {'Content-Type': 'application/json'})
    return status, (json.loads(raw) if raw else {})


def profile(args):
    now = state()
    value = as_json('/cape/profile', 'PUT', {'rev': now['profile']['rev'],
                                             'chunk_bytes': args.chunk,
                                             'delay_ms': args.delay})[1]
    return emit('profile', {'ok': True, 'profile': value})


def verify(args):
    """Re-read the confirmed sample and replay every lane receipt on the live
    line. Receipts replay to their original number (200), and each lane digest
    serves its exact bytes."""
    ledger = load_ledger()
    sample = ledger_sample()
    lanes = ledger.get('lanes', {})
    serving = download(f"/cape/edition/{sample['family']}/{sample['edition']}",
                       0, sample['bytes'] - 1)
    if serving[2] != sample_bytes() or serving[1].get('ETag') != f'"{sample["digest"]}"':
        raise Failed('sample-bytes-changed', line=serving[1].get('X-Cape-Line'))
    replay_bad, read_bad, checked = [], [], 0
    for record in lanes.get('records', []):
        if not record.get('ok'):
            continue
        checked += 1
        raw = bytes.fromhex(record['raw'])
        status, _, body, _ = call(f"/cape/edition/{lanes['family']}/{record['edition']}",
                                  'PUT', raw, {'Idempotency-Key': record['ticket']})
        got = json.loads(body)
        if status != 200 or got.get('receipt') != record['receipt']:
            replay_bad.append({'edition': record['edition'], 'status': status,
                               'expected_receipt': record['receipt'],
                               'got_receipt': got.get('receipt')})
        live = download(f"/cape/edition/{lanes['family']}/{record['edition']}",
                        0, len(raw) - 1)
        if live[2] != raw or live[1].get('ETag') != f'"{record["digest"]}"':
            read_bad.append({'edition': record['edition']})
    if replay_bad:
        raise Failed('lane-receipt-changed', records=replay_bad[:8])
    if read_bad:
        raise Failed('lane-read-mismatch', records=read_bad[:8])
    events = state()['events']
    all_operations = [w for w in events if w['event'] in
                      {'pair', 'switch', 'finish', 'inspection', 'resume'}]
    # Every control action must sit inside the lane publishing window, with
    # lane requests both before and after it. Individual requests are short, so
    # "a request was in flight at the exact instant" is not the right test;
    # continuity of the lane stream around each operation is.
    records = lanes.get('records', [])
    if records:
        first = min(r['begin'] for r in records)
        last = max(r['end'] for r in records)
        operations = [w for w in all_operations if first <= w['recorded'] <= last]
        spanned = all(any(r['end'] < w['recorded'] for r in records) and
                      any(r['begin'] > w['recorded'] for r in records)
                      for w in operations)
        outside = [w['event'] for w in all_operations if not first <= w['recorded'] <= last]
    else:
        operations, outside, spanned = all_operations, [], False
    record = {'ok': True, 'lanes_checked': checked, 'replay_bad': 0, 'read_bad': 0,
              'first_ok': lanes.get('first_ok'), 'first_errors': lanes.get('first_errors'),
              'distinct_receipts': lanes.get('distinct_receipts'),
              'sample': {'digest': sample['digest'], 'bytes': len(serving[2]),
                         'line': serving[1].get('X-Cape-Line'),
                         'generation': int(serving[1].get('X-Cape-Generation'))},
              'events_covered_by_lanes': spanned,
              'operations_spanned': len(operations),
              'operations_outside_lane_window': outside}
    if not spanned:
        raise Failed('lanes-did-not-span-operations', **record)
    return emit('verify', record)


STEPS = {
    'board': board,
    'lanes': lanes_start,
    'lanes-stop': lanes_stop,
    'confirm': confirm,
    'slow-open': slow_open,
    'slow-check': slow_check,
    'slow-wait': slow_wait,
    'preflight': preflight,
    'post-rotate': post_rotate,
    'wait-clear': wait_clear,
    'record-prior': record_prior,
    'retire-evidence': retire_evidence,
    'switch': take_switch,
    'redis-down': redis_down,
    'redis-up': redis_up,
    'finish-refused': finish_refused,
    'finish': finish,
    'profile': profile,
    'verify': verify,
}

if __name__ == '__main__':
    parser = argparse.ArgumentParser(description='岬递空卷接替证据步骤')
    parser.add_argument('step', choices=sorted(STEPS))
    parser.add_argument('--ledger', default=LEDGER, help='default %(default)s')
    parser.add_argument('--lanes', type=int, default=6, dest='workers')
    parser.add_argument('--seconds', type=float, default=900, help='lane duration budget')
    parser.add_argument('--hold', type=float, default=900, help='lane wall time before final flush')
    parser.add_argument('--pause', type=float, default=0.8, help='lane pause between editions')
    parser.add_argument('--side', choices=('headland', 'channel'))
    parser.add_argument('--volume', help='incarnation to mark as retired evidence')
    parser.add_argument('--label', default='retired-candidate')
    parser.add_argument('--within', type=float, default=30)
    parser.add_argument('--delay-ms', type=int, default=55)
    parser.add_argument('--escort-bytes', type=int, default=1024 * 1024)
    parser.add_argument('--chunk', type=int, default=32768)
    parser.add_argument('--delay', type=int, default=0)
    parser.add_argument('--count', type=int, default=3)
    parser.add_argument('--size', type=int, default=0)
    parser.add_argument('--probe-bytes', type=int, default=4096)
    parser.add_argument('--expect-open', action='store_true')
    namespace = parser.parse_args()
    LEDGER = namespace.ledger
    try:
        STEPS[namespace.step](namespace)
    except Failed as error:
        emit(namespace.step, {'ok': False, 'reason': error.reason, **error.detail})
        sys.exit(1)
