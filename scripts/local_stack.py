#!/usr/bin/env python3
"""在本机以多进程方式启动 CapeSpool 真实栈（无 Docker 时的等价演练）。

起两个独立 SQLite 卷的配送端（连续布局 / 分片布局）、一个网关和一个分发
进程，进程之间走真实 HTTP。Redis 缺失时 bell 唤醒被吞掉，分发进程按目录
状态轮询补齐，不影响任何已确认版本。
"""
import os
import socket
import subprocess
import sys
import time
from pathlib import Path
from urllib.request import urlopen

ROOT = Path(__file__).resolve().parents[1]
BASE = Path(os.environ.get('CAPE_LOCAL_BASE', ROOT / 'local-state'))

PORTS = {'headland': 18081, 'channel': 18082, 'switchboard': 18080}


def wait_healthy(url, timeout=20):
    deadline = time.monotonic() + timeout
    last_error = None
    while time.monotonic() < deadline:
        try:
            with urlopen(url, timeout=1) as reply:
                if reply.status == 200:
                    return
        except OSError as error:
            last_error = error
        time.sleep(0.1)
    raise RuntimeError(f'service did not become healthy: {url} ({last_error})')


def free_ports():
    for port in PORTS.values():
        with socket.socket() as probe:
            # 与 HTTPServer 一致允许复用，避免 TIME_WAIT 误报。
            probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                probe.bind(('127.0.0.1', port))
            except OSError as error:
                raise RuntimeError(f'port {port} already in use') from error


def spawn(name, command, env):
    log_dir = BASE / 'logs'
    log_dir.mkdir(parents=True, exist_ok=True)
    log = open(log_dir / f'{name}.log', 'ab')
    return subprocess.Popen(command, cwd=ROOT, env=env, stdout=log, stderr=log)


def main():
    free_ports()
    for dirname in ('headland', 'channel', 'catalog'):
        (BASE / dirname).mkdir(parents=True, exist_ok=True)
    env = os.environ.copy()
    shim = str(ROOT / 'scripts' / 'shim')
    env['PYTHONPATH'] = shim + os.pathsep + str(ROOT) + (
        os.pathsep + env['PYTHONPATH'] if env.get('PYTHONPATH') else '')
    env['CAPE_HEADLAND'] = f'http://127.0.0.1:{PORTS["headland"]}'
    env['CAPE_CHANNEL'] = f'http://127.0.0.1:{PORTS["channel"]}'
    env['CAPE_SWITCHBOARD'] = f'http://127.0.0.1:{PORTS["switchboard"]}'
    env['CAPE_BELL'] = '127.0.0.1'  # 无 Redis：连接失败被 bell 内部吞掉，退化为轮询

    processes = []
    try:
        for side, layout in (('headland', 'contiguous'), ('channel', 'segmented')):
            side_env = env.copy()
            side_env['CAPE_STATE'] = str(BASE / side)
            side_env['CAPE_LAYOUT'] = layout
            processes.append(spawn(
                side, [sys.executable, '-m', 'cape.depot'],
                side_env | {'CAPE_HTTP_PORT': str(PORTS[side])}))
        for side in ('headland', 'channel'):
            wait_healthy(f'http://127.0.0.1:{PORTS[side]}/health')

        gateway_env = env.copy()
        gateway_env['CAPE_STATE'] = str(BASE / 'catalog')
        gateway_env['CAPE_HTTP_PORT'] = str(PORTS['switchboard'])
        processes.append(spawn('switchboard', [sys.executable, '-m', 'cape.gateway'], gateway_env))
        wait_healthy(f'http://127.0.0.1:{PORTS["switchboard"]}/health')

        ferry_env = env.copy()
        ferry_env['CAPE_STATE'] = str(BASE / 'catalog')
        processes.append(spawn('ferry', [sys.executable, '-m', 'cape.ferry'], ferry_env))
        print('local stack ready:', {key: f'http://127.0.0.1:{port}' for key, port in PORTS.items()})
        if len(sys.argv) > 1:
            task = subprocess.run([sys.executable] + sys.argv[1:], cwd=ROOT, env=env)
            return task.returncode
        print('press Ctrl+C to stop', flush=True)
        while True:
            time.sleep(1)
    finally:
        for process in reversed(processes):
            process.terminate()
        for process in processes:
            try:
                process.wait(timeout=8)
            except subprocess.TimeoutExpired:
                process.kill()


if __name__ == '__main__':
    raise SystemExit(main())
