import os

from cape import assets, bell, blobkey, catalog, certificates, depotclient, handoff, journal, landings, leases, profile, publications, route, status, transfer
from cape.config import DEPOTS, MAX_BLOB
from cape.failures import Rejected
from cape.wire import Handler, Server


class Switchboard(Handler):
    def handle_request(self):
        path = self.path_parts
        method = self.command
        if method == 'GET' and path == ['health']:
            self.json(200, {'ready': True})
        elif method == 'GET' and len(path) == 1:
            assets.serve(self, path[0])
        elif method == 'GET' and path == ['cape', 'state']:
            self.json(200, status.overview())
        elif method == 'POST' and len(path) == 3 and path[:2] == ['cape', 'operation']:
            operation = path[-1]
            payload = self.read_json()
            expected = route.generation(payload.get('generation'))
            if operation == 'inspect':
                self.json(200, certificates.inspect(expected, payload.get('edge')))
            else:
                self.json(200, handoff.execute(operation, expected))
                bell.notify()
        elif method == 'POST' and path == ['cape', 'control', 'loss']:
            # Mark candidate bytes lost out-of-band: retire landing facts and any
            # standing evidence so the ferry redelivers from the catalog copy.
            payload = self.read_json()
            side = payload.get('side')
            keys = payload.get('keys')
            if side not in DEPOTS or not isinstance(keys, list) or not keys or len(keys) > 128:
                raise Rejected(400, 'invalid-loss')
            clean = [blobkey.key(key) for key in keys]
            with leases.GATE, catalog.open_db(write=True) as db:
                state = route.current(db)
                if state.phase != 'paired' or state.other != side:
                    raise Rejected(409, 'loss-only-for-candidate')
                volume = state.other_volume
                removed = landings.forget(db, side, volume, clean)
                db.execute('UPDATE route SET clearance=NULL')
                journal.event(db, 'candidate-loss', state.generation, side=side,
                              volume=volume, removed=removed, keys=clean)
            self.json(200, {'side': side, 'volume': volume, 'forgotten': removed})
            bell.notify()
        elif method == 'PUT' and path == ['cape', 'profile']:
            self.json(200, profile.replace(self.read_json()))
        elif len(path) == 4 and path[:2] == ['cape', 'edition'] and method in {'PUT', 'GET'}:
            locator = tuple(blobkey.label(part) for part in path[2:])
            if method == 'PUT':
                ticket = blobkey.token(self.headers.get('Idempotency-Key'))
                created, receipt = publications.publish(*locator, ticket, self.read_body(MAX_BLOB))
                self.json(201 if created else 200, receipt)
                if created:
                    bell.notify()
            else:
                transfer.deliver(self, locator)
        elif method == 'GET' and len(path) == 3 and path[:2] == ['cape', 'bytes']:
            transfer.deliver(self, (blobkey.key(path[-1]),))
        else:
            raise Rejected(404, 'route-missing')


if __name__ == '__main__':
    port = int(os.environ.get('CAPE_PORT', '8080'))
    with Server(('0.0.0.0', port), Switchboard) as server:
        catalog.init(lambda: depotclient.identity('headland'))
        server.serve_forever()
