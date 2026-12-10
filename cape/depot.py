import os
from urllib.parse import parse_qs, urlsplit

from cape import blobkey
from cape.config import MAX_BLOB, STATE
from cape.depotdb import Depot
from cape.failures import Rejected
from cape.wire import Handler, Server


def _int(options, name, default=None):
    try:
        return int(options[name][0]) if name in options else default
    except ValueError as error:
        raise Rejected(400, f'invalid-{name}') from error


class DepotHandler(Handler):
    def handle_request(self):
        path = self.path_parts
        method = self.command
        depot = self.server.depot
        if method == 'GET' and path == ['health']:
            self.json(200, depot.identity)
        elif method == 'GET' and path == ['inventory']:
            self.json(200, {'identity': depot.identity, 'objects': depot.inventory()})
        elif method == 'GET' and path == ['archive']:
            self.json(200, {'identity': depot.identity, 'released': depot.archive()})
        elif method == 'POST' and path == ['proof']:
            keys = self.read_json().get('keys')
            if not isinstance(keys, list) or len(keys) > 64:
                raise Rejected(400, 'invalid-proof-batch')
            facts = depot.proof([blobkey.key(key) for key in keys])
            self.json(200, {'identity': depot.identity, 'facts': facts})
        elif len(path) == 2 and path[0] == 'retired' and method == 'POST':
            options = parse_qs(urlsplit(self.path).query)
            key = blobkey.key(path[1])
            epoch = _int(options, 'epoch')
            if epoch is None or epoch < 1:
                raise Rejected(400, 'invalid-epoch')
            result = depot.retire(key, epoch)
            self.json(200, {'identity': depot.identity} | result)
        elif len(path) == 2 and path[0] == 'object':
            key = blobkey.key(path[1])
            if method == 'PUT':
                options = parse_qs(urlsplit(self.path).query)
                outcome = depot.put(key, self.read_body(MAX_BLOB), _int(options, 'epoch', 0))
                self.json(201 if outcome['created'] else 200,
                          {'identity': depot.identity, 'created': outcome['created'],
                           'stored': outcome['stored'], 'state': outcome['state'], 'epoch': outcome['epoch']})
            elif method == 'GET':
                options = parse_qs(urlsplit(self.path).query)
                begin = _int(options, 'begin', 0)
                end = _int(options, 'end')
                self.send(200, depot.read(key, begin, end), 'application/octet-stream',
                          {'X-Cape-Volume': depot.identity['incarnation']})
            else:
                raise Rejected(405, 'method-not-allowed')
        else:
            raise Rejected(404, 'route-missing')


if __name__ == '__main__':
    with Server(('0.0.0.0', int(os.environ.get('CAPE_BIND', '8080'))), DepotHandler) as server:
        server.depot = Depot(STATE / 'payload.sqlite', os.environ['CAPE_LAYOUT'])
        server.serve_forever()
