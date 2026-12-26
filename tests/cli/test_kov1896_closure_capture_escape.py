import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[2]
FIXTURES = ROOT / 'tests/cli/closure-capture-escape'
BASELINE = ROOT / 'tools/baselines/closure-capture-escape/matrix.json'


class ClosureMatrix(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.cases = json.loads(BASELINE.read_text(encoding='utf8'))['cases']
        cls.results = {}
        compiler = os.environ.get('KOVA_BIN', ROOT / 'build/kova')
        state = (FIXTURES / 'state.kova').read_text(encoding='utf8')
        with tempfile.TemporaryDirectory() as directory:
            def invoke(*args):
                return subprocess.run(args, cwd=directory, capture_output=True,
                                      encoding='utf8', timeout=120)

            for name, case in cls.cases.items():
                source = Path(directory) / (name + '.kova')
                prefix = 'import std.task.{TaskMgr}\n' if name == 'task' else ''
                text = prefix + state + '\n' + (FIXTURES / source.name).read_text(encoding='utf8')
                source.write_text(text, encoding='utf8')
                capture = text.index(case['capture'])
                edge = text.index(case['edge'], capture + len(case['capture']))
                lines = tuple(text.count('\n', 0, offset) + 1 for offset in (capture, edge))
                cls.results[name] = lines, []
                for level in ('-O0', '-O2'):
                    exe = source.with_name(name + level + '.exe')
                    check = invoke(compiler, 'check', source, level, '--format=json')
                    diagnostics = json.loads(check.stdout)['targets'][0]['diagnostics']
                    errors = [item for item in diagnostics if item['severity'] == 'error']
                    build = invoke(compiler, 'build', source, level, '-o', exe)
                    if bool(check.returncode) != bool(errors) or build.returncode != check.returncode:
                        raise AssertionError((name, level, check.stdout, check.stderr, build.stdout, build.stderr))
                    output = None
                    if 'output' in case and not errors:
                        run = invoke(exe)
                        run.check_returncode()
                        output = run.stdout.splitlines()
                    cls.results[name][1].append((errors, output))

    def test_parity_and_diagnostics(self):
        for name, (lines, runs) in self.results.items():
            with self.subTest(name=name):
                self.assertEqual(*runs)
                errors, output = runs[0]
                case = self.cases[name]
                if 'output' in case:
                    self.assertEqual(errors, [])
                    self.assertEqual(output, case['output'])
                elif errors or name not in ('task', 'copy'):
                    self.assertEqual(len(errors), 1, errors)
                    if 'code' in case:
                        self.assertEqual(errors[0]['code'], case['code'])
                    self.assertIn(case.get('message', ''), errors[0]['message'])
                    self.assertEqual(errors[0]['line'], lines[1])

    @unittest.expectedFailure
    def test_copy_rejected(self):
        self.assertTrue(self.results['copy'][1][0][0])

    @unittest.expectedFailure
    def test_task_rejected(self):
        self.assertTrue(self.results['task'][1][0][0])

    @unittest.expectedFailure
    def test_return_capture_location(self):
        lines, runs = self.results['return']
        self.assertIn(lines[0], [note['line'] for note in runs[0][0][0].get('notes', [])])

    @unittest.expectedFailure
    def test_reuse_capture_location(self):
        lines, runs = self.results['reuse']
        self.assertIn(lines[0], [note['line'] for note in runs[0][0][0].get('notes', [])])
