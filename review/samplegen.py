"""把真实换线演练的两侧流水扩充为 200 条设备 JSONL 复查样件。

产物（确定性生成，固定随机种子，重复执行字节一致）：
  samples/signoff-review/device_signoffs_200.jsonl  200 条设备记录（含 10 条原样重报）
  samples/signoff-review/gateway_ledger.jsonl        网关主流水（缺一条共同传输标识，供复演第 1 轮）
  samples/signoff-review/gateway_supplement.jsonl    5 条后补服务侧证据（来自原演练、可唯一对应）
  samples/signoff-review/sample_manifest.json        每行样件的来源与意图
  samples/signoff-review/replay/round{1,2,3}/        三次复演的工作副本（原件不被修改）
"""
import hashlib
import json
import shutil
from pathlib import Path

from review.model import DEVICE_FIELDS, GATEWAY_FIELDS

SEED = 20261209
TARGET_ROWS = 200
RE_REPORTS = 10
SUPPLEMENTS = 5
LINES = ('headland', 'channel')


def _read_jsonl(path):
    return [json.loads(line) for line in Path(path).read_text(encoding='utf-8').splitlines() if line.strip()]


def _write_jsonl(path, rows):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text('\n'.join(json.dumps(row, ensure_ascii=False, sort_keys=True) for row in rows) + '\n',
                    encoding='utf-8')


def _digest(seed_text):
    return hashlib.sha256(seed_text.encode()).hexdigest()


def _synthetic_device(index, complete, skew=0.0):
    digest = _digest(f'synthetic-{index}')
    length = 2048 + (index * 7919) % 90000
    line = LINES[index % 2]
    requested = 1796847000.0 + index * 13.7 + skew
    common = {'transfer_id': f'tx-sample-{index:04d}', 'family': f'field-{index % 9}',
              'edition': f'ed-{index:04d}', 'digest': digest, 'expected_bytes': length,
              'line': line, 'generation': 2 + index % 3, 'profile_rev': 1 + index % 4,
              'requested_at': requested}
    if complete:
        return common | {'received_bytes': length, 'completed_at': requested + 0.4,
                         'complete': True, 'digest_ok': True, 'aborted': False, 'abort_reason': None,
                         'millis': round(0.3 + (index % 7) * 0.05, 3)}
    return common | {'received_bytes': length // 3, 'completed_at': None,
                     'complete': False, 'digest_ok': False, 'aborted': True,
                     'abort_reason': 'client-closed',
                     'millis': round(0.2 + (index % 5) * 0.04, 3)}


def _synthetic_gateway(device_row):
    complete = device_row['complete']
    return {
        'transfer_id': device_row['transfer_id'], 'digest': device_row['digest'],
        'expected_bytes': device_row['expected_bytes'], 'line': device_row['line'],
        'generation': device_row['generation'], 'profile_rev': device_row['profile_rev'],
        'accepted_at': device_row['requested_at'] - 0.01,
        'ended_at': device_row['completed_at'] if complete else device_row['requested_at'] + 0.3,
        'sent_bytes': device_row['received_bytes'],
        'outcome': 'sent' if complete else 'aborted',
        'abort_reason': None if complete else 'ConnectionResetError',
    }


def build(live_dir, sample_dir):
    live_dir, sample_dir = Path(live_dir), Path(sample_dir)
    device_anchors = _read_jsonl(live_dir / 'device_signoffs.jsonl')
    gateway_anchors = _read_jsonl(live_dir / 'gateway_transfers.jsonl')
    if len(device_anchors) != 6 or len(gateway_anchors) != 6:
        raise SystemExit('真实演练流水应为六路各 6 条')
    manifest = []
    device_rows = []
    gateway_main = []

    def add_device(row, intent, source):
        clean = {field: row.get(field) for field in DEVICE_FIELDS}
        if 'lane' in row:
            clean['lane'] = row['lane']
        device_rows.append(clean)
        manifest.append({'line': len(device_rows), 'transfer_id': clean.get('transfer_id'),
                         'intent': intent, 'source': source})

    # 1) 六条真实演练记录原样落地。
    for row in device_anchors:
        add_device(row, 'live-drill-anchor', 'live/device_signoffs.jsonl')

    # 2) 十条原样重报：逐字段复制真实记录，仅来源行号不同。
    for index in range(RE_REPORTS):
        source_row = device_anchors[index % len(device_anchors)]
        add_device(dict(source_row), 'verbatim-re-report',
                   f'live anchor line {index % 6 + 1}')

    old_complete = next(row for row in device_anchors if row['lane'] == 'old-line-complete')
    aborted = next(row for row in device_anchors if row['lane'] == 'new-line-aborted')

    # 3) 复演第 1 轮专用：同摘要两次下载之一拿掉共同传输标识（原件保持不动）。
    stripped = dict(old_complete)
    stripped['transfer_id'] = None
    add_device(stripped, 'round1-transfer-id-removed', 'derived from old-line-complete anchor')
    # 主流水同步拿掉该传输的服务侧记录，制造第一轮“只能暂缓”的输入。
    gateway_main = [dict(row) for row in gateway_anchors
                    if row['transfer_id'] != old_complete['transfer_id']]

    seq = 0

    def next_seq():
        nonlocal seq
        seq += 1
        return seq

    # 4) 合成常规完整 / 未完整记录。
    for _ in range(146):
        row = _synthetic_device(next_seq(), complete=True)
        add_device(row, 'synthetic-complete', f'synthetic #{seq}')
        gateway_main.append(_synthetic_gateway(row))
    for _ in range(20):
        row = _synthetic_device(next_seq(), complete=False)
        add_device(row, 'synthetic-incomplete', f'synthetic #{seq}')
        gateway_main.append(_synthetic_gateway(row))

    # 5) 时钟偏差 / 迟到记录：设备时钟与服务侧相差很大，配对只认传输标识。
    for offset in range(4):
        row = _synthetic_device(next_seq(), complete=True, skew=(-900 if offset % 2 == 0 else 1800))
        add_device(row, 'clock-skew-late-record', 'synthetic with skewed device clock')
        gateway = _synthetic_gateway(row)
        gateway['accepted_at'] = 1796847000.0 + seq * 13.7 - 0.01
        gateway_main.append(gateway)

    # 6) 摘要冲突：设备摘要被篡改、与服务侧不一致。
    for _ in range(3):
        index = next_seq()
        row = _synthetic_device(index, complete=True)
        row['digest'] = _digest(f'tampered-{index}')
        row['digest_ok'] = False
        add_device(row, 'digest-mismatch-conflict', 'synthetic with tampered device digest')
        gateway_main.append(_synthetic_gateway(_synthetic_device(index, complete=True)))

    # 7) 服务侧缺失：设备有传输标识但网关无记录。
    for offset in range(2):
        index = next_seq()
        row = _synthetic_device(index, complete=True)
        row['transfer_id'] = f'tx-orphan-{offset + 1}'
        add_device(row, 'no-gateway-record-insufficient', 'synthetic orphan transfer id')

    # 8) 同摘要不同传输标识：成功传输的证据不得挪给同摘要的另一条。
    donor_index = next_seq()
    donor = _synthetic_device(donor_index, complete=True)
    donor['transfer_id'] = 'tx-donor-success'
    add_device(donor, 'same-digest-donor-success', 'synthetic donor transfer')
    gateway_main.append(_synthetic_gateway(donor))
    claimant_index = next_seq()
    claimant = _synthetic_device(claimant_index, complete=True)
    claimant['digest'] = donor['digest']
    claimant['expected_bytes'] = donor['expected_bytes']
    claimant['transfer_id'] = 'tx-claimant-missing'
    claimant['requested_at'] = donor['requested_at'] + 30
    add_device(claimant, 'same-digest-different-id-insufficient',
               'reuses donor digest, own transfer id has no gateway row')

    # 9) 第 3 轮复演专用冲突夹具：设备行在三轮共用，前两轮没有服务侧记录（暂缓），
    #     第 3 轮加入同一传输标识但 outcome=aborted 的服务侧行，判明确冲突。
    conflict_index = next_seq()
    conflict_device = _synthetic_device(conflict_index, complete=True)
    conflict_device['transfer_id'] = 'tx-round3-conflict'
    add_device(conflict_device, 'round3-device-complete-vs-server-aborted',
               'replay round 3 conflict fixture (insufficient until round 3)')
    conflict_gateway = _synthetic_gateway(conflict_device)
    conflict_gateway['outcome'] = 'aborted'
    conflict_gateway['sent_bytes'] = conflict_device['expected_bytes'] // 3
    conflict_gateway['abort_reason'] = 'BrokenPipeError'
    conflict_gateway['ended_at'] = conflict_device['requested_at'] + 0.25

    # 10) 后补证据对应的设备行：四条额外标识各有设备行；真实演练缺失的旧线完整
    #     传输本身已有锚点设备行，不再重复添加，避免与原样重报指纹撞车。
    for index in range(1, SUPPLEMENTS):
        row_index = next_seq()
        template = _synthetic_device(row_index, complete=True)
        template['transfer_id'] = f'tx-backfill-{index:02d}'
        template['family'] = 'backfill'
        template['edition'] = f'bf-{index:02d}'
        add_device(template, 'backfilled-evidence-device-side',
                   f'device row for supplement #{index}')
    # 配额补齐到 200：再加一条常规完整记录。
    filler = _synthetic_device(next_seq(), complete=True)
    add_device(filler, 'synthetic-complete', f'synthetic #{seq}')
    gateway_main.append(_synthetic_gateway(filler))

    if len(device_rows) != TARGET_ROWS:
        raise SystemExit(f'样件行数 {len(device_rows)} 不等于 {TARGET_ROWS}')

    supplement_rows = []
    missing_gateway = next(row for row in gateway_anchors
                           if row['transfer_id'] == old_complete['transfer_id'])
    supplement_rows.append(dict(missing_gateway))
    for index in range(1, SUPPLEMENTS):
        base = gateway_anchors[index % len(gateway_anchors)]
        row = dict(base)
        row['transfer_id'] = f'tx-backfill-{index:02d}'
        companion = next(r for r in device_rows if r.get('transfer_id') == f'tx-backfill-{index:02d}')
        # 后补服务侧记录与对应设备行必须在同一线路、代次和长度上对得上。
        row['digest'] = companion['digest']
        row['expected_bytes'] = companion['expected_bytes']
        row['line'] = companion['line']
        row['generation'] = companion['generation']
        row['profile_rev'] = companion['profile_rev']
        row['accepted_at'] = companion['requested_at'] - 0.01
        row['ended_at'] = companion['completed_at']
        row['sent_bytes'] = companion['expected_bytes']
        row['outcome'] = 'sent'
        row['abort_reason'] = None
        supplement_rows.append(row)

    sample_dir.mkdir(parents=True, exist_ok=True)
    device_path = sample_dir / 'device_signoffs_200.jsonl'
    gateway_path = sample_dir / 'gateway_ledger.jsonl'
    supplement_path = sample_dir / 'gateway_supplement.jsonl'
    _write_jsonl(device_path, device_rows)
    _write_jsonl(gateway_path, [{field: row[field] for field in GATEWAY_FIELDS} for row in gateway_main])
    _write_jsonl(supplement_path, [{field: row[field] for field in GATEWAY_FIELDS}
                                   for row in supplement_rows])
    (sample_dir / 'sample_manifest.json').write_text(
        json.dumps({'seed': SEED, 'rows': len(device_rows), 're_reports': RE_REPORTS,
                    'supplements': SUPPLEMENTS,
                    'live_anchor_transfer_ids': [row['transfer_id'] for row in device_anchors],
                    'entries': manifest}, ensure_ascii=False, indent=2, sort_keys=True) + '\n',
        encoding='utf-8')

    _build_replay_copies(sample_dir, device_path, gateway_path, supplement_path,
                         old_complete, conflict_device, conflict_gateway)
    return {
        'device_rows': len(device_rows),
        'gateway_main_rows': len(gateway_main),
        'supplement_rows': len(supplement_rows),
        'sample_dir': str(sample_dir),
    }


def _build_replay_copies(sample_dir, device_path, gateway_path, supplement_path,
                         old_complete, conflict_device, conflict_gateway):
    replay = sample_dir / 'replay'
    if replay.exists():
        shutil.rmtree(replay)
    # 第 1 轮：主流水缺旧线完整传输，设备侧对应行被拿掉共同传输标识。
    r1 = replay / 'round1'
    r1.mkdir(parents=True)
    shutil.copy(gateway_path, r1 / 'gateway_ledger.jsonl')
    shutil.copy(device_path, r1 / 'device_signoffs_200.jsonl')
    # 第 2 轮：补回来自原演练、能唯一对应的服务侧记录。
    r2 = replay / 'round2'
    r2.mkdir(parents=True)
    shutil.copy(gateway_path, r2 / 'gateway_ledger.jsonl')
    shutil.copy(device_path, r2 / 'device_signoffs_200.jsonl')
    shutil.copy(supplement_path, r2 / 'gateway_supplement.jsonl')
    # 第 3 轮：同一传输标识下设备完整、服务提前结束，验证冲突判定。
    r3 = replay / 'round3'
    r3.mkdir(parents=True)
    shutil.copy(gateway_path, r3 / 'gateway_ledger.jsonl')
    shutil.copy(supplement_path, r3 / 'gateway_supplement.jsonl')
    shutil.copy(device_path, r3 / 'device_signoffs_200.jsonl')
    _write_jsonl(r3 / 'gateway_conflict.jsonl',
                 [{field: conflict_gateway[field] for field in GATEWAY_FIELDS}])


if __name__ == '__main__':
    import argparse

    parser = argparse.ArgumentParser(description='扩充 200 条离线复查样件')
    parser.add_argument('--live', default='drill-out/live')
    parser.add_argument('--out', default='samples/signoff-review')
    options = parser.parse_args()
    print(json.dumps(build(options.live, options.out), ensure_ascii=False, indent=2, sort_keys=True))
