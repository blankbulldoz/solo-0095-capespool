"""用同一批流水复演三次复查，验证判定迁移、确定性与离线时限。

第 1 轮：同摘要两次下载中拿掉一条的共同传输标识，该条只能暂缓；
第 2 轮：补回来自原演练且能唯一对应的服务侧记录后重新判断；
第 3 轮：同一传输标识下设备完整签收与服务提前结束互相矛盾，判冲突。
另验证：时钟偏差/迟到记录不会挪用同摘要其他成功传输的证据；
重复执行结果字节一致；从读入到写出不超过 10 秒。
"""
import filecmp
import json
import time
from pathlib import Path

from review.cli import run
from review.model import COMPLETE, CONFLICT, INSUFFICIENT

TIME_BUDGET_SECONDS = 10.0


def _load_checklist(out_dir):
    rows = [json.loads(line) for line in Path(out_dir, 'review_checklist.jsonl').read_text(
        encoding='utf-8').splitlines()]
    return {row['transfer_id']: row for row in rows if row['transfer_id']}


def replay(sample_dir, out_root):
    sample_dir, out_root = Path(sample_dir), Path(out_root)
    manifest = json.loads((sample_dir / 'sample_manifest.json').read_text(encoding='utf-8'))
    stripped_line = next(entry['line'] for entry in manifest['entries']
                         if entry['intent'] == 'round1-transfer-id-removed')
    live_ids = set(manifest['live_anchor_transfer_ids'])
    timeline = []

    def execute(round_name, round_dir, extra_gateway=()):
        began = time.monotonic()
        gateway_paths = [round_dir / 'gateway_ledger.jsonl', *extra_gateway]
        out_dir = out_root / round_name
        summary = run(str(round_dir / 'device_signoffs_200.jsonl'),
                      [str(path) for path in gateway_paths], str(out_dir))
        elapsed = time.monotonic() - began
        assert elapsed < TIME_BUDGET_SECONDS, f'{round_name} 离线复查用时 {elapsed:.2f}s 超过 10 秒'
        assert summary['elapsed_seconds'] < TIME_BUDGET_SECONDS
        timeline.append({'round': round_name, 'elapsed_seconds': round(elapsed, 4),
                         'counts': summary['counts']})
        return out_dir, summary

    # 第 1 轮：无后补证据。
    r1_dir, r1_summary = execute('round1', sample_dir / 'replay' / 'round1')
    r1 = _load_checklist(r1_dir)
    by_line = [json.loads(line) for line in (r1_dir / 'review_checklist.jsonl').read_text(
        encoding='utf-8').splitlines()]
    stripped_items = [row for row in by_line
                      if (row.get('device_record') or {}).get('line') == stripped_line]
    assert len(stripped_items) == 1 and stripped_items[0]['verdict'] == INSUFFICIENT, \
        '拿掉共同传输标识后该条未暂缓'
    # 主流水缺失的真实演练标识同样只能暂缓，不能被同摘要成功传输顶替。
    missing_live = [row for tx, row in r1.items()
                    if tx in live_ids and row['reason'] == 'no-gateway-record']
    assert missing_live, '第 1 轮未发现缺失服务侧记录的真实演练标识'
    assert all(row['verdict'] == INSUFFICIENT for row in missing_live)
    donor = r1['tx-donor-success']
    claimant = r1['tx-claimant-missing']
    assert donor['verdict'] == COMPLETE and claimant['verdict'] == INSUFFICIENT, \
        '同摘要不同标识的证据被挪用'
    assert claimant['reason'] == 'no-gateway-record'
    # 冲突夹具在服务侧记录加入前只能暂缓。
    assert r1['tx-round3-conflict']['verdict'] == INSUFFICIENT

    # 第 2 轮：补回原演练唯一对应的服务侧记录。
    r2_dir, _ = execute(
        'round2', sample_dir / 'replay' / 'round2',
        [sample_dir / 'replay' / 'round2' / 'gateway_supplement.jsonl'])
    r2 = _load_checklist(r2_dir)
    recovered = [row for tx, row in r2.items()
                 if tx in live_ids and row.get('supplement')]
    assert recovered and all(row['verdict'] == COMPLETE for row in recovered), \
        '补回唯一服务侧记录后未改判完整'
    backfilled = [row for tx, row in r2.items() if tx.startswith('tx-backfill-')]
    assert len(backfilled) == 4 and all(row['verdict'] == COMPLETE for row in backfilled), \
        '后补证据对应的设备行未判完整'
    # 被拿掉标识的设备行没有标识可配对，仍然只能暂缓。
    stripped_r2 = [row for row in (json.loads(line) for line in
                                   (r2_dir / 'review_checklist.jsonl').read_text(encoding='utf-8').splitlines())
                   if (row.get('device_record') or {}).get('line') == stripped_line]
    assert stripped_r2[0]['verdict'] == INSUFFICIENT and \
        stripped_r2[0]['reason'] == 'missing-transfer-id'
    assert r2['tx-round3-conflict']['verdict'] == INSUFFICIENT

    # 第 3 轮：把矛盾服务侧行作为后补证据加入，同一标识两侧结论冲突。
    r3_dir, r3_summary = execute(
        'round3', sample_dir / 'replay' / 'round3',
        [sample_dir / 'replay' / 'round3' / 'gateway_supplement.jsonl',
         sample_dir / 'replay' / 'round3' / 'gateway_conflict.jsonl'])
    r3 = _load_checklist(r3_dir)
    conflict = r3['tx-round3-conflict']
    assert conflict['verdict'] == CONFLICT, \
        '设备完整签收与服务提前结束的矛盾未判冲突'
    assert any('互相矛盾' in issue for issue in conflict['issues'])

    # 重复执行结果字节一致（确定性）。
    deterministic_dir = out_root / 'round1-rerun'
    run(str(sample_dir / 'replay' / 'round1' / 'device_signoffs_200.jsonl'),
        [str(sample_dir / 'replay' / 'round1' / 'gateway_ledger.jsonl')],
        str(deterministic_dir))
    for name in ('review_checklist.jsonl', 'review_checklist.csv'):
        assert filecmp.cmp(r1_dir / name, deterministic_dir / name, shallow=False), \
            f'{name} 重复执行结果不一致'

    report = {
        'rounds': timeline,
        'round1_insufficient': r1_summary['counts'][INSUFFICIENT],
        'round2_recovered_complete': len(recovered),
        'round2_backfilled_complete': len(backfilled),
        'round3_conflicts': r3_summary['counts'][CONFLICT],
        'deterministic': True,
        'within_10_seconds': True,
    }
    (out_root / 'replay_report.json').write_text(
        json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True) + '\n', encoding='utf-8')
    return report


if __name__ == '__main__':
    import argparse

    parser = argparse.ArgumentParser(description='三次复演离线复查')
    parser.add_argument('--samples', default='samples/signoff-review')
    parser.add_argument('--out', default='review-out/replay')
    options = parser.parse_args()
    print(json.dumps(replay(options.samples, options.out), ensure_ascii=False, indent=2, sort_keys=True))
