import os

from cape import (assets, bell, blobkey, catalog, certificates, handoff, profile,
                  publications, retirement, route, status, transfer)
from cape.config import MAX_BLOB
from cape.failures import Rejected
from cape.wire import Handler, Server


def manifest(handler):
    # The retirement request body is a manifest: a list of
    # {"family","edition","ticket"} entries applied as one transaction.
    body = handler.read_json(limit=64 * 1024)
    entries = body.get('entries')
    if not isinstance(entries, list):
        raise Rejected(400, 'invalid-retirement-list')
    cleaned = []
    for entry in entries:
        if not isinstance(entry, dict):
            raise Rejected(400, 'invalid-retirement-list')
        cleaned.append((blobkey.label(entry.get('family')),
                        blobkey.label(entry.get('edition')),
                        blobkey.token(entry.get('ticket'))))
    generation = route.generation(body.get('generation'))
    return generation, cleaned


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
        elif method == 'GET' and path == ['cape', 'retired']:
            with catalog.open_db() as db:
                self.json(200, retirement.status(db, route.current(db)))
        elif method == 'POST' and path == ['cape', 'retire']:
            # The retirement manifest and its control serials commit in one
            # transaction under the same lock the delivery lease takes.  A
            # stream accepted before that commit keeps its pin and is
            # delivered in full; a request accepted after it is refused.
            # Release plans stay pending while replication is paused.
            generation, entries = manifest(self)
            result = retirement.retire_list(generation, entries)
            swept = retirement.sweep()
            bell.notify()
            self.json(200, result | {'swept': len(swept)})
        elif method == 'POST' and len(path) == 3 and path[:2] == ['cape', 'operation']:
            operation = path[-1]
            expected = route.generation(self.read_json().get('generation'))
            if operation == 'inspect':
                self.json(200, certificates.inspect(expected))
            else:
                self.json(200, handoff.execute(operation, expected))
                bell.notify()
                retirement.sweep()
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
    with Server(('0.0.0.0', int(os.environ.get('CAPE_BIND', '8080'))), Switchboard) as server:
        from cape import depotclient
        catalog.init(lambda: depotclient.identity('headland'))
        retirement.begin()
        server.serve_forever()
