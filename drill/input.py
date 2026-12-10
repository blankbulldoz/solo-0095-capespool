import hashlib
import random
import uuid
from dataclasses import dataclass


@dataclass(frozen=True)
class Edition:
    family: str
    edition: str
    ticket: str
    raw: bytes

    @property
    def url(self):
        return f'/cape/edition/{self.family}/{self.edition}'

    @property
    def digest(self):
        return hashlib.sha256(self.raw).hexdigest()


class Inputs:
    def __init__(self, size=65536):
        self.family = f'jetty-{uuid.uuid4().hex[:10]}'
        self.size = size

    def edition(self, name, size=None, seed=None):
        body = random.Random(seed if seed is not None else self.family + name).randbytes(size or self.size)
        return Edition(self.family, name, f'{self.family}.{name}', body)
