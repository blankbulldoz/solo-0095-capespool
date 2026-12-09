"""Frozen handover manifests for offline calibration package handover.

A manifest is a fixed version list frozen against one storage volume.  It pins
the exact editions, byte digests, sizes and the volume incarnation captured at
freeze time, so later routing changes can never move the selected bytes.
Missing objects are recorded truthfully from a real read of the target volume;
they stay visible in every offline bundle and in every later status report.
"""
import hashlib
import json
import time

try:
    from itertools import batched
except ImportError:  # Python < 3.12 local verification fallback
    from itertools import islice

    def batched(iterable, size):
        iterator = iter(iterable)
        while batch := tuple(islice(iterator, size)):
            yield batch

from cape import blobkey, catalog, depotclient, journal, route
from cape.config import MAX_BLOB
from cape.failures import Rejected

SIDES = ('headland', 'channel')
MEDIA_TYPE = 'application/x-cape-manifest+json'
BUNDLE_TYPE = 'application/x-cape-bundle'
REASONS = {
    'manifest-missing': 404, 'manifest-item-missing': 404,
    'manifest-side-invalid': 400, 'manifest-empty': 400,
    'manifest-entry-invalid': 400, 'manifest-edition-missing': 404,
    'manifest-volume-changed': 409, 'manifest-object-missing': 409,
    'manifest-range-invalid': 416,
}


def fail(reason, **headers):
    raise Rejected(REASONS[reason], reason, **headers)


def batched_64(keys):
    return batched(keys, 64)


def side(value):
    if value not in SIDES:
        fail('manifest-side-invalid')
    return value


def _entry(raw):
    if not isinstance(raw, dict):
        fail('manifest-entry-invalid')
    family = blobkey.label(raw.get('family'))
    edition = blobkey.label(raw.get('edition'))
    return family, edition


def _canonical(records):
    # Deterministic byte representation: the same version list always hashes
    # to the same manifest id even if the request order changes.
    ordered = [{'family': row['family'], 'edition': row['edition'],
                'digest': row['digest'], 'bytes': row['bytes'],
                'receipt': row['receipt']} for row in sorted(
                   records, key=lambda row: (row['receipt'], row['family'], row['edition']))]
    return json.dumps(ordered, ensure_ascii=False, sort_keys=True, separators=(',', ':')).encode()


def freeze(payload):
    """Create (or return the existing) frozen manifest for a fixed version list."""
    if not isinstance(payload, dict) or not isinstance(payload.get('editions'), list) or not payload['editions']:
        fail('manifest-empty')
    target = side(payload.get('side'))
    requested = sorted({_entry(item) for item in payload['editions']})
    with catalog.open_db() as db:
        rows, seen = [], set()
        for family, edition in requested:
            record = db.execute(
                'SELECT receipt,family,edition,digest,bytes FROM publication WHERE family=? AND edition=?',
                (family, edition)).fetchone()
            if record is None:
                fail('manifest-edition-missing')
            if record['digest'] in seen:
                continue
            seen.add(record['digest'])
            rows.append(dict(record))
        state = route.current(db)
        volume = depotclient.identity(target)
        facts = {}
        for batch in batched_64(sorted(seen)):
            proof = depotclient.proof(target, list(batch))
            if proof['identity']['incarnation'] != volume:
                fail('manifest-volume-changed')
            facts.update(proof['facts'])
        generation = state.generation
    items = []
    for ordinal, row in enumerate(sorted(rows, key=lambda r: (r['receipt'], r['family'], r['edition']))):
        evidence = facts.get(row['digest'])
        present = evidence is not None and evidence == [row['digest'], row['bytes']]
        items.append({'ordinal': ordinal, 'family': row['family'], 'edition': row['edition'],
                      'receipt': row['receipt'], 'digest': row['digest'], 'bytes': row['bytes'],
                      'present': present})
    manifest_id = hashlib.sha256(_canonical(rows) + b'|' + target.encode() + b'|' + volume.encode()).hexdigest()
    missing = [item['digest'] for item in items if not item['present']]
    with catalog.open_db(write=True) as db:
        existing = db.execute('SELECT manifest_id FROM handover WHERE manifest_id=?', (manifest_id,)).fetchone()
        if existing is None:
            db.execute('''INSERT INTO handover(manifest_id,side,volume,created_receipt,item_count,
                present_count,missing_count,digest,recorded) VALUES(?,?,?,?,?,?,?,?,?)''',
                       (manifest_id, target, volume,
                        db.execute('SELECT COALESCE(MAX(receipt),0) FROM publication').fetchone()[0],
                        len(items), len(items) - len(missing), len(missing),
                        hashlib.sha256(_canonical(rows)).hexdigest(), time.time()))
            db.executemany('''INSERT INTO handover_item(manifest_id,ordinal,family,edition,receipt,digest,bytes,present)
                VALUES(?,?,?,?,?,?,?,?)''',
                           [(manifest_id, item['ordinal'], item['family'], item['edition'], item['receipt'],
                             item['digest'], item['bytes'], 1 if item['present'] else 0) for item in items])
        journal.event(db, 'manifest', generation, manifest=manifest_id, side=target, volume=volume,
                      items=len(items), missing=len(missing), reused=existing is not None)
        document = load(db, manifest_id)
    document['frozen_missing'] = missing
    return document


def load(db, manifest_id):
    blobkey.key(manifest_id)
    head = db.execute('SELECT * FROM handover WHERE manifest_id=?', (manifest_id,)).fetchone()
    if head is None:
        fail('manifest-missing')
    items = [dict(row) for row in db.execute(
        'SELECT ordinal,family,edition,receipt,digest,bytes,present FROM handover_item WHERE manifest_id=? ORDER BY ordinal',
        (manifest_id,))]
    for item in items:
        item['present'] = bool(item['present'])
    return {
        'manifest_id': head['manifest_id'], 'side': head['side'], 'volume': head['volume'],
        'created_receipt': head['created_receipt'], 'items': items,
        'item_count': head['item_count'], 'present_count': head['present_count'],
        'missing_count': head['missing_count'], 'manifest_digest': head['digest'],
        'recorded': head['recorded'],
    }


def get(manifest_id):
    with catalog.open_db() as db:
        return load(db, manifest_id)


def locate(manifest_id, digest, begin, end):
    """Resolve one frozen item to one volume read, pinned to the frozen volume."""
    with catalog.open_db() as db:
        document = load(db, manifest_id)
        item = next((row for row in document['items'] if row['digest'] == digest), None)
        if item is None:
            fail('manifest-item-missing')
        if not item['present']:
            fail('manifest-object-missing')
        size = item['bytes']
        if end is None:
            end = size
        if not 0 <= begin <= end <= size:
            fail('manifest-range-invalid', **{'Content-Range': f'bytes */{size}'})
        # An empty span is only valid as the full representation of a zero-byte object.
        if begin == end and not (begin == 0 and size == 0):
            fail('manifest-range-invalid', **{'Content-Range': f'bytes */{size}'})
    if depotclient.identity(document['side']) != document['volume']:
        fail('manifest-volume-changed')
    return document, item, begin, end


def status(manifest_id):
    """Frozen facts plus a fresh real-read, letting retries classify every item."""
    with catalog.open_db() as db:
        document = load(db, manifest_id)
    current_volume = depotclient.identity(document['side'])
    volume_replaced = current_volume != document['volume']
    fresh = {}
    if not volume_replaced:
        for batch in batched_64(sorted(item['digest'] for item in document['items'])):
            fresh.update(depotclient.proof(document['side'], list(batch))['facts'])
    rows = []
    for item in document['items']:
        frozen_present = item['present']
        if volume_replaced:
            state = 'volume-changed'
        elif not frozen_present:
            state = 'missing' if fresh.get(item['digest']) is None else 'recovered'
        else:
            evidence = fresh.get(item['digest'])
            state = 'verified' if evidence == [item['digest'], item['bytes']] else 'corrupt'
        rows.append({'digest': item['digest'], 'family': item['family'], 'edition': item['edition'],
                     'bytes': item['bytes'], 'frozen_present': frozen_present, 'state': state})
    return {'manifest_id': manifest_id, 'side': document['side'], 'frozen_volume': document['volume'],
            'current_volume': current_volume, 'volume_replaced': volume_replaced,
            'manifest_digest': document['manifest_digest'], 'items': rows}


def bundle_records(manifest_id):
    """Yield (tar member name, byte size, loader factory) for an offline bundle.

    The factory returns a fresh iterator of byte chunks, so framing size can be
    computed before any object is read, and streaming can be retried per object.
    """
    with catalog.open_db() as db:
        document = load(db, manifest_id)
    manifest_bytes = json.dumps(document, ensure_ascii=False, sort_keys=True,
                                separators=(',', ':')).encode()
    yield 'manifest.json', len(manifest_bytes), lambda: iter([manifest_bytes])
    for item in document['items']:
        name = f'objects/{item["digest"]}'
        if not item['present']:
            marker = json.dumps({'digest': item['digest'], 'missing': True,
                                 'frozen_volume': document['volume']}).encode()
            yield name + '.missing', len(marker), lambda marker=marker: iter([marker])
            continue

        def chunks(item=item):
            offset = 0
            remaining = item['bytes']
            while remaining:
                step = min(MAX_BLOB, remaining)
                block = depotclient.read(document['side'], document['volume'],
                                         item['digest'], offset, offset + step)
                if len(block) != step:
                    fail('manifest-object-missing')
                yield block
                offset += step
                remaining -= step

        yield name, item['bytes'], chunks
