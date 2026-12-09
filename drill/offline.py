"""Offline verification of a frozen handover bundle.

Runs with no network access: it only reads a tar bundle on disk and rehashes
every member.  A single damaged object is located by manifest ordinal and
digest, and the frozen source volume is reported for every version.
"""
import hashlib
import json

from cape import bundle


def _recompute_manifest_id(document):
    # Mirror cape.manifest.freeze: the id binds the canonical edition list,
    # the target side and the frozen volume incarnation.  Any tampering with
    # those fields changes the recomputed id and is detected fully offline.
    ordered = sorted(document['items'],
                     key=lambda row: (row['receipt'], row['family'], row['edition']))
    canonical = [{'family': row['family'], 'edition': row['edition'],
                  'digest': row['digest'], 'bytes': row['bytes'],
                  'receipt': row['receipt']} for row in ordered]
    raw = json.dumps(canonical, ensure_ascii=False, sort_keys=True,
                     separators=(',', ':')).encode()
    return hashlib.sha256(raw + b'|' + document['side'].encode()
                          + b'|' + document['volume'].encode()).hexdigest()


def verify(tar_bytes, expected_manifest_id=None):
    members = bundle.parse(tar_bytes)
    document = json.loads(members['manifest.json'])
    report = {'manifest_id': document['manifest_id'], 'side': document['side'],
              'frozen_volume': document['volume'], 'items': [], 'ok': True,
              'missing': [], 'corrupt': [], 'verified': 0, 'verified_bytes': 0}
    # The document must be self-consistent (recomputed id matches the stored
    # one) and, when given, match the id handed to the operator out-of-band.
    recomputed = _recompute_manifest_id(document)
    self_consistent = recomputed == document['manifest_id']
    expected_match = expected_manifest_id is None or document['manifest_id'] == expected_manifest_id
    report['manifest_id_ok'] = self_consistent and expected_match
    report['ok'] = report['ok'] and report['manifest_id_ok']
    for item in document['items']:
        object_name = f'objects/{item["digest"]}'
        marker_name = object_name + '.missing'
        result = {'ordinal': item['ordinal'], 'family': item['family'],
                  'edition': item['edition'], 'digest': item['digest'],
                  'bytes': item['bytes'], 'frozen_volume': document['volume']}
        if not item['present']:
            result['state'] = 'missing'
            marker_ok = marker_name in members and json.loads(members[marker_name]).get('missing') is True
            result['marker_ok'] = marker_ok
            report['missing'].append(result)
            report['ok'] = report['ok'] and marker_ok
        else:
            raw = members.get(object_name)
            actual = hashlib.sha256(raw or b'').hexdigest()
            intact = raw is not None and actual == item['digest'] and len(raw) == item['bytes']
            result['state'] = 'verified' if intact else 'corrupt'
            if intact:
                report['verified'] += 1
                report['verified_bytes'] += len(raw)
            else:
                result['actual_digest'] = actual
                result['actual_bytes'] = 0 if raw is None else len(raw)
                report['corrupt'].append(result)
                report['ok'] = False
        report['items'].append(result)
    return report
