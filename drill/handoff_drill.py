"""六路首发全包下载贯穿一次真实换线的采证演练。

同一标定版（同摘要）在旧线路与新线路各下载一次，两次时间窗重叠，
其中新线路那一笔由客户端中途断开。网关与设备两侧分别记录同一个
X-Cape-Transfer-Id，并各自落一份 JSONL 流水，作为离线复查的输入。
"""
import json
import os
from pathlib import Path

from drill import client, signoff
from drill.client import require
from drill.input import Inputs
from drill.traffic import publish

OUT_DIR = Path(os.environ.get('CAPE_DRILL_OUT', 'drill-out/live'))


def _wait_backlog_clear():
    client.wait_for(client.state, lambda s: s['backlog'] == 0)


def run(lanes=6, out_dir=OUT_DIR):
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    initial = client.state()['route']
    require(initial['phase'] == 'solo', 'handoff drill must start in solo phase')
    home = initial['active']
    inputs = Inputs()
    # 同一版次的标定包：旧线与新线下载的是同一份不可变字节（同摘要）。
    shared = inputs.edition('handoff-shared', 262144)
    receipt, _ = publish(shared)
    stream = []

    def full_pull(suffix, abort_after=None, skew=0.0):
        record = signoff.full_download(shared, abort_after=abort_after)
        record['lane'] = suffix
        # 设备本地时钟偏差仅作用于设备侧时间戳，对账不得依赖时间猜测。
        record['requested_at'] = record['requested_at'] + skew
        if record['completed_at'] is not None:
            record['completed_at'] = record['completed_at'] + skew
        stream.append(record)
        return record

    # 接单先固定到慢档，让长下载与换线窗口真实重叠。
    slow = client.settings(4096, 18)
    client.operation('pair')
    try:
        import threading
        _wait_backlog_clear()
        inspection = client.operation('inspect')
        require(inspection['clear'], 'candidate inspection did not pass before switch')

        results = {}

        def old_line_pull():
            # 旧线路第一笔：正常完整下载，接单固定在换线前的活动线。
            results['old'] = full_pull('old-line-complete')

        def aborted_pull():
            # 等换线生效后接单，固定到新线路；读到三分之一即主动断开。
            client.wait_for(lambda: client.state(),
                            lambda s: s['route']['phase'] == 'draining')
            results['aborted'] = full_pull('new-line-aborted',
                                           abort_after=len(shared.raw) // 3, skew=7.5)

        old_thread = threading.Thread(target=old_line_pull)
        breaker = threading.Thread(target=aborted_pull)
        old_thread.start()
        # 等旧线传输真正进入在途，再换线并发起新线断连传输，
        # 使同摘要的两笔下载在时间窗上真实重叠。
        client.wait_for(lambda: client.state(),
                        lambda s: sum(s['active_downloads'].values()) > 0)
        switch = client.operation('switch')
        require(switch['phase'] == 'draining', 'switch did not enter draining')
        breaker.start()
        old_thread.join(timeout=20)
        breaker.join(timeout=15)
        require(not old_thread.is_alive() and not breaker.is_alive(), 'overlapping downloads hung')
        old_line, broken = results['old'], results['aborted']
        require(old_line['line'] == home and old_line['complete'],
                'old-line transfer did not pin to the previous line or failed to complete')
        require(broken['line'] != home and not broken['complete'],
                'aborted transfer did not pin to the new line')
        server_old = signoff.fetch_transfer(old_line['transfer_id'])
        server_broken = signoff.fetch_transfer(broken['transfer_id'])
        require(server_old['accepted_at'] < server_broken['ended_at']
                and server_broken['accepted_at'] < server_old['ended_at'],
                'same-digest transfers did not overlap in time')

        away = client.state()['route']
        # 余下首发：换线生效后的新线路完整下载，共凑满六路。
        for lane in range(2, lanes):
            pull = full_pull(f'new-line-complete-{lane}', skew=(-3.25 if lane % 2 else 4.5))
            require(pull['line'] == away['active'], 'post-switch transfer did not use the new line')
            require(pull['complete'], 'post-switch full download was not verified complete')

        # 旧线在途归零、补齐后结束收尾，回到独送。
        client.wait_for(lambda: client.operation('finish', codes=(200, 409)),
                        lambda result: result.get('phase') == 'solo')
    finally:
        # 无论演练是否顺利，恢复到起点的线路与独送阶段。
        state = client.state()['route']
        if state['phase'] != 'solo' or state['active'] != home:
            if state['phase'] == 'draining':
                client.wait_for(lambda: client.operation('finish', codes=(200, 409)),
                                lambda result: result.get('phase') == 'solo')
            state = client.state()['route']
            if state['active'] != home:
                client.operation('pair')
                client.wait_for(client.state, lambda s: s['backlog'] == 0)
                client.operation('inspect')
                client.operation('switch')
                client.wait_for(lambda: client.operation('finish', codes=(200, 409)),
                                lambda result: result.get('phase') == 'solo')

    server_rows = []
    for record in stream:
        server_rows.append(signoff.fetch_transfer(record['transfer_id']))
    require(len({row['transfer_id'] for row in server_rows}) == lanes, 'transfer ids are not unique')
    require(any(row['outcome'] == 'aborted' for row in server_rows), 'no aborted server transfer recorded')
    for device, server in zip(stream, server_rows):
        require(device['transfer_id'] == server['transfer_id'], 'two-side transfer id mismatch')
        require(device['digest'] == server['digest'], 'two-side digest mismatch')
        if device['complete']:
            require(server['outcome'] == 'sent' and server['sent_bytes'] == server['expected_bytes'],
                    'device-complete transfer lacks a completed server record')
        else:
            require(server['outcome'] == 'aborted', 'incomplete device transfer was marked sent on server')

    gateway_path = out_dir / 'gateway_transfers.jsonl'
    device_path = out_dir / 'device_signoffs.jsonl'
    gateway_path.write_text('\n'.join(json.dumps(row, ensure_ascii=False, sort_keys=True)
                                      for row in server_rows) + '\n')
    device_path.write_text('\n'.join(json.dumps(row, ensure_ascii=False, sort_keys=True)
                                     for record in stream for row in [record]) + '\n')
    summary = {
        'lanes': lanes,
        'shared_digest': shared.digest,
        'shared_bytes': len(shared.raw),
        'publication_receipt': receipt,
        'home_line': home,
        'new_line': client.state()['route']['active'],
        'slow_profile_rev': slow['rev'],
        'overlap': {
            'digest': shared.digest,
            'old_line_transfer': stream[0]['transfer_id'],
            'new_line_aborted_transfer': stream[1]['transfer_id'],
            'old_line': stream[0]['line'],
            'new_line': stream[1]['line'],
        },
        'device_complete': sum(1 for row in stream if row['complete']),
        'device_aborted': sum(1 for row in stream if not row['complete']),
        'server_outcomes': {outcome: sum(1 for row in server_rows if row['outcome'] == outcome)
                            for outcome in ('sent', 'aborted', 'open')},
        'gateway_input': str(gateway_path),
        'device_input': str(device_path),
    }
    (out_dir / 'drill_summary.json').write_text(
        json.dumps(summary, ensure_ascii=False, indent=2, sort_keys=True) + '\n')
    return summary, server_rows, stream


if __name__ == '__main__':
    summary, _, _ = run()
    print(json.dumps(summary, ensure_ascii=False, indent=2, sort_keys=True))
