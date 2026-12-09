from cape import assets, bell, blobkey, bundle, catalog, certificates, depotclient, handoff, manifest, profile, publications, route, status, transfer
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
        elif method == 'POST' and path == ['cape', 'manifest']:
            self.json(201, manifest.freeze(self.read_json()), {'Content-Type': manifest.MEDIA_TYPE})
        elif method == 'GET' and len(path) == 3 and path[:2] == ['cape', 'manifest']:
            self.json(200, manifest.get(blobkey.key(path[2])), {'Content-Type': manifest.MEDIA_TYPE})
        elif method == 'GET' and len(path) == 4 and path[:2] == ['cape', 'manifest'] and path[2] == 'status':
            self.json(200, manifest.status(blobkey.key(path[3])))
        elif method == 'GET' and len(path) == 5 and path[:2] == ['cape', 'manifest'] and path[3] == 'object':
            document, item, begin, end = manifest.locate(
                blobkey.key(path[2]), blobkey.key(path[4]), *self._span())
            self._frozen_object(document, item, begin, end)
        elif method == 'GET' and len(path) == 3 and path[:2] == ['cape', 'bundle']:
            document = manifest.get(blobkey.key(path[2]))
            length = bundle.content_length(document['manifest_id'])
            self.stream(200, length, manifest.BUNDLE_TYPE, bundle.stream(document['manifest_id'])(), {
                'Content-Disposition': f'attachment; filename="cape-handover-{document["manifest_id"][:12]}.tar"',
                'X-Cape-Manifest': document['manifest_id'],
                'X-Cape-Volume': document['volume'], 'X-Cape-Line': document['side']})
        else:
            raise Rejected(404, 'route-missing')

    def _span(self):
        from urllib.parse import parse_qs, urlsplit
        options = parse_qs(urlsplit(self.path).query)
        try:
            begin = int(options.get('begin', ['0'])[0])
            end = int(options['end'][0]) if 'end' in options else None
        except ValueError as error:
            raise Rejected(400, 'manifest-range-invalid') from error
        if begin < 0 or (end is not None and end < 0):
            raise Rejected(416, 'manifest-range-invalid')
        return begin, end

    def _frozen_object(self, document, item, begin, end):
        partial = end != item['bytes'] or begin != 0
        raw = depotclient.read(document['side'], document['volume'], item['digest'], begin, end)
        headers = {'ETag': f'"{item["digest"]}"', 'Accept-Ranges': 'bytes',
                   'X-Cape-Manifest': document['manifest_id'], 'X-Cape-Line': document['side'],
                   'X-Cape-Volume': document['volume']}
        if partial:
            headers['Content-Range'] = f'bytes {begin}-{end - 1}/{item["bytes"]}'
        self.send(206 if partial else 200, raw, 'application/octet-stream', headers)


if __name__ == '__main__':
    import os

    port = int(os.environ.get('CAPE_HTTP_PORT', '8080'))
    with Server(('0.0.0.0', port), Switchboard) as server:
        catalog.init(lambda: depotclient.identity('headland'))
        server.serve_forever()
