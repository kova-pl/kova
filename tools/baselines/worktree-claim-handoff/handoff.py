#!/usr/bin/env python3
"""Isolated, local-only claim and handoff experiment; not a source patcher."""
from __future__ import annotations

from collections import Counter
from contextlib import contextmanager
from dataclasses import asdict, dataclass
import hashlib
import fnmatch
import importlib.util
import json
from pathlib import Path
import sqlite3
import sys

_spec = importlib.util.spec_from_file_location("kov1909_classifier", Path(__file__).resolve().parent.parent / "substitutability-semantic-diff" / "classify.py")
classifier = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = classifier
_spec.loader.exec_module(classifier)


def encode(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def digest(value):
    return hashlib.sha256(encode(value).encode()).hexdigest()


@dataclass(frozen=True)
class ResourceKey:
    package: str
    path: str
    qualified_symbol: str


@dataclass(frozen=True)
class Snapshot:
    root: str
    revision: str
    task: dict
    api_surface: dict
    dependencies: dict


@dataclass(frozen=True)
class Lease:
    key: ResourceKey
    owner: str
    generation: int
    input_digest: str
    expires_at: int


@dataclass(frozen=True)
class Decision:
    status: str
    reasons: tuple = ()
    semantic_diff: dict | None = None
    acceptance_diff: dict | None = None


def resource_key(task, root):
    base, target, lease = task['baseline'], task['target'], task['suggested_lease']
    path = Path(base['file'])
    root = Path(root).resolve()
    path = (root / path).resolve() if not path.is_absolute() else path.resolve()
    relative = path.relative_to(root).as_posix()
    if not relative or relative == '.':
        raise ValueError('invalid path')
    key = ResourceKey(base['package'], relative, target['qualified_name'])
    if not all((key.package, key.qualified_symbol)) or lease['package'] != key.package or lease['symbol'] != key.qualified_symbol:
        raise ValueError('ambiguous resource')
    leasepath = Path(lease['file'])
    if (root / leasepath).resolve() != path:
        raise ValueError('lease path mismatch')
    return key


def validate_task(task, root):
    if task['schema'] != 'kova.implementation-task.v1' or task['read_only'] is not False or task['target']['found'] is not True:
        raise ValueError('task not writable')
    key = resource_key(task, root)
    lease, target = task['suggested_lease'], task['target']
    def covers(pattern):
        pathpart, sep, symbolpart = pattern.partition('#')
        patpath = Path(pathpart)
        if patpath.is_absolute():
            try:
                pathpart = patpath.resolve().relative_to(Path(root).resolve()).as_posix()
            except ValueError:
                return False
        symbol, _, scope = symbolpart.partition(':')
        return (fnmatch.fnmatchcase(key.path, pathpart) and
                (not sep or fnmatch.fnmatchcase(key.qualified_symbol, symbol or '*')) and
                scope in ('', 'body', 'all'))
    def exact_body_grant(pattern):
        if not isinstance(pattern, str) or not pattern:
            return False
        pathpart, sep, symbolpart = pattern.partition('#')
        symbol, colon, scope = symbolpart.partition(':')
        patpath = Path(pathpart)
        if patpath.is_absolute():
            try:
                pathpart = patpath.resolve().relative_to(Path(root).resolve()).as_posix()
            except ValueError:
                return False
        return (sep == '#' and (not colon or scope == 'body') and symbol == key.qualified_symbol and
                pathpart == key.path)
    if (lease['scope'] != 'body_only' or not isinstance(lease.get('write_set'), list) or not lease['write_set'] or
            not any(covers(p) for p in task['scope']['allowed_write']) or
            any(covers(p) for p in task['scope']['protected'])):
        raise ValueError('missing write permission or protected target')
    if any(not exact_body_grant(grant) for grant in lease['write_set']):
        raise ValueError('write_set exceeds body-only grant')
    for field in ('expected_body_hash', 'expected_contract_hash'):
        v = target[field]
        if not isinstance(v, str) or len(v) != 64 or any(c not in '0123456789abcdef' for c in v) or lease[field] != v:
            raise ValueError('invalid digest')
    if (not isinstance(task['budget']['max_tokens'], int) or task['budget']['max_tokens'] <= 0 or
            not isinstance(task['budget']['estimated_tokens'], int) or task['budget']['estimated_tokens'] < 0 or
            task['budget']['truncated'] or task['budget']['estimated_tokens'] > task['budget']['max_tokens'] or task['missing_context']):
        raise ValueError('incomplete task')
    if not isinstance(task['acceptance_commands'], list) or not task['acceptance_commands'] or not all(isinstance(x, str) and x for x in task['acceptance_commands']):
        raise ValueError('invalid acceptance')
    return key


def validate_surface(surface):
    if surface['schema'] != 'kova.api-surface.v1':
        raise ValueError('invalid surface')
    target = surface['target']
    if not isinstance(target.get('triple'), str) or not target['triple'] or target.get('pointer_bits') not in (32, 64) or not isinstance(target.get('abi'), str) or not target['abi']:
        raise ValueError('missing target identity')
    symbols = surface['symbols']
    if not isinstance(symbols, list) or not symbols:
        raise ValueError('empty surface')
    normalized = classifier.normalize_snapshot(surface)['declarations']
    keys = [v['key'] for v in normalized]
    if len(keys) != len(symbols) or not all(keys) or len(set(keys)) != len(keys):
        raise ValueError('ambiguous surface identity')


def validate_snapshot(snapshot):
    if not snapshot.revision or not isinstance(snapshot.dependencies, dict):
        raise ValueError('incomplete snapshot')
    key = validate_task(snapshot.task, snapshot.root)
    validate_surface(snapshot.api_surface)
    if sum(s.get('canonical_symbol') == key.qualified_symbol for s in snapshot.api_surface['symbols']) != 1:
        raise ValueError('target missing from surface')
    for name, dep in snapshot.dependencies.items():
        if not name or not isinstance(dep, dict) or not dep.get('digest') or not isinstance(dep.get('surface'), dict):
            raise ValueError('invalid dependency')
        validate_surface(dep['surface'])
    return key


def acceptance_delta(before, after):
    a, b = Counter(before), Counter(after)
    added, removed = b - a, a - b
    return {'before': before, 'after': after,
            'added': list(added.elements()), 'removed': list(removed.elements()),
            'order_changed': a == b and before != after}


def public_declaration(declaration):
    # Body-only leases may change implementation facts, but never identity or
    # a caller-visible declaration promise. Drop classifier fields derived from
    # implementation details before comparing the public projections.
    public = json.loads(encode(declaration))
    for field in ('raw', 'impl', 'cost', 'call_sites'):
        public.pop(field, None)
    effects = public.get('effects')
    if isinstance(effects, dict):
        effects.pop('status', None)
        effects.pop('inferred_may', None)
    compat = public.get('compat')
    if isinstance(compat, dict):
        compat.pop('derived_fact', None)
    aspect = public.get('aspect')
    if isinstance(aspect, dict):
        aspect.pop('derived_fact', None)
        aspect.pop('call_count', None)
    semantics = public.get('semantics')
    if isinstance(semantics, dict):
        semantics.pop('derived_fact', None)
    return public


def compare_body_scope(base, current):
    try:
        if validate_snapshot(base) != validate_snapshot(current):
            raise ValueError('resource mismatch')
        before = {d['key']: public_declaration(d) for d in classifier.normalize_snapshot(base.api_surface)['declarations']}
        after = {d['key']: public_declaration(d) for d in classifier.normalize_snapshot(current.api_surface)['declarations']}
        added = sorted(after.keys() - before.keys())
        removed = sorted(before.keys() - after.keys())
        changed = sorted(key for key in before.keys() & after.keys() if before[key] != after[key])
        reasons = []
        if added:
            reasons.append('public_declaration_added')
        if removed:
            reasons.append('public_declaration_removed')
        if changed:
            reasons.append('public_contract_changed')
        report = {'added': added, 'removed': removed, 'changed': changed}
        return Decision('rejected' if reasons else 'ok', tuple(reasons), {'body_scope': report})
    except (KeyError, TypeError, ValueError, AttributeError, classifier.ClassifierError) as exc:
        return Decision('invalid_snapshot', (str(exc),))


def compare_inputs(base, current):
    try:
        if validate_snapshot(base) != validate_snapshot(current):
            raise ValueError('resource mismatch')
        old, new = base.task['target'], current.task['target']
        delta = acceptance_delta(base.task['acceptance_commands'], current.task['acceptance_commands'])
        reports = {'target': classifier.classify_pair(base.api_surface, current.api_surface), 'dependencies': {}}
        reasons = []
        if old['expected_body_hash'] != new['expected_body_hash']:
            reasons.append('stale_body')
        if old['expected_contract_hash'] != new['expected_contract_hash']:
            reasons.append('stale_contract')
        if delta['before'] != delta['after']:
            reasons.append('acceptance_changed')
        if base.dependencies.keys() != current.dependencies.keys():
            reasons.append('stale_dependency')
        for name in base.dependencies.keys() & current.dependencies.keys():
            a, b = base.dependencies[name], current.dependencies[name]
            reports['dependencies'][name] = classifier.classify_pair(a['surface'], b['surface'])
            if a['digest'] != b['digest']:
                reasons.append('stale_dependency')
        counts = [r['counts'] for r in [reports['target'], *reports['dependencies'].values()]]
        if any(c['breaking'] or c['incomparable'] for c in counts):
            reasons.append('semantic_blocked')
        if any(c['needs_review'] for c in counts):
            reasons.append('needs_review')
        return Decision('rejected' if reasons else 'ok', tuple(dict.fromkeys(reasons)), reports, delta)
    except (KeyError, TypeError, ValueError, AttributeError, classifier.ClassifierError) as exc:
        return Decision('invalid_snapshot', (str(exc),))


def snapshot_data(snapshot):
    data = asdict(snapshot)
    # Worktree-local paths do not form part of the semantic input identity.
    data['root'] = ''
    data['task']['baseline']['file'] = resource_key(snapshot.task, snapshot.root).path
    data['task']['suggested_lease']['file'] = data['task']['baseline']['file']
    return data


def input_digest(snapshot):
    # Preserve all inputs while normalizing worktree-local paths.
    root = str(Path(snapshot.root).resolve())
    def normalize(value):
        if isinstance(value, str):
            return value.replace(root, '<worktree>')
        if isinstance(value, list):
            return [normalize(v) for v in value]
        if isinstance(value, dict):
            return {k: normalize(v) for k, v in value.items()}
        return value
    return digest(normalize(asdict(snapshot)))


class LocalCoordinator:
    def __init__(self, path, ttl=10):
        self.path, self.ttl = str(path), ttl
        with self.connect() as db:
            db.executescript('''CREATE TABLE IF NOT EXISTS leases (key TEXT PRIMARY KEY, owner TEXT, generation INTEGER, input_digest TEXT, expires INTEGER, snapshot TEXT, result_version INTEGER NOT NULL DEFAULT 0);
            CREATE TABLE IF NOT EXISTS requests (id TEXT PRIMARY KEY, fingerprint TEXT, lease TEXT);
            CREATE TABLE IF NOT EXISTS results (key TEXT PRIMARY KEY, version INTEGER, generation INTEGER, candidate TEXT, publishes INTEGER);
            CREATE TABLE IF NOT EXISTS receipts (id TEXT PRIMARY KEY, fingerprint TEXT, decision TEXT);''')

    @contextmanager
    def connect(self):
        db = sqlite3.connect(self.path, timeout=30, isolation_level=None)
        db.row_factory = sqlite3.Row
        try:
            yield db
        finally:
            db.close()

    def claim(self, snapshot, owner, request_id, now, previous=None, refresh_version=None):
        try:
            key = validate_snapshot(snapshot)
            if not owner or not request_id or self.ttl <= 0:
                raise ValueError('invalid request')
            if refresh_version is not None and (type(refresh_version) is not int or refresh_version <= 0):
                raise ValueError('invalid refresh version')
            keystr, inp = encode(asdict(key)), input_digest(snapshot)
            fp = digest([keystr, owner, inp, asdict(previous) if previous else None, refresh_version])
        except (KeyError, TypeError, ValueError, AttributeError, classifier.ClassifierError) as exc:
            return Decision('invalid_snapshot', (str(exc),))
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            req = db.execute('SELECT * FROM requests WHERE id=?', (request_id,)).fetchone()
            if req:
                if req['fingerprint'] != fp:
                    return Decision('request_mismatch')
                return self._lease(json.loads(req['lease']))
            row = db.execute('SELECT * FROM leases WHERE key=?', (keystr,)).fetchone()
            refresh = refresh_version is not None
            if row and now < row['expires'] and not refresh:
                return Decision('conflict')
            if previous and (not row or previous.key != key or previous.owner != row['owner'] or previous.generation != row['generation'] or
                             previous.input_digest != row['input_digest'] or (not refresh and previous.expires_at != row['expires'])):
                return Decision('fenced')
            result = db.execute('SELECT * FROM results WHERE key=?', (keystr,)).fetchone()
            if refresh and result is None:
                return Decision('stale_result')
            if result:
                authority = Snapshot(**json.loads(result['candidate']))
                if not refresh:
                    check = compare_inputs(authority, snapshot)
                    if check.status != 'ok':
                        return check
                else:
                    if refresh_version != result['version'] or previous is None or row['result_version'] != result['version']:
                        return Decision('stale_result')
                    if authority.task['target']['expected_body_hash'] != snapshot.task['target']['expected_body_hash']:
                        return Decision('rejected', ('stale_body',))
                    if authority.task['target']['expected_contract_hash'] != snapshot.task['target']['expected_contract_hash']:
                        return Decision('rejected', ('stale_contract',))
                    check = compare_body_scope(authority, snapshot)
                    if check.status != 'ok':
                        return check
            generation = row['generation'] + 1 if row else 1
            lease = Lease(key, owner, generation, inp, now + self.ttl)
            version = row['result_version'] if row else 0
            db.execute('INSERT OR REPLACE INTO leases VALUES (?,?,?,?,?,?,?)', (keystr, owner, generation, inp, lease.expires_at, encode(asdict(snapshot)), version))
            db.execute('INSERT INTO requests VALUES (?,?,?)', (request_id, fp, encode(asdict(lease))))
            db.commit()
            return lease

    def reclaim(self, previous, fresh, owner, request_id, now):
        return self.claim(fresh, owner, request_id, now, previous)

    def refresh_baseline(self, previous, fresh, owner, request_id, now, expected_result_version):
        if previous is None:
            return Decision('invalid_request')
        if not isinstance(expected_result_version, int) or isinstance(expected_result_version, bool) or expected_result_version <= 0:
            return Decision('invalid_snapshot', ('invalid refresh version',))
        return self.claim(fresh, owner, request_id, now, previous, refresh_version=expected_result_version)

    @staticmethod
    def _lease(data):
        data['key'] = ResourceKey(**data['key'])
        return Lease(**data)

    def recover(self, request_id, now):
        with self.connect() as db:
            req = db.execute('SELECT lease FROM requests WHERE id=?', (request_id,)).fetchone()
            if not req:
                return Decision('missing_request')
            lease = self._lease(json.loads(req['lease']))
            row = db.execute('SELECT * FROM leases WHERE key=?', (encode(asdict(lease.key)),)).fetchone()
            if not row or row['generation'] != lease.generation or row['owner'] != lease.owner or now >= row['expires']:
                return Decision('fenced')
            return lease

    def publish(self, lease, current, candidate, operation_id, now, acceptance_run, tokens_used):
        try:
            validate_snapshot(current)
            if validate_snapshot(candidate) != lease.key or not operation_id:
                raise ValueError('candidate mismatch')
            fp = digest([asdict(lease), asdict(current), asdict(candidate), acceptance_run, tokens_used])
        except (KeyError, TypeError, ValueError, AttributeError, classifier.ClassifierError) as exc:
            return Decision('invalid_snapshot', (str(exc),))
        keystr = encode(asdict(lease.key))
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            receipt = db.execute('SELECT * FROM receipts WHERE id=?', (operation_id,)).fetchone()
            if receipt:
                if receipt['fingerprint'] != fp:
                    return Decision('operation_mismatch')
                return Decision(**json.loads(receipt['decision']))
            row = db.execute('SELECT * FROM leases WHERE key=?', (keystr,)).fetchone()
            if not row or row['generation'] != lease.generation or row['owner'] != lease.owner or row['input_digest'] != lease.input_digest or row['expires'] != lease.expires_at or now >= row['expires']:
                return Decision('fenced')
            base = Snapshot(**json.loads(row['snapshot']))
            result = db.execute('SELECT * FROM results WHERE key=?', (keystr,)).fetchone()
            if (result['version'] if result else 0) != row['result_version']:
                return Decision('stale_result')
            decision = compare_inputs(base, current)
            if decision.status != 'ok':
                return decision
            current_scope = compare_body_scope(base, current)
            if current_scope.status != 'ok':
                return current_scope
            candidate_check = compare_inputs(base, candidate)
            if candidate_check.status == 'invalid_snapshot':
                return candidate_check
            candidate_scope = compare_body_scope(base, candidate)
            if candidate_scope.status != 'ok':
                if candidate_scope.status == 'invalid_snapshot':
                    return candidate_scope
                return Decision('rejected', candidate_scope.reasons, candidate_scope.semantic_diff)
            forbidden = tuple(r for r in candidate_check.reasons if r != 'stale_body')
            if forbidden:
                return Decision('rejected', forbidden, candidate_check.semantic_diff, candidate_check.acceptance_diff)
            if acceptance_run != current.task['acceptance_commands']:
                return Decision('unrun_acceptance')
            effective_budget = min(base.task['budget']['max_tokens'], current.task['budget']['max_tokens'])
            if not isinstance(tokens_used, int) or tokens_used < 0 or tokens_used > effective_budget:
                return Decision('over_budget')
            version = row['result_version'] + 1
            db.execute('INSERT OR REPLACE INTO results VALUES (?,?,?,?,?)', (keystr, version, lease.generation, encode(asdict(candidate)), (result['publishes'] if result else 0) + 1))
            db.execute('UPDATE leases SET result_version=?, expires=? WHERE key=?', (version, now, keystr))
            done = Decision('published')
            db.execute('INSERT INTO receipts VALUES (?,?,?)', (operation_id, fp, encode(asdict(done))))
            db.commit()
            return done

    def result(self, key):
        with self.connect() as db:
            row = db.execute('SELECT * FROM results WHERE key=?', (encode(asdict(key)),)).fetchone()
            return dict(row) if row else None
