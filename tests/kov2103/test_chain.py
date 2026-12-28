"""Use the same consumer and oracles for both spellings and package layouts."""
from pathlib import Path
import sys
import unittest

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / 'cli' / 'iter-inference-baseline'))
from assoc_support import AssocCase

PREDICATE = '|x| { trace.set(trace.get() * 10 + 6); return x.id % 2 == 0 }'
TRANSFORM = '|x| { trace.set(trace.get() * 10 + 7); return x.id * scale }'
METHOD = f'xs.iter().filter({PREDICATE}).map({TRANSFORM}).take(2).collect()'
EXPLICIT = (f'Limited.collect(Mapped.take(Selected.map(Source.filter(Rows.iter(xs), '
            f'{PREDICATE}), {TRANSFORM}), 2))')


class Chain(AssocCase):
    def layout(self, external):
        provider = (HERE / 'orchard.kova').read_text()
        if external:
            (self.project / 'orchard.kova').write_text(provider)
            return 'package client\nimport orchard\nimport std.sync.{LockSlot}\n'
        return provider

    def parity(self, external):
        source = self.layout(external) + (HERE / 'client.kova.in').read_text()
        fallback = f'explicit_rows(xs, {PREDICATE}, {TRANSFORM})'
        for pipeline in (METHOD, EXPLICIT, fallback):
            with self.subTest(pipeline=pipeline):
                path = self.project / 'main.kova'
                client = source.replace('PIPELINE', pipeline)
                if pipeline == fallback:
                    # Only iter is wrapped. The four free adapters add no markers.
                    client = client.replace('12345667667', '1667667')
                path.write_text(client)
                self.invoke('run', path)

    def test_same_package(self):
        self.parity(False)

    def test_external_package(self):
        self.parity(True)

    def test_stored_callback_boundaries(self):
        for external in (False, True):
            prefix = self.layout(external)
            for call in ('xs.iter().filter(PRED)', 'Source.filter(Rows.iter(xs), PRED)'):
                with self.subTest(external=external, call=call):
                    self.check(prefix + """
fn bad(xs: Rows, pred: scoped @no_suspend fn(Token) -> bool) -> Selected {
    return """ + call.replace('PRED', 'pred') + """
}
fn main() {}
""", 'E0933')
                    pred = 'mut |x: Token| { count += 1; return x.id > count }'
                    error = self.check(prefix + """
fn bad(xs: Rows) -> Selected {
    let mut count = 0
    return """ + call.replace('PRED', pred) + """
}
fn main() {}
""", 'E0202')
                    self.assertIn('mut fn', error)


if __name__ == '__main__':
    unittest.main()
