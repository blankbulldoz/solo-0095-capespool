#!/usr/bin/env python3
"""端到端采证与离线复查流水线（本机多进程真实栈，无需 Docker）。

步骤：
  1. 启动两个独立卷配送端 + 网关 + 分发进程（真实 HTTP 多进程）；
  2. 跑六路首发贯穿真实换线的采证演练，落两侧 JSONL；
  3. 以演练流水扩充 200 条设备 JSONL 样件（10 条原样重报、5 条后补证据）；
  4. 用同一批流水复演三次离线复查，校验判定迁移、确定性和 10 秒时限。

生产环境（Python 3.12 + compose）等价入口见 README。
"""
import json
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
ENV = os.environ.copy()
ENV['PYTHONPATH'] = str(ROOT / 'scripts' / 'shim') + os.pathsep + str(ROOT)
ENV.setdefault('CAPE_SWITCHBOARD', 'http://127.0.0.1:18080')
ENV['CAPE_DRILL_OUT'] = 'drill-out/live'


def run_step(title, command):
    print(f'\n=== {title} ===', flush=True)
    result = subprocess.run(command, cwd=ROOT, env=ENV)
    if result.returncode != 0:
        raise SystemExit(f'步骤失败：{title}（exit {result.returncode}）')


def main():
    stack = [sys.executable, str(ROOT / 'scripts' / 'local_stack.py')]
    task = ['-m', 'drill.handoff_drill']
    # local_stack 在栈就绪后以子进程运行给定模块，并在结束时拆掉整条栈。
    run_step('1/4 启动真实栈并执行六路换线采证演练', stack + task)
    run_step('2/4 扩充 200 条复查样件',
             [sys.executable, '-m', 'review.samplegen',
              '--live', 'drill-out/live', '--out', 'samples/signoff-review'])
    run_step('3/4 三轮离线复查复演',
             [sys.executable, '-m', 'review.replay',
              '--samples', 'samples/signoff-review', '--out', 'review-out/replay'])
    summary = json.loads((ROOT / 'review-out' / 'replay' / 'replay_report.json').read_text(encoding='utf-8'))
    print('\n=== 4/4 流水线结论 ===')
    print(json.dumps(summary, ensure_ascii=False, indent=2, sort_keys=True))


if __name__ == '__main__':
    main()
