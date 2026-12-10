#!/usr/bin/env python3
"""End-to-end operation record for the blank-volume rotation.

This driver runs the same ordered steps as ops/ROTATION-RUNBOOK.md and keeps
one JSONL line per step. Two backends:

  --driver native   local process rig: headland/channel depots, gateway,
                    ferry and a bell stand-in, each state in its own directory.
                    "Blanking" a side stops its depot, moves the directory
                    aside and starts a fresh empty one - the same physical
                    change Compose makes by mounting the next volume.
  --driver compose  real stack. Steps run via
                    `docker compose ... exec switchboard python ops/rotate.py`;
                    blanking is `rm -sf <side>` then `up -d --no-deps <side>`
                    with the next volume name in .env.volgen.

The native record is a faithful trace of the same procedure on the same
modules; it is not a substitute for the Compose commands. Run both when Docker
is available and compare the `step` values.

    python ops/rehearse.py --driver native  --out ops/records/native.jsonl
    python ops/rehearse.py --driver compose --out ops/records/compose.jsonl
"""

import argparse
import json
import os
import shutil
import signal
import subprocess
import sys
import time
from urllib.request import urlopen

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
OPS = os.path.join(ROOT, 'ops')
PORT = int(os.environ.get('CAPE_PORT', '8095'))
# The native rig binds the gateway on 8080 (the module default); Compose
# publishes it on CAPE_PORT.
NATIVE_ORIGIN = 'http://127.0.0.1:8080'
ORIGIN = f'http://127.0.0.1:{PORT}'
# In compose the ledger is on the shared catalog volume; in the native rig the
# same path is a host directory under the rig root.
LEDGER = os.environ.get('CAPE_ROTATION_LEDGER', '/state/rotation.json')
SAMPLE_FAMILY = 'calibration'


def native_ledger():
    return os.environ.get('CAPE_ROTATION_LEDGER', '/tmp/rotate-rig/rotation.json')


class StepFailed(Exception):
    pass


def wait_for(predicate, timeout, what):
    bound = time.monotonic() + timeout
    while time.monotonic() < bound:
        try:
            if predicate():
                return
        except Exception:
            pass
        time.sleep(0.4)
    raise StepFailed(f'{what} did not settle within {timeout}s')


def gateway_ready():
    try:
        with urlopen(ORIGIN + '/health', timeout=2) as reply:
            return reply.status == 200
    except Exception:
        return False


def roundtrip(origin):
    """The gateway binds before catalog.init finishes; /health alone would let
    the driver race the first depot identity read. A state read proves the
    route row is present."""
    try:
        with urlopen(origin + '/cape/state', timeout=3) as reply:
            return reply.status == 200 and 'route' in json.load(reply)
    except Exception:
        return False


def gateway_state():
    with urlopen(ORIGIN + '/cape/state', timeout=5) as reply:
        return json.load(reply)


def probe_state():
    with urlopen(ORIGIN + '/cape/probe', timeout=5) as reply:
        return json.load(reply)


# ------------------------------------------------------------------ native rig

class Native:
    name = 'native'

    def __init__(self, python, keep=False):
        self.python = python
        self.keep = keep
        self.root = os.environ.get('CAPE_NATIVE_ROOT', '/tmp/rotate-rig')
        self.dirs = {side: os.path.join(self.root, side, 'g1')
                     for side in ('headland', 'channel')}
        self.ports = {'headland': 8081, 'channel': 8082}
        self.layout = {'headland': 'contiguous', 'channel': 'segmented'}
        self.catalog = os.path.join(self.root, 'catalog')
        self.generation = {'headland': 1, 'channel': 1}
        self.procs = {}
        self.bell = None
        self.laner = None
        self.logs = {}

    def env(self, **extra):
        base = dict(os.environ, PYTHONUNBUFFERED='1', PYTHONDONTWRITEBYTECODE='1',
                    CAPE_HEADLAND='http://127.0.0.1:8081',
                    CAPE_CHANNEL='http://127.0.0.1:8082',
                    CAPE_BELL='127.0.0.1',
                    CAPE_ORIGIN='http://127.0.0.1:8080',
                    CAPE_ROTATION_LEDGER=native_ledger(),
                    CAPE_STATE=self.catalog)
        base.update(extra)
        return base

    def log(self, name):
        """Hold each log handle for the rig's lifetime: a closed parent file
        descriptor must not become an early-exit signal for a still-running
        child that inherited it."""
        os.makedirs(os.path.join(self.root, 'logs'), exist_ok=True)
        if name not in self.logs:
            self.logs[name] = open(os.path.join(self.root, 'logs', f'{name}.log'), 'ab')
        return self.logs[name]

    def start(self):
        # Reclaim ports from a previous run that exited before teardown.
        pidfile = os.path.join(self.root, 'pids')
        if os.path.exists(pidfile):
            for line in open(pidfile, encoding='utf-8'):
                try:
                    os.kill(int(line.strip()), signal.SIGTERM)
                except (OSError, ValueError):
                    pass
            time.sleep(0.5)
        shutil.rmtree(self.root, ignore_errors=True)
        os.makedirs(self.catalog, exist_ok=True)
        os.makedirs(os.path.join(self.root, 'logs'), exist_ok=True)
        for side, directory in self.dirs.items():
            os.makedirs(directory)
        self.procs = {}
        self.bell = subprocess.Popen([self.python, os.path.join(OPS, 'bell_standin.py')],
                                     stdout=self.log('bell'), stderr=subprocess.STDOUT)
        time.sleep(0.6)
        for side in self.dirs:
            self.procs[side] = subprocess.Popen(
                [self.python, '-m', 'cape.depot'], cwd=ROOT,
                env=self.env(CAPE_STATE=self.dirs[side], CAPE_LAYOUT=self.layout[side],
                             CAPE_BIND_PORT=str(self.ports[side])),
                stdout=self.log(f'{side}-g{self.generation[side]}'), stderr=subprocess.STDOUT)
        wait_for(lambda: all(self.depot_up(side) for side in self.dirs), 25, 'both depots')
        self.procs['switchboard'] = subprocess.Popen(
            [self.python, '-m', 'cape.gateway'], cwd=ROOT,
            env=self.env(CAPE_STATE=self.catalog, CAPE_BIND_PORT='8080'),
            stdout=self.log('switchboard'), stderr=subprocess.STDOUT)
        wait_for(lambda: roundtrip('http://127.0.0.1:8080'), 25, 'gateway catalog')
        self.procs['ferry'] = subprocess.Popen(
            [self.python, '-m', 'cape.ferry'], cwd=ROOT, env=self.env(CAPE_STATE=self.catalog),
            stdout=self.log('ferry'), stderr=subprocess.STDOUT)

    def depot_up(self, side):
        try:
            with urlopen(f'http://127.0.0.1:{self.ports[side]}/health', timeout=2) as reply:
                return json.load(reply)['incarnation'] is not None
        except Exception:
            return False

    def blank(self, side):
        """Stop the depot, move its stored state aside, start it on an empty
        directory. The directory name carries the incarnation generation."""
        proc = self.procs.pop(side)
        proc.terminate()
        proc.wait(timeout=10)
        old = self.dirs[side]
        archived = f'{old}.retired'
        if os.path.exists(archived):
            shutil.rmtree(archived)
        os.rename(old, archived)
        self.generation[side] += 1
        self.dirs[side] = os.path.join(self.root, side, f'g{self.generation[side]}')
        os.makedirs(self.dirs[side])
        self.procs[side] = subprocess.Popen(
            [self.python, '-m', 'cape.depot'], cwd=ROOT,
            env=self.env(CAPE_STATE=self.dirs[side], CAPE_LAYOUT=self.layout[side],
                         CAPE_BIND_PORT=str(self.ports[side])),
            stdout=self.log(f'{side}-g{self.generation[side]}'), stderr=subprocess.STDOUT)
        wait_for(lambda: self.depot_up(side), 20, f'{side} fresh depot')
        return {'backend': 'native', 'archived_state': archived, 'fresh_state': self.dirs[side],
                'generation': self.generation[side]}

    def bell_stop(self):
        if self.bell and self.bell.poll() is None:
            self.bell.terminate()
            self.bell.wait(timeout=5)

    def bell_start(self):
        self.bell = subprocess.Popen([self.python, os.path.join(OPS, 'bell_standin.py')],
                                     stdout=self.log('bell'), stderr=subprocess.STDOUT)
        time.sleep(0.5)

    def ferry_stop(self):
        proc = self.procs.pop('ferry', None)
        if proc and proc.poll() is None:
            proc.terminate()
            proc.wait(timeout=5)
            return True
        return False

    def ferry_start(self):
        self.procs['ferry'] = subprocess.Popen(
            [self.python, '-m', 'cape.ferry'], cwd=ROOT, env=self.env(CAPE_STATE=self.catalog),
            stdout=self.log('ferry'), stderr=subprocess.STDOUT)

    def backlog(self):
        return gateway_state()['backlog']

    def tool(self, argv, wait=True, timeout=120):
        command = [self.python, os.path.join(OPS, 'rotate.py')] + argv
        if not wait:
            # Background tools must not be killed when this driver exits; the
            # lane publisher and the pinned escort outlive the driver's calls.
            return subprocess.Popen(command, cwd=ROOT, env=self.env(),
                                    stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                    text=True, start_new_session=True)
        done = subprocess.run(command, cwd=ROOT, env=self.env(), capture_output=True,
                              text=True, timeout=timeout)
        return done.returncode, (done.stdout or '') + (done.stderr or '')

    def collect(self, proc, timeout=120):
        out, _ = proc.communicate(timeout=timeout)
        return proc.returncode, out

    def write_pids(self):
        pids = [proc.pid for proc in list(self.procs.values()) + [self.bell] if proc]
        if self.laner:
            pids.append(self.laner.pid)
        with open(os.path.join(self.root, 'pids'), 'w', encoding='utf-8') as stream:
            stream.write('\n'.join(str(pid) for pid in pids))

    def finish(self):
        """Stop the rig but keep both state directories and the logs: the
        retired g1 volume and the fresh g2 volume are part of the record.
        The final live checks run while the rig is up, so this is called only
        after them."""
        if self.laner and self.laner.poll() is None:
            self.laner.terminate()
            self.laner.wait(timeout=10)
        for proc in list(self.procs.values()) + [self.bell]:
            if proc and proc.poll() is None:
                proc.terminate()
        time.sleep(0.3)
        for proc in list(self.procs.values()) + [self.bell]:
            if proc and proc.poll() is None:
                proc.kill()
        for stream in self.logs.values():
            stream.close()


# ------------------------------------------------------------------ compose rig

class Compose:
    name = 'compose'

    def __init__(self, project='capespool'):
        self.project = project
        self.envfile = os.path.join(ROOT, '.env.volgen')

    def compose(self, *argv, check=True):
        done = subprocess.run(['docker', 'compose', '-f', 'compose.yaml',
                               '-f', 'ops/compose.blank-volume.yaml',
                               '--project-name', self.project] + list(argv),
                              cwd=ROOT, capture_output=True, text=True, check=check)
        return done.stdout

    def start(self):
        if not os.path.exists(self.envfile):
            shutil.copyfile(os.path.join(ROOT, '.env.volgen.example'), self.envfile)
        self.laner = None
        self.compose('up', '-d', '--build', '--wait')
        wait_for(lambda: roundtrip(ORIGIN), 120, 'compose gateway catalog')

    def volumes(self):
        with open(self.envfile, encoding='utf-8') as stream:
            return dict(line.split('=', 1) for line in stream.read().splitlines() if '=' in line)

    def blank(self, side):
        variable = f'CAPE_VOLGEN_{side.upper()}'
        names = self.volumes()
        current = names[variable]
        stem, _, generation = current.rpartition('_g')
        if not generation.isdigit():
            raise StepFailed(f'volume name {current} does not end in _gN')
        self.compose('rm', '-sf', side)
        with open(self.envfile, encoding='utf-8') as stream:
            lines = [line for line in stream.read().splitlines() if line.strip()]
        updated = [f'{variable}={stem}_g{int(generation) + 1}' if line.startswith(variable + '=')
                   else line for line in lines]
        with open(self.envfile, 'w', encoding='utf-8') as stream:
            stream.write('\n'.join(updated) + '\n')
        self.compose('up', '-d', '--no-deps', side)
        self.compose('exec', '-T', side, 'python', '-c',
                     'import json,urllib.request;print(urllib.request.urlopen("http://127.0.0.1:8080/health").read().decode())'
                     )
        return {'backend': 'compose', 'previous_volume': current, 'fresh_volume': f'{stem}_g{int(generation) + 1}'}

    def bell_stop(self):
        self.compose('stop', 'bell')

    def bell_start(self):
        self.compose('start', 'bell')
        wait_for(lambda: probe_state()['bell']['reachable'], 30, 'bell')

    def ferry_stop(self):
        self.compose('stop', 'ferry')
        return True

    def ferry_start(self):
        self.compose('start', 'ferry')

    def backlog(self):
        return gateway_state()['backlog']

    def tool(self, argv, wait=True, timeout=120):
        base = ['docker', 'compose', '-f', 'compose.yaml', '-f', 'ops/compose.blank-volume.yaml',
                '--project-name', self.project, 'exec', '-T']
        if wait:
            done = subprocess.run(base + ['switchboard', 'python', 'ops/rotate.py'] + argv,
                                  cwd=ROOT, capture_output=True, text=True, timeout=timeout)
            return done.returncode, (done.stdout or '') + (done.stderr or '')
        return subprocess.Popen(base + ['-d', 'switchboard', 'python', 'ops/rotate.py'] + argv,
                                cwd=ROOT, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)

    def collect(self, proc, timeout=120):
        out, _ = proc.communicate(timeout=timeout)
        return proc.returncode, out

    def finish(self):
        pass


# Recorded after `preflight` refuses on the serving side: proves a rerun of the
# blanking step cannot stop the line that is currently serving.


# ------------------------------------------------------------------ runbook

class Runbook:
    def __init__(self, backend, out):
        self.backend = backend
        self.out = out
        self.rows = []

    def record(self, step, value, extra=None):
        row = {'step': step, 'at': round(time.time(), 3), 'value': value} | (extra or {})
        with open(self.out, 'a', encoding='utf-8') as stream:
            stream.write(json.dumps(row, ensure_ascii=False, sort_keys=True) + '\n')
        print(json.dumps(row, ensure_ascii=False, sort_keys=True), flush=True)
        self.rows.append(row)
        return value

    def parse(self, name, code, out, expect_ok=True, allow_pending=False):
        lines = [line for line in (out or '').splitlines() if line.strip().startswith('{')]
        value = json.loads(lines[-1]) if lines else {'ok': False, 'raw': (out or '')[-400:]}
        pending = value.get('reason') == 'candidate-incomplete-within-window'
        if pending and allow_pending:
            return value
        if (code != 0 or not value.get('ok', False)) and expect_ok:
            raise StepFailed(f'{name} failed: {value}')
        return value

    def step(self, name, argv, expect_ok=True, allow_pending=False, timeout=120,
             want=False):
        """`want=False` means this step is expected to be *refused*: the refusal
        itself is the evidence, and the step must not abort the run."""
        code, out = self.backend.tool(argv, timeout=timeout)
        value = self.parse(name, code, out, expect_ok and not want, allow_pending)
        if want and (value.get('ok') or code == 0):
            raise StepFailed(f'{name}: expected refusal, got {value}')
        return self.record(name, value, {'exit': code, 'expected_refusal': want})

    def lane(self, argv, name, timeout=120):
        proc = self.backend.tool(argv, wait=False)
        code, out = self.backend.collect(proc, timeout)
        value = self.parse(name, code, out)
        return self.record(name, value, {'exit': code})

    def run(self):
        driver = self.backend.name
        shutil.rmtree(self.out, ignore_errors=True) if os.path.isdir(self.out) else None
        if os.path.exists(self.out):
            os.remove(self.out)
        self.record('layout', {'backend': driver})
        self.backend.start()
        if hasattr(self.backend, 'write_pids'):
            self.backend.write_pids()
        self.record('start', {'ready': gateway_ready(), 'state': gateway_state()['route']})

        # 0. Six-lane first publications run through the whole procedure.
        self.backend.laner = self.backend.tool(
            ['lanes', '--lanes', '6', '--hold', '900', '--pause', '0.9'], wait=False)
        self.record('lanes-started', {'pid': self.backend.laner.pid})
        time.sleep(3)
        self.record('lanes-initial', {'pid_alive': self.backend.laner.poll() is None,
                                      'lanes': (load_ledger() if False else {})})

        # 1. Confirmed >= 1 MiB sample; record both volume identities.
        self.step('confirm', ['confirm'])
        self.step('board-before', ['board'])

        # 2. Retire headland: pair, verify, switch, drain. The clearance that
        #    authorized the old line is captured first so it can be shown not to
        #    authorize the replacement volume later.
        self.step('pair-headland', ['wait-clear', '--within', '60'])
        self.step('record-prior-headland', ['record-prior', '--label', 'authorized-headland-before-retire'])
        switched = self.step('switch-headland', ['switch', '--within', '60'])
        self.step('finish-headland', ['finish', '--within', '60'])
        self.step('retire-evidence-headland',
                  ['retire-evidence', '--volume', switched['before']['active_volume']])
        self.step('board-headland-retired', ['board'])

        # 3. Blank the retired headland side and prove the replacement within
        #    30 s: byte-level candidate proof or an exact pending reason while
        #    channel (the serving line) keeps delivering.
        pre = self.step('preflight-headland', ['preflight', '--side', 'headland'])
        blanked = self.backend.blank('headland')
        self.record('blank-headland', blanked, {'old_volume': pre['old_identity']})
        rotated = self.step('post-rotate-headland', ['post-rotate', '--side', 'headland',
                                                      '--within', '30'],
                            allow_pending=True)
        if not rotated.get('ok'):
            self.step('wait-clear-headland', ['wait-clear', '--within', '90'])

        # 4. Fill and verify the replacement while channel still serves, then
        #    open one slow pinned download on channel. The stream is pinned
        #    before the swap, so it must finish on the retired line.
        self.step('confirm-headland-clear', ['wait-clear', '--within', '90'])
        self.step('board-headland-filled', ['board'])
        escort = self.backend.tool(['slow-open', '--side', 'channel',
                                    '--escort-bytes', str(1024 * 1024),
                                    '--delay-ms', '55'], wait=False)
        time.sleep(1.5)
        self.step('slow-check', ['slow-check', '--side', 'channel', '--expect-open'])

        # 5. Take over to the filled headland volume while the stream is pinned.
        #    After the switch the pinned stream still reads the retired channel
        #    line; its volume must stay unchanged and finish must be refused
        #    with the in-flight count until the stream ends.
        switched = self.step('switch-back-headland', ['switch', '--within', '60'])
        self.step('slow-check-after-switch', ['slow-check', '--side', 'channel',
                                              '--expect-open'])
        # The blanking gate itself must refuse while the old line is draining:
        # that is the check that keeps the pinned volume from being replaced
        # before the stream ends.
        self.step('slow-preflight-guard', ['preflight', '--side', 'channel'], want=True)
        # finish-refused itself reports ok:true only when the gateway refused,
        # so a normal successful step here is the evidence.
        self.step('finish-refused', ['finish-refused'])
        code, out = self.backend.collect(escort, timeout=240)
        self.record('escort', self.parse('slow-open', code, out))
        self.step('slow-wait', ['slow-wait', '--within', '30'])
        # The pin must survive the swap and finish on the old line.
        self.step('finish-back-headland', ['finish', '--within', '60'])
        self.step('retire-evidence-channel', ['retire-evidence', '--volume',
                                              switched['before']['active_volume'],
                                              '--side', 'channel'])
        self.step('board-headland-solo', ['board'])

        # 6. Now blank channel (the side that just retired) while headland serves.
        #    But first, while headland is solo, wait for a just-published sample
        #    to fall behind its replica: the 30 s window for the new volume is
        #    measured from that real gap, not from an empty catalog.
        self.step('preflight-channel', ['preflight', '--side', 'channel'])
        blanked = self.backend.blank('channel')
        self.record('blank-channel', blanked)
        # Deliberately fill the new volume slowly: pause the replica path so the
        # candidate cannot show byte-level evidence inside the window.
        self.backend.ferry_stop()
        rotated = self.step('post-rotate-channel', ['post-rotate', '--side', 'channel',
                                                    '--within', '30'],
                            allow_pending=True)
        if rotated.get('ok'):
            raise StepFailed('pending-reason branch not exercised: ferry still delivered in window')
        # Exact pending reason recorded, serving line still verified. Restore the
        # ferry and show the candidate becomes byte-level evident afterwards.
        self.backend.ferry_start()
        self.step('post-pending-evidence', ['post-rotate', '--side', 'channel', '--within',
                                            '60'])

        # 7. Redis-outage control on the paired phase of the new channel volume.
        #    The ferry is paused with the bell so that receipts confirmed during
        #    the outage genuinely stay pending; the catalog still records them.
        self.step('pair-channel', ['wait-clear', '--within', '90'])
        self.backend.ferry_stop()
        self.backend.bell_stop()
        self.record('bell-stopped', probe_state()['bell'])
        self.step('redis-down', ['redis-down', '--count', '3'])
        self.backend.bell_start()
        self.record('bell-started', probe_state()['bell'])
        self.backend.ferry_start()
        self.step('redis-up', ['redis-up', '--within', '60'])
        self.step('finish-back-channel', ['finish', '--within', '60'])
        self.step('board-channel-solo', ['board'])

        # 8. Rerun the blanking step now. The target side is retired; repeating
        #    it must be accepted without touching the serving line. The
        #    serving-side attempt is also recorded and must be refused, which is
        #    what guarantees a mistyped rerun cannot stop the live line.
        retired = ('channel' if gateway_state()['route']['active'] == 'headland'
                   else 'headland')
        serving = gateway_state()['route']['active']
        before = self.step('rerun-solo-before', ['board'])
        self.step('rerun-guard-serving-side', ['preflight', '--side', serving],
                  want=True)
        self.step('rerun-blank-retired', ['preflight', '--side', retired])
        rerun = self.backend.blank(retired)
        self.record('rerun-blank-retired', rerun)
        refreshed = self.step('rerun-post-check', ['post-rotate', '--side', retired,
                                                   '--within', '30'], allow_pending=True)
        if not refreshed.get('ok'):
            self.step('rerun-fill', ['wait-clear', '--within', '90'])
        after = self.step('rerun-solo-after', ['board'])
        serving_row = before['sides'][serving], after['sides'][serving]
        if after['active_downloads'][serving] or after['sides'][serving]['label'] != 'in-service':
            raise StepFailed(f'rerun disturbed the serving line: {serving_row}')
        self.record('rerun-serving-line-unchanged', {
            'serving': serving,
            'volume_before': before['sides'][serving]['volume'],
            'volume_after': after['sides'][serving]['volume'],
            'same_volume': before['sides'][serving]['volume'] == after['sides'][serving]['volume'],
            'label_after': after['sides'][serving]['label'],
            'in_flight_after': after['active_downloads'][serving]})

        # 9. Complete the rerun pairing through a normal handoff so the record
        #    ends in solo on the freshest volume (never an ad-hoc state exit).
        self.step('rerun-fill-clear', ['wait-clear', '--within', '90'])
        self.step('rerun-switch', ['switch', '--within', '60'])
        self.step('rerun-finish', ['finish', '--within', '60'])
        self.lane(['lanes-stop'], 'lanes-final', timeout=120)
        self.step('profile-restore', ['profile'])
        self.step('verify', ['verify'])
        self.step('board-final', ['board'])
        self.backend.finish()
        self.record('done', {'backend': driver, 'steps': len(self.rows)})


BACKENDS = {'native': Native, 'compose': Compose}


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description='岬递空卷接替演练')
    parser.add_argument('--driver', choices=sorted(BACKENDS), default='native')
    parser.add_argument('--out', default='ops/records/native.jsonl')
    parser.add_argument('--python', default=sys.executable)
    parser.add_argument('--keep', action='store_true')
    options = parser.parse_args()
    os.makedirs(os.path.dirname(os.path.abspath(options.out)), exist_ok=True)
    if options.driver == 'native':
        ORIGIN = NATIVE_ORIGIN
        backend = Native(options.python, options.keep)
    else:
        backend = Compose()
    try:
        Runbook(backend, os.path.abspath(options.out)).run()
    except StepFailed as error:
        print(json.dumps({'step': 'FAILED', 'error': str(error)}, ensure_ascii=False), flush=True)
        backend.finish()
        raise SystemExit(1)
    except BaseException:  # keep the rig from leaking ports on any crash
        backend.finish()
        raise
