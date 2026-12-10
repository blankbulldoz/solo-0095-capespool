"""现场复验：按交班手册逐组重建面板状态，核对判定与两类验收记录。

用法（Compose）::

    docker compose up -d --wait
    docker compose run --rm client python -m drill.handover_verify

需要让候选配送端暂时不可达时，脚本会等待。两种做法任选其一：

* 按提示在另一个终端执行 ``docker compose stop channel``（恢复时执行
  ``docker compose start channel``）后回车；
* 或者事先设置 ``CAPE_CANDIDATE_STOP_CMD`` / ``CAPE_CANDIDATE_START_CMD``，
  脚本直接执行该命令并轮询候选健康状态。

复验从独送开始，到独送结束，每轮使用新的系列名。输出逐组包含面板快照、
独立实读、判定、操作结果与两次验收读：一次按判定继续后读到新线路字节，
一次判为暂缓且原线路仍在服务。
"""
import argparse
import hashlib
import json
import os
import random
import subprocess
import time
import uuid
from http.client import HTTPConnection
from itertools import batched
from urllib.parse import urlsplit

from drill import handover
from drill.client import call, json_call, require

ORIGIN = handover.ORIGIN
DEPOTS = handover.DEPOTS
SLOW = {'chunk_bytes': 8192, 'delay_ms': 22}
ADVICE_TIMES = []
OPERATIONS = []


def panel_state():
    return json_call('/cape/state', origin=ORIGIN)[1]


def snapshot(tag):
    return {'tag': tag, 'at': round(time.time(), 3), 'panel': panel_state()}


def operation(name, generation, want=(200,), tag=None):
    started = time.monotonic()
    code, value, _ = json_call('/cape/operation/' + name, 'POST',
                               {'generation': generation}, codes=want, origin=ORIGIN)
    OPERATIONS.append({'tag': tag, 'name': name, 'generation': generation,
                       'status': code, 'response': value,
                       'ms': round((time.monotonic() - started) * 1000, 1)})
    return code, value


def wait_until(observe, predicate, timeout, context):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = observe()
        if predicate(value):
            return value
        time.sleep(.1)
    raise RuntimeError(f'{context}: condition not reached')


def wait_backlog_zero(context):
    return wait_until(lambda: panel_state()['backlog'], lambda n: n == 0, 30, context)


def publish(family, name, size, raw=None):
    raw = raw if raw is not None else random.Random(family + '.' + name).randbytes(size)
    code, _, body, _ = call('/cape/edition/' + family + '/' + name, 'PUT', raw,
                            {'Idempotency-Key': family + '.' + name,
                             'Content-Type': 'application/octet-stream'}, (201,), origin=ORIGIN)
    receipt = json.loads(body)
    require(code == 201 and receipt['digest'] == hashlib.sha256(raw).hexdigest(),
            'first publication was not confirmed')
    return raw, receipt


def read_bytes(family, name, begin, end, source):
    code, reply, body, _ = call('/cape/edition/' + family + '/' + name,
                                headers={'Range': f'bytes={begin}-{end}'}, codes=(206,), origin=ORIGIN)
    require(body == source[begin:end + 1], f'{name} bytes differ from the published source')
    require(reply['ETag'] == f'"{hashlib.sha256(source).hexdigest()}"', f'{name} ETag differs')
    return {'name': name, 'begin': begin, 'end': end, 'line': reply['X-Cape-Line'],
            'generation': int(reply['X-Cape-Generation']),
            'profile': int(reply['X-Cape-Profile']), 'etag': reply['ETag'],
            'bytes': len(body), 'sha256': hashlib.sha256(body).hexdigest()}


def advise():
    started = time.monotonic()
    result = handover.advise()
    elapsed = round((time.monotonic() - started) * 1000, 1)
    ADVICE_TIMES.append(elapsed)
    return result | {'elapsed_ms': elapsed}


def expect(result, decision, context):
    require(result['decision'] == decision,
            f'{context}: expected {decision}, advisor said {result["decision"]}')


def candidate_health():
    try:
        _, _, body, _ = call('/health', origin=DEPOTS['channel'])
        return json.loads(body)
    except Exception:
        return None


def wait_candidate(present, context):
    wait_until(candidate_health, (lambda v: v is not None) if present else (lambda v: v is None),
               30, context)


def stop_candidate():
    command = os.environ.get('CAPE_CANDIDATE_STOP_CMD')
    if command:
        subprocess.run(command, shell=True, check=True)
    else:
        print('>>> 请在另一终端执行 docker compose stop channel，完成后按回车：', flush=True)
        input()
    wait_candidate(False, 'candidate stop')


def start_candidate():
    command = os.environ.get('CAPE_CANDIDATE_START_CMD')
    if command:
        subprocess.run(command, shell=True, check=True)
    else:
        print('>>> 请在另一终端执行 docker compose start channel，完成后按回车：', flush=True)
        input()
    wait_candidate(True, 'candidate start')


def publications(records):
    return {'attempts': len(records), 'receipts': [record['receipt'] for _, record in records],
            'digests': [record['digest'] for _, record in records]}


def group_a(family):
    """A 复制暂缓：面板 paused=1、积压增长，候选缺最新对象；暂缓不动原线路。"""
    records = []
    base_raw, base = publish(family, 'base', 17003)
    records.append((base_raw, base))
    operation('pair', panel_state()['route']['generation'], tag='A-pair')
    generation = panel_state()['route']['generation']
    operation('pause', generation, tag='A-pause')
    deferred_raw, deferred = publish(family, 'deferred', 11000)
    records.append((deferred_raw, deferred))
    for index in range(4):
        raw, receipt = publish(family, f'lane-{index}', 2048)
        records.append((raw, receipt))
        read_bytes(family, f'lane-{index}', 0, 1023, raw)

    wait_until(lambda: panel_state()['backlog'], lambda n: n > 0, 10, 'A backlog')
    stable = wait_until(lambda: (panel_state()['backlog'], panel_state()['backlog']),
                        lambda pair: pair[0] == pair[1], 10, 'A backlog stability')
    held = snapshot('A 面板：暂缓且积压增长')
    require(held['panel']['route']['paused'] == 1 and held['panel']['backlog'] > 0,
            'A panel does not show paused replication with backlog')
    code, blocked = operation('inspect', generation, tag='A-inspect')
    require(code == 200 and not blocked['clear'] and deferred['digest'] in blocked['missing'],
            'paused inspection did not report the deferred object as missing')
    require(len(blocked['missing']) >= 1,
            'paused inspection reported a clear candidate')
    advice = advise()
    expect(advice, 'wait:resume-then-catch-up', 'A')

    independent = handover.probe(DEPOTS['channel'], '/proof', 'POST',
                                 {'keys': [deferred['digest']]})
    require(independent['reachable'] and independent['json']['facts'][deferred['digest']] is None,
            'the candidate unexpectedly held the deferred object')
    served = read_bytes(family, 'deferred', 4092, 4111, deferred_raw)
    require(served['line'] == held['panel']['route']['active'],
            'the active line moved while the handoff was held')
    code, refused = operation('switch', generation, want=(200, 409), tag='A-switch')
    require(code == 409 and refused['reason'] == 'inspection-required',
            'switch was not refused for missing inspection')
    operation('resume', generation, tag='A-resume')
    return {'publications': publications(records), 'held': held, 'advice': advice,
            'certificate': blocked, 'candidate_proof': independent['json'],
            'held_read': served,
            'switch_refused': {'status': code, 'reason': refused['reason']}}


def group_b(family):
    """B 候选暂时不可达：面板绿灯零积压，只有独立探测能拆穿；原线路继续服务。"""
    records = []
    wait_backlog_zero('B preparation')
    wait_until(lambda: panel_state()['backlog'], lambda n: n == 0, 15, 'B caught up')
    code, certificate = operation('inspect', panel_state()['route']['generation'], tag='B-inspect')
    require(code == 200 and certificate['clear'], 'B inspection did not clear')
    ready = snapshot('B 面板：绿灯零积压且候选可达')
    ready_advice = advise()
    expect(ready_advice, 'continue:switch', 'B before the candidate went down')

    stop_candidate()
    down = snapshot('B 面板：候选不可达')
    advice = advise()
    expect(advice, 'wait:candidate-unreachable', 'B while the candidate is down')
    generation = down['panel']['route']['generation']
    code, refused = operation('switch', generation, want=(200, 409, 503), tag='B-switch')
    require(code == 503 and refused['reason'] == 'depot-unavailable',
            'switch did not report the candidate as unreachable')

    offline_raw, offline = publish(family, 'while-offline', 5000)
    records.append((offline_raw, offline))
    for index in range(40):
        raw, receipt = publish(family, f'burst-{index:02d}', 2048)
        records.append((raw, receipt))
    writing = snapshot('B 面板：停摆期间继续写入')
    require(writing['panel']['backlog'] > 0, 'writes during the outage left no backlog')
    served = read_bytes(family, 'while-offline', 0, 63, offline_raw)
    require(served['line'] == writing['panel']['route']['active'],
            'the active line moved during the outage')
    active_proof = handover.probe(DEPOTS[writing['panel']['route']['active']], '/proof', 'POST',
                                  {'keys': [offline['digest'], records[-1][1]['digest']]})
    require(active_proof['reachable'] and all(active_proof['json']['facts'][key] for key in
            (offline['digest'], records[-1][1]['digest'])),
            'the active line did not keep the writes made during the outage')
    down_proof = handover.probe(DEPOTS['channel'], '/proof', 'POST', {'keys': [offline['digest']]})
    require(not down_proof['reachable'], 'the candidate answered while it was supposed to be down')

    start_candidate()
    recovered = snapshot('B 面板：候选恢复')
    advice_after = advise()
    expect(advice_after, 'wait:catch-up-then-reverify', 'B after recovery')
    return {'publications': publications(records), 'ready': ready,
            'ready_advice': ready_advice, 'down': down, 'advice_down': advice,
            'switch_refused': {'status': code, 'reason': refused['reason']},
            'writing': writing, 'held_read': served, 'active_proof': active_proof['json'],
            'recovered': recovered, 'advice_after': advice_after}


def stage_catch_up(family, tag):
    """暂停复制、写入一批对象、恢复，并采到积压仍在下降的面板样本。"""
    generation = panel_state()['route']['generation']
    operation('pause', generation, tag=f'{tag}-pause')
    records, raws = [], {}
    for index in range(260):
        raw, receipt = publish(family, f'{tag}-{index:03d}', 65536)
        records.append((raw, receipt))
        raws[receipt['digest']] = raw
    before = panel_state()['backlog']
    require(before > 0, f'{tag}: staged backlog is empty')
    operation('resume', generation, tag=f'{tag}-resume')
    samples = []
    mid = mid_advice = mid_proof = None
    deadline = time.monotonic() + 25
    while time.monotonic() < deadline:
        state = panel_state()
        if not samples or samples[-1][1] != state['backlog']:
            samples.append([round(time.time(), 3), state['backlog']])
        if state['backlog'] > 0 and mid is None:
            mid = {'tag': f'{tag} 面板：追赶中', 'at': round(time.time(), 3), 'panel': state}
            mid_advice = advise()
            latest = state['recent'][0]['digest']
            mid_proof = handover.probe(DEPOTS['channel'], '/proof', 'POST', {'keys': [latest]})
        if state['backlog'] == 0:
            break
        time.sleep(.005)
    require(samples and samples[0][1] > 0, f'{tag}: catch-up was never observed with backlog')
    require(samples[-1][1] == 0, f'{tag}: backlog did not reach zero')
    require(mid is not None and mid_advice is not None, f'{tag}: no mid-catch-up sample was captured')
    return {'records': records, 'raws': raws, 'samples': samples,
            'first_nonzero': samples[0][1], 'mid': mid, 'mid_advice': mid_advice,
            'mid_proof': mid_proof}


def group_c(family):
    """C 候选追赶：积压归零后证书仍停在旧边界，补核后继续换线并读到新线路字节。"""
    staged = stage_catch_up(family, 'caught')
    records = staged['records']
    mid, advice_mid, mid_proof = staged['mid'], staged['mid_advice'], staged['mid_proof']
    expect(advice_mid, 'wait:catch-up-then-reverify', 'C mid catch-up')
    latest = mid['panel']['recent'][0]['digest']
    require(mid_proof['reachable'] and mid_proof['json']['facts'][latest] is None,
            'the newest receipt was already present in the middle of the catch-up')

    caught = snapshot('C 面板：积压归零、证书停在旧边界')
    advice_stale = advise()
    expect(advice_stale, 'reverify', 'C with a stale certificate')
    generation = caught['panel']['route']['generation']
    code, certificate = operation('inspect', generation, tag='C-inspect')
    require(code == 200 and certificate['clear'] and
            certificate['edge'] >= caught['panel']['recent'][0]['receipt'],
            're-inspection did not extend the edge to the newest receipt')
    fresh = snapshot('C 面板：新证书覆盖最新回执')
    advice_ready = advise()
    expect(advice_ready, 'continue:switch', 'C after re-inspection')
    code, switched = operation('switch', generation, tag='C-switch')
    require(code == 200 and switched['phase'] == 'draining', 'switch did not take effect')
    after = snapshot('C 面板：已换线')
    raw = staged['raws'][caught['panel']['recent'][0]['digest']]
    served = read_bytes(family, caught['panel']['recent'][0]['edition'], 0, 4095, raw)
    require(served['line'] == after['panel']['route']['active'] and
            served['generation'] == after['panel']['route']['generation'],
            'the new line did not serve the next read')
    code, finished = operation('finish', after['panel']['route']['generation'], tag='C-finish')
    require(code == 200 and finished['phase'] == 'solo', 'finish did not return to solo')
    return {'publications': publications(records), 'samples': staged['samples'],
            'mid': mid, 'advice_mid': advice_mid, 'mid_proof': mid_proof['json'],
            'caught': caught, 'advice_stale': advice_stale, 'certificate': certificate,
            'fresh': fresh, 'advice_ready': advice_ready, 'switch': switched,
            'after': after, 'continued_read': served}


def group_d(family):
    """D 核验边界后有新写：证书仍绿但边界落后；同面板下换线还会被积压和旧代次拒绝。返回正文供 E 继续读取。"""
    records = []
    wait_backlog_zero('D pair')
    operation('pair', panel_state()['route']['generation'], tag='D-pair')
    wait_backlog_zero('D initial catch-up')
    generation = panel_state()['route']['generation']
    long_raw, long = publish(family, 'long', 850000)
    records.append((long_raw, long))
    wait_backlog_zero('D long catch-up')
    operation('pause', generation, tag='D-pause')
    paused = snapshot('D 面板：边界前暂停')
    code, at_edge = operation('inspect', generation, tag='D-inspect-edge')
    require(code == 200 and at_edge['clear'], 'boundary inspection did not clear')
    after_raw, after = publish(family, 'after-edge', 13000)
    records.append((after_raw, after))
    written = snapshot('D 面板：边界后有新写')
    require(written['panel']['certificate']['clear'] and
            written['panel']['certificate']['edge'] < written['panel']['recent'][0]['receipt'],
            'the panel does not show a clear but stale certificate')
    candidate_proof = handover.probe(DEPOTS[written['panel']['route']['other']], '/proof',
                                     'POST', {'keys': [after['digest']]})
    require(candidate_proof['reachable'] and
            candidate_proof['json']['facts'][after['digest']] is None,
            'the candidate already held the post-boundary object while paused')
    code_backlog, refused_backlog = operation('switch', generation, want=(200, 409), tag='D-switch-backlog')
    require(code_backlog == 409 and refused_backlog['reason'] == 'candidate-has-backlog',
            'switch was not refused for the post-boundary backlog')
    code_stale, refused_stale = operation('switch', paused['panel']['route']['generation'] - 1,
                                          want=(200, 409), tag='D-switch-stale')
    require(code_stale == 409 and refused_stale['reason'] == 'stale-generation',
            'switch did not refuse the stale generation')
    expect(advise(), 'wait:resume-then-catch-up', 'D while paused with backlog')

    operation('resume', generation, tag='D-resume')
    wait_backlog_zero('D after-edge catch-up')
    caught = snapshot('D 面板：积压归零、证书仍停在边界')
    advice_stale = advise()
    expect(advice_stale, 'reverify', 'D with a boundary-before certificate')
    code, fresh_certificate = operation('inspect', generation, tag='D-inspect-after-edge')
    require(code == 200 and fresh_certificate['clear'] and
            fresh_certificate['edge'] == caught['panel']['recent'][0]['receipt'],
            're-inspection did not extend the edge to the newest receipt')
    fresh = snapshot('D 面板：证书覆盖边界后新写')
    advice_ready = advise()
    expect(advice_ready, 'continue:switch', 'D after re-inspection')
    code, switched = operation('switch', generation, tag='D-switch')
    require(code == 200 and switched['phase'] == 'draining', 'switch did not take effect')
    after_switch = snapshot('D 面板：已换线')
    served = read_bytes(family, 'after-edge', 0, 63, after_raw)
    require(served['line'] == after_switch['panel']['route']['active'] and
            served['generation'] == after_switch['panel']['route']['generation'],
            'the new line did not serve the post-boundary write')
    code, finished = operation('finish', after_switch['panel']['route']['generation'], tag='D-finish')
    require(code == 200, 'finish after the D switch failed')
    report = {'publications': publications(records), 'paused': paused,
            'certificate_at_edge': at_edge, 'written': written,
            'candidate_proof': candidate_proof['json'],
            'switch_backlog': {'status': code_backlog, 'reason': refused_backlog['reason']},
            'switch_stale': {'status': code_stale, 'reason': refused_stale['reason']},
            'caught': caught, 'advice_stale': advice_stale,
            'certificate_fresh': fresh_certificate, 'fresh': fresh,
            'advice_ready': advice_ready, 'after_switch': after_switch,
            'continued_read': served}
    return report, long_raw


def group_e(family, long_raw):
    """E 旧流未结束：换线可继续，但收尾须暂缓；旧流按原线路、原代次读完。"""
    wait_backlog_zero('E pair')
    operation('pair', panel_state()['route']['generation'], tag='E-pair')
    wait_backlog_zero('E initial catch-up')
    generation = panel_state()['route']['generation']
    code, certificate = operation('inspect', generation, tag='E-inspect')
    require(code == 200 and certificate['clear'], 'E inspection did not clear')
    rev = panel_state()['profile']['rev']
    code, payload, _ = json_call('/cape/profile', 'PUT',
                                 {'rev': rev, 'chunk_bytes': SLOW['chunk_bytes'],
                                  'delay_ms': SLOW['delay_ms']}, codes=(200,), origin=ORIGIN)
    require(code == 200, 'profile update refused')
    updated = payload

    target = urlsplit(ORIGIN)
    connection = HTTPConnection(target.hostname, target.port, timeout=30)
    connection.putrequest('GET', '/cape/edition/' + family + '/long')
    connection.endheaders()
    response = connection.getresponse()
    pinned = {'line': response.getheader('X-Cape-Line'),
              'generation': int(response.getheader('X-Cape-Generation')),
              'profile': int(response.getheader('X-Cape-Profile')),
              'etag': response.getheader('ETag'),
              'content_length': int(response.getheader('Content-Length'))}
    head = response.read(8192)
    opened = snapshot('E 面板：旧流打开、即将换线')
    require(opened['panel']['active_downloads'][pinned['line']] == 1,
            'the open stream is not counted as in flight')
    advice_before = advise()
    expect(advice_before, 'continue:switch', 'E before the switch')
    code, switched = operation('switch', generation, tag='E-switch')
    require(code == 200, 'switch with an open stream was refused')
    inflight = snapshot('E 面板：收尾、旧线在途 1')
    require(inflight['panel']['active_downloads'][pinned['line']] == 1,
            'the old line in-flight count dropped right after the switch')
    advice_wait = advise()
    expect(advice_wait, 'wait:old-stream', 'E while the old stream is open')
    code_busy, refused = operation('finish', inflight['panel']['route']['generation'],
                                   want=(200, 409), tag='E-finish')
    require(code_busy == 409 and refused['reason'] == 'previous-line-busy',
            'finish was not refused for the open stream')
    rest = response.read()
    connection.close()
    body = head + rest
    require(body == long_raw, 'the pinned stream did not deliver the original bytes')
    require(hashlib.sha256(body).hexdigest() == pinned['etag'][1:-1],
            'the pinned stream digest differs from the strong ETag')
    completed = {'bytes': len(body), 'sha256': hashlib.sha256(body).hexdigest(),
                 'pinned': pinned, 'at': round(time.time(), 3)}
    released = snapshot('E 面板：旧流已释放')
    advice_finish = advise()
    expect(advice_finish, 'continue:finish', 'E after the stream closed')
    return {'certificate': certificate, 'profile': updated, 'opened': opened,
            'advice_before_switch': advice_before, 'switch': switched,
            'inflight': inflight, 'advice_inflight': advice_wait,
            'finish_refused': {'status': code_busy, 'reason': refused['reason']},
            'stream': completed, 'released': released, 'advice_after': advice_finish}


def group_f(family):
    """F 同表面症状、不同原因：收尾被拒，但这次是补齐积压而不是旧流占线。"""
    records = []
    start = snapshot('F 面板：收尾、零在途')
    require(start['panel']['route']['phase'] == 'draining', 'F did not start in draining')
    generation = start['panel']['route']['generation']
    operation('pause', generation, tag='F-pause')
    raw, receipt = publish(family, 'during-drain', 4000)
    records.append((raw, receipt))
    backlog = snapshot('F 面板：收尾、零在途、积压 1')
    require(backlog['panel']['backlog'] == 1 and
            backlog['panel']['active_downloads'][backlog['panel']['route']['other']] == 0,
            'the contrast case does not show backlog without an in-flight stream')
    advice = advise()
    expect(advice, 'wait:replication', 'F contrast')
    code_refused, refused = operation('finish', generation, want=(200, 409), tag='F-finish')
    require(code_refused == 409 and refused['reason'] == 'previous-line-has-backlog',
            'finish was not refused for the replication backlog')
    old_proof = handover.probe(DEPOTS[start['panel']['route']['other']], '/proof', 'POST',
                               {'keys': [receipt['digest']]})
    require(old_proof['reachable'] and old_proof['json']['facts'][receipt['digest']] is None,
            'the old line already held the backlog object')
    operation('resume', generation, tag='F-resume')
    wait_backlog_zero('F catch-up')
    caught = snapshot('F 面板：积压归零')
    advice_ready = advise()
    expect(advice_ready, 'continue:finish', 'F after catch-up')
    code, finished = operation('finish', caught['panel']['route']['generation'], tag='F-finish-after-catch-up')
    require(code == 200 and finished['phase'] == 'solo', 'finish after catch-up failed')
    return {'publications': publications(records), 'start': start, 'backlog': backlog,
            'advice_wait': advice,
            'finish_refused': {'status': code_refused, 'reason': refused['reason']},
            'old_line_proof': old_proof['json'], 'caught': caught,
            'advice_ready': advice_ready, 'finished': finished}


def final_check(groups):
    digests = set()
    for group in groups.values():
        if 'publications' in group:
            digests.update(group['publications']['digests'])
    reports = {}
    for side in ('headland', 'channel'):
        inventory = handover.probe(DEPOTS[side], '/inventory')
        require(inventory['reachable'], f'{side} inventory unreachable')
        rows = {row['digest']: row for row in inventory['json']['objects']}
        require(digests <= set(rows), f'{side} inventory misses confirmed bytes')
        verified = 0
        for batch in batched(sorted(digests), 64):
            proof = handover.probe(DEPOTS[side], '/proof', 'POST', {'keys': list(batch)})
            require(proof['reachable'] and proof['json']['identity'] == inventory['json']['identity'],
                    f'{side} proof identity changed')
            for digest in batch:
                fact = proof['json']['facts'][digest]
                require(fact is not None and fact[0] == digest,
                        f'{side} proof mismatch for {digest}')
                verified += fact[1]
        reports[side] = {'identity': inventory['json']['identity'],
                         'objects': len(rows),
                         'checked': len(digests),
                         'bytes_verified': verified}
    require(reports['headland']['identity']['incarnation'] !=
            reports['channel']['identity']['incarnation'], 'the two depots share a volume')
    return reports


def scenario():
    initial = panel_state()
    require(initial['route']['phase'] == 'solo',
            'start the handover rehearsal from solo with no pending handoff')
    family = 'handover-' + uuid.uuid4().hex[:10]
    report = {'family': family, 'started': round(time.time(), 3), 'groups': {}}
    report['groups']['A'] = group_a(family)
    report['groups']['B'] = group_b(family)
    report['groups']['C'] = group_c(family)
    report['groups']['D'], long_raw = group_d(family)
    report['groups']['E'] = group_e(family, long_raw)
    report['groups']['F'] = group_f(family)
    final = snapshot('最终面板')
    require(final['panel']['route']['phase'] == 'solo', 'the rehearsal did not end in solo')
    report['final'] = final
    report['advice_latency'] = {'samples': list(ADVICE_TIMES), 'max_ms': max(ADVICE_TIMES)}
    receipted = [receipt for group in report['groups'].values() if 'publications' in group
                 for receipt in group['publications']['receipts']]
    report['operations'] = OPERATIONS
    report['final_check'] = final_check(report['groups'])
    slowest = max(ADVICE_TIMES)
    require(slowest < 120000, 'an advice call took longer than the two-minute acceptance bound')
    continued = report['groups']['C']['continued_read']
    held = [report['groups'][g]['held_read'] for g in ('A', 'B')]
    report['acceptance'] = {
        'advice_calls': len(ADVICE_TIMES), 'slowest_ms': slowest,
        'within_two_minutes': slowest < 120000,
        'continued_read': continued,
        'held_reads': held,
        'first_status_201': True,
        'both_sides_bytes_verified': report['final_check']['headland']['bytes_verified'] ==
                                     report['final_check']['channel']['bytes_verified'],
    }
    report['first_publications'] = {
        'attempts': len(receipted), 'first_status': 201,
        'receipts': receipted, 'distinct_receipts': len(set(receipted)),
        'last_receipt': max(receipted),
    }
    return report


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description='交班手册的现场复验')
    parser.add_argument('--details', action='store_true')
    options = parser.parse_args()
    result = scenario()
    print(json.dumps(result, ensure_ascii=False, separators=(',', ':'), indent=1))
