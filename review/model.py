"""离线复查的记录模型与判定口径。"""

# 四类判定：
# complete    两端一致确认本次传输完整签收
# incomplete  两端一致确认本次传输提前结束、未完整签收
# conflict    两侧记录指向同一传输但结论或字节/摘要互相矛盾
# insufficient 证据不足，只能暂缓（缺标识、无服务侧记录、服务侧记录不唯一等）
COMPLETE = 'complete'
INCOMPLETE = 'incomplete'
CONFLICT = 'conflict'
INSUFFICIENT = 'insufficient'

VERDICTS = (COMPLETE, INCOMPLETE, CONFLICT, INSUFFICIENT)

GATEWAY_FIELDS = (
    'transfer_id', 'digest', 'expected_bytes', 'line', 'generation', 'profile_rev',
    'accepted_at', 'ended_at', 'sent_bytes', 'outcome', 'abort_reason',
)
DEVICE_FIELDS = (
    'transfer_id', 'family', 'edition', 'digest', 'expected_bytes', 'received_bytes',
    'line', 'generation', 'profile_rev', 'requested_at', 'completed_at', 'complete',
    'digest_ok', 'aborted', 'abort_reason', 'millis',
)
TRANSFER_ID_PATTERN = r'[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}'
DIGEST_PATTERN = r'[a-f0-9]{64}'
