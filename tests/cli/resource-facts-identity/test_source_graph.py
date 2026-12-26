import subprocess
import sys
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parents[2] / 'tools/baselines/resource-facts-identity'))
from source_graph import SourceGraph, State


class SourceTests(unittest.TestCase):
    def setUp(self):
        self.graph = SourceGraph('fn', 'rev')
        self.source, self.target = [self.graph.declare(dict(
            owner_item_key='fn', source_revision_sha256='rev',
            scope_ordinal=0, decl_ordinal=ordinal)) for ordinal in (1, 2)]

    def fact(self, place):
        return self.graph.facts[self.graph.current[place]]

    def test_states_and_rebinding(self):
        self.assertEqual(self.fact(self.source).state, State.UNWRITTEN)
        self.assertRaises(ValueError, self.graph.read, self.source)
        self.graph.write(self.source)
        first = self.fact(self.source)
        self.assertEqual(first.state, State.LIVE)
        self.graph.move(self.source, self.target)
        self.assertEqual(self.fact(self.source).state, State.MOVED)
        self.assertEqual(self.fact(self.target).generation, first.generation)
        self.graph.write(self.source)
        self.assertNotEqual(self.fact(self.source).generation, first.generation)
        self.graph.cleanup(self.target)
        self.assertEqual(self.fact(self.target).state, State.DROPPED)
        self.assertRaises(ValueError, self.graph.cleanup, self.target)
        self.graph.read(self.source)

    def test_partial_move_and_cleanup(self):
        self.graph.write(self.source, fields=(('inner', 'left'), ('inner', 'right')), variant='Some')
        inner = self.source + (('variant', 'Some'), 'inner')
        left, right = inner + ('left',), inner + ('right',)
        self.assertRaises(ValueError, self.graph.read, self.source + (('variant', 'None'),))
        self.graph.move(left, self.target, capture=True)
        self.assertRaises(ValueError, self.graph.read, inner)
        self.assertRaises(ValueError, self.graph.read, self.source)
        self.graph.read(right)
        self.graph.cleanup(self.source)
        self.assertEqual(self.fact(left).state, State.MOVED)
        self.assertEqual(self.fact(right).state, State.DROPPED)
        self.graph.read(self.target)

    def test_capture_lifetime(self):
        self.graph.write(self.source)
        loan = self.graph.borrow(self.source)
        capture = self.graph.derived(loan, capture=True)
        self.assertEqual(self.graph.facts[capture].sources, (loan,))
        self.graph.end(loan)
        self.assertRaises(ValueError, self.graph.move, self.source, self.target)
        self.assertRaises(ValueError, self.graph.cleanup, self.source)
        self.graph.derived(capture)
        self.graph.end(capture)
        self.graph.move(self.source, self.target)
        self.assertRaises(ValueError, self.graph.derived, capture)

    def test_staging(self):
        publish = self.graph.stage(self.source)
        self.assertEqual(self.fact(self.source).state, State.UNWRITTEN)
        with self.assertRaises(ValueError):
            self.graph.read(self.source)
        publish()
        self.assertEqual(self.fact(self.source).state, State.LIVE)
        with self.assertRaises(ValueError):
            publish()

    def test_unique_capture(self):
        self.graph.write(self.source)
        loan = self.graph.borrow(self.source, mutable=True)
        capture = self.graph.derived(loan, capture=True)
        with self.assertRaises(ValueError):
            self.graph.derived(loan)
        with self.assertRaises(ValueError):
            self.graph.read(self.source)
        self.graph.end(capture)
        self.graph.read(self.source)

    def test_compiler_rebind(self):
        fixture = HERE / 'rebind.kova'
        def check(path):
            return subprocess.run([binary, 'check', str(path)], capture_output=True, text=True, timeout=60)
        valid = check(fixture)
        self.assertEqual(valid.returncode, 0, valid.stdout + valid.stderr)
        result = subprocess.run([binary, 'run', str(fixture)], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(result.stdout.splitlines(), ['7', '42'])


if __name__ == '__main__':
    binary = str(Path(sys.argv.pop(1)).resolve())
    unittest.main()
