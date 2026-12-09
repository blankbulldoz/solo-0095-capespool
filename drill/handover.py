"""Fixed-manifest handover rehearsal.

Exercises the frozen version list against both storage layouts with one shared
edition list: twelve 64 KiB editions, with two deliberately held back from the
segmented side.  The same list is frozen against each volume, bundles are taken
offline and re-verified without any network, and a mid-transfer disconnect is
recovered by re-fetching pinned objects one at a time.
"""
import json
import time

from drill import client, offline
from drill.client import ORIGIN, call, json_call, require, state, wait_for
from drill.input import Inputs

SIZE = 65536
COUNT = 12
HELD = 2


def editions(inputs):
    return [inputs.edition(f'handover-{index:02d}', SIZE, seed=1000 + index) for index in range(COUNT)]


def publish(edition, expected=201):
    return call(edition.url, 'PUT', edition.raw,
                {'Idempotency-Key': edition.ticket}, (expected,))


def freeze(side, editions_list):
    payload = {'side': side, 'editions': [
        {'family': item.family, 'edition': item.edition} for item in editions_list]}
    code, document, ms = json_call('/cape/manifest', 'POST', payload, (201,))
    return document, ms


def object_url(manifest_id, digest, begin=None, end=None):
    query = ''
    if begin is not None or end is not None:
        parts = []
        if begin is not None:
            parts.append(f'begin={begin}')
        if end is not None:
            parts.append(f'end={end}')
        query = '?' + '&'.join(parts)
    return f'/cape/manifest/{manifest_id}/object/{digest}{query}'


def bundle_bytes(manifest_id):
    _, headers, raw, ms = call(f'/cape/bundle/{manifest_id}')
    require(headers['X-Cape-Manifest'] == manifest_id, 'bundle lost manifest identity')
    require(int(headers['Content-Length']) == len(raw), 'bundle framing length mismatch')
    return raw, ms


def scenario():
    initial = state()['route']
    require(initial['phase'] == 'solo', 'start the handover rehearsal in solo phase')
    inputs = Inputs()
    items = editions(inputs)
    held = items[-HELD:]
    ready = items[:-HELD]
    start = time.monotonic()
    for item in ready:
        publish(item)
    generation = state()['route']['generation']

    client.operation('pair')
    # Let the ferry land every edition that existed before the hold.
    wait_for(state, lambda value: value['backlog'] == 0)
    client.operation('pause')
    wait_for(state, lambda value: value['route']['paused'] == 1)
    for item in held:
        publish(item)
    # The hold must actually be in effect: the held objects stay in the
    # backlog and never land on the candidate while replication is paused.
    wait_for(state, lambda value: value['backlog'] == HELD)
    for _ in range(5):
        require(state()['backlog'] == HELD, 'the paused backlog was not stable before the freeze')
        time.sleep(0.05)

    # The same fixed version list is frozen against each layout's volume.
    channel_doc, channel_freeze_ms = freeze('channel', items)
    headland_doc, headland_freeze_ms = freeze('headland', items)
    require(channel_doc['item_count'] == COUNT and headland_doc['item_count'] == COUNT,
            'manifest did not retain the full fixed version list')
    require(channel_doc['missing_count'] == HELD, 'segmented side did not report the two held items')
    require(headland_doc['missing_count'] == 0, 'contiguous side falsely reported missing items')
    channel_missing = {item['digest'] for item in channel_doc['items'] if not item['present']}
    require(channel_missing == {item.digest for item in held},
            'the missing set did not match the truly held back editions')
    require(channel_doc['volume'] != headland_doc['volume'], 'manifests did not pin distinct volumes')

    # Re-freezing the identical list is idempotent and starts within the window.
    again, again_ms = freeze('channel', items)
    require(again['manifest_id'] == channel_doc['manifest_id'], 'manifest id drifted for the same list')
    require(max(channel_freeze_ms, headland_freeze_ms, again_ms) < 5000,
            'manifest freeze did not start delivering within 5 s')

    # Offline bundles: missing markers travel with the package; verify with no network.
    channel_tar, channel_bundle_ms = bundle_bytes(channel_doc['manifest_id'])
    headland_tar, _ = bundle_bytes(headland_doc['manifest_id'])
    require(channel_bundle_ms < 5000, 'bundle did not start delivering within 5 s')
    channel_offline = offline.verify(channel_tar, channel_doc['manifest_id'])
    headland_offline = offline.verify(headland_tar, headland_doc['manifest_id'])
    require(channel_offline['ok'] and len(channel_offline['missing']) == HELD,
            'offline check lost the truthful missing items')
    require(headland_offline['ok'] and headland_offline['verified'] == COUNT,
            'contiguous bundle failed offline verification')
    require({row['digest'] for row in channel_offline['missing']} == {item.digest for item in held},
            'offline missing markers pointed at the wrong editions')
    require(all(row['frozen_volume'] == channel_doc['volume']
                for row in channel_offline['items']), 'offline report lost the source volume')

    # Status before resume: verified, missing and the frozen volume are distinct.
    before = json_call(f"/cape/manifest/status/{channel_doc['manifest_id']}")[1]
    require(before['volume_replaced'] is False, 'fresh manifest already saw a replaced volume')
    states = {row['digest']: row['state'] for row in before['items']}
    require(all(states[item.digest] == 'verified' for item in ready), 'present items were not verified')
    require(all(states[item.digest] == 'missing' for item in held), 'held items were not marked missing')

    # Recover the held items, then the same manifest distinguishes recovered from verified.
    client.operation('resume')
    wait_for(lambda: json_call(f"/cape/manifest/status/{channel_doc['manifest_id']}")[1],
             lambda report: all(row['state'] != 'missing' for row in report['items']))
    after = json_call(f"/cape/manifest/status/{channel_doc['manifest_id']}")[1]
    after_states = {row['digest']: row['state'] for row in after['items']}
    require(all(after_states[item.digest] == 'recovered' for item in held),
            're-fetch could not distinguish recovered items from the original gap')
    require(all(after_states[item.digest] == 'verified' for item in ready),
            'already accepted items lost their verified classification')

    # Mid-transfer disconnect: pin to the frozen volume and fetch object by object.
    sample = ready[0]
    code, headers, first_half, _ = call(object_url(channel_doc['manifest_id'], sample.digest, 0, 1024),
                                        codes=(206,))
    require(headers['X-Cape-Volume'] == channel_doc['volume'], 'pinned fetch escaped the frozen volume')
    require(headers['Content-Range'] == f'bytes 0-1023/{SIZE}', 'pinned range framing wrong')
    code, headers, second_half, _ = call(
        object_url(channel_doc['manifest_id'], sample.digest, 1024, SIZE), codes=(206,))
    require(headers['X-Cape-Volume'] == channel_doc['volume'], 'resumed fetch changed volume')
    require(first_half + second_half == sample.raw, 're-fetched pinned bytes do not reconstruct the edition')
    held_item = held[0]
    blocked = call(object_url(channel_doc['manifest_id'], held_item.digest), codes=(409,))[0]
    require(blocked == 409, 'a frozen-missing object was served despite the gap')

    # A route switch while the delivery continues must not move selected bytes.
    client.wait_for(lambda: client.operation('inspect'), lambda report: report['clear'])
    client.wait_for(lambda: client.operation('switch', codes=(200, 409)),
                    lambda result: result.get('phase') == 'draining')
    switched = state()
    require(switched['route']['active'] == 'channel', 'switch did not move new traffic to the segmented side')
    for item in ready[:3]:
        _, pinned_headers, pinned, _ = call(
            object_url(headland_doc['manifest_id'], item.digest), codes=(200,))
        require(pinned_headers['X-Cape-Line'] == 'headland', 'frozen manifest drifted with the route')
        require(pinned_headers['X-Cape-Volume'] == headland_doc['volume'], 'frozen source volume changed')
        require(pinned == item.raw, 'bytes delivered after switch no longer match the frozen edition')

    # Return the rehearsal to its original route and solo phase, like the baseline drill.
    client.wait_for(lambda: client.operation('finish', codes=(200, 409)),
                    lambda result: result.get('phase') == 'solo')
    client.operation('pair')
    client.wait_for(lambda: client.operation('inspect'), lambda report: report['clear'])
    client.wait_for(lambda: client.operation('switch', codes=(200, 409)),
                    lambda result: result.get('phase') == 'draining')
    client.wait_for(lambda: client.operation('finish', codes=(200, 409)),
                    lambda result: result.get('phase') == 'solo')
    final = state()
    require(final['route']['active'] == initial['active'] and final['route']['phase'] == 'solo',
            'handover rehearsal did not restore the initial routing')
    return {
        'editions': COUNT, 'edition_bytes': SIZE, 'held_missing': HELD,
        'freeze_ms': {'channel': round(channel_freeze_ms, 3),
                      'headland': round(headland_freeze_ms, 3)},
        'bundle_ms': round(channel_bundle_ms, 3),
        'manifests': {'channel': channel_doc['manifest_id'], 'headland': headland_doc['manifest_id']},
        'volumes': {'channel': channel_doc['volume'], 'headland': headland_doc['volume']},
        'offline': {'channel': {key: channel_offline[key] for key in ('verified', 'verified_bytes', 'missing', 'ok')},
                    'headland': {'verified': headland_offline['verified'],
                                 'verified_bytes': headland_offline['verified_bytes'], 'ok': headland_offline['ok']}},
        'recovered': [item.digest for item in held],
        'generation': generation,
        'pinned_after_switch': 3,
        'elapsed_ms': round((time.monotonic() - start) * 1000, 3),
    }


if __name__ == '__main__':
    from drill.evidence import write
    write(scenario())
