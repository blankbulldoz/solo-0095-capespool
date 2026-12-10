from collections import Counter
from threading import RLock

# In-flight download references, keyed by (side, digest).  The gateway is the
# only writer.  Physical retirement consults these counters so an already
# connected stream is never truncated, even when the stream runs on just one
# of the two volumes.
GATE = RLock()
PINNED = Counter()


def acquire(side, key):
    with GATE:
        PINNED[(side, key)] += 1


def release(side, key):
    with GATE:
        PINNED[(side, key)] -= 1
        if PINNED[(side, key)] <= 0:
            del PINNED[(side, key)]


def busy(side, key):
    with GATE:
        return PINNED[(side, key)] > 0
