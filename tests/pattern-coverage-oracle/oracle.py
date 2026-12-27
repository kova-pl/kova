"""KOV-2087: independent small-domain pattern coverage oracle."""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import unittest

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
CORPUS = HERE / 'corpus-v1.json'


def compiler_path() -> Path | None:
    for index, arg in enumerate(sys.argv[1:], start=1):
        candidate = Path(arg)
        if not arg.startswith('-') and candidate.is_file() and os.access(candidate, os.X_OK):
            os.environ.setdefault('KOVA_BIN', str(candidate.resolve()))
            sys.argv.pop(index)
            break
    value = os.environ.get('KOVA_BIN')
    return Path(value).resolve() if value and Path(value).is_file() else None


def env() -> dict[str, str]:
    result = dict(os.environ)
    result.setdefault('KOVA_STD_DIR', str(ROOT / 'std'))
    result.setdefault('KEEL_STD_DIR', str(ROOT / 'std'))
    result.setdefault('KOVA_SOURCE_ROOT', str(ROOT))
    result.setdefault('KEEL_SOURCE_ROOT', str(ROOT))
    return result


def main() -> int:
    kova = compiler_path()
    if kova is None:
        print('no Kova compiler: pass argv path or set KOVA_BIN')
        return 2
    corpus = json.loads(CORPUS.read_text(encoding='utf8'))
    for case in corpus['cases']:
        source = HERE / case['source']
        result = subprocess.run(
            [str(kova), 'check', '--format=json', str(source)],
            cwd=str(ROOT), env=env(), text=True, capture_output=True, timeout=180)
        print(case['id'], result.returncode, result.stdout.strip())
    return 0


class Smoke(unittest.TestCase):
    def test_smoke_fixture_compiles(self) -> None:
        kova = compiler_path()
        if kova is None:
            raise unittest.SkipTest('set KOVA_BIN or pass a compiler path')
        result = subprocess.run(
            [str(kova), 'check', str(HERE / 'fixtures/smoke.kova')],
            cwd=str(ROOT), env=env(), text=True, capture_output=True, timeout=180)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)


if __name__ == '__main__':
    if sys.argv[1:] == ['--replay']:
        raise SystemExit(main())
    unittest.main()
