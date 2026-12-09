import os
from urllib.parse import urlsplit

from cape import assets, bell, blobkey, catalog, certificates, depotclient, handoff, ledger, profile, publications, route, status, transfer
from cape.config import MAX_BLOB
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
        elif method == 'GET' and path == ['cape', 'transfers']:
            query = urlsplit(self.path).query
            params = {item.split('=', 1)[0]: item.split('=', 1)[1] for item in query.split('&') if '=' in item}
            self.json(200, {'transfers': ledger.listing(params.get('limit', '200'), params.get('outcome'))})
        elif method == 'GET' and len(path) == 3 and path[:2] == ['cape', 'transfer']:
            row = ledger.get(ledger.parse_id(path[-1]))
            if row is None:
                raise Rejected(404, 'transfer-missing')
            self.json(200, row)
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
    port = int(os.environ.get('CAPE_HTTP_PORT', '8080'))
    with Server(('0.0.0.0', port), Switchboard) as server:
        catalog.init(lambda: depotclient.identity('headland'))
        server.serve_forever()
