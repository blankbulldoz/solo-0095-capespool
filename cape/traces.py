"""Single-gateway, in-memory transfer traces.

The gateway owns the in-flight download references for one process.  Besides the
aggregate lease counters in :mod:`cape.leases`, this registry keeps a bounded
per-stream record so the rehearsal can observe *mid-stream* profile adoption
while the pinned line / range / validator stay fixed.  It is observability
only: the catalog and lease counters remain the authority for drain decisions.
"""

import threading
import time
from collections import deque


class TransferTraces:
    def __init__(self, recent_limit=24):
        self._lock = threading.Lock()
        self._seq = 0
        self._active = {}
        self._recent = deque(maxlen=recent_limit)

    def open(self, **fields):
        with self._lock:
            self._seq += 1
            trace_id = self._seq
            record = {
                'id': trace_id,
                'tag': fields.pop('tag', ''),
                'locator': fields.pop('locator', ''),
                'line': fields.get('line'),
                'generation': fields.get('generation'),
                'volume': fields.get('volume'),
                'begin': fields.get('begin'),
                'end': fields.get('end'),
                'key': fields.get('key'),
                'pinned_rev': fields.get('pinned_rev'),
                'milestone_bytes': fields.get('milestone_bytes'),
                'segments': 0,
                'bytes': 0,
                'rev_counts': {},
                'profile_steps': [],
                'outcome': 'streaming',
                'active': True,
                '_t0': time.monotonic(),
            }
            self._active[trace_id] = record
            return trace_id

    def segment(self, trace_id, rev, nbytes):
        with self._lock:
            record = self._active.get(trace_id)
            if record is None:
                return
            record['segments'] += 1
            record['bytes'] += nbytes
            record['rev_counts'][str(rev)] = record['rev_counts'].get(str(rev), 0) + 1

    def profile_step(self, trace_id, rev, chunk_bytes, delay_ms, at_bytes):
        with self._lock:
            record = self._active.get(trace_id)
            if record is None:
                return
            record['profile_steps'].append({
                'rev': rev, 'chunk_bytes': chunk_bytes, 'delay_ms': delay_ms,
                'at_bytes': at_bytes,
            })

    def finish(self, trace_id, outcome):
        with self._lock:
            record = self._active.pop(trace_id, None)
            if record is None:
                return None
            record['outcome'] = outcome
            record['active'] = False
            record['duration_ms'] = round((time.monotonic() - record.pop('_t0')) * 1000, 2)
            self._recent.append(dict(record))
            return dict(record)

    def snapshot(self, tag=None):
        with self._lock:
            items = list(self._recent) + [dict(record) for record in self._active.values()]
        if tag:
            items = [item for item in items if item.get('tag') == tag]
        return [{key: value for key, value in item.items() if not key.startswith('_')}
                for item in items[-24:]]


TRACES = TransferTraces()
