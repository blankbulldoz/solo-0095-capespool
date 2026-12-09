"""Small compatibility helpers shared across modules."""

try:
    from itertools import batched as _batched
except ImportError:  # Python < 3.12
    from itertools import islice

    def _batched(iterable, size):
        iterator = iter(iterable)
        while True:
            batch = tuple(islice(iterator, size))
            if not batch:
                return
            yield batch


def batched(iterable, size):
    yield from _batched(iterable, size)
