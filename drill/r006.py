"""r006 三次演示：换线后旧慢速流的热调档接管、断开释放与六路首发。

演示一 ``takeover``
    用原慢档（8 KiB/段、30 ms 间隔）开始读 850,000 字节标定包；设备收到首个
    8 KiB 后执行换线并把传输设定改为快档（64 KiB/段、0 间隔）。从接到首字节
    起，完整旧流必须在 1.8 秒内结束；响应仍锁定原请求选中的线路、字节范围与
    强 ETag。换线前后各发一个节奏探针，头部线路/修订与到达节奏均可区分。
    另保留一次旧修订 PUT /cape/profile 被 409 stale-profile 拒绝的证据。

演示二 ``disconnect``
    再开一条慢档旧线流，在换线与更改设定期间由客户端主动断开；随后轮询旧线
    在途计数归零并顺利 finish 回独送，证明残留连接状态不会让收尾永久等待。

演示三 ``lanes``
    运行项目自带的 ``drill.run.scenario(lanes=6)`` 六路并发全流程演练，六路
    首发全部成功，并独立核对两侧卷字节。

用法（Compose 内）::

    docker compose run --rm --no-deps client python -m drill.r006 --lanes 6

本地直跑可设置 ``CAPE_ORIGIN`` / ``CAPE_HEADLAND_ORIGIN`` /
``CAPE_CHANNEL_ORIGIN`` 指向直起的进程；``CAPE_R006_EVIDENCE`` 可把证据
JSON 额外落盘。标准输出最后一行是完整证据 JSON。
"""

import argparse
import json
import os
import sys
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from drill import client, rhythm, traffic
from drill.client import require
from drill.input import Inputs

CALIB_BYTES = 850_000
FIRST_MILESTONE = 8192
DEADLINE_S = 1.8
SLOW_PROFILE = {'chunk_bytes': 8192, 'delay_ms': 30}
FAST_PROFILE = {'chunk_bytes': 65536, 'delay_ms': 0}
DISCONNECT_SLOW = {'chunk_bytes': 1024, 'delay_ms': 60}
PROBE_BYTES = 131_072


def log(message):
    print(f'[r006 {time.strftime("%H:%M:%S")}] {message}', flush=True, file=sys.stderr)


def profile_put(spec, rev=None):
    if rev is None:
        rev = client.state()['profile']['rev']
    code, body, _ = client.json_call('/cape/profile', 'PUT', {'rev': rev, **spec})
    return code, body


def six_way_burst(inputs, tag, size=4096):
    """Six genuinely concurrent first publications, each read back."""
    items = [inputs.edition(f'six-{tag}-{i}-{uuid.uuid4().hex[:8]}', size)
             for i in range(6)]

    def one(item):
        started = time.monotonic()
        record, publish_ms = traffic.publish(item)
        read = traffic.device(item, 0, 255)
        return {'edition': item.edition, 'digest': item.digest, 'receipt': record['receipt'],
                'publish_ms': round(publish_ms, 3), 'read_line': read['line'],
                'read_profile': read['profile'],
                'roundtrip_ms': round((time.monotonic() - started) * 1000, 3)}

    with ThreadPoolExecutor(6) as pool:
        rows = list(pool.map(one, items))
    require(len({row['receipt'] for row in rows}) == 6, 'six-way burst produced duplicate receipts')
    return {'lanes': 6, 'first_publish_ok': 6, 'errors': 0,
            'publish_p99_ms': traffic.percentile([row['publish_ms'] for row in rows], .99),
            'rows': rows}


def find_trace(state, tag):
    for trace in state.get('transfers', []):
        if trace.get('tag') == tag:
            return trace
    return None


def wait_trace(tag, outcome_prefix=None, timeout=8):
    def observe():
        return client.state()
    trace = client.wait_for(observe, lambda state: find_trace(state, tag) is not None
                            and (outcome_prefix is None
                                 or str(find_trace(state, tag).get('outcome', '')).startswith(outcome_prefix)),
                            timeout=timeout)
    return find_trace(trace, tag)


def _probe_brief(probe):
    return {
        'status': probe['status'], 'bytes': probe['body_bytes'],
        'first_body_ms': probe['first_body_ms'], 'total_ms': probe['total_ms'],
        'gap_max_ms': probe['gap_max_ms'], 'gap_median_ms': probe['gap_median_ms'],
        'arrival_batches': probe['arrival_batches'], 'arrivals': probe['arrivals'],
    }


def rhythm_contrast(before, after):
    return {
        'before': _probe_brief(before),
        'after': _probe_brief(after),
        'line_before': before['headers'].get('X-Cape-Line'),
        'line_after': after['headers'].get('X-Cape-Line'),
        'profile_before': int(before['headers']['X-Cape-Profile']),
        'profile_after': int(after['headers']['X-Cape-Profile']),
        'total_speedup_x': round(before['total_ms'] / max(after['total_ms'], 0.001), 2),
    }


def prepare_handoff(inputs, editions, tag):
    """Publish editions on the active line, open dual-send and get a green cert."""
    for item in editions:
        traffic.publish(item)
    burst = six_way_burst(inputs, tag)
    paired = client.operation('pair')
    client.wait_for(client.state, lambda state: state['backlog'] == 0)
    cleared = client.wait_for(lambda: client.operation('inspect'),
                              lambda report: report.get('clear') is True, timeout=20)
    return paired, cleared, burst


def act_takeover(report):
    log('演示一：850,000 字节慢档起步 → 首个 8 KiB 后换线 + 快档 → 1.8s 内收尾')
    act_started = time.monotonic()
    inputs = Inputs()
    initial = client.state()['route']
    require(initial['phase'] == 'solo', '演示一必须从独送阶段开始')
    home = initial['active']

    calib = inputs.edition('calib-850k', CALIB_BYTES)
    probe_before_item = inputs.edition('rhythm-before', PROBE_BYTES)
    probe_after_item = inputs.edition('rhythm-after', PROBE_BYTES)
    paired, cleared, burst = prepare_handoff(
        inputs, (calib, probe_before_item, probe_after_item), 'act1')
    paired_generation = paired['generation']

    _, slow_profile = profile_put(SLOW_PROFILE)
    slow_rev = slow_profile['rev']
    log(f'慢档已启用：rev={slow_rev} chunk={SLOW_PROFILE["chunk_bytes"]} '
        f'delay={SLOW_PROFILE["delay_ms"]}ms；当前活动线 {home}（代次 {paired_generation}）')

    before = rhythm.probe(client.ORIGIN, probe_before_item.url)
    require(before['status'] == 200 and before['body_bytes'] == PROBE_BYTES, '换线前探针字节不符')
    require(before['headers']['X-Cape-Line'] == home, '换线前探针未走原线路')
    require(int(before['headers']['X-Cape-Profile']) == slow_rev, '换线前探针修订不是慢档修订')
    require(before['total_ms'] > 250, f'慢档节奏不可观察：{before["total_ms"]}ms')
    require(before['gap_max_ms'] >= 25, f'慢档分段间隔不可观察：gap_max={before["gap_max_ms"]}ms')

    stream = rhythm.open_get(client.ORIGIN, calib.url, {
        'Range': f'bytes=0-{CALIB_BYTES - 1}',
        'If-Range': f'"{calib.digest}"',
        'X-Cape-Trace': 'r006-act1-main',
    })
    headers = stream.headers
    require(stream.status == 206, f'标定包应返回 206，实际 {stream.status}')
    require(headers.get('X-Cape-Line') == home, '旧流响应锁定线路被改写')
    require(int(headers['X-Cape-Profile']) == slow_rev, '旧流响应锁定修订不是接单慢档')
    require(headers.get('ETag') == f'"{calib.digest}"', '强 ETag 未保留')
    require(headers.get('Content-Range') == f'bytes 0-{CALIB_BYTES - 1}/{CALIB_BYTES}',
            '字节范围元数据未保留')
    first8 = stream.read_exact(FIRST_MILESTONE)
    require(len(first8) == FIRST_MILESTONE and first8 == calib.raw[:FIRST_MILESTONE],
            '首个 8 KiB 内容不符')
    first_byte_at = stream.first_body_at
    milestone_at = time.monotonic()
    log(f'已收到首个 8 KiB（首字节后 {(milestone_at - first_byte_at) * 1000:.1f}ms 读满），'
        f'执行换线与快档')

    switch = client.operation('switch')
    require(switch['phase'] == 'draining' and switch['active'] != home, '换线未进入收尾并切换活动侧')
    new_line = switch['active']
    busy_refusal = client.operation('finish', codes=(409,))
    require(busy_refusal['reason'] == 'previous-line-busy',
            f'旧线在途未被计数：{busy_refusal}')

    fast_code, fast_profile = profile_put(FAST_PROFILE, rev=slow_rev)
    require(fast_code == 200 and fast_profile['rev'] == slow_rev + 1, '快档修订提交失败')
    fast_rev = fast_profile['rev']

    stale_code, stale_body, _ = client.json_call(
        '/cape/profile', 'PUT', {'rev': slow_rev, **FAST_PROFILE}, codes=(409,))
    stale_evidence = {'request_rev': slow_rev, 'current_rev_after_fast': fast_rev,
                     'status': stale_code, 'reason': stale_body.get('reason'), 'body': stale_body}
    require(stale_code == 409 and stale_body.get('reason') == 'stale-profile',
            f'旧修订更新未被拒绝：{stale_evidence}')
    log(f'换线完成：新活动线 {new_line}（代次 {switch["generation"]}）；快档 rev={fast_rev}；'
        f'旧修订 rev={slow_rev} 的更新已被 409 stale-profile 拒绝')

    remainder = stream.read_to_end()
    end_at = stream.end_at
    stream.close()
    body = first8 + remainder
    require(body == calib.raw, '接管后的旧流字节与标定包不一致')
    from_first_s = end_at - first_byte_at
    request_to_end_s = end_at - stream.t_send
    require(from_first_s <= DEADLINE_S,
            f'完整旧流从首字节计 {from_first_s:.3f}s，超过 {DEADLINE_S}s 上限')
    log(f'完整旧流结束：{len(body)} 字节，首字节→结束 {from_first_s * 1000:.1f}ms '
        f'（请求→结束 {request_to_end_s * 1000:.1f}ms），上限 {DEADLINE_S * 1000:.0f}ms')

    trace = wait_trace('r006-act1-main', outcome_prefix='completed')
    require(trace is not None, '网关缺少旧流传输 trace')
    adopted_revs = [step['rev'] for step in trace.get('profile_steps', [])]
    require(fast_rev in adopted_revs, f'旧流未在中途追随快档修订：{trace.get("profile_steps")}')
    require(trace['line'] == home and trace['begin'] == 0 and trace['end'] == CALIB_BYTES,
            'trace 显示锁定线路/范围被改变')

    after = rhythm.probe(client.ORIGIN, probe_after_item.url,
                         headers={'X-Cape-Trace': 'r006-act1-after'})
    require(after['status'] == 200 and after['body_bytes'] == PROBE_BYTES, '换线后探针字节不符')
    require(after['headers']['X-Cape-Line'] == new_line, '换线后探针未走新线路')
    require(int(after['headers']['X-Cape-Profile']) == fast_rev, '换线后探针修订不是快档修订')
    require(after['total_ms'] < before['total_ms'] / 3,
            f'快慢节奏对比不足：before={before["total_ms"]}ms after={after["total_ms"]}ms')

    solo = client.wait_for(lambda: client.operation('finish', codes=(200, 409)),
                           lambda result: result.get('phase') == 'solo', timeout=20)
    require(solo['phase'] == 'solo', '演示一结束未能回到独送')

    report['act1_takeover'] = {
        'calib_bytes': CALIB_BYTES,
        'milestone_bytes': FIRST_MILESTONE,
        'deadline_s': DEADLINE_S,
        'from_first_byte_s': round(from_first_s, 4),
        'request_to_end_s': round(request_to_end_s, 4),
        'within_deadline': from_first_s <= DEADLINE_S,
        'pinned_line': home,
        'new_line': new_line,
        'pinned_generation': headers.get('X-Cape-Generation'),
        'pinned_profile_rev': slow_rev,
        'fast_profile_rev': fast_rev,
        'etag': headers.get('ETag'),
        'content_range': headers.get('Content-Range'),
        'bytes_verified': len(body) == CALIB_BYTES,
        'finish_busy_refusal': busy_refusal,
        'stale_profile_rejection': stale_evidence,
        'server_trace': {key: trace.get(key) for key in
                         ('id', 'line', 'generation', 'begin', 'end', 'pinned_rev',
                          'segments', 'bytes', 'rev_counts', 'profile_steps', 'outcome',
                          'duration_ms')},
        'main_arrival_rhythm': arrival_brief(stream),
        'probes': rhythm_contrast(before, after),
        'six_way_burst': burst,
        'paired_generation': paired_generation,
        'inspect_clear': bool(cleared.get('clear')),
        'returned_solo_generation': solo['generation'],
        'elapsed_s': round(time.monotonic() - act_started, 3),
    }


def arrival_brief(stream):
    # RawStream keeps every recv arrival timestamp; the object outlives close().
    return {'events': [{'at_ms': round((at - stream.t_send) * 1000, 3), 'bytes': size}
                       for at, size in stream.events[:80]],
            'event_batches': len(stream.events)}


def act_disconnect(report):
    log('演示二：更改设定期间客户端主动断开，验证旧线在途释放与收尾')
    act_started = time.monotonic()
    inputs = Inputs()
    initial = client.state()['route']
    require(initial['phase'] == 'solo', '演示二必须从独送阶段开始（演示一已收尾）')
    pinned_line = initial['active']

    disc_item = inputs.edition('disconnect-220k', 220_000)
    paired, cleared, burst = prepare_handoff(inputs, (disc_item,), 'act2')

    _, slow_profile = profile_put(DISCONNECT_SLOW)
    slow_rev = slow_profile['rev']
    log(f'断开演练慢档 rev={slow_rev}：chunk={DISCONNECT_SLOW["chunk_bytes"]} '
        f'delay={DISCONNECT_SLOW["delay_ms"]}ms，流锁定线路 {pinned_line}')

    stream = rhythm.open_get(client.ORIGIN, disc_item.url, {
        'Range': 'bytes=0-219999',
        'If-Range': f'"{disc_item.digest}"',
        'X-Cape-Trace': 'r006-act2-disconnect',
    })
    require(stream.status == 206, f'断开演练流应 206，实际 {stream.status}')
    require(stream.headers.get('X-Cape-Line') == pinned_line, '断开演练流未锁定预期旧线')
    first_chunk = stream.read_exact(DISCONNECT_SLOW['chunk_bytes'])
    require(len(first_chunk) == DISCONNECT_SLOW['chunk_bytes'], '慢档首段读取失败')

    timing = {}
    switch_done = threading.Event()
    profile_begin = threading.Event()
    change_errors = []

    def change_route_and_profile():
        try:
            timing['switch_begin_ms'] = round((time.monotonic() - act_started) * 1000, 1)
            switched = client.operation('switch')
            timing['switch_end_ms'] = round((time.monotonic() - act_started) * 1000, 1)
            timing['new_active'] = switched['active']
            timing['old_line'] = switched['other']
            switch_done.set()
            # 主客户端在这个事件上立即断开下载连接，使断开与设定更新同窗口发生。
            profile_begin.set()
            timing['profile_put_begin_ms'] = round((time.monotonic() - act_started) * 1000, 1)
            code, body, _ = client.json_call('/cape/profile', 'PUT',
                                              {'rev': slow_rev, **FAST_PROFILE})
            timing['profile_put_end_ms'] = round((time.monotonic() - act_started) * 1000, 1)
            timing['fast_rev'] = body['rev']
            require(code == 200, '断开窗口内快档更新失败')
        except Exception as error:  # noqa: BLE001 - recorded as act failure evidence
            change_errors.append(repr(error))

    worker = threading.Thread(target=change_route_and_profile, daemon=True)
    worker.start()
    require(switch_done.wait(6), '换线在断开演练中未完成')
    require(profile_begin.wait(6), '设定更新窗口未开始')
    disconnect_at = time.monotonic()
    stream.close()  # 更改设定的同一时刻主动断开旧流
    timing['disconnect_ms'] = round((disconnect_at - act_started) * 1000, 1)
    worker.join(8)
    require(not change_errors, f'更改设定线程异常：{change_errors}')

    old_line = timing['old_line']
    count_trajectory = []

    def observe_counts():
        state = client.state()
        count = state['active_downloads'].get(old_line, 0)
        count_trajectory.append({'t_ms': round((time.monotonic() - disconnect_at) * 1000, 1),
                                  'count': count})
        return state

    state = client.wait_for(observe_counts,
                            lambda value: value['active_downloads'].get(old_line, 0) == 0,
                            timeout=8)
    release_at = time.monotonic()
    release_ms = round((release_at - disconnect_at) * 1000, 1)
    require(release_ms <= 5000, f'断开后旧线引用 {release_ms}ms 仍未释放')
    log(f'客户端已断开；旧线 {old_line} 在途计数在 {release_ms}ms 内归零'
        f'（轨迹 {count_trajectory[:6]}）')

    trace = wait_trace('r006-act2-disconnect', outcome_prefix='aborted')
    require(trace is not None and str(trace.get('outcome', '')).startswith('aborted'),
            f'缺少断开流的 aborted trace：{trace}')

    finish_started = time.monotonic()
    solo = client.wait_for(lambda: client.operation('finish', codes=(200, 409)),
                           lambda result: result.get('phase') == 'solo', timeout=20)
    finish_ms = round((time.monotonic() - finish_started) * 1000, 1)
    require(solo['phase'] == 'solo', '断开演练后旧线收尾未回到独送')
    log(f'旧线收尾完成，回到独送（代次 {solo["generation"]}），finish 等待 {finish_ms}ms')

    report['act2_disconnect'] = {
        'pinned_line': pinned_line,
        'old_line_after_switch': old_line,
        'new_line': timing['new_active'],
        'slow_rev': slow_rev,
        'fast_rev': timing.get('fast_rev'),
        'change_window': timing,
        'lease_release_ms_after_disconnect': release_ms,
        'release_within_5s': release_ms <= 5000,
        'count_trajectory': count_trajectory[-10:],
        'trace_outcome': trace['outcome'],
        'trace_segments': trace['segments'],
        'trace_bytes': trace['bytes'],
        'finish_wait_ms': finish_ms,
        'returned_solo_generation': solo['generation'],
        'six_way_burst': burst,
        'inspect_clear': bool(cleared.get('clear')),
        'elapsed_s': round(time.monotonic() - act_started, 3),
    }


def act_lanes(report, lanes):
    log(f'演示三：官方六路全流程演练 drill.run.scenario(lanes={lanes})')
    from drill import run as drill_run
    result = drill_run.scenario(lanes)
    require(result['first_errors'] == 0, '六路演练存在首发错误')
    require(result['first_ok'] >= lanes, '六路首发未全部成功')
    report['act3_six_lanes'] = {
        'lanes': lanes,
        'lane_first_publish_marks': lanes,
        'first_publish_rows_total': result['first_ok'],
        'first_errors': result['first_errors'],
        'first_publish_p99_ms': result['first_p99_ms'],
        'distinct_receipts': result['distinct_receipts'],
        'replay_same_receipt': result['replay_same_receipt'],
        'intentional_conflicts': result['intentional_conflicts'],
        'long_transfer_ms': result['long_transfer_ms'],
        'long_bytes_verified': result['long_bytes_verified'],
        'reload_crossing_ms': result['reload_crossing_ms'],
        'finish_while_streaming_refused': result['finish_while_streaming_refused'],
        'after_edge_refused': result['after_edge_refused'],
        'windows': [{'name': window['name'], 'active': window.get('active'),
                     'completed': window.get('completed')} for window in result['windows']],
        'volumes': result['volumes'],
    }
    log(f'六路演练通过：首发行 {result["first_ok"]}，错误 0，p99={result["first_p99_ms"]}ms，'
        f'长流 {result["long_transfer_ms"]}ms / {result["long_bytes_verified"]} 字节核验')


def main(argv=None):
    parser = argparse.ArgumentParser(description='r006 三次演示：热调档接管 / 断开释放 / 六路首发')
    parser.add_argument('--lanes', type=int, default=6)
    parser.add_argument('--act', choices=('all', 'takeover', 'disconnect', 'lanes'), default='all')
    parser.add_argument('--evidence', default=os.environ.get('CAPE_R006_EVIDENCE'))
    options = parser.parse_args(argv)

    report = {
        'task': 'r006-run-eqmbvk_4',
        'mode': 'three-demonstrations',
        'origin': client.ORIGIN,
        'constants': {'calib_bytes': CALIB_BYTES, 'first_milestone_bytes': FIRST_MILESTONE,
                     'deadline_seconds_from_first_byte': DEADLINE_S,
                     'slow_profile': SLOW_PROFILE, 'fast_profile': FAST_PROFILE,
                     'disconnect_slow_profile': DISCONNECT_SLOW, 'probe_bytes': PROBE_BYTES},
        'started_wall': time.time(),
        'acts': {},
    }
    acts = (('takeover', act_takeover), ('disconnect', act_disconnect), ('lanes', act_lanes))
    failure = None
    for name, runner in acts:
        if options.act != 'all' and options.act != name:
            continue
        try:
            if name == 'lanes':
                runner(report, options.lanes)
            else:
                runner(report)
            report['acts'][name] = 'passed'
            log(f'演示 {name} 通过')
        except Exception as error:  # noqa: BLE001 - evidence must capture the failure
            report['acts'][name] = f'failed: {type(error).__name__}: {error}'
            failure = f'{name}: {type(error).__name__}: {error}'
            log(f'演示 {name} 失败：{error}')
            break

    report['ok'] = failure is None
    report['failure'] = failure
    report['finished_wall'] = time.time()

    evidence_text = json.dumps(report, ensure_ascii=False, separators=(',', ':'))
    print(evidence_text, flush=True)
    if options.evidence:
        Path(options.evidence).write_text(json.dumps(report, ensure_ascii=False, indent=2),
                                          encoding='utf-8')
        log(f'证据 JSON 已写入 {options.evidence}')
    if failure:
        log(f'演示未全部通过：{failure}')
        return 1
    log('三次演示全部通过')
    return 0


if __name__ == '__main__':
    sys.exit(main())
