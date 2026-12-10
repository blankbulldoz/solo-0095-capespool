import argparse
import json
import os
from urllib.error import URLError

from drill import client

ORIGIN = os.environ.get('CAPE_ORIGIN', client.ORIGIN)
DEPOTS = {
    side: os.environ.get(f'CAPE_{side.upper()}_ORIGIN', f'http://{side}:8080')
    for side in ('headland', 'channel')
}


def probe(origin, path, method='GET', value=None):
    raw = json.dumps(value).encode() if value is not None else None
    headers = {'Content-Type': 'application/json'} if raw is not None else {}
    try:
        code, _, payload, millis = client.call(path, method, raw, headers, (200,), origin)
    except (OSError, URLError, RuntimeError) as error:
        return {'reachable': False, 'error': type(error).__name__}
    return {'reachable': True, 'status': code, 'millis': round(millis, 3),
            'json': json.loads(payload) if payload[:1] in (b'{', b'[') else None}


def read_state():
    _, state, _ = client.json_call('/cape/state', origin=ORIGIN)
    return state


def usable(certificate, route):
    return bool(certificate and certificate['clear']
                and certificate['generation'] == route['generation']
                and certificate['side'] == route['other']
                and certificate['volume'] == route['other_volume'])


def _probe_fact(depot, digest):
    facts = probe(depot, '/proof', 'POST', {'keys': [digest]})
    if not facts['reachable']:
        return None, facts
    return facts['json']['facts'][digest], facts


def gather():
    state = read_state()
    route = state['route']
    latest = state['recent'][0] if state['recent'] else None
    active = probe(DEPOTS[route['active']], '/health') if route['active'] in DEPOTS else {'reachable': False}
    candidate = None
    if route['other']:
        candidate = probe(DEPOTS[route['other']], '/health')
        if candidate['reachable'] and latest:
            candidate['latest'], candidate['latest_proof'] = _probe_fact(DEPOTS[route['other']], latest['digest'])
            if not candidate['latest_proof']['reachable']:
                candidate['proof_reachable'] = False
        elif candidate['reachable']:
            candidate['latest'] = None
    active_latest = None
    if active['reachable'] and latest:
        active_latest, _ = _probe_fact(DEPOTS[route['active']], latest['digest'])
    return state, route, latest, active, candidate, active_latest


def decide(state, route, latest, active, candidate, active_latest):
    generation = route['generation']
    phase = route['phase']
    paused = bool(route['paused'])
    backlog = state['backlog']
    certificate = state['certificate']
    old = route['other'] if phase == 'draining' else None
    old_busy = state['active_downloads'].get(old, 0) if old else 0
    latest_receipt = latest['receipt'] if latest else 0
    latest_digest = latest['digest'] if latest else None
    trusted = usable(certificate, route)
    reason = []

    def decision(code, label, next_step, *facts):
        reason.extend(facts)
        return {'decision': code, 'label': label, 'next': next_step, 'why': reason,
                'generation': generation}

    reason.append(f'面板：代次 {generation}，阶段 {phase}，活动 {route["active"]}，候选 {route["other"]}，'
                  f'暂缓 {int(paused)}，积压 {backlog}，在途 {state["active_downloads"]}')
    reason.append(f'目录最新回执 {latest_receipt}' + (f'，摘要 {latest_digest[:16]}…' if latest_digest else '，尚无版本'))
    if certificate:
        reason.append(f'证书 {certificate["id"]}：代次 {certificate["generation"]}，侧 {certificate["side"]}，'
                      f'卷 {certificate["volume"][:8]}，边界 {certificate["edge"]}，'
                      f'缺 {len(certificate["missing"])}，不符 {len(certificate["mismatch"])}，'
                      f'{"可用" if trusted else "不可用"}')
    else:
        reason.append('证书：无')
    if candidate:
        reason.append(f'候选实读：{"可达" if candidate["reachable"] else "不可达"}'
                      + (f'，卷 {candidate["json"]["incarnation"][:8]}，布局 {candidate["json"]["layout"]}'
                         if candidate.get('reachable') and candidate.get('json') else '')
                      + ('，最新回执字节 ' + ('在' if candidate.get('latest') else '缺')
                         if candidate.get('reachable') and latest_digest else ''))
    if active.get('reachable'):
        reason.append('活动实读：可达' + ('，最新回执字节在' if active_latest else '，最新回执字节缺'))
    else:
        reason.append('活动实读：不可达')

    if phase == 'solo':
        return decision('none:solo', '无交接：独送',
                        f'若需要交接：POST /cape/operation/pair {{"generation": {generation}}}',
                        '独送阶段没有候选；switch/finish 都会返回 phase-conflict。')

    if phase == 'paired':
        if not candidate['reachable']:
            return decision('wait:candidate-unreachable', '暂缓：候选不可达',
                            '保持原线路服务；恢复候选后重新运行 advise；不要换线',
                            '候选配送端不可达，任何 switch 都不会成功；活动线仍可发布和下载。')
        if not candidate.get('json'):
            return decision('wait:candidate-unreadable', '暂缓：候选身份不可读',
                            '保持原线路服务；确认候选 /health 返回身份后重新运行 advise',
                            '候选可达但没有返回卷身份，无法确认候选卷。')
        if candidate['json']['incarnation'] != route['other_volume']:
            return decision('wait:candidate-volume', '暂缓：候选卷变化',
                            '等分发进程采用新卷并清空当前证据，再重新 inspect；旧证书不能跨卷使用',
                            f'候选卷 {candidate["json"]["incarnation"][:8]} 与面板登记 {route["other_volume"][:8]} 不同；'
                            '旧证书不能跨卷使用。')
        if paused and backlog:
            next_step = ('POST /cape/operation/resume ' + json.dumps({'generation': generation}))
            return decision('wait:resume-then-catch-up', '等待：先恢复复制',
                            next_step + '；积压归零后重新运行 advise',
                            '已暂缓复制且积压非零；先恢复，再等复制追赶。不要反复 inspect 当作换线。')
        if backlog:
            return decision('wait:catch-up-then-reverify', '等待：复制追赶后补核',
                            '等 backlog 归零，然后 POST /cape/operation/inspect '
                            + json.dumps({'generation': generation}),
                            f'候选仍缺 {backlog} 个目录对象；最新回执在候选侧实读'
                            + ('存在' if candidate.get('latest') else '缺失') + '。')
        if not trusted:
            return decision('reverify', '补核：校验候选',
                            'POST /cape/operation/inspect ' + json.dumps({'generation': generation}),
                            '积压为零，但没有同代次、同候选卷的可用证书。')
        if certificate['edge'] < latest_receipt:
            return decision('reverify', '补核：边界后有新写',
                            'POST /cape/operation/inspect ' + json.dumps({'generation': generation})
                            + '。边界后内容虽已在候选落地，但按流程仍要补核，使证据覆盖最新回执',
                            f'证书边界 {certificate["edge"]} 小于最新回执 {latest_receipt}；'
                            '边界后内容已落地但未被证书实读覆盖。')
        return decision('continue:switch', '继续交接：换线',
                        'POST /cape/operation/switch ' + json.dumps({'generation': generation}),
                        '积压为零，证书同代次、同候选卷且覆盖最新回执；可换线。')

    if phase == 'draining':
        if not old:
            return decision('wait:state-check', '告警：状态不一致',
                            '暂缓操作并人工核对 /cape/state 与事件', '收尾阶段缺少旧线记录。')
        if old_busy and backlog:
            return decision('wait:both', '等待：旧流与补齐',
                            '等旧线在途归零且积压归零；若已暂缓复制，先 resume',
                            f'旧线 {old} 在途 {old_busy}，仍缺 {backlog} 个对象。')
        if old_busy:
            return decision('wait:old-stream', '等待：旧流结束',
                            '不要 finish；等在途归零后重新运行 advise',
                            f'旧线 {old} 在途 {old_busy}；新请求已走 {route["active"]}，旧连接仍按接单时的线路和代次读完。')
        if backlog:
            next_step = ('POST /cape/operation/resume ' + json.dumps({'generation': generation})
                         if paused else '等复制推进；积压归零后 finish')
            return decision('wait:replication', '等待：旧线补齐',
                            next_step,
                            f'旧线 {old} 已无在途，但仍缺 {backlog} 个对象；这不是旧连接占线。')
        return decision('continue:finish', '继续交接：结束收尾',
                        'POST /cape/operation/finish ' + json.dumps({'generation': generation}),
                        '旧线在途为零且积压为零；可退回独送。')

    return decision('wait:state-check', '告警：未知阶段', '暂缓操作并人工核对', f'未知阶段 {phase}。')


def advise():
    state, route, latest, active, candidate, active_latest = gather()
    result = decide(state, route, latest, active, candidate, active_latest)
    result['panel'] = {
        'route': route, 'backlog': state['backlog'],
        'active_downloads': state['active_downloads'],
        'certificate': state['certificate'], 'profile': state['profile'],
        'latest_receipt': latest['receipt'] if latest else None,
        'latest_digest': latest['digest'] if latest else None,
    }
    result['independent'] = {
        'active': {key: active.get(key) for key in ('reachable', 'status', 'json')},
        'candidate': ({key: candidate.get(key) for key in
                       ('reachable', 'status', 'json', 'latest', 'proof_reachable')}
                      if candidate else None),
    }
    result['guard'] = ('操作前立即重读 /cape/state；若代次已变，按新代次重做判断，'
                       '不要沿用旧 generation 或旧证书。')
    return result


def main():
    parser = argparse.ArgumentParser(description='交班判定：只读面板、候选实读与最新回执实读')
    parser.add_argument('command', nargs='?', default='advise', choices=('advise',))
    options = parser.parse_args()
    if options.command == 'advise':
        print(json.dumps(advise(), ensure_ascii=False, indent=1))


if __name__ == '__main__':
    main()
