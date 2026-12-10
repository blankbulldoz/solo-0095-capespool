import argparse
import json
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from threading import Event, Thread
from urllib.request import urlopen

from drill import client, evidence, traffic
from drill.client import call, require, state
from drill.input import Inputs
from drill.overlap import across_write


WIDTH = 65536          # every staged edition is exactly 64 KiB
MANIFEST = 12          # editions staged for the retirement manifest
LANES = 6              # concurrent first publications


def caught_up():
    return client.wait_for(state, lambda s: s['backlog'] == 0)


def begin_window(name, action, windows):
    start = time.monotonic()
    result = action()
    windows.append({'name': name, 'begin': start, 'end': time.monotonic()})
    return result


def blocked_read(edition, expected=(410, 404)):
    code, _, body, _ = call(edition.url, codes=expected)
    return code, json.loads(body) if body.startswith(b'{') else None


def scenario(lanes):
    overall = client.state()['route']
    require(overall['phase'] == 'solo', 'start the rehearsal in solo phase')
    home = overall['active']
    inputs = Inputs(WIDTH)
    sample = inputs.edition('span', 17003)
    alias = replace(sample, edition='alias', ticket=f'{sample.ticket}.alias')
    long = inputs.edition('ocean', 6 * WIDTH)
    receipts = [traffic.publish(item)[0] for item in (sample, alias, long)]
    first, _ = traffic.publish(sample, 200)
    require(receipts[0]['receipt'] == first['receipt'], 'retry issued a new receipt')
    require(traffic.publish(replace(sample, raw=b'changed'), 409)[0]['reason'] == 'ticket-conflict', 'wrong ticket conflict')
    require(traffic.publish(sample, 409, sample.ticket + '.conflict')[0]['reason'] == 'edition-conflict', 'wrong edition conflict')
    local = traffic.device(sample, 4092, 4111)
    invalid, headers, _, _ = client.call(sample.url, headers={'Range': 'bytes=17003-'}, codes=(416,))
    stale = traffic.device(sample, 4092, 4111, 200, '"stale"')
    require(invalid == 416 and headers['Content-Range'] == 'bytes */17003', 'invalid range total missing')
    _, _, suffix, _ = client.call(sample.url, headers={'Range': 'bytes=-19'}, codes=(206,))
    require(suffix == sample.raw[-19:], 'suffix bytes mismatch')

    # Stage the 12-edition retirement manifest.  One staged edition is byte
    # identical to a live edition that stays in service; another is the one
    # a device is slowly downloading when the retirement is requested.
    staged = [inputs.edition(f'manifest-{n}') for n in range(MANIFEST)]
    # The held edition is published only after the pause, so the candidate
    # cannot already hold it when the boundary is frozen.
    for item in staged:
        if item is not staged[4]:
            receipts.append(traffic.publish(item)[0])
    retired_targets = [staged[0], staged[1], staged[2]]
    shared_victim, slow_victim, retired_victim = retired_targets
    # the shared edition: the retired manifest-2 is byte identical to the
    # twin-live edition that stays in service
    twin = replace(shared_victim, edition='twin-live', ticket=f'{shared_victim.ticket}.twin')
    receipts.append(traffic.publish(twin)[0])
    require(shared_victim.digest == twin.digest, 'shared preconditions differ')

    halt, ready = Event(), [Event() for _ in range(lanes)]
    windows = []
    with ThreadPoolExecutor(lanes + 3) as workers:
        jobs = [workers.submit(traffic.lane, inputs, num, halt, ready) for num in range(lanes)]

        def slow():
            with urlopen(client.ORIGIN + slow_victim.url, timeout=60) as ongoing:
                body = ongoing.read()
                slow_state.update({'len': len(body), 'body': body == slow_victim.raw,
                                   'line': ongoing.headers['X-Cape-Line'],
                                   'generation': int(ongoing.headers['X-Cape-Generation'])})

        slow_state = {}
        try:
            require(all(mark.wait(4) for mark in ready), 'concurrent producers did not start')
            paired = begin_window('pair', lambda: client.operation('pair'), windows)
            paired_generation = paired['generation']
            client.operation('pause')
            # The slow device starts while replication is held: retirement
            # for the held side cannot release anything yet.
            client.settings(4096, 700)
            # Published after the pause: this edition is guaranteed to stay
            # off the candidate volume until replication resumes.
            receipts.append(traffic.publish(staged[4])[0])
            slow_thread = Thread(target=slow)
            slow_thread.start()
            require(client.wait_for(lambda: client.state(), lambda s: s['active_downloads'][home] > 0),
                    'slow download was not accepted')
            windows.append({'name': 'slow-download', 'begin': time.monotonic(), 'end': None})
            client.settings(32768, 0)
            # The boundary-frozen inspection must still see the held object
            # missing and refuse a switch while replication is paused.
            blocked = begin_window('inspect-paused', lambda: client.operation('inspect'), windows)
            require(staged[4].digest in blocked['missing'], 'inspection missed the held object')
            require(client.operation('switch', codes=(409,))['reason'] == 'inspection-required',
                    'failed proof was accepted')
            held = traffic.retire([staged[4]])[0]
            require(held['retired'][0]['physical'][home] in ('pending', 'none'),
                    'paused retirement released an object')
            require(held['retired'][0]['reason'] == 'retired-exclusive', 'exclusive marker wrong')
            # Retire the manifest while replication is paused: the victim,
            # the slowly downloaded edition and the shared-bytes edition.
            retired = traffic.retire([retired_victim, slow_victim, shared_victim])[0]
            require([item['edition'] for item in retired['retired']] ==
                    [retired_victim.edition, slow_victim.edition, shared_victim.edition],
                    'retirement manifest did not cover the staged list')
            require(retired['retired'][2]['reason'] == 'retired-shared', 'shared retirement not flagged')
            require(not retired['replayed'], 'first retirement was reported as a replay')
            require(traffic.retire([staged[5]])[0]['generation'] >= retired['generation'],
                    'a second retirement did not record the control generation')
            # While paused, the not-yet-replicated side still holds nothing:
            # the victim is present on the active volume only.
            probe = evidence.archive(home, [retired_victim.digest])
            require(probe[retired_victim.digest] is None, 'released before anything was reclaimed')
            require(client.state()['backlog'] > 0, 'paused retirement silently dropped backlog')
            # Retired editions cannot be fetched by locator, but their bytes
            # cannot be restored by the original request either.
            require(blocked_read(retired_victim)[0] == 410, 'retired edition still served by locator')
            require(blocked_read(shared_victim)[0] == 410, 'shared retirement still served by locator')
            require(traffic.publish(shared_victim, 409)[0]['reason'] == 'edition-retired',
                    'original ticket restored a retired edition')
            require(traffic.publish(retired_victim, 409,
                                    ticket=retired_victim.ticket + '.new')[0]['reason'] == 'edition-retired',
                    'a new ticket reused a retired locator')
            # The shared live edition is still served by its own locator and
            # by content digest; only the retired twin is gone.
            require(call(twin.url)[2] == twin.raw, 'shared live edition lost its bytes')
            require(call('/cape/bytes/' + twin.digest)[2] == twin.raw, 'shared bytes unreachable by digest')
            require(call(retired_victim.url, codes=(410,))[0] == 410, 'retired locator revived')
            client.operation('resume')
            caught_up()
            cleared = client.wait_for(lambda: client.operation('inspect'),
                                      lambda report: report['clear'], timeout=20)
            # A new retirement request arriving now must be replayed against
            # its original decision, never resurrect the retired edition.
            replay = traffic.retire([retired_victim])[0]
            require(replay['replayed'] and replay['retired'][0]['reason'] == 'retired-exclusive',
                    'retirement replay changed the recorded decision')
            slow_thread.join(timeout=30)
            require(slow_state.get('body') is True and slow_state.get('line') == home,
                    'the connected slow download did not complete on its accepted line')
            # A download accepted before retirement is served in full; one
            # accepted after it is refused.
            for window in windows:
                if window['name'] == 'slow-download':
                    window['end'] = time.monotonic()
            # The forward switch must coincide with a first publication.  A
            # writer keeps publishing across the switch; the switch is only
            # attempted while that writer is provably between requests.
            slow = client.settings(8192, 120)
            tail_start = time.monotonic()
            with urlopen(client.ORIGIN + long.url, timeout=12) as ongoing:
                partial = ongoing.read(8192)
                require(ongoing.headers['X-Cape-Line'] == home and
                        int(ongoing.headers['X-Cape-Profile']) == slow['rev'], 'old transfer not pinned')
                overlap_edition = inputs.edition('switch-overlap', WIDTH)
                began = Event()

                def spanning():
                    began.set()
                    receipt, _ = traffic.publish(overlap_edition)
                    crossings.append(receipt)

                crossings = []
                spinner = Thread(target=spanning)
                spinner.start()
                require(began.wait(4), 'switch-overlap writer did not start')
                switch_begin = time.monotonic()
                result = client.wait_for(lambda: client.operation('switch', codes=(200, 409)),
                                         lambda value: value.get('phase') == 'draining', timeout=20)
                windows.append({'name': 'switch-forward', 'begin': switch_begin, 'end': time.monotonic(),
                                'active': 1, 'crossed_receipt': crossings[0]['receipt']})
                spinner.join(timeout=10)
                require(not spinner.is_alive() and crossings, 'switch-overlap publication did not finish')
                require(result.get('phase') == 'draining', 'switch did not settle')
                receipts.append(crossings[0])
                require(client.operation('finish', codes=(409,))['reason'] == 'previous-line-busy',
                        'finished with an open stream')
                updated, during_reload, reload_span = across_write(
                    inputs.edition('reload-crossing', 12000),
                    lambda: begin_window('reload', lambda: client.settings(16384, 0), windows))
                receipts.append(during_reload)
                away = traffic.device(sample, 4092, 4111, validator=f'"{sample.digest}"')
                require(away['line'] != home and away['profile'] == updated['rev'],
                        'new transfer has stale route/profile')
                old_body = partial + ongoing.read()
                require(old_body == long.raw, 'in-flight transfer lost or mixed bytes')
            long_ms = round((time.monotonic() - tail_start) * 1000, 3)
            require(client.operation('finish', paired_generation, (409,))['reason'] == 'stale-generation',
                    'stale operation got through')
            require(client.wait_for(lambda: client.operation('finish', codes=(200, 409)),
                                    lambda result: result.get('phase') == 'solo', timeout=20)['phase'] == 'solo',
                    'finish did not settle')
            begin_window('pair-back', lambda: client.operation('pair'), windows)
            client.wait_for(lambda: client.operation('inspect'), lambda report: report['clear'], timeout=20)
            begin_window('switch-back',
                         lambda: client.wait_for(lambda: client.operation('switch', codes=(200, 409)),
                                                 lambda result: result.get('phase') == 'draining'),
                         windows)
            require(traffic.device(sample, 4092, 4111)['line'] == home, 'reverse switch did not restore initial line')
            retired_digests = [retired_victim.digest, slow_victim.digest, staged[4].digest, staged[5].digest]
            released = evidence.released_both(retired_digests)
            require(all(released[side][key] is not None for side in released
                        for key in released[side]), 'a released side did not record the reclaim')
            require(all(released[side][key]['state'] in ('removed', 'absent') for side in released
                        for key in released[side]), 'a side did not reach physical release')
            require(all(evidence.archive(side, [shared_victim.digest])[shared_victim.digest] is None
                        for side in ('headland', 'channel')), 'shared bytes were physically released')
            time.sleep(.15)
        finally:
            halt.set()
        traffic_rows = [row for job in jobs for row in job.result()]
    # The rehearsal is still in the drain of the reverse switch, and no
    # writer is running any more.  Once replication has caught up both sides
    # must hold every live byte; the retired manifest digests must be
    # physically absent from both.
    caught_up()
    all_receipts = receipts + [row['receipt'] for row in traffic_rows]
    expected = {}
    for record in all_receipts:
        if record['digest'] not in retired_digests:
            expected[record['digest']] = record['bytes']
    reports = evidence.inventories(expected, absent=retired_digests)
    require(len({row['receipt'] for row in all_receipts}) == len(all_receipts), 'receipt collision')
    require(traffic.publish(sample, 200)[0]['receipt'] == receipts[0]['receipt'],
            'post-switch retry lost original receipt')
    # Logical retirement is visible independently of the physical archive.
    fresh_retired = [row for row in client.state()['retired'] if row['logical']]
    require(len(fresh_retired) >= 3, 'retirement marker not visible in state')
    require(all(row['logically_released'] for row in fresh_retired), 'a retirement was not logically released')
    # Releasing is final: a late delivery carrying an old control serial is
    # refused by the depot's own fence, so the freed slot stays free.
    late = evidence.archive(home, [retired_victim.digest])[retired_victim.digest]
    require(late is not None, 'no release epoch recorded')
    refused = evidence.late_delivery(home, retired_victim, late['epoch'])
    require(refused in ('released', 'fenced'), 'late delivery reoccupied a released slot')
    for window in windows:
        start, end = window['begin'], window['end']
        if end is None:
            continue
        window['active'] = window.get('active', 0) + sum(
            row['begin'] <= end and row['end'] >= start for row in traffic_rows)
        window['completed'] = sum(start <= row['end'] <= end for row in traffic_rows)
        if window['name'] == 'reload':
            require(reload_span[0] < start < end < reload_span[1], 'request did not span profile reload')
            window['active'] += 1
    require(all(any(row['end'] < window['begin'] for row in traffic_rows) and
                any(row['begin'] > window['end'] for row in traffic_rows)
                for window in windows if window['end'] is not None), 'writers did not span all online operations')
    require(sum(window.get('active', 0) for window in windows) > 0, 'no actual request overlap')
    switch_spans = [window for window in windows if window['name'] == 'switch-forward']
    require(switch_spans and switch_spans[0].get('crossed_receipt') is not None,
            'switch did not overlap a first publication')
    latencies = [row['ms'] for row in traffic_rows]
    p99 = traffic.percentile(latencies, .99)
    require(p99 <= 250, f'first publication p99 {p99} exceeded 250 ms')
    return {'first_ok': len(traffic_rows), 'lanes': lanes, 'first_errors': 0, 'first_p99_ms': p99,
            'distinct_receipts': len(all_receipts), 'replay_same_receipt': True, 'intentional_conflicts': 2,
            'reload_crossing_ms': round((reload_span[1] - reload_span[0]) * 1000, 3),
            'long_transfer_ms': long_ms, 'long_bytes_verified': len(old_body),
            'range_local': local, 'range_switched': away, 'full_fallback_ms': stale['millis'],
            'retirement': retired, 'retirement_replay': replay, 'held': held,
            'slow_download': {key: slow_state.get(key) for key in ('len', 'body', 'line', 'generation')},
            'retired_digests': retired_digests, 'shared_digest': twin.digest,
            'late_delivery': refused, 'released': released, 'windows': windows, 'volumes': reports,
            'client_records': traffic_rows}


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description='岬递在线交替演练')
    parser.add_argument('--lanes', type=int, default=LANES, choices=range(2, 13), metavar='2..12')
    parser.add_argument('--workflow', choices=('publish', 'retry', 'ranges', 'pair', 'hold', 'inspect',
                                              'switch', 'drain', 'reload', 'evidence', 'retire'))
    parser.add_argument('--details', action='store_true')
    options = parser.parse_args()
    result = scenario(options.lanes)
    if options.workflow:
        from drill.report import summarize
        result = summarize(options.workflow, result)
    if not options.details:
        result.pop('client_records', None)
    evidence.write(result)
