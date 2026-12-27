import os
import subprocess
import sys
from pathlib import Path


def main():
    compiler = Path(sys.argv[1]).resolve()
    root = Path(__file__).resolve().parents[2]
    source = root / 'tests' / 'comptime_derive' / 'default_sources_test.kova'
    env = dict(os.environ, KEEL_FRONTEND_CACHE='0')
    result = subprocess.run(
        [compiler, 'test', source], cwd=root, env=env,
        capture_output=True, text=True, timeout=180,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    print('KOV-2067 default source tests passed')


if __name__ == '__main__':
    main()
