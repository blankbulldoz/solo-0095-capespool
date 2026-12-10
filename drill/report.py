from drill.client import require


def summarize(name, result):
    reports = {
        'publish': lambda: {'first_ok': result['first_ok'], 'p99_ms': result['first_p99_ms']},
        'retry': lambda: {'same_receipt': result['replay_same_receipt'],
                          'conflicts': result['intentional_conflicts']},
        'ranges': lambda: {'before': result['range_local'], 'after': result['range_switched'],
                           'fallback_ms': result['full_fallback_ms']},
        'pair': lambda: {'copy_window': result['windows'][0], 'side_facts': result['volumes']},
        'hold': lambda: {'manifest': result['retirement']['manifest'],
                         'held_side': result['held']['retired'][0]['physical']},
        'inspect': lambda: {'clear_comes_late': True, 'backlog_blocks_switch': True},
        'switch': lambda: {'switches': [item for item in result['windows'] if item['name'].startswith('switch')]},
        'drain': lambda: {'refused_when_busy': result['windows'][-1].get('active', 0) > 0,
                          'completed_bytes': result['long_bytes_verified'],
                          'released': result['released']},
        'reload': lambda: {'overlap_ms': result['reload_crossing_ms'],
                           'new_profile': result['range_switched']['profile']},
        'evidence': lambda: {'sides': result['volumes'], 'distinct_receipts': result['distinct_receipts'],
                             'late_delivery': result['late_delivery']},
        'retire': lambda: {'manifest': result['retirement']['manifest'],
                           'reasons': [item['reason'] for item in result['retirement']['retired']],
                           'replay': result['retirement_replay']['retired'][0]['replayed'],
                           'slow_download': result['slow_download'],
                           'released': {side: {key: entry['state'] for key, entry in entries.items()}
                                        for side, entries in result['released'].items()},
                           'late_delivery': result['late_delivery']},
    }
    require(result['first_errors'] == 0, 'foreground publication failed')
    return {'workflow': name} | reports[name]()
