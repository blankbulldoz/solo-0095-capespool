import re
from dataclasses import dataclass

from cape.failures import Rejected

# A single byte-range spec: DIGIT* "-" DIGIT*, with at least one side present.
# The digit bound is far above anything a <= 2 MiB calibration package needs
# and keeps pathological headers bounded.
SPEC = re.compile(r'^([0-9]{0,20})-([0-9]{0,20})$', re.ASCII)
PREFIX = 'bytes='


@dataclass(frozen=True)
class Span:
    begin: int
    end: int
    partial: bool


@dataclass(frozen=True)
class Part:
    """A merged absolute half-open interval [begin, end) carried by one part."""

    begin: int
    end: int


@dataclass(frozen=True)
class Plan:
    # 'full': deliver the whole representation (no Range, stale If-Range or
    #         an unparseable range set, matching the existing contract);
    # 'single': one satisfiable range -> classic 206 + Content-Range;
    # 'multi': two or more requested specs -> 206 multipart/byteranges with
    #          overlap/duplicate clusters merged into absolute Part intervals.
    mode: str
    size: int
    span: Span | None = None
    parts: tuple[Part, ...] = ()
    # Normalized half-open intervals of every raw request spec; None marks a
    # spec that is wholly outside the representation.
    requested: tuple[tuple[int, int] | None, ...] = ()


def _normalize(first: str, last: str, size: int):
    """Map one parsed spec to a clamped half-open interval or None if unsatisfiable."""
    if first:
        begin = int(first)
        if last:
            # RFC 9110 clamps a last-byte-pos at length-1.
            end = min(size, int(last) + 1)
        else:
            end = size
        if begin >= size or end <= begin:
            return None
        return begin, end
    length = int(last)
    if length <= 0:
        return None
    begin = max(0, size - length)
    if begin >= size:
        return None
    return begin, size


def parse_specs(range_header):
    """Return the raw normalized intervals for a byte-range-set header.

    Returns None when the header is not a parseable byte range set; callers
    then fall back to whole-representation semantics.
    """
    header = range_header.strip()
    if not header.startswith(PREFIX):
        return None
    tokens = [token.strip(' \t') for token in header[len(PREFIX):].split(',')]
    intervals = []
    for token in tokens:
        match = SPEC.fullmatch(token)
        if match is None:
            return None
        first, last = match.groups()
        if not first and not last:  # bare "-" is not a valid spec
            return None
        intervals.append((first, last))
    return intervals


def select(range_header, if_range, key, size):
    # A non-matching strong validator (including an expired/stale one) always
    # delivers the complete representation, exactly as before.
    if if_range is not None and if_range != f'"{key}"':
        return Plan('full', size, Span(0, size, False))
    if not range_header:
        return Plan('full', size, Span(0, size, False))

    raw = parse_specs(range_header)
    if raw is None:
        # Unparseable range sets keep the historical whole-package behavior.
        return Plan('full', size, Span(0, size, False))

    requested = tuple(_normalize(first, last, size) for first, last in raw)
    valid = [interval for interval in requested if interval is not None]
    if not valid:
        raise Rejected(416, 'range-outside-object', **{'Content-Range': f'bytes */{size}'})

    if len(raw) == 1:
        begin, end = valid[0]
        return Plan('single', size, Span(begin, end, True), requested=requested)

    # Merge overlapping and duplicate intervals only. Adjacent intervals stay
    # separate so every response part maps transparently to absolute ranges.
    merged = []
    for begin, end in sorted(valid):
        if merged and begin < merged[-1][1]:
            if end > merged[-1][1]:
                merged[-1] = (merged[-1][0], end)
        else:
            merged.append((begin, end))
    return Plan('multi', size, parts=tuple(Part(begin, end) for begin, end in merged),
                requested=requested)
