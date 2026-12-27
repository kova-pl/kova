import os
import subprocess
import sys
import tempfile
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
    with tempfile.TemporaryDirectory(prefix='kova-kov2067-') as folder:
        project = Path(folder)
        (project / 'mod.kova').write_text('Mod { name: "app", version: "0.1.0" }\n', encoding='utf-8', newline='\n')
        (project / 'domain.kova').write_text(
            'package domain\npub struct NoDefault { pub value: i64 }\n',
            encoding='utf-8', newline='\n',
        )
        main_file = project / 'main.kova'
        main_file.write_text(
            'package app\nimport std.derive.{Default}\nimport domain.{NoDefault}\n'
            'fn require_default[T: Default]() -> i64 { return 1 }\n'
            'fn main() { let _ = require_default[NoDefault]() }\n',
            encoding='utf-8', newline='\n',
        )
        rejected = subprocess.run(
            [compiler, 'check', project], cwd=project, env=env,
            capture_output=True, text=True, timeout=180,
        )
        diagnostic = rejected.stdout + rejected.stderr
        assert rejected.returncode != 0 and 'Default' in diagnostic and 'NoDefault' in diagnostic, diagnostic
    print('KOV-2067 default source tests passed')


if __name__ == '__main__':
    main()
