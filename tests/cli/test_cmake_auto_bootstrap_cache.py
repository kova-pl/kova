"""Configure-time bootstrap selection and atomic refresh integration tests."""
import concurrent.futures
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
MODULE = ROOT / 'cmake/kova_local_bootstrap_cache.cmake'
REFRESH = ROOT / 'scripts/update_bootstrap_cache.py'


@unittest.skipIf(os.name == 'nt', 'executable shell mocks require POSIX')
class BootstrapCacheTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        (self.root / 'CMakeLists.txt').write_text(f'''cmake_minimum_required(VERSION 3.20)
project(probe NONE)
include("{MODULE}")
option(KEEL_BOOTSTRAP_FROM_SEED "seed" ON)
file(WRITE "${{CMAKE_BINARY_DIR}}/result" "${{KEEL_BOOTSTRAP_FROM_SEED}}|${{KOVA_BOOTSTRAP}}")
''')
        (self.root / 'runtime/sync').mkdir(parents=True)
        (self.root / 'runtime/sync/wait_core_exports.kova').touch()
        self.env = os.environ.copy()
        self.env.pop('CI', None)
        self.env.pop('KOVA_LOCAL_BOOTSTRAP_CACHE', None)
        self.candidate = self.root / 'candidate'

    def mock(self, compatible=True, runtime_compatible=True):
        self.candidate.write_text(f'''#!/bin/sh
if [ "$1" = --version ]; then exit 0; fi
[ "$KEEL_INSTALLED_ROOT" = "{self.root}" ] || exit 2
[ "$KEEL_SOURCE_ROOT" = "{self.root}" ] || exit 2
[ "$KOVA_STD_DIR" = "{self.root}/std" ] || exit 2
[ "$KEEL_STD_DIR" = "{self.root}/std" ] || exit 2
if [ "$1" = check ] && [ "$2" = --syntax-only ] && [ "$3" = "{self.root}/compiler/kova_s1.kova" ] && [ "$#" -eq 3 ]; then
    exit {0 if compatible else 1}
fi
if [ "$1" = check ] && [ "$2" = "{self.root}/runtime/sync/wait_core_exports.kova" ] && [ "$#" -eq 2 ]; then
    exit {0 if runtime_compatible else 1}
fi
exit 2
''')
        self.candidate.chmod(0o755)

    def configure(self, *flags, env=None):
        build = self.root / ('build' + str(len(list(self.root.glob('build*')))))
        result = subprocess.run(['cmake', '-S', str(self.root), '-B', str(build),
                                 '-DKOVA_LOCAL_BOOTSTRAP_CACHE_PATH=' + str(self.candidate), *flags],
                                text=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                env=env or self.env, timeout=20)
        self.assertEqual(result.returncode, 0, result.stdout)
        return result.stdout, (build / 'result').read_text()

    def test_hit(self):
        self.mock()
        output, result = self.configure()
        self.assertIn('cache HIT', output)
        self.assertEqual(result, f'OFF|{self.candidate}')
        cache = (self.root / 'build0/CMakeCache.txt').read_text()
        self.assertNotIn('KEEL_BOOTSTRAP_FROM_SEED:BOOL=', cache)
        self.assertNotIn('KOVA_BOOTSTRAP:', cache)
        self.assertNotIn('KOVA_PREBUILT_COMPILER:', cache)

    def test_incompatible(self):
        self.mock(False)
        output, result = self.configure()
        self.assertIn('probe failed', output)
        self.assertEqual(result, 'ON|')

    def test_incompatible_runtime(self):
        self.mock(runtime_compatible=False)
        output, result = self.configure()
        self.assertIn('probe failed', output)
        self.assertEqual(result, 'ON|')

    def test_missing_runtime_root_skips_runtime_probe(self):
        (self.root / 'runtime/sync/wait_core_exports.kova').unlink()
        self.mock(runtime_compatible=False)
        output, result = self.configure()
        self.assertIn('cache HIT', output)
        self.assertEqual(result, f'OFF|{self.candidate}')

    def test_missing(self):
        output, result = self.configure()
        self.assertIn('cache missing', output)
        self.assertEqual(result, 'ON|')

    def test_seed_ci_and_explicit_compiler_bypass(self):
        self.mock()
        output, result = self.configure('-DKEEL_BOOTSTRAP_FROM_SEED=ON')
        self.assertNotIn('cache HIT', output)
        self.assertEqual(result, 'ON|')
        env = dict(self.env, CI='1')
        output, result = self.configure(env=env)
        self.assertNotIn('cache HIT', output)
        self.assertEqual(result, 'ON|')
        output, result = self.configure('-DKOVA_BOOTSTRAP=explicit')
        self.assertNotIn('cache HIT', output)
        self.assertEqual(result, 'ON|explicit')

    def test_refresh_concurrent_and_noop(self):
        self.mock()
        dest = self.root / 'cache/kova'
        cmd = [sys.executable, str(REFRESH), '--source', str(self.candidate), '--dest', str(dest), '--source-root', str(ROOT)]
        def refresh():
            return subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=10)
        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(lambda _: refresh(), range(12)))
        self.assertTrue(all(r.returncode == 0 and not r.stderr for r in results))
        self.assertEqual(dest.read_bytes(), self.candidate.read_bytes())
        self.assertEqual(dest.stat().st_mode & 0o777, 0o755)
        before = dest.stat().st_mtime_ns
        self.assertEqual(refresh().returncode, 0)
        self.assertEqual(dest.stat().st_mtime_ns, before)
        self.assertEqual(list(dest.parent.glob('*.tmp.*')), [])
        self.candidate.write_text('#!/bin/sh\nexit 0\n# changed\n')
        self.assertEqual(refresh().returncode, 0)
        self.assertEqual(dest.read_bytes(), self.candidate.read_bytes())


if __name__ == '__main__':
    unittest.main()
