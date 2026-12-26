import os
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / 'tools/baselines/eval-order-trace'))
import runner


RUNTIME = '''arguments
call 1
call 2
value 12
short circuit
call 0
value false
early return
drop 3
cleanup
drop 2
value 42
explicit Err
drop 4
rollback
cleanup
err 8
catch
fail
drop 5
cleanup
ok 9
replacement
fail
rollback
cleanup
drop 1
replacement failed
drop 6
err 7
cancel
cancel requested
cancel confirmed
drop 7
cleanup
joined'''.splitlines()

GUARD = '''last read true
available false
unlock
available true
unlock
available true'''.splitlines()


class EvaluationTrace(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.results = runner.collect(Path(os.environ['KOVA_BIN']))

    def check_trace(self, case, expected):
        for mode in ('Debug', 'Release'):
            with self.subTest(mode=mode, case=case):
                result = self.results[mode][case]
                self.assertEqual(result['exit'], 0, result['stderr'])
                self.assertEqual(result['events'], expected)

    def test_runtime(self):
        self.check_trace('runtime', RUNTIME)

    def test_guard(self):
        self.check_trace('guard', GUARD)

    def test_comptime(self):
        self.check_trace('comptime', ['value 12', 'value false'])
        for mode, results in self.results.items():
            with self.subTest(mode=mode):
                self.assertEqual(results['comptime']['events'], results['runtime']['events'][3:7:3])

    def test_isolated_trap(self):
        for mode, results in self.results.items():
            with self.subTest(mode=mode):
                trap = results['trap']
                self.assertNotEqual(trap['exit'], 0)
                self.assertIn('KOV1894 isolated trap', trap['stderr'])


if __name__ == '__main__':
    if len(sys.argv) > 1 and not sys.argv[1].startswith('-'):
        os.environ['KOVA_BIN'] = sys.argv.pop(1)
    unittest.main()
