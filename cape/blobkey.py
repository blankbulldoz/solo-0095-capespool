import hashlib
import re

from cape.failures import Rejected

LABEL = re.compile(r'[a-zA-Z0-9][a-zA-Z0-9_-]{0,47}', re.ASCII)
HASH = re.compile(r'[a-f0-9]{64}', re.ASCII)
TOKEN = re.compile(r'[a-zA-Z0-9][a-zA-Z0-9_.:-]{0,95}', re.ASCII)


def label(value):
    if not isinstance(value, str) or not LABEL.fullmatch(value):
        raise Rejected(400, 'invalid-label')
    return value


def token(value):
    if not isinstance(value, str) or not TOKEN.fullmatch(value):
        raise Rejected(400, 'invalid-ticket')
    return value


def key(value):
    if not isinstance(value, str) or not HASH.fullmatch(value):
        raise Rejected(400, 'invalid-digest')
    return value


def digest(raw):
    return hashlib.sha256(raw).hexdigest()
