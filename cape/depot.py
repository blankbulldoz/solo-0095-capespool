import os
from urllib.parse import parse_qs, urlsplit

from cape import blobkey
from cape.config import MAX_BLOB, STATE
from cape.depotdb import Depot
from cape.failures import Rejected
from cape.wire import Handler, Server


class DepotHandler(Handler):
    def handle_request(self):
        path = self.path_parts
        method = self.command
        depot = self.server.depot
        if method == 'GET' and path == ['health']:
            self.json(200, depot.identity)
        elif method == 'GET' and path == ['inventory']:
            self.json(200, {'identity': depot.identity, 'objects': depot.inventory()})
        elif method == 'POST' and path == ['proof']:
            keys = self.read_json().get('keys')
            if not isinstance(keys, list) or len(keys) > 64:
                raise Rejected(400, 'invalid-proof-batch')
            facts = depot.proof([blobkey.key(key) for key in keys])
            self.json(200, {'identity': depot.identity, 'facts': facts})
        elif len(path) == 2 and path[0] == 'object' and method in {'PUT', 'GET'}:
            key = blobkey.key(path[1])
            if method == 'PUT':
                created = depot.put(key, self.read_body(MAX_BLOB))
                self.json(201 if created else 200, {'identity': depot.identity, 'created': created})
            else:
                options = parse_qs(urlsplit(self.path).query)
                try:
                    begin = int(options.get('begin', ['0'])[0])
                    end = int(options['end'][0]) if 'end' in options else None
                except ValueError as error:
                    raise Rejected(400, 'invalid-span') from error
                self.send(200, depot.read(key, begin, end), 'application/octet-stream',
                          {'X-Cape-Volume': depot.identity['incarnation']})
        else:
            raise Rejected(404, 'route-missing')


if __name__ == '__main__':
    port = int(os.environ.get('CAPE_HTTP_PORT', '8080'))
    with Server(('0.0.0.0', port), DepotHandler) as server:
        server.depot = Depot(STATE / 'payload.sqlite', os.environ['CAPE_LAYOUT'])
        server.serve_forever()
