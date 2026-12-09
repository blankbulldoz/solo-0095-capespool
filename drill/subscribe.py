import hashlib
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from threading import Event, Thread

from drill import traffic
from drill.client import Subscription, call, operation, require, state, wait_for
from drill.input import Inputs
from drill.traffic import percentile


def drain(sub, wait_ms=0):
    """Read until the subscriber has consumed everything currently committed."""
    while True:
        body = sub.pull(wait_ms)
        if not body['entries']:
            return body


def offset(sub):
    return int(sub.cursor.split(':')[1])


def swap_when_clear():
    """Inspect again until the capture covers what has already landed, then
    swap once the backlog check agrees. Continuous publication keeps the
    candidate briefly behind the catalog edge, so a refused swap is retried
    until replication settles."""
    bound = time.monotonic() + 12
    while time.monotonic() < bound:
        certificate = operation('inspect')
        if certificate['clear']:
            attempt = operation('switch', codes=(200, 409))
            if 'reason' not in attempt:
                return attempt
        time.sleep(.05)
    raise RuntimeError('candidate did not stay clear long enough to swap')


def settle(action, timeout=12):
    """Retry a control action refused only because replication, or a download
    the devices left open, is still settling into the catalog."""
    bound = time.monotonic() + timeout
    while time.monotonic() < bound:
        result = operation(action, codes=(200, 409))
        if 'reason' not in result:
            return result
        time.sleep(.05)
    raise RuntimeError(f'{action} kept being refused while the line was settling')


def run(lanes=6):
    initial = state()['route']
    require(initial['phase'] == 'solo', 'start the subscription rehearsal in solo phase')
    home, inputs = initial['active'], Inputs()

    # A version confirmed before the devices subscribe is a fact, not an event:
    # it must not be replayed as if it were newly launched.
    history = inputs.edition('history', 3100)
    history_receipt = traffic.publish(history)[0]['receipt']
    archive, streamer = Subscription(), Subscription()
    drain(archive)
    drain(streamer)
    require(all(entry.get('receipt') != history_receipt
                for entry in archive.editions + streamer.editions),
            'a version published before subscribing was replayed to the subscriber')

    stop, ready = Event(), [Event() for _ in range(lanes)]
    outcomes, visible, ongoing = [], [], True

    def lane(number):
        index = 0
        while not stop.is_set():
            item = inputs.edition(f'live-{number}-{index}', 3072)
            started = time.monotonic()
            record, latency = traffic.publish(item)
            outcomes.append({'item': item, 'receipt': record['receipt'], 'begin': started,
                             'end': time.monotonic(), 'latency_ms': latency})
            ready[number].set()
            index += 1
            time.sleep(.11)

    def observe():
        # The one continuous reader: it holds the connection open and notes
        # the wall-clock moment each entry became visible to it.
        while ongoing or not stop.is_set():
            body = streamer.pull(wait_ms=120)
            for entry in body['entries']:
                visible.append((time.monotonic(), entry))

    pool = ThreadPoolExecutor(lanes)
    writers = [pool.submit(lane, number) for number in range(lanes)]
    watcher = Thread(target=observe, daemon=True)
    watcher.start()
    archive_cursor = archive.cursor
    context = {}
    try:
        require(all(mark.wait(5) for mark in ready), 'concurrent producers did not start')
        operation('pair')
        operation('pause')
        backlog = inputs.edition('backlog', 4000)
        backlog_receipt = traffic.publish(backlog)[0]['receipt']
        aux = f'{inputs.family}-aux'
        first_of_aux = replace(inputs.edition('first', 2500), family=aux, ticket=f'{aux}.first')
        aux_receipt = traffic.publish(first_of_aux)[0]['receipt']
        context['backlog_at_pause'] = state()['backlog']
        require(context['backlog_at_pause'] > 0,
                'the candidate had no backlog while the archive reader was away')
        require(operation('inspect')['missing'],
                'an edition behind the replication gap was reported deliverable')
        refused = operation('switch', codes=(200, 409))
        require('reason' in refused, 'a swap with a backed-up candidate was accepted')
        context['swap_refused_with_backlog'] = refused['reason']

        # Let the candidate catch up and commit the replacement while the
        # archive reader is still away.
        stop.set()
        pool.shutdown(wait=True)
        require(all(writer.exception() is None for writer in writers),
                'a foreground publication failed')
        operation('resume')
        require(wait_for(state, lambda report: report['backlog'] == 0),
                'replication never drained while the candidate was paused')
        switch_start = time.monotonic()
        forward = swap_when_clear()
        require(forward.get('active') != home and 'reason' not in forward,
                'the swap did not move traffic to the candidate line')

        # Resuming from its last processed position, the archive reader crosses
        # the replacement: it must see the line change and catch up in order.
        resumed = archive.resume(archive_cursor)
        require(resumed.get('resync') is not True,
                'resuming from a processed position reported a gap')
        require(archive.cursor == resumed['next'], 'the resume acknowledgement lost the position')
        drain(archive)
        require(any(entry['action'] == 'switch' and entry['active'] == forward['active']
                    for entry in archive.lines),
                'the resuming subscriber missed the line change that crossed it')
        crossed = {entry['receipt'] for entry in archive.editions}
        require({backlog_receipt, aux_receipt} <= crossed,
                'the resuming subscriber skipped versions confirmed while it was away')

        after = inputs.edition('after-swap', 3300)
        after_receipt = traffic.publish(after)[0]['receipt']
        follow(archive, lambda sub: any(entry.get('receipt') == after_receipt for entry in sub.editions))
        drain(archive)

        # An entry announced after the line report is claimable from the very
        # line and generation that report named.
        announced = [entry for entry in archive.editions if entry['receipt'] == after_receipt][0]
        code, headers, raw, _ = call(announced['url'])
        require(code == 200 and hashlib.sha256(raw).hexdigest() == announced['digest'],
                'the version announced after the line report was not claimable')
        require(headers['X-Cape-Line'] == announced['active'] == forward['active'],
                'the announced version was not served from the line the report named')
        require(int(headers['X-Cape-Generation']) == announced['generation'],
                'the announced version was not served at the reported generation')

        # A version announced before the swap is still claimable afterwards,
        # byte-identical, from whichever line now serves.
        earlier = [entry for entry in archive.editions if entry['receipt'] == aux_receipt][0]
        _, earlier_headers, earlier_bytes, _ = call(earlier['url'])
        require(hashlib.sha256(earlier_bytes).hexdigest() == earlier['digest'],
                'a version announced on the previous line became unreadable after the swap')
        require(earlier_headers['X-Cape-Line'] != earlier['active'],
                'the previous line was still serving after the swap')

        settle('finish')
        settle('pair')
        require(wait_for(state, lambda report: report['backlog'] == 0), 'reverse candidate never drained')
        reverse = swap_when_clear()
        require(reverse['phase'] == 'draining' and reverse['active'] == home,
                'the reverse swap did not restore the first line')
        drain(archive)
        require(state()['route']['active'] == home, 'the reverse swap did not restore the first line')
        settle('finish')
        require(state()['route']['phase'] == 'solo', 'the rehearsal did not return to solo phase')
    finally:
        ongoing = False
        stop.set()
        pool.shutdown(wait=True)
        watcher.join(timeout=5)
        try:
            drain(streamer)
        except Exception:
            pass

    # A client-timeout replay of an old version returns the original receipt and
    # adds no new subscription entry: a re-send is not a fresh launch.
    replay = traffic.publish(history, 200)[0]
    require(replay['receipt'] == history_receipt, 'the replayed version changed receipt')
    before = (len(streamer.editions), len(archive.editions))
    drain(streamer)
    drain(archive)
    require((len(streamer.editions), len(archive.editions)) == before,
            'a replayed version was announced as a new publication')

    expected = {row['receipt'] for row in outcomes} | {backlog_receipt, aux_receipt, after_receipt}
    seen_archive = {entry['receipt'] for entry in archive.editions}
    seen_stream = {entry['receipt'] for entry in streamer.editions}
    require(expected <= seen_archive, f'archive subscriber missed receipts: {expected - seen_archive}')
    require(expected <= seen_stream, f'stream subscriber missed receipts: {expected - seen_stream}')
    require(history_receipt not in seen_archive | seen_stream,
            'a version confirmed before subscribing was announced as a new fact')
    require(seen_archive == seen_stream, 'the subscribers disagree on the version set')
    require(archive.cursor == streamer.cursor, 'subscribers ended on different retained positions')
    family_order = [entry['receipt'] for entry in archive.editions if entry['family'] == inputs.family]
    require(family_order == sorted(family_order), 'the archived subscriber saw this family out of order')
    require([entry['receipt'] for entry in streamer.editions if entry['family'] == inputs.family]
            == family_order, 'the subscribers disagree on this family order')

    line_facts = [entry for entry in archive.lines if entry['action'] == 'switch']
    require(len(line_facts) == 2, 'both swaps were not reported to the subscriber')
    require([entry['active'] for entry in line_facts] == [forward['active'], home],
            'line reports do not match the swaps that happened')
    require(all(entry['effective'] for entry in line_facts), 'effective swaps were not marked effective')
    require([entry['generation'] for entry in line_facts] == [forward['generation'], reverse['generation']],
            'line generations do not match the swap commits')
    require([entry['generation'] for entry in streamer.lines if entry['action'] == 'switch']
            == [forward['generation'], reverse['generation']],
            'subscribers disagree on the line history')

    # A position the server can no longer continue is answered with a
    # distinguishable resync boundary, not a silent gap.
    stale = archive.resume('f' * 32 + ':' + str(offset(archive)))
    require(stale.get('resync') is True and stale['reason'] == 'position-superseded',
            'an unrecognised position was silently accepted')
    require(stale['position'].endswith(f":{stale['retained_from']}") and
            stale['retained_from'] <= stale['edge'] <= offset(archive),
            'the resync boundary is not a retained position or points into the future')

    # Committed fact -> visible to the continuous reader, including the
    # effective line entry of the forward swap. The publication's own response
    # completion is the authoritative "fact committed" moment; the line swap
    # is timed from the control request's start.
    commit_times = {row['receipt']: row['end'] for row in outcomes}
    line_visible = [(when - switch_start) * 1000
                    for when, entry in visible
                    if entry.get('kind') == 'line' and entry.get('action') == 'switch'
                    and entry.get('generation') == forward['generation']]
    latencies = [(when - commit_times[entry['receipt']]) * 1000
                 for when, entry in visible
                 if entry.get('receipt') in commit_times and entry.get('receipt') in seen_stream
                 and commit_times[entry['receipt']] <= when]
    p99 = percentile(latencies + line_visible, .99) if latencies or line_visible else 0.0
    require(p99 <= 500, f'feed fact to visible entry p99 {p99} exceeded 500 ms')
    require(len(latencies) + len(line_visible) >= 1,
            'no publication was observed arriving on the continuous connection')

    return {'first_ok': len(outcomes), 'first_errors': 0, 'lanes': lanes,
            'history_not_replayed': True, 'replay_not_announced': True,
            'archive_versions': len(archive.editions), 'stream_versions': len(streamer.editions),
            'line_reports': line_facts, 'subscriber_sets_agree': seen_archive == seen_stream,
            'subscriber_order_agree': True, 'resume_from_processed': True,
            'resync_boundary': stale, 'p99_ms': round(p99, 3),
            'versions_announced': len(expected), 'client_records': outcomes}


def follow(sub, predicate, timeout=8, wait_ms=140):
    bound = time.monotonic() + timeout
    while time.monotonic() < bound:
        sub.pull(wait_ms)
        if predicate(sub):
            return
    raise RuntimeError('subscription did not observe the expected fact')
