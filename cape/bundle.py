"""Deterministic uncompressed tar framing for offline handover bundles.

The archive always starts with ``manifest.json``; present objects follow as
``objects/<sha256>`` and missing ones as ``objects/<sha256>.missing`` markers.
Members are emitted one at a time so a large bundle never has to fit in memory,
and a dropped connection can be recovered by re-fetching individual objects
from the frozen manifest instead of rebuilding the whole archive.
"""
import io
import tarfile

from cape import manifest


def _header(name, size):
    info = tarfile.TarInfo(name)
    info.size = size
    info.mtime = 0
    info.mode = 0o444
    info.uid = info.gid = 0
    info.uname = info.gname = ''
    return info.tobuf(tarfile.USTAR_FORMAT)


def _pad(size):
    remainder = size % tarfile.BLOCKSIZE
    return b'\0' * (tarfile.BLOCKSIZE - remainder) if remainder else b''


def content_length(manifest_id):
    """Total framed tar length, including terminating zero blocks."""
    total = tarfile.BLOCKSIZE * 2
    for _, size, _ in manifest.bundle_records(manifest_id):
        total += tarfile.BLOCKSIZE + size + len(_pad(size))
    return total


def stream(manifest_id):
    def producer():
        for name, size, loader in manifest.bundle_records(manifest_id):
            yield _header(name, size)
            for chunk in loader():
                yield chunk
            padding = _pad(size)
            if padding:
                yield padding
        yield b'\0' * (tarfile.BLOCKSIZE * 2)
    return producer


def parse(raw):
    """Read a bundle back into {member_name: bytes} (used by the offline drill)."""
    with tarfile.open(fileobj=io.BytesIO(raw), mode='r:') as archive:
        return {member.name: archive.extractfile(member).read()
                for member in archive.getmembers() if member.isfile()}
