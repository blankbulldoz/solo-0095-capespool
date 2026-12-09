"""Reinspection drill: resumable candidate verification on a frozen boundary.

Layout requested by the handoff task:
  * 32 independent 32 KiB contents plus 4 aliases that reuse identical bytes;
  * the first inspection happens while two contents are unavailable on the
    candidate volume, then the originals are backfilled on that same volume;
  * the same volume, the same evidence edge and the same initial cache
    conditions are reused for every run;
  * each inspection is metered independently from issuing ``inspect`` until
    its result returns, counting the logical bytes actually read from the
    candidate objects (operating-system cache hits included);
  * after backfill the same-boundary reinspection reads at most 96 KiB.
"""
import argparse
import json
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from urllib.error import HTTPError

from drill import evidence, traffic
from drill.client import json_call, operation, require, state, wait_for
from drill.evidence import DEPOT_URLS
from drill.input import Inputs

SIZE = 32 * 1024
CONTENTS = 32
ALIASES = 4
READ_BUDGET = 96 * 1024


def depot_call(side, path, method='GET', value=None):
    raw = json.dumps(value).encode() if value is not None else None
    req = urllib.request.Request(DEPOT_URLS[side] + path, data=raw, method=method,
                                 headers={'Content-Type': 'application/json'})
    try:
        with urllib.request.urlopen(req, timeout=10) as reply:
            return json.loads(reply.read())
    except HTTPError as error:
        raise RuntimeError(f'{side}{path} -> {error.status}: {error.read()[:200]!r}') from error


def candidate_loss(side, keys):
    """Remove candidate bytes and retire the matching catalog landing facts."""
    depot_call(side, '/control/evict', 'POST', {'keys': keys})
    return json_call('/cape/control/loss', 'POST', {'side': side, 'keys': keys})[1]


def timed_inspect(edge=None):
    """Issue inspect and meter both the request window and candidate reads."""
    generation = state()['route']['generation']
    start = time.monotonic()
    report = operation('inspect', generation, edge=edge)
    elapsed_ms = round((time.monotonic() - start) * 1000, 3)
    report['elapsed_ms'] = elapsed_ms
    return report


def backlog_zero():
    return state()['backlog'] == 0


def scenario(lanes=6):
    initial = state()['route']
    require(initial['phase'] == 'solo', 'reinspection drill starts in solo phase')
    inputs = Inputs()

    contents = [inputs.edition(f'block-{index}', SIZE, seed=2000 + index) for index in range(CONTENTS)]
    distinct = {item.digest: item for item in contents}
    require(len(distinct) == CONTENTS, 'seed produced duplicate contents')
    aliases = []
    for index in range(ALIASES):
        source = contents[index]
        aliases.append(type(source)(source.family, f'alias-{index}',
                                    f'{inputs.family}.alias-{index}', source.raw))
    # Publish 32 independent contents first, then 4 byte-identical aliases.
    receipts = [traffic.publish(item)[0] for item in contents]
    alias_receipts = [traffic.publish(item)[0] for item in aliases]
    require(len({r['receipt'] for r in receipts + alias_receipts}) == CONTENTS + ALIASES,
            'alias publications must keep their own receipts')
    edge_keys = set(distinct)

    operation('pair')
    wait_for(backlog_zero, lambda done: done)
    # Freeze replication and pin the evidence boundary to the 32+4 data set;
    # later first publications (including the six lanes) live beyond this edge.
    operation('pause')
    frozen_edge = max(r['receipt'] for r in receipts + alias_receipts)
    candidate = state()['route']['other']
    candidate_volume = state()['route']['other_volume']

    # Six lanes of fresh first publications stay successful throughout.
    halt, ready = Event(), [Event() for _ in range(lanes)]
    with ThreadPoolExecutor(lanes) as workers:
        jobs = [workers.submit(traffic.lane, inputs, num, halt, ready) for num in range(lanes)]
        try:
            require(all(mark.wait(4) for mark in ready), 'background publishers did not start')

            # Remove two contents from the candidate volume only; the catalog and
            # active line keep their copies so backfill remains possible. Retry the
            # eviction because the ferry may finish an in-flight batch right after pause.
            unavailable = [contents[7].digest, contents[21].digest]

            def gap_is_open():
                loss = candidate_loss(candidate, unavailable)
                inventory = {obj['digest'] for obj in depot_call(candidate, '/inventory')['objects']}
                return loss, not (set(unavailable) & inventory)

            loss, open_gap = wait_for(gap_is_open, lambda ready: ready, timeout=8)
            require(open_gap, 'the two candidate objects must stay unavailable before inspection')
            require(set(unavailable).isdisjoint(
                {obj['digest'] for obj in depot_call(candidate, '/inventory')['objects']}),
                'eviction did not remove both candidate objects')
            require(state()['route']['clearance'] is None, 'loss must invalidate standing evidence')

            first = timed_inspect(edge=frozen_edge)
            require(not first['clear'], 'inspection should fail while two objects are unavailable')
            require(set(first['missing']) == set(unavailable),
                    'missing set must name exactly the two gaps inside the frozen boundary')
            require(first['edge'] == frozen_edge, 'the first certificate must freeze the boundary')
            require(first['read_bytes'] == first['verified_bytes'],
                    'every standing pass must come from an actual candidate read')
            require(first['rechecked'] == CONTENTS and first['reused'] == 0,
                    'the first inspection reads the whole frozen boundary once')
            full_boundary_bytes = CONTENTS * SIZE
            require(first['read_bytes'] == (CONTENTS - 2) * SIZE,
                    'the two unavailable objects contribute no read bytes; cache hits still count')

            # Switching on the blocked evidence must be refused; the edge stays frozen.
            refused = operation('switch', codes=(409,))
            require(refused['reason'] == 'inspection-required', 'blocked evidence was accepted')

            # Backfill on the original candidate volume through the normal ferry path.
            operation('resume')
            wait_for(backlog_zero, lambda done: done)
            operation('pause')

            second = timed_inspect(edge=frozen_edge)
            require(second['clear'], 'reinspection after backfill must pass')
            require(second['edge'] == frozen_edge == first['edge'],
                    'reinspection must reuse the same evidence edge')
            require(second['volume'] == candidate_volume, 'reinspection must stay on the same volume')
            require(second['reused'] == CONTENTS - 2 and second['rechecked'] == 2,
                    'only the two failed objects are re-read')
            require(second['read_bytes'] <= READ_BUDGET,
                    f'reinspection read {second["read_bytes"]} B, budget is {READ_BUDGET} B')
            require(second['parent'] == first['id'] and second['attempts'] == 2,
                    'the passing certificate must chain to the failed attempt')

            # A new publication past the frozen edge cannot be covered by old evidence.
            late = inputs.edition('beyond-edge', 12288)
            late_receipt = traffic.publish(late)[0]
            require(late_receipt['receipt'] > frozen_edge, 'late publication must follow the edge')
            late_switch = operation('switch', codes=(409,))
            require(late_switch['reason'] == 'candidate-has-backlog',
                    'a post-edge first publication must trigger a safe refusal')
            operation('resume')
            wait_for(backlog_zero, lambda done: done)

            # Swapping in an empty volume voids every previously passing item.
            # Hold replication immediately so the replacement volume is observed empty.
            operation('pause')
            empty = depot_call(candidate, '/control/reset-volume', 'POST')
            new_volume = empty['identity']['incarnation']
            require(new_volume != candidate_volume, 'reset must mint a new volume identity')
            wait_for(lambda: state()['route'],
                     lambda route: route['other_volume'] == new_volume, timeout=8)
            require(state()['route']['clearance'] is None,
                    'old evidence must be invalidated when the candidate volume changes')
            empty_inspection = timed_inspect(edge=frozen_edge)
            require(not empty_inspection['clear'], 'empty volume cannot inherit prior passes')
            require(empty_inspection['reused'] == 0, 'no passing evidence may carry onto a new volume')
            require(set(empty_inspection['missing']) == edge_keys,
                    'every boundary object is missing from the empty replacement volume')

            # Ferry backfills the replacement volume; a fresh full inspection then
            # produces valid evidence and the line switch completes. The six-lane
            # stream keeps creating new objects, so the switch is retried until the
            # ferry is momentarily caught up — switch itself remains the authority.
            operation('resume')
            wait_for(backlog_zero, lambda done: done, timeout=40)
            fresh = timed_inspect(edge=frozen_edge)
            require(fresh['clear'] and fresh['reused'] == 0,
                    'valid evidence after backfill must come from fresh reads')

            def attempt_switch():
                return operation('switch', codes=(200, 409))

            switched = wait_for(attempt_switch,
                                lambda result: result.get('phase') == 'draining', timeout=40)
            require(switched['phase'] == 'draining', 'switch should complete under valid evidence')
            probe = traffic.device(contents[0], 10, 409)
            require(probe['line'] == candidate, 'new downloads must use the candidate line')
            finished = wait_for(lambda: operation('finish', codes=(200, 409)),
                                lambda result: result.get('phase') == 'solo', timeout=40)
            require(finished['phase'] == 'solo', 'drain must return to solo phase')
        finally:
            halt.set()
        lanes_rows = [row for job in jobs for row in job.result()]

    # After the lanes stop, let the ferry settle every remaining publication so
    # the independent two-volume inventory check sees the complete picture.
    wait_for(backlog_zero, lambda done: done, timeout=40)
    expected = {item.digest: len(item.raw) for item in contents}
    expected.update({item.digest: len(item.raw) for item in aliases})
    expected.update({row['receipt']['digest']: row['receipt']['bytes'] for row in lanes_rows})
    expected[late.digest] = len(late.raw)
    volumes = evidence.inventories(expected)
    return {
        'contents': CONTENTS, 'aliases': ALIASES, 'object_bytes': SIZE,
        'first_inspection': {k: first[k] for k in
                             ('id', 'edge', 'missing', 'mismatch', 'checked', 'read_bytes',
                              'verified_bytes', 'reused', 'rechecked', 'attempts', 'elapsed_ms')},
        'reinspection': {k: second[k] for k in
                         ('id', 'parent', 'volume', 'edge', 'missing', 'mismatch', 'checked',
                          'read_bytes', 'verified_bytes', 'reused', 'rechecked', 'attempts', 'elapsed_ms')},
        'empty_volume_inspection': {k: empty_inspection[k] for k in
                                    ('edge', 'missing', 'reused', 'rechecked', 'read_bytes', 'elapsed_ms')},
        'fresh_inspection': {k: fresh[k] for k in
                             ('edge', 'read_bytes', 'verified_bytes', 'reused', 'rechecked', 'elapsed_ms')},
        'full_boundary_bytes': full_boundary_bytes,
        'reinspection_budget_bytes': READ_BUDGET,
        'blocked_switch_refused': True,
        'post_edge_refused': True,
        'old_evidence_voided_on_empty_volume': True,
        'switched_under_valid_evidence': True,
        'background_first_ok': len(lanes_rows),
        'volumes': volumes,
    }


def main():
    parser = argparse.ArgumentParser(description='可续候选核验复核演练')
    parser.add_argument('--lanes', type=int, default=6, choices=range(2, 13), metavar='2..12')
    options = parser.parse_args()
    result = scenario(options.lanes)
    print(json.dumps(result, ensure_ascii=False, indent=2), flush=True)


if __name__ == '__main__':
    main()
