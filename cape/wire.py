import json
import socket
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit

from cape.failures import Rejected


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.respond()

    def do_POST(self):
        self.respond()

    def do_PUT(self):
        self.respond()

    @property
    def path_parts(self):
        return urlsplit(self.path).path.strip('/').split('/')

    def setup(self):
        super().setup()
        self.connection.settimeout(12)

    def respond(self):
        try:
            self.handle_request()
        except Rejected as error:
            payload = {'reason': error.reason}
            payload.update(error.details)
            self.json(error.status, payload, error.headers)
        except (BrokenPipeError, ConnectionResetError, socket.timeout):
            self.close_connection = True

    def read_body(self, limit):
        try:
            length = int(self.headers.get('Content-Length', '-1'))
        except ValueError:
            length = -1
        if length < 0:
            raise Rejected(400, 'length-required')
        if length > limit:
            raise Rejected(413, 'payload-too-large')
        raw = self.rfile.read(length)
        if len(raw) != length:
            raise Rejected(400, 'incomplete-body')
        return raw

    def read_json(self, limit=8192):
        try:
            value = json.loads(self.read_body(limit))
        except (ValueError, UnicodeDecodeError) as error:
            raise Rejected(400, 'invalid-json') from error
        if not isinstance(value, dict):
            raise Rejected(400, 'expected-object')
        return value

    def read_json_value(self, limit=65536):
        try:
            return json.loads(self.read_body(limit))
        except (ValueError, UnicodeDecodeError) as error:
            raise Rejected(400, 'invalid-json') from error

    def read_optional_json(self, limit=65536):
        length_header = self.headers.get('Content-Length')
        if not length_header:
            return {}
        try:
            length = int(length_header)
        except ValueError:
            return {}
        if length <= 0:
            return {}
        return self.read_json(limit)

    def start(self, status, size, content_type, headers=None):
        self.send_response(status)
        self.send_header('Content-Type', content_type)
        self.send_header('Content-Length', str(size))
        for name, value in (headers or {}).items():
            self.send_header(name, str(value))
        self.end_headers()

    def send(self, status, raw, content_type, headers=None):
        self.start(status, len(raw), content_type, headers)
        self.wfile.write(raw)

    def json(self, status, value, headers=None):
        self.send(status, json.dumps(value, ensure_ascii=False).encode(), 'application/json', headers)

    def log_message(self, *args):
        pass


class Server(ThreadingHTTPServer):
    request_queue_size = 128
    daemon_threads = True
