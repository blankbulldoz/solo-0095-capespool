import time

from cape import depotclient, leases, span
from cape.failures import Rejected


def deliver(handler, locator):
    def select(key, size):
        return span.select(handler.headers.get('Range'), handler.headers.get('If-Range'), key, size)

    with leases.lease(locator, select) as (state, policy, key, size, selection):
        begin, end = selection.begin, selection.end
        chunk = policy['chunk_bytes']
        stop = min(begin + chunk, end)
        raw = depotclient.read(state.active, state.active_volume, key, begin, stop)
        headers = {'ETag': f'"{key}"', 'Accept-Ranges': 'bytes', 'X-Cape-Line': state.active,
                   'X-Cape-Generation': state.generation, 'X-Cape-Profile': policy['rev']}
        if selection.partial:
            headers['Content-Range'] = f'bytes {begin}-{end - 1}/{size}'
        handler.start(206 if selection.partial else 200, end - begin, 'application/octet-stream', headers)
        handler.wfile.write(raw)
        while stop < end:
            if policy['delay_ms']:
                time.sleep(policy['delay_ms'] / 1000)
            start, stop = stop, min(stop + chunk, end)
            try:
                raw = depotclient.read(state.active, state.active_volume, key, start, stop)
            except Rejected:
                handler.close_connection = True
                break
            handler.wfile.write(raw)
