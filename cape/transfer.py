import time

from cape import depotclient, leases, profile, span, traces
from cape.failures import Rejected

# 设备接到首个 8 KiB 之后，旧流才开始向前追随最新传输修订。
# 在此之前严格使用接单时封存的分段与间隔；线路、代次、字节范围与强校验头
# 自始至终取接单快照，热调档只改变剩余字节的分段节奏。
FOLLOW_MILESTONE = 8192


def deliver(handler, locator):
    def select(key, size):
        return span.select(handler.headers.get('Range'), handler.headers.get('If-Range'), key, size)

    with leases.lease(locator, select) as (state, policy, key, size, selection):
        begin, end = selection.begin, selection.end
        total = end - begin
        pinned_rev = policy['rev']
        active_rev = pinned_rev
        chunk = policy['chunk_bytes']
        delay_ms = policy['delay_ms']

        tag = handler.headers.get('X-Cape-Trace') or ''
        locator_text = '/'.join(str(part) for part in locator)
        trace_id = traces.TRACES.open(
            tag=tag, locator=locator_text, line=state.active, generation=state.generation,
            volume=state.active_volume, begin=begin, end=end, key=key,
            pinned_rev=pinned_rev, milestone_bytes=FOLLOW_MILESTONE)

        headers = {'ETag': f'"{key}"', 'Accept-Ranges': 'bytes', 'X-Cape-Line': state.active,
                   'X-Cape-Generation': state.generation, 'X-Cape-Profile': pinned_rev}
        if selection.partial:
            headers['Content-Range'] = f'bytes {begin}-{end - 1}/{size}'

        outcome = 'completed'
        delivered = 0
        try:
            stop = min(begin + chunk, end)
            raw = depotclient.read(state.active, state.active_volume, key, begin, stop)
            handler.start(206 if selection.partial else 200, total, 'application/octet-stream', headers)
            handler.wfile.write(raw)
            delivered += len(raw)
            traces.TRACES.segment(trace_id, active_rev, len(raw))

            while stop < end:
                # 首个 8 KiB 已交给设备：每个分段边界都重新读取已提交的最新设定，
                # 让换线后仍占着旧线的慢速流尽快换成快档，加快旧线收尾。
                if delivered >= FOLLOW_MILESTONE:
                    latest = profile.latest()
                    if (latest['rev'], latest['chunk_bytes'], latest['delay_ms']) != (
                            active_rev, chunk, delay_ms):
                        active_rev = latest['rev']
                        chunk = latest['chunk_bytes']
                        delay_ms = latest['delay_ms']
                        traces.TRACES.profile_step(
                            trace_id, active_rev, chunk, delay_ms, delivered)

                if delay_ms:
                    time.sleep(delay_ms / 1000)
                start, stop = stop, min(stop + chunk, end)
                try:
                    raw = depotclient.read(state.active, state.active_volume, key, start, stop)
                except Rejected:
                    handler.close_connection = True
                    outcome = 'depot-rejected'
                    break
                handler.wfile.write(raw)
                delivered += len(raw)
                traces.TRACES.segment(trace_id, active_rev, len(raw))
            if outcome == 'completed' and delivered != total:
                outcome = 'truncated'
        except Exception as error:
            # 客户端主动断开（BrokenPipe/Reset/超时）或其他传输异常：
            # lease 的 finally 会释放旧线在途引用，trace 留下真实结局。
            outcome = f'aborted:{type(error).__name__}'
            raise
        finally:
            traces.TRACES.finish(trace_id, outcome)
