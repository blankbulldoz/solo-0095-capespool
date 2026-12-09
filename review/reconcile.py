"""离线复查对账引擎。

唯一配对键是两侧记录的同一个传输标识（transfer_id），再辅以摘要校验。
不使用时间窗口、线路名或摘要做猜测性配对：时钟有偏差、记录迟到或同摘要的
另一笔成功传输，都不能被当成本条签收的证据。
"""
from collections import defaultdict

from review.evidenceio import valid_digest, valid_id
from review.model import COMPLETE, CONFLICT, INCOMPLETE, INSUFFICIENT


def _index_gateway(rows):
    indexed = defaultdict(list)
    for row in rows:
        indexed[row.data['transfer_id']].append(row)
    return indexed


def _same_digest_other_ids(device_rows, transfer_id, digest):
    """同摘要但不同传输标识的其他设备记录（防止证据被张冠李戴）。"""
    others = []
    for row in device_rows:
        data = row.data
        if data.get('digest') == digest and data.get('transfer_id') != transfer_id:
            others.append(row.locator.as_dict())
    return others


def reconcile(device_rows, gateway_rows):
    gateway_index = _index_gateway(gateway_rows)
    consumed = set()
    checklist = []

    for device in device_rows:
        item = _judge_device(device, device_rows, gateway_index, consumed)
        checklist.append(item)

    # 服务侧有记录但设备侧没有对应签收（含后补证据覆盖不到的传输）。
    for transfer_id, matches in gateway_index.items():
        if transfer_id in consumed:
            continue
        for gateway in matches:
            checklist.append({
                'verdict': INSUFFICIENT,
                'reason': 'gateway-without-device-record',
                'transfer_id': transfer_id,
                'digest': gateway.data['digest'],
                'device_record': None,
                'gateway_record': gateway.locator.as_dict(),
                'gateway_outcome': gateway.data['outcome'],
                'supplement': gateway.supplement,
                'duplicate_of': None,
                'same_digest_other_transfers': [],
                'issues': ['服务侧存在传输记录，但设备侧没有同标识签收，不能据此确认签收'],
            })
    return checklist


def _judge_device(device, all_devices, gateway_index, consumed):
    data = device.data
    transfer_id = data.get('transfer_id')
    base = {
        'transfer_id': transfer_id if isinstance(transfer_id, str) else None,
        'digest': data.get('digest'),
        'device_record': device.locator.as_dict(),
        'gateway_record': None,
        'gateway_outcome': None,
        'supplement': False,
        'duplicate_of': None,
        'same_digest_other_transfers': [],
        'issues': [],
    }
    if not transfer_id or not valid_id(transfer_id):
        base['verdict'] = INSUFFICIENT
        base['reason'] = 'missing-transfer-id'
        base['issues'].append('设备记录缺少可核对的共同传输标识，无法与服务侧配对，暂缓')
        return base
    if not valid_digest(data.get('digest')):
        base['verdict'] = INSUFFICIENT
        base['reason'] = 'invalid-digest'
        base['issues'].append('摘要字段不合法，无法核对内容身份')
        return base

    base['same_digest_other_transfers'] = _same_digest_other_ids(all_devices, transfer_id, data['digest'])
    matches = gateway_index.get(transfer_id, [])
    if not matches:
        base['verdict'] = INSUFFICIENT
        base['reason'] = 'no-gateway-record'
        base['issues'].append('服务侧没有同传输标识的接单记录，不能用同摘要的其他传输替代，暂缓')
        return base
    if len(matches) > 1:
        base['verdict'] = INSUFFICIENT
        base['reason'] = 'ambiguous-gateway-record'
        base['gateway_record'] = [row.locator.as_dict() for row in matches]
        base['issues'].append('同一传输标识对应多条服务侧记录，无法唯一对应，暂缓')
        return base

    gateway = matches[0]
    consumed.add(transfer_id)
    base['gateway_record'] = gateway.locator.as_dict()
    base['gateway_outcome'] = gateway.data['outcome']
    base['supplement'] = gateway.supplement
    issues = _contradictions(data, gateway.data)
    if issues:
        base['verdict'] = CONFLICT
        base['reason'] = 'two-side-conflict'
        base['issues'] = issues
        return base

    if data['complete'] and gateway.data['outcome'] == 'sent':
        base['verdict'] = COMPLETE
        base['reason'] = 'two-side-complete'
        return base
    if data.get('aborted') and gateway.data['outcome'] == 'aborted':
        base['verdict'] = INCOMPLETE
        base['reason'] = 'two-side-incomplete'
        base['issues'].append('两侧一致显示传输提前结束，本次未完整签收')
        return base
    base['verdict'] = CONFLICT
    base['reason'] = 'unexplained-state'
    base['issues'].append(
        f"两侧状态无法对应（设备 complete={data['complete']}，服务 outcome={gateway.data['outcome']}）")
    return base


def _contradictions(device, gateway):
    issues = []
    if device['digest'] != gateway['digest']:
        issues.append(f"摘要不一致：设备 {device['digest']} / 服务 {gateway['digest']}")
    if device.get('line') != gateway['line']:
        issues.append(f"线路不一致：设备 {device.get('line')} / 服务 {gateway['line']}")
    if device.get('generation') != gateway['generation']:
        issues.append(f"线路代次不一致：设备 {device.get('generation')} / 服务 {gateway['generation']}")
    if device.get('expected_bytes') != gateway['expected_bytes']:
        issues.append('约定传输长度不一致')
    if gateway['outcome'] == 'sent' and gateway.get('sent_bytes') != gateway['expected_bytes']:
        issues.append('服务侧记为发送完成但发送字节数不等于约定长度')
    if device.get('complete') and device.get('received_bytes') != device['expected_bytes']:
        issues.append('设备记为完整但接收字节数不等于约定长度')
    if device.get('complete') and not device.get('digest_ok'):
        issues.append('设备记为完整但摘要校验未通过')
    # 同一传输两侧结论直接矛盾：设备称完整签收，服务侧却是提前结束。
    if device.get('complete') and gateway['outcome'] == 'aborted':
        issues.append('设备完整签收与服务侧提前结束互相矛盾')
    if device.get('aborted') and gateway['outcome'] == 'sent' and not device.get('complete'):
        issues.append('设备中途断开与服务侧发送完成互相矛盾')
    if gateway['outcome'] == 'aborted' and gateway.get('sent_bytes', 0) > gateway['expected_bytes']:
        issues.append('服务侧已发送字节数超过约定长度')
    return issues


def mark_duplicates(checklist, device_rows):
    """原样重报：除来源行号外内容完全一致的设备记录，指向首条并沿用判定。"""
    seen = {}
    for row in device_rows:
        key = _fingerprint(row.data)
        if key in seen:
            seen[key].append(row.locator)
        else:
            seen[key] = [row.locator]
    first_locator = {}
    for key, locators in seen.items():
        for locator in locators[1:]:
            first_locator[(locator.file, locator.line)] = locators[0].as_dict()
    for item in checklist:
        loc = item.get('device_record')
        if isinstance(loc, dict):
            duplicate = first_locator.get((loc['file'], loc['line']))
            if duplicate:
                item['duplicate_of'] = duplicate
                item['issues'].append('该记录为另一条设备记录的原样重报，判定与首条一致')
    return checklist


def _fingerprint(data):
    # 原样重报判定只看记录内容，不看来源行号；时间戳等字段不同即不算原样。
    return tuple(sorted((key, value) for key, value in data.items()))
