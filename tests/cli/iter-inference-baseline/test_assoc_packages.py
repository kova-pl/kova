import re

from assoc_support import AssocCase


PROVIDER = """package provider
pub trait Source { type Element }
pub struct Token { pub value: i64 }
impl Source for Token { type Element = i64 }
pub fn probe[X, S: Source[Element = X]](input: S) -> bool { return true }
"""
MAIN = """import provider.{Token, probe}
fn main() { assert(probe(Token { value: 1 })) }
"""


class Packages(AssocCase):
    def test_diamond_and_order(self):
        (self.project / 'provider.kova').write_text(PROVIDER, encoding="utf-8")
        for branch in ('left', 'right'):
            (self.project / f'{branch}.kova').write_text(f"""package {branch}
import provider.{{Token}}
pub fn {branch}_token() -> Token {{ return Token {{ value: 1 }} }}
""", encoding="utf-8")
        errors = []
        for a, b in [('left', 'right'), ('right', 'left')]:
            source = f"""import {a}
import {b}
import provider.{{Source, Token, probe}}
fn main() {{
    assert(probe(left_token()))
    assert(probe(right_token()))
}}
"""
            self.check(source)
            output = self.check(source.replace('probe(left', 'probe[bool, Token](left'), 'E0202')
            errors.append(re.findall(r'\[E\d+\].*', output))
            self.assertIn('Element = i64', output)
        self.assertEqual(*errors)

    def test_cross_package_overlap(self):
        (self.project / 'blanket.kova').write_text("""package blanket
pub trait Source { type Element }
impl[T] Source for T { type Element = i64 }
""", encoding="utf-8")
        (self.project / 'other.kova').write_text('package other\npub trait Source { type Element }\n', encoding="utf-8")
        errors = []
        for a, b in [('other', 'blanket'), ('blanket', 'other')]:
            source = f"""import {a}
import {b}
struct Local {{ n: i64 }}
impl blanket.Source for Local {{ type Element = i64 }}
fn main() {{}}
"""
            self.check(source.replace('impl blanket.', 'impl other.'))
            errors.append(re.findall(r'\[E0721\].*', self.check(source, 'E0721')))
        self.assertEqual(*errors)

    def test_cache_and_provider_change(self):
        self.env.update(KOVA_ZERO_KIR='1', KOVA_ZERO_KIR_TRACE='1')
        self.env.pop('KOVA_NO_CACHE', None)
        provider = self.project / 'provider.kova'
        provider.write_text(PROVIDER, encoding="utf-8")
        main = self.project / 'main.kova'
        main.write_text(MAIN.replace('probe(', 'probe[i64, Token]('), encoding="utf-8")
        out = self.project / 'app'
        self.invoke('build', main, 0, '-o', str(out))
        sidecar, = self.cache.rglob('provider-*.exports')
        data = sidecar.read_bytes()
        self.assertEqual(data[:6], b'KQEX\x09\x00')
        self.assertIn(b'Element=i64', data)
        main.write_text(MAIN, encoding="utf-8")
        warm = self.invoke('build', main, 0, '-o', str(out))
        self.assertRegex(warm, r'green=[1-9]')
        main.write_text(MAIN.replace('probe(', 'probe[i64, Token]('), encoding="utf-8")
        provider.write_text(PROVIDER.replace('Element = i64', 'Element = bool'), encoding="utf-8")
        error = self.invoke('build', main, 1, '-o', str(out))
        self.assertIn('E0202', error)
        self.assertIn('Element = bool', error)

    def test_import_private_associated_bound(self):
        provider = self.project / 'provider.kova'
        private = PROVIDER.replace('pub trait Source', 'trait Source')
        provider.write_text(private, encoding="utf-8")
        consumer = """import provider.{Token, probe}
fn main() { let token = Token { value: 1 } }
"""
        self.check(consumer)
        self.check(consumer.replace('fn main', 'trait Source { type Other }\nfn main'))
        provider.write_text(private.replace('Element = X', 'Unknown = X'), encoding="utf-8")
        self.check(consumer, 'E0883')
