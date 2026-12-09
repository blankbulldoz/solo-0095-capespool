from pathlib import Path

from cape.failures import Rejected

WEB = Path(__file__).resolve().parents[1] / 'web'
FILES = {
    '': ('index.html', 'text/html; charset=utf-8'),
    'console.css': ('console.css', 'text/css; charset=utf-8'),
    'console.js': ('console.js', 'text/javascript; charset=utf-8'),
    'render.js': ('render.js', 'text/javascript; charset=utf-8'),
    'actions.js': ('actions.js', 'text/javascript; charset=utf-8'),
    'suites.js': ('suites.js', 'text/javascript; charset=utf-8'),
}


def serve(handler, name):
    if name not in FILES:
        raise Rejected(404, 'route-missing')
    filename, content_type = FILES[name]
    handler.send(200, (WEB / filename).read_bytes(), content_type, {'Cache-Control': 'no-cache'})
