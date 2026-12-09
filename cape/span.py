import re
from dataclasses import dataclass

from cape.failures import Rejected

BYTES = re.compile(r'bytes=([0-9]{0,16})-([0-9]{0,16})')


@dataclass(frozen=True)
class Span:
    begin: int
    end: int
    partial: bool


def select(range_header, if_range, key, size):
    if not range_header or (if_range is not None and if_range != f'"{key}"'):
        return Span(0, size, False)
    match = BYTES.fullmatch(range_header)
    if not match:
        return Span(0, size, False)
    first, last = match.groups()
    if first:
        begin = int(first)
        end = min(size, int(last) + 1) if last else size
    else:
        end = size
        begin = max(0, size - int(last or '0'))
    if begin >= end:
        raise Rejected(416, 'range-outside-object', **{'Content-Range': f'bytes */{size}'})
    return Span(begin, end, True)
