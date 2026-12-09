import time

from cape import depotclient, leases, ledger, span
from cape.failures import Rejected


def deliver(handler, locator):
    def select(key, size):
        return span.select(handler.headers.get('Range'), handler.headers.get('If-Range'), key, size)

    transfer_id = handler.headers.get('X-Cape-Transfer-Id')
    with leases.lease(locator, select, transfer_id) as (state, policy, key, size, selection, record):
        transfer_id = record['transfer_id']
        begin, end = selection.begin, selection.end
        scope = 'full' if not selection.partial else 'range'
        chunk = policy['chunk_bytes']
        stop = min(begin + chunk, end)
        raw = depotclient.read(state.active, state.active_volume, key, begin, stop)
        headers = {'ETag': f'"{key}"', 'Accept-Ranges': 'bytes', 'X-Cape-Line': state.active,
                   'X-Cape-Generation': state.generation, 'X-Cape-Profile': policy['rev'],
                   'X-Cape-Transfer-Id': transfer_id,
                   'X-Cape-Transfer-Scope': scope, 'X-Cape-Expected-Bytes': str(end - begin)}
        if selection.partial:
            headers['Content-Range'] = f'bytes {begin}-{end - 1}/{size}'
        sent = len(raw)
        handler.start(206 if selection.partial else 200, end - begin, 'application/octet-stream', headers)
        try:
            handler.wfile.write(raw)
            while stop < end:
                if policy['delay_ms']:
                    time.sleep(policy['delay_ms'] / 1000)
                start, stop = stop, min(stop + chunk, end)
                try:
                    raw = depotclient.read(state.active, state.active_volume, key, start, stop)
                except Rejected:
                    handler.close_connection = True
                    ledger.close(transfer_id, 'aborted', sent, 'depot-read-failed')
                    return
                handler.wfile.write(raw)
                sent += len(raw)
                ledger.progress(transfer_id, sent)
        except (BrokenPipeError, ConnectionResetError, TimeoutError, OSError) as error:
            # 设备提前断开：服务侧如实记为提前结束，不允许之后被算作签收完成。
            handler.close_connection = True
            ledger.close(transfer_id, 'aborted', sent, type(error).__name__)
            return
        ledger.close(transfer_id, 'sent', sent)
