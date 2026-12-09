#!/usr/bin/env python3
"""离线复查对账口径的针对性测试（纯标准库，python3 直接运行）。"""
import json
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from review.evidenceio import EvidenceError, read_device, read_gateway
from review.reconcile import reconcile, mark_duplicates
from review.model import COMPLETE, CONFLICT, INCOMPLETE, INSUFFICIENT


def gateway_row(tx, outcome='sent', digest='a' * 64, expected=100, sent=100, line='headland'):
    return {'transfer_id': tx, 'digest': digest, 'expected_bytes': expected, 'line': line,
            'generation': 1, 'profile_rev': 1, 'accepted_at': 1.0, 'ended_at': 2.0,
            'sent_bytes': sent, 'outcome': outcome, 'abort_reason': None}


def device_row(tx, complete=True, digest='a' * 64, expected=100, line='headland'):
    return {'transfer_id': tx, 'family': 'f', 'edition': 'e', 'digest': digest,
            'expected_bytes': expected, 'received_bytes': expected if complete else expected // 3,
            'line': line, 'generation': 1, 'profile_rev': 1, 'requested_at': 1.0,
            'completed_at': 2.0 if complete else None, 'complete': complete,
            'digest_ok': complete, 'aborted': not complete,
            'abort_reason': None if complete else 'client-closed', 'millis': 1.0}


def write_jsonl(path, rows):
    path.write_text('\n'.join(json.dumps(row, sort_keys=True) for row in rows) + '\n', encoding='utf-8')


def verdict_of(rows, tx=None, reason=None):
    for item in rows:
        if (tx is None or item['transfer_id'] == tx) and (reason is None or item['reason'] == reason):
            return item['verdict'], item
    raise AssertionError(f'no checklist row for tx={tx} reason={reason}')


def main():
    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp)
        dev = tmp / 'device.jsonl'
        gw = tmp / 'gateway.jsonl'

        # 1. 服务有、设备无 -> 证据不足。
        write_jsonl(dev, [device_row('tx-1')])
        write_jsonl(gw, [gateway_row('tx-1'), gateway_row('tx-ghost', digest='b' * 64)])
        checklist = reconcile(read_device(dev), read_gateway(gw))
        verdict, item = verdict_of(checklist, 'tx-ghost')
        assert verdict == INSUFFICIENT and item['reason'] == 'gateway-without-device-record'

        # 2. 同一标识多条服务侧记录 -> 不唯一，暂缓。
        write_jsonl(gw, [gateway_row('tx-1'), gateway_row('tx-1')])
        checklist = reconcile(read_device(dev), read_gateway(gw))
        assert verdict_of(checklist, 'tx-1')[0] == INSUFFICIENT
        assert verdict_of(checklist, 'tx-1')[1]['reason'] == 'ambiguous-gateway-record'

        # 3. 设备完整但服务 aborted -> 冲突。
        write_jsonl(dev, [device_row('tx-2')])
        write_jsonl(gw, [gateway_row('tx-2', outcome='aborted', sent=30)])
        assert verdict_of(reconcile(read_device(dev), read_gateway(gw)), 'tx-2')[0] == CONFLICT

        # 4. 两侧均 aborted -> 明确未完整。
        write_jsonl(dev, [device_row('tx-3', complete=False)])
        write_jsonl(gw, [gateway_row('tx-3', outcome='aborted', sent=33)])
        verdict, item = verdict_of(reconcile(read_device(dev), read_gateway(gw)), 'tx-3')
        assert verdict == INCOMPLETE

        # 5. 缺传输标识 -> 暂缓，且不依赖时间或摘要猜测。
        broken = device_row('tx-4'); broken['transfer_id'] = None
        write_jsonl(dev, [broken, device_row('tx-4', digest='a' * 64)])
        write_jsonl(gw, [gateway_row('tx-4')])
        checklist = reconcile(read_device(dev), read_gateway(gw))
        assert verdict_of(checklist, reason='missing-transfer-id')[0] == INSUFFICIENT

        # 6. 原样重报：内容一致、行号不同，标记 duplicate_of 且沿用判定。
        write_jsonl(dev, [device_row('tx-5'), device_row('tx-5')])
        write_jsonl(gw, [gateway_row('tx-5')])
        device_rows = read_device(dev)
        checklist = mark_duplicates(reconcile(device_rows, read_gateway(gw)), device_rows)
        dupes = [item for item in checklist if item['duplicate_of']]
        assert len(dupes) == 1 and dupes[0]['verdict'] == COMPLETE

        # 7. 损坏输入：缺字段 / 非法 JSON 被明确拒绝，不产出静默错误清单。
        bad = tmp / 'bad.jsonl'
        bad.write_text(json.dumps({'transfer_id': 'x'}) + '\n', encoding='utf-8')
        try:
            read_device(bad)
        except EvidenceError:
            pass
        else:
            raise AssertionError('missing fields were accepted')
        bad.write_text('{not-json\n', encoding='utf-8')
        try:
            read_gateway(str(bad))
        except EvidenceError:
            pass
        else:
            raise AssertionError('invalid JSON was accepted')

        # 8. CLI 退出码：合法输入为 0，损坏输入为 2。
        write_jsonl(dev, [device_row('tx-6')])
        write_jsonl(gw, [gateway_row('tx-6')])
        ok = subprocess.run([sys.executable, '-m', 'review.cli', '--device', str(dev),
                             '--gateway', str(gw), '--out', str(tmp / 'out')],
                            cwd=ROOT, capture_output=True, text=True)
        assert ok.returncode == 0, ok.stderr
        bad_run = subprocess.run([sys.executable, '-m', 'review.cli', '--device', str(bad),
                                  '--gateway', str(gw), '--out', str(tmp / 'out2')],
                                 cwd=ROOT, capture_output=True, text=True)
        assert bad_run.returncode == 2 and '输入无法复查' in bad_run.stderr

    print('review/reconcile 针对性测试全部通过')


if __name__ == '__main__':
    main()
