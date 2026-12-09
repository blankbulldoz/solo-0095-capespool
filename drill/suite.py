"""成套校准套件 · 真实多容器演练。

叙事与验收口径（对应任务单）：

1. 旧套件 ``suit-old-*`` 由主表 / 补偿表 / 说明包三件各 256 KiB 组成，先确认并
   激活为设备当前指针；设备在切线前逐件实读，摘要与源一致。
2. 六路首发流在整个操作窗口持续发布新版本并回读范围，全部成功。
3. 新套件 ``suit-new-*`` 引用旧套件的主表、补偿表两个既有版本，外加一个后到的
   说明包 ``note-v2``。末件未发布时，登记只落 ``pending``，任何设备读取都拿不到
   半套；同一标识换成员的重试被 409 拒绝且原套件保留。
4. 期间在 headland（连续 BLOB）与 channel（4 KiB 分片）两个真实容器之间完成一次
   线路接替（切线）。切线后旧套件的成员摘要逐字节保持一致，两侧卷内对象各自实读
   核验；共享成员在每个卷内只有一个内容对象。
5. 末件补齐后立即重试同一套件登记，2 秒内确认新套件；重试与多次 GET 的成员摘要
   完全一致，再把设备指针切到新套件并逐件下载核验。
6. 最后把线路反向归还初始容器（保持演练可重复），汇总六路首发证据与双容器核算。

入口：``docker compose run --rm --no-deps client python -m drill.suite --lanes 6``
本地直跑（无 Docker）可用 ``CAPE_ORIGIN`` / ``CAPE_HEADLAND_URL`` /
``CAPE_CHANNEL_URL`` 指向本机进程。
"""

import argparse
import hashlib
import json
import random
import sys
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor

from drill import client, evidence, traffic
from drill.client import (CHANNEL_ORIGIN, HEADLAND_ORIGIN, call, json_call,
                          require, wait_for)
from drill.input import Inputs
from drill.input import Edition

MEMBER_SIZE = 256 * 1024
ROLES = ('main', 'comp', 'note')
ROLE_NAMES = {'main': '主表', 'comp': '补偿表', 'note': '说明包'}


def sha256_raw(raw):
    return hashlib.sha256(raw).hexdigest()


def make_edition(family, edition, seed):
    raw = random.Random(seed).randbytes(MEMBER_SIZE)
    return Edition(family, edition, f'{family}.{edition}', raw)


def suite_request(suite_id, members=None, method='PUT', codes=(200, 201, 409), path_suffix=''):
    path = f'/cape/suite/{suite_id}{path_suffix}'
    raw = json.dumps({'members': members}, ensure_ascii=False).encode() if members is not None else None
    headers = {'Content-Type': 'application/json'} if raw is not None else {}
    status, _, payload, ms = call(path, method, raw, headers, codes)
    return status, json.loads(payload), ms


def suite_get(suite_id, codes=(200, 404, 409)):
    status, body, _ = json_call(f'/cape/suite/{suite_id}', codes=codes)
    return status, body


def fetch_full(item):
    """Download an edition through the gateway and verify bytes + strong ETag."""
    status, headers, body, ms = call(item.url, 'GET', codes=(200,))
    digest = sha256_raw(body)
    require(status == 200, f'{item.edition} full download status {status}')
    require(body == item.raw, f'{item.edition} bytes differ from source')
    require(headers['ETag'] == f'"{item.digest}"', f'{item.edition} ETag mismatch')
    require(digest == item.digest, f'{item.edition} digest mismatch')
    return {'digest': digest, 'bytes': len(body), 'line': headers.get('X-Cape-Line'),
            'generation': int(headers['X-Cape-Generation']), 'profile': int(headers['X-Cape-Profile']),
            'millis': round(ms, 3)}


def depot_side(side, origin, keys):
    _, inventory, _ = json_call('/inventory', origin=origin)
    rows = {entry['digest']: entry for entry in inventory['objects']}
    _, proof, _ = json_call('/proof', 'POST', {'keys': keys}, origin=origin)
    require(proof['identity'] == inventory['identity'], f'{side} identity drifted during proof')
    facts = {}
    for key in keys:
        require(key in rows, f'{side} inventory missing {key[:12]}')
        require(rows[key]['size'] == MEMBER_SIZE and rows[key]['created'] == 1,
                f'{side} object row not unique/size-wrong for {key[:12]}')
        facts[key] = proof['facts'][key]
        require(facts[key] == [key, MEMBER_SIZE], f'{side} actual bytes proof failed for {key[:12]}')
    return {'side': side, 'origin': origin, 'incarnation': inventory['identity']['incarnation'],
            'layout': inventory['identity']['layout'], 'objects': len(inventory['objects']),
            'verified_keys': len(keys), 'facts': facts,
            'shared_rows': {k: rows[k] for k in keys}}


def wait_suite_bytes_both(keys, timeout=90):
    """Wait until every suite digest reads back correctly from BOTH containers.

    The six publish lanes keep producing unrelated blobs, so waiting on the
    global catalog backlog (which counts the whole churn) is the wrong gate;
    the suite's own four contents are the actual claimability requirement.
    """
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        ready = True
        for origin in (HEADLAND_ORIGIN, CHANNEL_ORIGIN):
            _, proof, _ = json_call('/proof', 'POST', {'keys': keys}, origin=origin)
            for key in keys:
                if proof['facts'].get(key) != [key, MEMBER_SIZE]:
                    ready = False
        if ready:
            return
        time.sleep(0.25)
    raise RuntimeError('suite member bytes did not become readable on both containers')


def suite_lane(inputs, number, halt, ready, stats):
    publishes = reads = 0
    errors = []
    first_at = last_at = None
    n = 0
    while not halt.is_set():
        item = inputs.edition(f'suite-live-{number}-{n}', 3072)
        started = time.monotonic()
        try:
            receipt, _ = traffic.publish(item)
            publishes += 1
            if first_at is None:
                first_at = started
            last_at = time.monotonic()
            read = traffic.device(item, 301, 431)
            reads += 1
            stats['events'].append({'lane': number, 'begin': started, 'end': time.monotonic(),
                                    'receipt': receipt['receipt'], 'line': read['line']})
        except Exception as error:  # noqa: BLE001 - recorded as drill evidence
            errors.append(f'{type(error).__name__}: {error}')
            if len(errors) > 5:
                break
        finally:
            ready[number].set()
        n += 1
        time.sleep(0.10)
    stats['lanes'][number] = {'publishes': publishes, 'reads': reads,
                              'errors': errors, 'first_at': first_at, 'last_at': last_at}


def collect_lane_stats(stats, lanes):
    lane_reports = []
    total_publishes = total_reads = 0
    all_errors = []
    for number in range(lanes):
        row = stats['lanes'][number]
        if row is None:
            row = {'publishes': 0, 'reads': 0, 'errors': ['lane thread did not report'],
                   'first_at': None, 'last_at': None}
        lane_reports.append(row)
        total_publishes += row['publishes']
        total_reads += row['reads']
        all_errors.extend(f'lane-{number}: {error}' for error in row['errors'])
    timed = [row for row in lane_reports if row['first_at'] and row['last_at']]
    return {'lanes': lanes, 'first_publishes': total_publishes, 'range_reads': total_reads,
            'errors': len(all_errors), 'error_detail': all_errors[:5],
            'span_seconds': round(max((row['last_at'] - row['first_at'] for row in timed), default=0), 3),
            'per_lane': lane_reports}


def wait_phase(phase, active=None, timeout=60):
    def observe():
        return client.state()['route']
    route = wait_for(observe, lambda r: r['phase'] == phase and (active is None or r['active'] == active),
                     timeout=timeout)
    return route


def pair_and_inspect(windows, label):
    t0 = time.monotonic()
    paired = client.operation('pair')
    windows.append({'window': f'{label}-pair', 'begin': t0, 'end': time.monotonic(),
                    'generation': paired['generation'], 'from': paired.get('active'),
                    'to_candidate': paired.get('other')})
    # 六路发流仍在产生新对象，全局 backlog 瞬时为零不是可靠门禁；inspect 对
    # 目录边界内的候选字节做独立实读，clear 才是可换线的就绪信号。
    cleared = wait_for(lambda: client.operation('inspect'), lambda report: report['clear'], timeout=120)
    return paired, cleared


def switch_forward(windows, label):
    t0 = time.monotonic()
    route = wait_for(lambda: client.operation('switch', codes=(200, 409)),
                     lambda result: result.get('phase') == 'draining', timeout=120)
    windows.append({'window': f'{label}-switch', 'begin': t0, 'end': time.monotonic(),
                    'generation': route['generation'], 'active': route['active'],
                    'active_volume': route['active_volume']})
    return route


def finish_to_solo(timeout=120):
    return wait_for(lambda: client.operation('finish', codes=(200, 409)),
                    lambda result: result.get('phase') == 'solo', timeout=timeout)


def recover_to_solo():
    """收敛上一次中断演练可能留下的 paired/draining 状态（不重复 pair）。"""
    route = client.state()['route']
    if route['phase'] == 'draining':
        finish_to_solo()
        route = client.state()['route']
    if route['phase'] == 'paired':
        wait_for(lambda: client.operation('inspect'), lambda report: report['clear'], timeout=120)
        switch_forward([], 'startup-recovery')
        finish_to_solo()
        route = client.state()['route']
    return route


def return_home(home):
    """Bring the route back to the starting side in solo phase (re-runnable drill)."""
    route = client.state()['route']
    if route['phase'] == 'draining':
        finish_to_solo()
        route = client.state()['route']
    if route['phase'] == 'paired':
        client.operation('switch', codes=(200, 409))
        finish_to_solo()
        route = client.state()['route']
    if route['active'] != home:
        pair_and_inspect([], 'restore')
        switch_forward([], 'restore-back')
        finish_to_solo()
    final = client.state()['route']
    require(final['phase'] == 'solo' and final['active'] == home,
            f'route not restored to solo/{home}: {final}')
    return final


def run_suite(lanes=6):
    run_id = uuid.uuid4().hex[:10]
    family = f'capsuite-{run_id}'
    old_id = f'suit-old-{run_id}'
    new_id = f'suit-new-{run_id}'

    initial = client.state()['route']
    if initial['phase'] != 'solo':
        # 可能是上一次中断的演练留下的交接状态：先收敛回独送，再以当前活动侧为起点。
        initial = recover_to_solo()
    home = initial['active']
    require(initial['phase'] == 'solo', 'suite drill could not recover to solo phase')
    windows = []
    checkpoints = {}
    conflicts = []

    # ---- 1. 旧套件：三件各 256 KiB 的既有校准版本 -----------------------
    old_items = {
        'main': make_edition(family, 'main-v1', f'{run_id}-main'),
        'comp': make_edition(family, 'comp-v1', f'{run_id}-comp'),
        'note': make_edition(family, 'note-v1', f'{run_id}-note'),
    }
    old_receipts = {}
    for role in ROLES:
        receipt, _ = traffic.publish(old_items[role], 201)
        old_receipts[role] = receipt
    old_spec = [{'role': role, 'family': family, 'edition': old_items[role].edition} for role in ROLES]
    expected_old_digests = [old_items[r].digest for r in ROLES]

    status, old_manifest, old_ms = suite_request(old_id, old_spec)
    require(status == 201, f'old suite confirm expected 201 got {status}: {old_manifest}')
    require(old_manifest['status'] == 'confirmed', 'old suite not confirmed')
    require(old_manifest['member_digests'] == expected_old_digests, 'old suite frozen digests mismatch')
    require(len(old_manifest['suite_digest']) == 64, 'suite digest missing')
    _, activated, _ = json_call(f'/cape/suite/{old_id}/activate', 'POST', {}, codes=(200,))
    _, current_before, _ = json_call('/cape/suite/current')
    require(current_before['suite'] == old_id, 'device pointer did not start on old suite')

    # 切线前设备领取旧套件
    before = {}
    for role in ROLES:
        before[role] = fetch_full(old_items[role])
    checkpoints['before_cutover'] = {
        'suite': old_id, 'member_digests': [before[r]['digest'] for r in ROLES],
        'lines': {r: before[r]['line'] for r in ROLES},
        'suite_digest': old_manifest['suite_digest'],
    }
    require(all(before[r]['line'] == home for r in ROLES), 'pre-cut downloads did not pin home line')

    # ---- 2. 六路首发流全程持续 -----------------------------------------
    lane_inputs = Inputs()
    halt = threading.Event()
    ready = [threading.Event() for _ in range(lanes)]
    stats = {'lanes': [None] * lanes, 'events': []}
    executor = ThreadPoolExecutor(max_workers=lanes)
    jobs = [executor.submit(suite_lane, lane_inputs, number, halt, ready, stats)
            for number in range(lanes)]
    succeeded = False
    lane_summary = None
    try:
        require(all(mark.wait(20) for mark in ready), 'six publish lanes did not all start')

        # ---- 3. 新套件：两个既有版本 + 一个后到版本（尚未发布） ----------
        late_item = make_edition(family, 'note-v2', f'{run_id}-note-late')
        new_spec = [
            {'role': 'main', 'family': family, 'edition': 'main-v1'},
            {'role': 'comp', 'family': family, 'edition': 'comp-v1'},
            {'role': 'note', 'family': family, 'edition': 'note-v2'},
        ]
        t_pending = time.monotonic()
        status, pending_body, pending_ms = suite_request(new_id, new_spec, codes=(409,))
        require(status == 409 and pending_body.get('reason') == 'suite-incomplete',
                f'pending new suite should be 409 suite-incomplete: {status} {pending_body}')
        require([m['role'] for m in pending_body['missing']] == ['note'],
                f'pending missing should name only the late note: {pending_body.get("missing")}')
        status, got_pending = suite_get(new_id, codes=(409,))
        require(status == 409 and got_pending.get('reason') == 'suite-not-confirmed',
                'device GET must not expose an unconfirmed suite')
        status, confirm_pending, _ = suite_request(new_id, method='POST', codes=(409,),
                                                   path_suffix='/confirm')
        require(status == 409 and confirm_pending.get('reason') == 'suite-incomplete',
                'confirm on incomplete suite must stay rejected')

        # 同规范重试仍停留在 pending，且不产生第二份套件
        status, replay_pending, _ = suite_request(new_id, new_spec, codes=(409,))
        require(status == 409 and replay_pending.get('suite') == new_id, 'pending retry lost suite id')

        # ---- 4. 同标识换成员：拒绝并保留原套件（pending 阶段） ----------
        changed_spec = [
            {'role': 'main', 'family': family, 'edition': 'main-v1'},
            {'role': 'comp', 'family': family, 'edition': 'comp-v1'},
            {'role': 'note', 'family': family, 'edition': 'note-v1'},  # 新套件末件换成旧说明包
        ]
        old_changed_spec = [
            {'role': 'main', 'family': family, 'edition': 'main-v1'},
            {'role': 'comp', 'family': family, 'edition': 'comp-v1'},
            {'role': 'note', 'family': family, 'edition': 'note-v2'},  # 旧套件换成后到说明包
        ]
        status, conflict_body, _ = suite_request(new_id, changed_spec, codes=(409,))
        require(status == 409 and conflict_body.get('reason') == 'suite-conflict',
                f'changed members must conflict: {status} {conflict_body}')
        conflicts.append({'phase': 'pending-new', 'status': status, 'reason': conflict_body['reason']})
        status, retained = suite_get(new_id, codes=(409,))
        require(retained['reason'] == 'suite-not-confirmed'
                and [m['role'] for m in retained['missing']] == ['note'],
                'conflict retry mutated the original pending suite')

        # 已确认的旧套件换成员同样拒绝，原回执与摘要不动
        status, old_conflict, _ = suite_request(old_id, old_changed_spec, codes=(409,))
        require(status == 409 and old_conflict.get('reason') == 'suite-conflict',
                'confirmed suite must reject member changes')
        conflicts.append({'phase': 'confirmed-old', 'status': status, 'reason': old_conflict['reason']})
        _, old_again = suite_get(old_id)
        require(old_again['suite_digest'] == old_manifest['suite_digest']
                and old_again['receipt'] == old_manifest['receipt'],
                'old suite receipt/digest changed after conflict')

        # 未确认的新套件不得抢占设备当前指针
        status, activate_pending, _ = suite_request(new_id, method='POST', codes=(409,),
                                                   path_suffix='/activate')
        require(status == 409 and activate_pending.get('reason') == 'suite-not-confirmed',
                'pointer must not move to a pending suite')
        _, current_still_old, _ = json_call('/cape/suite/current')
        require(current_still_old['suite'] == old_id, 'device pointer leaked to half suite')

        # ---- 5. 跨两个实际存储容器切线（headland <-> channel） ----------
        paired, inspection = pair_and_inspect(windows, 'forward')
        forward = switch_forward(windows, 'forward')
        new_active = forward['active']
        require(new_active != home, 'forward cutover did not change active container')

        # 切线后设备仍领取旧套件，摘要与切线前/重试完全一致
        post_old = {}
        for role in ROLES:
            post_old[role] = fetch_full(old_items[role])
        checkpoints['after_cutover_old'] = {
            'suite': old_id, 'member_digests': [post_old[r]['digest'] for r in ROLES],
            'lines': {r: post_old[r]['line'] for r in ROLES},
        }
        require(checkpoints['after_cutover_old']['member_digests'] == expected_old_digests,
                'old suite digests changed across cutover')
        require(all(post_old[r]['line'] == new_active for r in ROLES),
                'post-cut downloads did not pin the new line')
        retry_digests = []
        for _ in range(3):
            _, retry_manifest = suite_get(old_id)
            retry_digests.append(retry_manifest['member_digests'])
        require(all(d == expected_old_digests for d in retry_digests), 'old suite retry digests unstable')
        checkpoints['old_retry_digest_lists'] = retry_digests

        # 两个真实容器的独立实读核算 + 共享成员去重证据
        old_keys = expected_old_digests
        head_report = depot_side('headland', HEADLAND_ORIGIN, old_keys)
        channel_report = depot_side('channel', CHANNEL_ORIGIN, old_keys)
        require(head_report['incarnation'] != channel_report['incarnation'],
                'the two depots share one volume identity')
        route_now = client.state()['route']
        volume_by_side = {'headland': route_now['active_volume'] if route_now['active'] == 'headland'
                          else route_now['other_volume'],
                          'channel': route_now['active_volume'] if route_now['active'] == 'channel'
                          else route_now['other_volume']}
        require(head_report['incarnation'] == volume_by_side['headland'], 'headland volume mismatch')
        require(channel_report['incarnation'] == volume_by_side['channel'], 'channel volume mismatch')
        shared_keys = [old_items['main'].digest, old_items['comp'].digest]
        for container_report in (head_report, channel_report):
            for key in shared_keys:
                require(container_report['shared_rows'][key]['created'] == 1,
                        'shared member duplicated as object')

        # ---- 6. 末件后到（在切线后的活动容器首发），2 秒内确认新套件 ----
        t_fill_begin = time.monotonic()
        late_receipt, late_ms = traffic.publish(late_item, 201)
        t_fill_end = time.monotonic()
        require(late_receipt['digest'] == late_item.digest, 'late edition receipt digest wrong')
        expected_new_digests = [old_items['main'].digest, old_items['comp'].digest, late_item.digest]

        confirm_begin = time.monotonic()
        status, new_manifest, suite_ms = suite_request(new_id, new_spec, codes=(201, 200))
        confirm_end = time.monotonic()
        fill_to_confirm_ms = round((confirm_end - t_fill_end) * 1000, 3)
        confirm_call_ms = round(suite_ms, 3)
        require(status == 201, f'new suite should confirm on first retry after fill: {status}')
        require(new_manifest['status'] == 'confirmed', 'new suite manifest not confirmed')
        require(new_manifest['member_digests'] == expected_new_digests,
                f'new suite frozen digests wrong: {new_manifest["member_digests"]}')
        require(fill_to_confirm_ms <= 2000, f'new suite confirmation took {fill_to_confirm_ms} ms (>2s)')
        new_suite_digest = new_manifest['suite_digest']

        # 同标识同成员重试：原回执、原摘要
        status, replay_new, replay_ms = suite_request(new_id, new_spec, codes=(200,))
        require(status == 200 and replay_new['receipt'] == new_manifest['receipt']
                and replay_new['suite_digest'] == new_suite_digest, 'suite retry produced a new suite')
        status, confirm_alias, _ = suite_request(new_id, method='POST', codes=(200,),
                                                 path_suffix='/confirm')
        require(status == 200 and confirm_alias['suite_digest'] == new_suite_digest,
                'confirm alias changed the frozen suite')
        stable_lists = []
        for _ in range(3):
            _, got = suite_get(new_id)
            stable_lists.append(got['member_digests'])
        require(all(d == expected_new_digests for d in stable_lists), 'new suite retry digests unstable')

        # 切设备指针到新套件（切线层面的成套接替）
        _, activated_new, _ = json_call(f'/cape/suite/{new_id}/activate', 'POST', {}, codes=(200,))
        require(activated_new['suite_digest'] == new_suite_digest, 'activate returned wrong suite')
        _, current_new, _ = json_call('/cape/suite/current')
        require(current_new['suite'] == new_id and current_new['member_digests'] == expected_new_digests,
                'device current pointer did not switch to new suite')
        _, activate_replay, _ = json_call(f'/cape/suite/{new_id}/activate', 'POST', {}, codes=(200,))
        require(activate_replay['receipt'] == new_manifest['receipt'], 'activate replay changed receipt')

        # 设备在切线后 + 重试后领取新套件全部成员，摘要一致
        new_checks = {}
        for role, item in (('main', old_items['main']), ('comp', old_items['comp']), ('note', late_item)):
            new_checks[role] = fetch_full(item)
        checkpoints['after_confirm_new'] = {
            'suite': new_id, 'member_digests': [new_checks[r]['digest'] for r in ROLES],
            'lines': {r: new_checks[r]['line'] for r in ROLES},
            'millis': {r: new_checks[r]['millis'] for r in ROLES},
        }
        require(checkpoints['after_confirm_new']['member_digests'] == expected_new_digests,
                'device-downloaded new suite digests differ from frozen manifest')
        require(all(new_checks[r]['line'] == new_active for r in ROLES),
                'new suite downloads did not use post-cut active line')
        # 再重试一轮领取
        for role, item in (('main', old_items['main']), ('comp', old_items['comp']), ('note', late_item)):
            again = fetch_full(item)
            require(again['digest'] == new_checks[role]['digest'], f'{role} retry digest drifted')

        # 已确认新套件换成员仍拒绝并保留
        status, new_conflict, _ = suite_request(new_id, changed_spec, codes=(409,))
        require(status == 409 and new_conflict.get('reason') == 'suite-conflict',
                'confirmed new suite accepted changed members')
        conflicts.append({'phase': 'confirmed-new', 'status': status, 'reason': new_conflict['reason']})
        _, new_retained = suite_get(new_id)
        require(new_retained['suite_digest'] == new_suite_digest
                and new_retained['receipt'] == new_manifest['receipt'],
                'new suite was not retained after conflict retry')

        # ---- 7. 新套件字节在两个容器均可实读，双容器统一核算 ------------
        all_keys = expected_old_digests + [late_item.digest]
        wait_suite_bytes_both(all_keys)
        head_final = depot_side('headland', HEADLAND_ORIGIN, all_keys)
        channel_final = depot_side('channel', CHANNEL_ORIGIN, all_keys)
        distinct_logical = len(set(all_keys))
        require(distinct_logical == 4, 'expected 3 old + 1 late distinct contents (2 shared)')

        # 六路首发已覆盖登记、冲突、切线、补齐、确认与领取全过程；此刻停止
        # 发流，让归还线路时的待复制队列有界，排空与收尾即可确定性完成。
        halt.set()
        executor.shutdown(wait=True)
        lane_summary = collect_lane_stats(stats, lanes)
        require(lane_summary['errors'] == 0,
                f'six lanes reported errors: {lane_summary["error_detail"]}')
        require(lane_summary['first_publishes'] >= lanes * 10,
                f'too few first publishes: {lane_summary["first_publishes"]}')
        require(lane_summary['range_reads'] == lane_summary['first_publishes'],
                'lane read/publish count mismatch')
        # 六路发流必须在切线操作之前、跨越切线窗口、并在换线之后都有实际请求，
        # 而不只是在某个几十毫秒的 RPC 子窗口里碰巧相交。
        pair_window = next(w for w in windows if w['window'] == 'forward-pair')
        switch_window = next(w for w in windows if w['window'] == 'forward-switch')
        events = stats['events']
        traffic_before_pair = sum(1 for e in events if e['end'] <= pair_window['begin'])
        traffic_across_cutover = sum(
            1 for e in events
            if e['begin'] <= switch_window['end'] and e['end'] >= pair_window['begin'])
        traffic_after_switch = sum(1 for e in events if e['begin'] >= switch_window['end'])
        window_overlap = {
            'forward-pair-rpc': sum(
                1 for e in events
                if e['begin'] <= pair_window['end'] and e['end'] >= pair_window['begin']),
            'forward-switch': sum(
                1 for e in events
                if e['begin'] <= switch_window['end'] and e['end'] >= switch_window['begin']),
            'traffic_before_pair': traffic_before_pair,
            'traffic_across_cutover': traffic_across_cutover,
            'traffic_after_switch': traffic_after_switch,
        }
        require(traffic_before_pair > 0, 'no six-lane traffic before the cutover pair')
        require(traffic_across_cutover > 0, 'six-lane traffic did not span the cutover')
        require(traffic_after_switch > 0, 'no six-lane traffic after the switch')

        # ---- 8. 队列排空后归还初始线路，保持演练可重复 -------------------
        wait_for(client.state, lambda s: s['backlog'] == 0, timeout=120)
        restored = return_home(home)
        windows.append({'window': 'restore-home', 'end': time.monotonic(), 'active': restored['active']})

        # 归还后设备摘要依旧一致
        _, current_final, _ = json_call('/cape/suite/current')
        require(current_final['suite'] == new_id
                and current_final['member_digests'] == expected_new_digests,
                'current suite changed during route restore')
        post_restore = {r: fetch_full(old_items[r]) for r in ROLES}
        require([post_restore[r]['digest'] for r in ROLES] == expected_old_digests,
                'old suite bytes not claimable after route restore')

        report = {
            'workflow': 'suite',
            'run_id': run_id,
            'member_size_bytes': MEMBER_SIZE,
            'member_count': 3,
            'old_suite': {'id': old_id, 'receipt': old_manifest['receipt'],
                          'suite_digest': old_manifest['suite_digest'],
                          'member_digests': expected_old_digests,
                          'edition_receipts': old_receipts},
            'new_suite': {'id': new_id, 'receipt': new_manifest['receipt'],
                          'suite_digest': new_suite_digest,
                          'member_digests': expected_new_digests,
                          'shared_digests': shared_keys,
                          'late_edition': {'family': family, 'edition': 'note-v2',
                                           'receipt': late_receipt['receipt'],
                                           'digest': late_item.digest}},
            'timing_ms': {'late_publish_call': round(late_ms, 3),
                          'fill_to_confirm': fill_to_confirm_ms,
                          'suite_confirm_call': confirm_call_ms,
                          'confirm_within_2s': fill_to_confirm_ms <= 2000,
                          'pending_submit_call': round(pending_ms, 3),
                          'old_confirm_call': round(old_ms, 3)},
            'checkpoints': checkpoints,
            'conflict_rejections': conflicts,
            'cutover_windows': windows,
            'containers': {
                'home_start': home,
                'forward_active': new_active,
                'restored_active': restored['active'],
                'headland': {k: head_final[k] for k in ('incarnation', 'layout', 'objects', 'verified_keys')},
                'channel': {k: channel_final[k] for k in ('incarnation', 'layout', 'objects', 'verified_keys')},
                'shared_member_object_rows_per_container': 1,
                'distinct_logical_contents': distinct_logical,
            },
            'lanes': lane_summary,
            'window_lane_overlap': window_overlap,
            'lane_events_sample': stats['events'][:6],
        }
        evidence.write(report)
        succeeded = True
        print(f"SUITE-DRILL-OK old={old_id} new={new_id} "
              f"publishes={lane_summary['first_publishes']} confirm={fill_to_confirm_ms}ms",
              file=sys.stderr, flush=True)
        return report
    finally:
        halt.set()
        executor.shutdown(wait=True)
        if not succeeded:
            # 场景断言失败时仍输出六路统计，便于排障；原始异常继续向上抛
            failure_lanes = lane_summary or collect_lane_stats(stats, lanes)
            evidence.write({'workflow': 'suite', 'failed_before_report': True, 'lanes': failure_lanes})


def main(argv=None):
    parser = argparse.ArgumentParser(description='岬递成套校准套件演练（三件 256 KiB × 两容器 × 六路首发）')
    parser.add_argument('--lanes', type=int, default=6, choices=range(2, 13), metavar='2..12')
    args = parser.parse_args(argv)
    run_suite(lanes=args.lanes)


if __name__ == '__main__':
    main()
