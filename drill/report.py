from drill.client import require


def summarize(name, result):
    reports = {
        'publish': lambda: {'first_ok':result['first_ok'],'p99_ms':result['first_p99_ms']},
        'retry': lambda: {'same_receipt':result['replay_same_receipt'],'conflicts':result['intentional_conflicts']},
        'ranges': lambda: {'before':result['range_local'],'after':result['range_switched'],'fallback_ms':result['full_fallback_ms']},
        'pair': lambda: {'copy_window':result['windows'][0],'side_facts':result['volumes']},
        'hold': lambda: {'missing_while_paused':len(result['inspection_blocked']['missing']),'after_resume':result['inspection_clear']['clear']},
        'inspect': lambda: {'clear_checked_bytes':result['inspection_clear']['verified_bytes'],'late_write_blocks':result['after_edge_refused']},
        'switch': lambda: {'switches':[item for item in result['windows'] if item['name'].startswith('switch')]},
        'drain': lambda: {'refused_when_busy':result['finish_while_streaming_refused'],'completed_bytes':result['long_bytes_verified']},
        'reload': lambda: {'overlap_ms':result['reload_crossing_ms'],'new_profile':result['range_switched']['profile']},
        'evidence': lambda: {'sides':result['volumes'],'distinct_receipts':result['distinct_receipts']},
        'subscribe': lambda: {key:result[key] for key in ('first_ok','first_errors','lanes','history_not_replayed',
            'replay_not_announced','subscriber_sets_agree','subscriber_order_agree','resume_from_processed',
            'resync_boundary','line_reports','versions_announced','p99_ms')},
    }
    require(result['first_errors'] == 0, 'foreground publication failed')
    if name == 'subscribe':
        require(result['p99_ms'] <= 500, f"feed-to-visible p99 {result['p99_ms']} exceeded 500 ms")
    return {'workflow':name} | reports[name]()
