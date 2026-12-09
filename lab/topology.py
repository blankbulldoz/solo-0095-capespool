"""Launch the full CapeSpool topology as local processes (Docker-free).

Each container from compose.yaml maps to a subprocess with its own state
directory and port: two depots (contiguous + segmented layouts), the bell,
the switchboard gateway sharing a catalog volume with the ferry, and the
ferry itself. Used only by the local verification lab.
"""
import os
import shutil
import socket
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def free_port(preferred):
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            probe.bind(('127.0.0.1', preferred))
            return preferred
        except OSError:
            probe.bind(('127.0.0.1', 0))
            return probe.getsockname()[1]


def wait_http(url, timeout=15):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            with urllib.request.urlopen(url, timeout=1) as reply:
                if reply.status == 200:
                    return
        except OSError:
            time.sleep(0.1)
    raise RuntimeError(f'service did not become ready: {url}')


class Topology:
    def __init__(self, root: Path, clean=True):
        self.root = root
        self.state = root / 'state'
        if clean and self.state.exists():
            shutil.rmtree(self.state)
        for stale in root.glob('*.log'):
            stale.unlink()
        self.headland_port = free_port(18091)
        self.channel_port = free_port(18092)
        self.gateway_port = free_port(18095)
        self.bell_port = free_port(16390)
        self.processes = []
        self.logs = {}

    def _start(self, name, module, env, layout=None, shared_state=None):
        state_dir = shared_state or (self.state / name)
        state_dir.mkdir(parents=True, exist_ok=True)
        full_env = os.environ.copy()
        full_env.update({
            'PYTHONPATH': str(ROOT),
            'CAPE_STATE': str(state_dir),
            'CAPE_HEADLAND': f'http://127.0.0.1:{self.headland_port}',
            'CAPE_CHANNEL': f'http://127.0.0.1:{self.channel_port}',
            'CAPE_BELL': '127.0.0.1',
            'CAPE_BELL_PORT': str(self.bell_port),
        })
        full_env.update(env)
        if layout:
            full_env['CAPE_LAYOUT'] = layout
        log = open(self.root / f'{name}.log', 'ab', buffering=0)
        self.logs[name] = log
        proc = subprocess.Popen([sys.executable, '-m', module], env=full_env,
                                cwd=str(ROOT), stdout=log, stderr=subprocess.STDOUT)
        self.processes.append((name, proc))
        return proc

    def start(self):
        self._start('bell', 'lab.minibell', {})
        self._start('headland', 'cape.depot',
                    {'CAPE_PORT': str(self.headland_port)}, layout='contiguous')
        self._start('channel', 'cape.depot',
                    {'CAPE_PORT': str(self.channel_port)}, layout='segmented')
        wait_http(f'http://127.0.0.1:{self.headland_port}/health')
        wait_http(f'http://127.0.0.1:{self.channel_port}/health')
        self._start('switchboard', 'cape.gateway', {'CAPE_PORT': str(self.gateway_port)})
        wait_http(f'http://127.0.0.1:{self.gateway_port}/health')
        self._start('ferry', 'cape.ferry', {}, shared_state=self.state / 'switchboard')
        return self

    def stop(self):
        for name, proc in reversed(self.processes):
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=5)
        for log in self.logs.values():
            log.close()

    @property
    def gateway(self):
        return f'http://127.0.0.1:{self.gateway_port}'

    @property
    def headland(self):
        return f'http://127.0.0.1:{self.headland_port}'

    @property
    def channel(self):
        return f'http://127.0.0.1:{self.channel_port}'

    def drill_env(self):
        return {
            'CAPE_DRILL_ORIGIN': self.gateway,
            'CAPE_DRILL_HEADLAND': self.headland,
            'CAPE_DRILL_CHANNEL': self.channel,
            'PYTHONPATH': str(ROOT),
        }
