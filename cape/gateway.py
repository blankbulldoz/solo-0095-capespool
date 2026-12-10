from cape import assets, bell, blobkey, catalog, certificates, depotclient, handoff, profile, publications, route, status, transfer
from cape.config import BIND_PORT, MAX_BLOB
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
        elif method == 'GET' and path == ['cape', 'probe']:
            self.json(200, status.probe())
        elif method == 'POST' and len(path) == 3 and path[:2] == ['cape', 'operation']:
            operation = path[-1]
            expected = route.generation(self.read_json().get('generation'))
            if operation == 'inspect':
                self.json(200, certificates.inspect(expected))
            else:
                self.json(200, handoff.execute(operation, expected))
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
    with Server(('0.0.0.0', BIND_PORT), Switchboard) as server:
        catalog.init(lambda: depotclient.identity('headland'))
        server.serve_forever()
