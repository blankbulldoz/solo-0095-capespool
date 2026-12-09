"""离线复查入口：读入两份落地输入，写出可导入的复查清单。

用法：
  python -m review.cli --device 设备.jsonl --gateway 网关.jsonl \
      [--supplement 后补.jsonl ...] --out 输出目录

全程只读输入、只写输出目录，不访问网络；重复执行结果一致。
"""
import argparse
import csv
import json
import os
import sys
import time
from collections import Counter
from pathlib import Path

from review.evidenceio import EvidenceError, read_device, read_gateway
from review.model import VERDICTS
from review.reconcile import mark_duplicates, reconcile

VERDICT_TEXT = {
    'complete': '确实完整',
    'incomplete': '确认未完整',
    'conflict': '明确冲突',
    'insufficient': '证据不足（暂缓）',
}


def run(device_path, gateway_paths, out_dir):
    began = time.monotonic()
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    device_rows = read_device(device_path)
    gateway_rows = read_gateway(gateway_paths)
    checklist = reconcile(device_rows, gateway_rows)
    checklist = mark_duplicates(checklist, device_rows)
    # 固定排序：先按来源文件、再按行号，保证重复执行输出字节一致。
    order = {verdict: index for index, verdict in enumerate(VERDICTS)}
    checklist.sort(key=lambda item: (
        order[item['verdict']],
        (item['device_record'] or item['gateway_record'] or {}).get('file', ''),
        (item['device_record'] or item['gateway_record'] or {}).get('line', 0),
    ))

    checklist_path = out / 'review_checklist.jsonl'
    with open(checklist_path, 'w', encoding='utf-8') as stream:
        for item in checklist:
            stream.write(json.dumps(item, ensure_ascii=False, sort_keys=True) + '\n')

    csv_path = out / 'review_checklist.csv'
    columns = ['verdict', 'verdict_text', 'transfer_id', 'digest', 'reason',
               'device_file', 'device_line', 'gateway_file', 'gateway_line',
               'gateway_outcome', 'supplement', 'duplicate_of', 'issues']
    with open(csv_path, 'w', encoding='utf-8', newline='') as stream:
        writer = csv.DictWriter(stream, fieldnames=columns)
        writer.writeheader()
        for item in checklist:
            device_loc = item['device_record'] if isinstance(item['device_record'], dict) else None
            gateway_loc = item['gateway_record'] if isinstance(item['gateway_record'], dict) else None
            writer.writerow({
                'verdict': item['verdict'],
                'verdict_text': VERDICT_TEXT[item['verdict']],
                'transfer_id': item.get('transfer_id') or '',
                'digest': item.get('digest') or '',
                'reason': item['reason'],
                'device_file': (device_loc or {}).get('file', ''),
                'device_line': (device_loc or {}).get('line', ''),
                'gateway_file': (gateway_loc or {}).get('file', ''),
                'gateway_line': (gateway_loc or {}).get('line', ''),
                'gateway_outcome': item.get('gateway_outcome') or '',
                'supplement': 'yes' if item.get('supplement') else 'no',
                'duplicate_of': json.dumps(item['duplicate_of'], ensure_ascii=False)
                if item.get('duplicate_of') else '',
                'issues': '；'.join(item.get('issues', [])),
            })

    counts = Counter(item['verdict'] for item in checklist)
    summary = {
        'inputs': {'device': os.path.abspath(device_path),
                   'gateway': [os.path.abspath(path) for path in gateway_paths]},
        'device_records': len(device_rows),
        'gateway_records': len(gateway_rows),
        'checklist_rows': len(checklist),
        'counts': {verdict: counts.get(verdict, 0) for verdict in VERDICTS},
        'supplement_rows': sum(1 for row in gateway_rows if row.supplement),
        'duplicate_device_rows': sum(1 for item in checklist if item.get('duplicate_of')),
        'elapsed_seconds': round(time.monotonic() - began, 4),
        'outputs': {'jsonl': str(checklist_path), 'csv': str(csv_path)},
    }
    summary_path = out / 'review_summary.json'
    summary_path.write_text(json.dumps(summary, ensure_ascii=False, indent=2, sort_keys=True) + '\n',
                            encoding='utf-8')
    return summary


def main(argv=None):
    parser = argparse.ArgumentParser(description='岬递签收离线复查')
    parser.add_argument('--device', required=True, help='设备侧 JSONL 落地输入')
    parser.add_argument('--gateway', required=True, help='网关侧 JSONL 落地输入')
    parser.add_argument('--supplement', action='append', default=[],
                        help='后补服务侧证据 JSONL，可重复传入')
    parser.add_argument('--out', required=True, help='复查输出目录')
    options = parser.parse_args(argv)
    try:
        summary = run(options.device, [options.gateway, *options.supplement], options.out)
    except EvidenceError as error:
        print(f'输入无法复查：{error}', file=sys.stderr)
        return 2
    print(json.dumps(summary, ensure_ascii=False, indent=2, sort_keys=True))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
