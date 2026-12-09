from dataclasses import dataclass

from cape.failures import Rejected


@dataclass(frozen=True)
class Route:
    phase: str
    active: str
    active_volume: str
    other: str | None
    other_volume: str | None
    generation: int
    paused: int
    clearance: int | None

    def check(self, expected, *phases):
        if expected != self.generation:
            raise Rejected(409, 'stale-generation')
        if self.phase not in phases:
            raise Rejected(409, 'phase-conflict')


def current(db):
    record = db.execute('SELECT phase,active,active_volume,other,other_volume,generation,paused,clearance FROM route').fetchone()
    return Route(*record)


def generation(value):
    if type(value) is not int or value < 1:
        raise Rejected(400, 'invalid-generation')
    return value
