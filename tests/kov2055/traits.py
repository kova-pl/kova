import os
from pathlib import Path
import subprocess
import sys
import tempfile


ROOT = Path(__file__).resolve().parents[2]
EXE = Path(sys.argv[1]).resolve()
ENV = dict(os.environ, KEEL_FRONTEND_CACHE='0', KEEL_SOURCE_ROOT=str(ROOT),
           KEEL_INSTALLED_ROOT=str(ROOT), KOVA_STD_DIR=str(ROOT / 'std'),
           KEEL_STD_DIR=str(ROOT / 'std'))


def run(command, path, expected=None):
    result = subprocess.run([EXE, command, path], cwd=ROOT, env=ENV,
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                            encoding='utf-8', errors='replace')
    if expected is None:
        assert result.returncode == 0, result.stdout[:1200]
    else:
        assert result.returncode == 1 and expected in result.stdout, result.stdout[:1200]
    print('PASS', path.name)


run('test', Path('tests/kov2055/relations.kova'))
run('test', Path('tests/kov2055/hash_generic.kova'))
with tempfile.TemporaryDirectory() as folder:
    for scalar in ('f32', 'f64'):
        for bound in ('Eq', 'Ord', 'Hash'):
            path = Path(folder) / f'{scalar}_{bound}.kova'
            path.write_text(f'''package main
import std.cmp.{{Eq, Ord}}
import std.hash.{{Hash}}
fn requires[T: {bound}](value: T) -> void {{}}
fn main() -> void {{ requires[{scalar}](0.0 as {scalar}) }}
''', encoding='utf-8')
            run('check', path, bound)
    path = Path(folder) / 'missing_parent.kova'
    path.write_text('''package main
import std.cmp.{Eq, PartialEq}
struct Missing { value: i32 }
impl Eq for Missing {}
fn needs_parent[T: Eq](value: T) -> void {}
fn main() -> void { needs_parent[Missing](Missing { value: 1 }) }
''', encoding='utf-8')
    run('check', path, 'PartialEq')
