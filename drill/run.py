import argparse
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from threading import Event
from urllib.request import urlopen

from drill import client, evidence, traffic
from drill.client import require
from drill.input import Inputs
from drill.overlap import across_write


def caught_up():
    return client.wait_for(client.state, lambda s: s['backlog'] == 0)


def begin_window(name, action, windows):
    start = time.monotonic()
    result = action()
    windows.append({'name':name,'begin':start,'end':time.monotonic()})
    return result


def scenario(lanes):
    initial = client.state()['route']
    require(initial['phase'] == 'solo', 'start the rehearsal in solo phase')
    home, inputs = initial['active'], Inputs()
    sample = inputs.edition('span', 17003)
    alias = replace(sample, edition='alias', ticket=f'{sample.ticket}.alias')
    long = inputs.edition('ocean', 850000)
    offline = inputs.edition('held', 11000)
    tail = inputs.edition('beyond-proof', 11001)
    receipts = [traffic.publish(item)[0] for item in (sample, alias, long)]
    first, _ = traffic.publish(sample, 200)
    require(receipts[0] == first, 'retry issued a new receipt')
    require(traffic.publish(replace(sample, raw=b'changed'), 409)[0]['reason'] == 'ticket-conflict', 'wrong ticket conflict')
    require(traffic.publish(sample, 409, sample.ticket+'.conflict')[0]['reason'] == 'edition-conflict', 'wrong edition conflict')
    local = traffic.device(sample, 4092, 4111)
    invalid, headers, _, _ = client.call(sample.url, headers={'Range':'bytes=17003-'}, codes=(416,))
    stale = traffic.device(sample, 4092, 4111, 200, '"stale"')
    require(invalid == 416 and headers['Content-Range'] == 'bytes */17003', 'invalid range total missing')
    _, _, suffix, _ = client.call(sample.url, headers={'Range':'bytes=-19'},codes=(206,))
    require(suffix == sample.raw[-19:], 'suffix bytes mismatch')

    halt, ready = Event(), [Event() for _ in range(lanes)]
    windows = []
    with ThreadPoolExecutor(lanes + 2) as workers:
        jobs = [workers.submit(traffic.lane,inputs,num,halt,ready) for num in range(lanes)]
        try:
            require(all(mark.wait(4) for mark in ready), 'concurrent producers did not start')
            paired = begin_window('pair',lambda: client.operation('pair'),windows)
            client.operation('pause')
            receipts.append(traffic.publish(offline)[0])
            blocked = begin_window('inspect-paused',lambda: client.operation('inspect'),windows)
            require(offline.digest in blocked['missing'], 'inspection missed paused object')
            require(client.operation('switch',codes=(409,))['reason'] == 'inspection-required','failed proof was accepted')
            client.operation('resume')
            caught_up()
            cleared = begin_window('inspect',lambda: client.operation('inspect'),windows)
            if not cleared['clear']:
                cleared = client.wait_for(lambda: client.operation('inspect'), lambda report: report['clear'])
            client.operation('pause')
            receipts.append(traffic.publish(tail)[0])
            require(client.operation('switch',codes=(409,))['reason'] == 'candidate-has-backlog', 'proof incorrectly covered future publication')
            client.operation('resume')
            slow = client.settings(8192, 22)
            long_start = time.monotonic()
            with urlopen(client.ORIGIN + long.url,timeout=12) as ongoing:
                partial = ongoing.read(8192)
                require(ongoing.headers['X-Cape-Line'] == home and int(ongoing.headers['X-Cape-Profile']) == slow['rev'], 'old transfer not pinned')
                client.wait_for(lambda: client.operation('switch',codes=(200,409)),lambda result: result.get('phase') == 'draining')
                windows.append({'name':'switch-forward','begin':long_start,'end':time.monotonic()})
                require(client.operation('finish',codes=(409,))['reason'] == 'previous-line-busy', 'finished with open stream')
                updated, during_reload, reload_span = across_write(
                    inputs.edition('reload-crossing', 12000),
                    lambda: begin_window('reload',lambda: client.settings(32768,0),windows))
                receipts.append(during_reload)
                away = traffic.device(sample,4092,4111,validator=f'"{sample.digest}"')
                require(away['line'] != home and away['profile'] == updated['rev'], 'new transfer has stale route/profile')
                old_body = partial + ongoing.read()
                require(old_body == long.raw, 'in-flight transfer lost or mixed bytes')
            long_ms = round((time.monotonic() - long_start) * 1000, 3)
            require(client.operation('finish', paired['generation'],(409,))['reason'] == 'stale-generation', 'stale operation got through')
            client.wait_for(lambda: client.operation('finish',codes=(200,409)),lambda result: result.get('phase') == 'solo')
            begin_window('pair-back',lambda: client.operation('pair'),windows)
            client.wait_for(lambda: client.operation('inspect'), lambda report: report['clear'])
            begin_window('switch-back',lambda: client.wait_for(lambda: client.operation('switch',codes=(200,409)),lambda result: result.get('phase') == 'draining'),windows)
            require(traffic.device(sample,4092,4111)['line'] == home, 'reverse switch did not restore initial line')
            time.sleep(.15)
        finally:
            halt.set()
        traffic_rows = [row for job in jobs for row in job.result()]
    caught_up()
    expected = {record['digest']:record['bytes'] for record in receipts}
    all_receipts = receipts + [row['receipt'] for row in traffic_rows]
    expected.update({row['digest']:row['bytes'] for row in all_receipts})
    require(len({row['receipt'] for row in all_receipts}) == len(all_receipts),'receipt collision')
    require(traffic.publish(sample,200)[0] == receipts[0], 'post-switch retry lost original receipt')
    reports = evidence.inventories(expected)
    client.operation('finish')
    for window in windows:
        start, end = window['begin'], window['end']
        window['active'] = sum(row['begin'] <= end and row['end'] >= start for row in traffic_rows)
        window['completed'] = sum(start <= row['end'] <= end for row in traffic_rows)
        if window['name'] == 'reload':
            require(reload_span[0] < start < end < reload_span[1], 'request did not span profile reload')
            window['active'] += 1
    require(all(any(row['end'] < window['begin'] for row in traffic_rows) and
                any(row['begin'] > window['end'] for row in traffic_rows)
                for window in windows), 'writers did not span all online operations')
    require(sum(window['active'] for window in windows) > 0, 'no actual request overlap')
    latencies = [row['ms'] for row in traffic_rows]
    p99 = traffic.percentile(latencies, .99)
    require(p99 <= 250, f'first publication p99 {p99} exceeded 250 ms')
    return {'first_ok':len(traffic_rows), 'first_errors':0,'first_p99_ms':p99,
            'distinct_receipts':len(all_receipts),'replay_same_receipt':True,'intentional_conflicts':2,
            'reload_crossing_ms':round((reload_span[1]-reload_span[0])*1000,3), 'long_transfer_ms':long_ms,'long_bytes_verified':len(old_body), 'range_local':local,'range_switched':away,
            'full_fallback_ms':stale['millis'],'inspection_blocked':blocked,'inspection_clear':cleared,
            'after_edge_refused':True,'finish_while_streaming_refused':True,'windows':windows,'volumes':reports,
            'client_records':traffic_rows}


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description='岬递在线交替演练')
    parser.add_argument('--lanes',type=int,default=6,choices=range(2,13),metavar='2..12')
    parser.add_argument('--workflow', choices=('publish','retry','ranges','pair','hold','inspect','switch','drain','reload','evidence','subscribe'))
    parser.add_argument('--details',action='store_true')
    options = parser.parse_args()
    if options.workflow == 'subscribe':
        from drill import subscribe
        result = subscribe.run(options.lanes)
        if not options.details:
            result.pop('client_records', None)
        evidence.write(result)
    else:
        result = scenario(options.lanes)
        if options.workflow:
            from drill.report import summarize
            result = summarize(options.workflow, result)
        if not options.details:
            result.pop('client_records', None)
        evidence.write(result)
