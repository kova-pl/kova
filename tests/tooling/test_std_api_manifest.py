import json
import re
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]
MANIFEST = ROOT / 'contracts/std_api_manifest.json'
FIXTURES = Path(__file__).with_name('fixtures') / 'std_api_manifest.json'


def source_index():
    public, private, exports = set(), set(), {}
    for path in (ROOT / 'std').rglob('*.kova'):
        source = path.read_text(encoding="utf-8").removeprefix("\ufeff")
        package = re.search(r'^package\s+([\w.]+)', source, re.M)
        if not package:
            continue
        module = package[1]
        owner = None
        for line in source.splitlines():
            if line.startswith('}'):
                owner = None
            impl = re.match(r'impl(?:\[[^]]+\])?\s+(\w+)', line)
            if impl:
                owner = impl[1]
            imported = re.match(r'import\s+([\w.]+)\.\{([^}]+)\}', line)
            if imported:
                for name in imported[2].split(','):
                    exports[f'{module}.{name.strip()}'] = f'{imported[1]}.{name.strip()}'
            declaration = re.match(r'\s*(?:@\w+(?:\([^)]*\))?\s+)*(pub\s+)?(?:fn|struct|enum|type|trait)\s+(\w+)', line)
            if declaration and (owner or line == line.lstrip()):
                scope = f'{module}.{owner}' if owner else module
                (public if declaration[1] else private).add(f'{scope}.{declaration[2]}')
    return public, private, exports


def validate(data, index):
    public, private, exports = index
    if data['schema_version'] != 1 or data['alias_policy'] != {
        'hidden_from_recommendations': True, 'retain_through': '0.5.x', 'removal': None
    }:
        raise ValueError('invalid version or alias policy')
    roles = data['positional_roles']
    if set(roles) != {'domain_type', 'policy_enum', 'request_value', 'config_struct'}:
        raise ValueError('invalid positional roles')
    required = set(roles.values()) | set(data['legacy_keys'])
    if not set(data['internal']) <= private - public:
        raise ValueError('invalid internal helper')
    keys, recommendations, aliases = set(), set(), {}
    for entry in data['entries'] + data['target_only']:
        key = tuple(entry[field] for field in ('intent', 'target', 'ownership'))
        if not all(key) or key[2] not in {'owned', 'borrow', 'borrow_mut', 'move'}:
            raise ValueError('invalid intent key')
        if key in keys:
            raise ValueError('duplicate primary')
        keys.add(key)
    for entry in data['entries']:
        primary = entry['primary']
        recommendations.update([primary, *entry.get('experts', [])])
        for export in entry.get('reexports', []):
            if exports.get(export) != primary:
                raise ValueError(f're-export mismatch: {export}')
        for alias, replacement in entry.get('aliases', {}).items():
            if alias in aliases:
                raise ValueError('duplicate alias')
            aliases[alias] = replacement
    for entry in data['entries']:
        for alias in entry.get('aliases', {}):
            seen = set()
            current = alias
            while current in aliases:
                if current in seen:
                    raise ValueError('alias cycle')
                seen.add(current)
                current = aliases[current]
            if current != entry['primary']:
                raise ValueError('incorrect replacement')
    if any(name.endswith('.create') for name in recommendations):
        raise ValueError('hidden create')
    if recommendations.intersection(aliases) or recommendations.intersection(data['legacy_keys']):
        raise ValueError('compatibility entry recommended')
    missing = (required | recommendations | set(aliases)) - public - {
        name for name in aliases if exports.get(name) == aliases[name]
    }
    if missing:
        raise ValueError(f'unknown declaration: {sorted(missing)}')


class ManifestTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.index = source_index()
        cls.data = json.loads(MANIFEST.read_text(encoding="utf-8"))

    def test_manifest(self):
        validate(self.data, self.index)
        entries = self.data['entries']
        self.assertTrue({'bytes', 'fmt', 'io', 'collections', 'task', 'sync', 'http', 'cmp', 'derive', 'hash'} <=
                        {name.split('.')[1] for entry in entries
                         for name in [entry['primary'], *entry.get('experts', [])]})
        self.assertTrue({'byte_len', 'byte_slice', 'scalar_count', 'scalars', 'graphemes', 'utf16'} <= {entry['intent'] for entry in entries})
        self.assertEqual(self.data['target_only'], [{'intent': 'as_bytes', 'target': 'String', 'ownership': 'borrow'}])
        self.assertEqual({entry['target'] for entry in entries if entry.get('stage') == 'collection'},
                         {'Vec', 'Slice', 'Map', 'Set'})
        self.assertEqual({entry['stage'] for entry in entries if 'stage' in entry}, {'collection', 'adapter', 'terminal'})

    def test_associative_traversal(self):
        routes = {(e['target'], e['ownership']): e for e in self.data['entries']
                  if e['intent'] == 'traverse'}
        for target, mode, method in (
            ('Map', 'borrow', 'entry_at'), ('Map', 'borrow_mut', 'value_at_mut'),
            ('Set', 'borrow', 'member_at'), ('Map', 'move', 'drain'), ('Set', 'move', 'drain'),
        ):
            route = routes[target, mode]
            self.assertEqual(route['primary'], f'std.collections.Hash{target}.{method}')
            if mode == 'move':
                self.assertIn('std.iter.generic.into_iter', route['experts'])

    def test_fixtures(self):
        for fixture in json.loads(FIXTURES.read_text(encoding="utf-8")):
            with self.subTest(case=fixture['case']):
                entries = [dict({'intent': 'example', 'target': 'example', 'ownership': 'owned'}, **entry)
                           for entry in fixture['entries']]
                data = dict(self.data, entries=entries)
                if 'error' in fixture:
                    with self.assertRaisesRegex(ValueError, fixture['error']):
                        validate(data, self.index)
                else:
                    validate(data, self.index)


if __name__ == '__main__':
    unittest.main()
