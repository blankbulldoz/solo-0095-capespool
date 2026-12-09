from cape import assets, bell, blobkey, catalog, certificates, depotclient, handoff, profile, publications, route, status, suites, transfer
from cape.config import MAX_BLOB
from cape.failures import Rejected
from cape.wire import Handler, Server


class Switchboard(Handler):
    def suite_route(self, path, method):
        # /cape/suite... 是规范入口；/cape/suites... 作为同义复数别名。
        root = path[1]
        if method == 'GET' and path == ['cape', root]:
            self.json(200, {'suites': suites.list_all(), 'current': suites.current()})
            return True
        if len(path) == 3 and path[:2] == ['cape', root] and method in {'GET', 'PUT', 'POST'}:
            suite_id = blobkey.label(path[2])
            if method == 'GET' and path[2] == 'current':
                current = suites.current()
                if current is None:
                    raise Rejected(404, 'suite-pointer-unset')
                self.json(200, current)
            elif method == 'GET':
                self.json(200, suites.get(suite_id))
            elif method == 'PUT':
                code, payload = suites.submit(suite_id, self.read_json_value(65536))
                self.json(code, payload)
            else:
                self.json(200, suites.confirm(suite_id, self.read_optional_json(65536)))
            return True
        if method == 'POST' and len(path) == 4 and path[:2] == ['cape', root] \
                and path[3] in {'confirm', 'activate'}:
            suite_id = blobkey.label(path[2])
            if path[3] == 'confirm':
                self.json(200, suites.confirm(suite_id, self.read_optional_json(65536)))
            else:
                self.read_optional_json(65536)
                self.json(200, suites.activate(suite_id))
            return True
        return False

    def handle_request(self):
        path = self.path_parts
        method = self.command
        if method == 'GET' and path == ['health']:
            self.json(200, {'ready': True})
        elif method == 'GET' and len(path) == 1:
            assets.serve(self, path[0])
        elif method == 'GET' and path == ['cape', 'state']:
            self.json(200, status.overview())
        elif len(path) >= 2 and path[0] == 'cape' and path[1] in {'suite', 'suites'}:
            if not self.suite_route(path, method):
                raise Rejected(404, 'route-missing')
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
    with Server(('0.0.0.0', 8080), Switchboard) as server:
        catalog.init(lambda: depotclient.identity('headland'))
        server.serve_forever()
