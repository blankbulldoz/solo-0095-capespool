"""Run a drill module against a locally launched topology and print its result."""
import os
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from lab.topology import ROOT, Topology


def main(module):
    lab_root = Path(__file__).resolve().parent
    topology = Topology(lab_root).start()
    try:
        env = os.environ.copy()
        env.update(topology.drill_env())
        proc = subprocess.run([sys.executable, '-m', module], env=env, cwd=str(ROOT))
        if proc.returncode != 0:
            for name in ('switchboard', 'ferry', 'headland', 'channel'):
                log = lab_root / f'{name}.log'
                if log.exists():
                    print(f'--- {name}.log ---', flush=True)
                    print(log.read_text()[-4000:], flush=True)
            raise SystemExit(proc.returncode)
    finally:
        topology.stop()


if __name__ == '__main__':
    main(sys.argv[1] if len(sys.argv) > 1 else 'drill.reinspect')
