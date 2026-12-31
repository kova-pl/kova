#!/usr/bin/env python3
"""Real CLI inputs and two Git worktrees for the isolated KOV-1913 harness."""
import copy
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import unittest
from dataclasses import replace

ROOT = Path(__file__).resolve().parents[2]
SPEC = importlib.util.spec_from_file_location('kov1913_handoff', ROOT / 'tools/baselines/worktree-claim-handoff/handoff.py')
h = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = h
SPEC.loader.exec_module(h)
BIN = os.environ.get('KOVA_BIN', str(ROOT / 'build/kova'))
# Explicit fixture assumptions: api-surface does not emit target/ABI metadata.
TARGET = {'triple': 'aarch64-apple-darwin', 'pointer_bits': 64, 'abi': 'fixture-assumed'}


class Kov1913WorktreeHandoffTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory(prefix='kov1913-')
        cls.base = Path(cls.tmp.name)
        cls.repo = cls.base / 'repo'
        cls.repo.mkdir()
        cls.git(cls.repo, 'init', '-q')
        cls.git(cls.repo, 'config', 'user.name', 'Fixture')
        cls.git(cls.repo, 'config', 'user.email', 'fixture@example.invalid')
        for module, symbol in [('quota', 'compute_allowed'), ('policy', 'limit'), ('metrics', 'count')]:
            p = cls.repo / module
            p.mkdir()
            (p / 'mod.kova').write_text(f'Mod {{\n    name: "{module}",\n    version: "0.1.0",\n}}\n')
            (p / 'lib.kova').write_text(f'package {module}\n\npub fn {symbol}(x: i64) -> i64 {{ return x + 1 }}\n')
        cls.git(cls.repo, 'add', '.')
        cls.git(cls.repo, '-c', 'commit.gpgsign=false', 'commit', '-qm', 'fixture')
        cls.revision = cls.git(cls.repo, 'rev-parse', 'HEAD').strip()
        cls.a, cls.b = cls.base / 'tree-a', cls.base / 'tree-b'
        cls.git(cls.repo, 'worktree', 'add', '-q', '--detach', str(cls.a), cls.revision)
        cls.git(cls.repo, 'worktree', 'add', '-q', '--detach', str(cls.b), cls.revision)

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    @staticmethod
    def git(cwd, *args):
        return subprocess.run(['git', *args], cwd=cwd, capture_output=True, text=True, check=True).stdout

    def setUp(self):
        for tree in (self.a, self.b):
            self.git(tree, 'reset', '--hard', '-q', self.revision)
        self.dbfile = self.base / (self.id().replace('.', '_') + '.sqlite3')
        self.co = h.LocalCoordinator(self.dbfile)

    def run_cli(self, tree, *args):
        p = subprocess.run([BIN, *args], cwd=tree, capture_output=True, text=True, timeout=60)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        return json.loads(p.stdout)

    def surface(self, tree, module):
        result = self.run_cli(tree, 'inspect', 'api-surface', module, '--json')
        result['target'] = TARGET.copy()
        return result

    def capture(self, tree, module='quota', symbol='compute_allowed', acceptance=None, dep=False):
        cmd = 'kova check ' + module + '/lib.kova' if acceptance is None else acceptance
        task = self.run_cli(tree, 'inspect', 'ai-context', f'{module}/lib.kova', '--format=json', '--symbol', symbol,
                            '--baseline', self.revision, '--allow-write', f'{module}/lib.kova#{module}.{symbol}:body',
                            '--acceptance', cmd)['implementation_task']
        dependencies = {}
        if dep:
            # Explicit fixture manifest: policy is a declared read, not an inferred dependency.
            data = (tree / 'policy/lib.kova').read_bytes()
            import hashlib
            dependencies['policy'] = {'digest': hashlib.sha256(data).hexdigest(), 'surface': self.surface(tree, 'policy')}
        return h.Snapshot(str(tree), self.revision, task, self.surface(tree, module), dependencies)

    def change(self, tree, module='quota', old='x + 1', new='x + 2'):
        p = tree / module / 'lib.kova'
        data = p.read_text()
        self.assertIn(old, data)
        p.write_text(data.replace(old, new))

    def publish(self, lease, current, candidate, op='op', now=1, runs=None, tokens=1):
        return self.co.publish(lease, current, candidate, op, now,
                               current.task['acceptance_commands'] if runs is None else runs, tokens)

    def test_parallel_same_symbol_one_winner(self):
        snapshots = [self.capture(self.a), self.capture(self.b)]
        barrier = threading.Barrier(2)
        results = [None, None]
        def worker(i):
            c = h.LocalCoordinator(self.dbfile)
            barrier.wait(timeout=10)
            results[i] = c.claim(snapshots[i], str(i), str(i), 0)
        threads = [threading.Thread(target=worker, args=(i,)) for i in range(2)]
        for t in threads: t.start()
        for t in threads: t.join(timeout=20)
        self.assertTrue(all(not t.is_alive() for t in threads))
        self.assertEqual(sum(isinstance(x, h.Lease) for x in results), 1, results)
        self.assertEqual(sum(isinstance(x, h.Decision) and x.status == 'conflict' for x in results), 1)

    def test_disjoint_modules_can_publish(self):
        a, b = self.capture(self.a), self.capture(self.b, 'metrics', 'count')
        la, lb = self.co.claim(a, 'a', 'a', 0), self.co.claim(b, 'b', 'b', 0)
        self.assertEqual(self.publish(la, a, a, 'a').status, 'published')
        self.assertEqual(self.publish(lb, b, b, 'b').status, 'published')

    def test_stale_body_never_overwrites_winner(self):
        a, b = self.capture(self.a), self.capture(self.b)
        old = self.co.claim(a, 'a', 'first', 0)
        self.change(self.a)
        self.change(self.b, new='x + 3')
        candidate_a, candidate_b = self.capture(self.a), self.capture(self.b)
        new = self.co.reclaim(old, b, 'b', 'second', 10)
        self.assertEqual(self.publish(new, b, candidate_b, 'winner', 11).status, 'published')
        before = self.co.result(new.key)
        self.assertEqual(self.publish(old, a, candidate_a, 'loser', 12).status, 'fenced')
        self.assertEqual(self.co.result(new.key), before)
        self.assertEqual((before['version'], before['generation'], before['publishes']), (1, 2, 1))
        self.assertEqual(json.loads(before['candidate'])['task']['target']['expected_body_hash'], candidate_b.task['target']['expected_body_hash'])

    def test_stale_current_body_and_stale_reclaim_are_rejected(self):
        a = self.capture(self.a)
        lease = self.co.claim(a, 'a', 'old', 0)
        self.change(self.a)
        changed = self.capture(self.a)
        self.assertIn('stale_body', self.publish(lease, changed, changed).reasons)
        self.assertEqual(self.publish(lease, a, changed, 'win').status, 'published')
        result = self.co.result(lease.key)
        stale = self.co.claim(a, 'b', 'stale', 2)
        self.assertIn('stale_body', stale.reasons)
        self.assertEqual(self.co.result(lease.key), result)

    def test_unrelated_module_and_revision_change_are_allowed(self):
        a = self.capture(self.a)
        self.change(self.b, 'metrics')
        b = replace(self.capture(self.b), revision='new-revision')
        self.assertEqual(h.compare_inputs(a, b).status, 'ok')

    def test_contract_change_requires_reclaim(self):
        a = self.capture(self.a)
        lease = self.co.claim(a, 'a', 'a', 0)
        self.change(self.a, old='pub fn', new='@pure\npub fn')
        current = self.capture(self.a)
        result = self.publish(lease, current, current)
        self.assertIn('stale_contract', result.reasons)
        fresh = self.co.reclaim(lease, current, 'b', 'b', 10)
        self.assertEqual(fresh.generation, 2)

    def test_body_only_lease_rejects_public_addition(self):
        a = self.capture(self.a)
        lease = self.co.claim(a, 'a', 'a', 0)
        p = self.a / 'quota/lib.kova'
        p.write_text(p.read_text() + '\npub fn added_public(x: i64) -> i64 { return x }\n')
        candidate = self.capture(self.a)
        # The generic classifier calls a new public declaration compatible.
        self.assertEqual(h.compare_inputs(a, candidate).status, 'ok')
        report = h.classifier.classify_pair(a.api_surface, candidate.api_surface)
        self.assertIn('new public declaration added', [r for d in report['declarations'] for r in d['reasons']])
        result = self.publish(lease, a, candidate)
        self.assertEqual(result.status, 'rejected')
        self.assertIn('public_declaration_added', result.reasons)
        self.assertIsNone(self.co.result(lease.key))

    def test_dependency_change_invalidates_reader(self):
        a = self.capture(self.a, dep=True)
        lease = self.co.claim(a, 'a', 'a', 0)
        self.change(self.a, 'policy', 'pub fn', '@pure\npub fn')
        current = self.capture(self.a, dep=True)
        result = self.publish(lease, current, current)
        self.assertIn('stale_dependency', result.reasons)
        self.assertTrue(result.semantic_diff['dependencies']['policy']['declarations'])

    def test_fenced_baseline_refresh_recovers_published_input_change(self):
        a = self.capture(self.a, acceptance='check-old', dep=True)
        lease = self.co.claim(a, 'a', 'a', 0)
        self.assertEqual(self.co.refresh_baseline(lease, a, 'pre', 'pre-refresh', 1, 1).status, 'stale_result')
        self.change(self.a)
        published = self.capture(self.a, acceptance='check-old', dep=True)
        self.assertEqual(self.publish(lease, a, published, 'publish').status, 'published')
        version = self.co.result(lease.key)['version']
        contract_only = replace(published, task=copy.deepcopy(published.task))
        contract_only.task['target']['expected_contract_hash'] = '0' * 64
        contract_only.task['suggested_lease']['expected_contract_hash'] = '0' * 64
        contract = self.co.refresh_baseline(lease, contract_only, 'contract', 'contract-change', 2, version)
        self.assertEqual(contract.status, 'rejected')
        self.assertEqual(contract.reasons, ('stale_contract',))

        self.change(self.a, 'policy', 'pub fn', '@pure\npub fn')
        refreshed = self.capture(self.a, acceptance='check-new', dep=True)
        blocked = self.co.reclaim(lease, refreshed, 'b', 'ordinary', 2)
        self.assertEqual(blocked.status, 'fenced')
        self.assertEqual(self.co.refresh_baseline(lease, refreshed, 'wrong', 'wrong-version', 2, version + 1).status, 'stale_result')

        stale = self.co.refresh_baseline(lease, a, 'stale', 'stale-refresh', 2, version)
        self.assertEqual(stale.status, 'rejected')
        self.assertEqual(stale.reasons, ('stale_body',))

        fresh = self.co.refresh_baseline(lease, refreshed, 'b', 'refresh', 2, version)
        self.assertEqual(fresh.generation, lease.generation + 1)
        self.assertEqual(self.co.result(lease.key)['version'], version)

        refreshed_again = self.capture(self.a, acceptance='check-newer', dep=True)
        fresh = self.co.refresh_baseline(fresh, refreshed_again, 'c', 'refresh-again', 2, version)
        self.assertEqual(fresh.generation, 3)

        self.change(self.a, old='x + 2', new='x + 3')
        next_candidate = self.capture(self.a, acceptance='check-newer', dep=True)
        result = self.publish(fresh, refreshed_again, next_candidate, 'next', 3)
        self.assertEqual(result.status, 'published')
        self.assertEqual(self.co.result(lease.key)['version'], version + 1)

    def test_baseline_refresh_rejects_call_count_change(self):
        a = self.capture(self.a)
        lease = self.co.claim(a, 'a', 'a', 0)
        self.change(self.a)
        published = self.capture(self.a)
        self.assertEqual(self.publish(lease, a, published, 'publish').status, 'published')
        version = self.co.result(lease.key)['version']

        changed = copy.deepcopy(published)
        declaration = next(d for d in changed.api_surface['symbols'] if d['canonical_symbol'] == 'quota.compute_allowed')
        declaration['aspect'] = {'call_count': 2}
        self.assertEqual(changed.task['target'], published.task['target'])
        report = h.classifier.classify_pair(published.api_surface, changed.api_surface)
        self.assertEqual(report['counts']['breaking'], 1)
        self.assertIn('aspect call_count changed', [r for d in report['declarations'] for r in d['reasons']])

        result = self.co.refresh_baseline(lease, changed, 'b', 'call-count', 2, version)
        self.assertEqual(result.status, 'rejected')
        self.assertEqual(result.reasons, ('public_contract_changed',))
        self.assertEqual(self.co.result(lease.key)['version'], version)

    def test_acceptance_only_reported_separately(self):
        a = self.capture(self.a, acceptance='one,two,one')
        b = self.capture(self.b)
        a.task['acceptance_commands'] = ['one', 'two', 'one']
        b.task['acceptance_commands'] = ['one', 'one', 'two']
        d = h.compare_inputs(a, b)
        self.assertIn('acceptance_changed', d.reasons)
        self.assertTrue(d.acceptance_diff['order_changed'])
        self.assertEqual(d.acceptance_diff['added'], [])

    def test_acceptance_and_contract_both_reported(self):
        a = self.capture(self.a, acceptance='one,two')
        self.change(self.b, old='pub fn', new='@pure\npub fn')
        b = self.capture(self.b)
        a.task['acceptance_commands'] = ['one', 'two']
        b.task['acceptance_commands'] = ['one', 'three']
        d = h.compare_inputs(a, b)
        self.assertIn('stale_contract', d.reasons)
        self.assertIn('acceptance_changed', d.reasons)
        self.assertEqual(d.acceptance_diff['added'], ['three'])
        self.assertEqual(d.acceptance_diff['removed'], ['two'])

    def test_claim_retry_is_idempotent(self):
        a = self.capture(self.a)
        lease = self.co.claim(a, 'a', 'id', 0)
        self.assertEqual(self.co.claim(a, 'a', 'id', 1), lease)
        self.assertEqual(self.co.claim(a, 'b', 'id', 1).status, 'request_mismatch')

    def test_expired_generation_cannot_publish(self):
        a = self.capture(self.a)
        old = self.co.claim(a, 'a', 'old', 0)
        self.assertEqual(self.publish(old, a, a, now=10).status, 'fenced')
        new = self.co.reclaim(old, a, 'b', 'new', 10)
        self.assertEqual(new.generation, 2)
        self.assertEqual(self.co.recover('old', 10).status, 'fenced')

    def test_restart_recovery_and_publish_retry(self):
        a = self.capture(self.a)
        lease = self.co.claim(a, 'a', 'id', 0)
        self.co = h.LocalCoordinator(self.dbfile)
        self.assertEqual(self.co.recover('id', 1), lease)
        self.assertEqual(self.publish(lease, a, a).status, 'published')
        self.co = h.LocalCoordinator(self.dbfile)
        self.assertEqual(self.publish(lease, a, a).status, 'published')
        self.assertEqual(self.co.result(lease.key)['publishes'], 1)
        self.assertEqual(self.publish(lease, a, a, tokens=2).status, 'operation_mismatch')

    def test_read_only_protected_and_missing_target(self):
        a = self.capture(self.a)
        for field in ('read_only', 'protected', 'missing'):
            t = copy.deepcopy(a.task)
            if field == 'read_only': t['read_only'] = True
            if field == 'protected': t['scope']['protected'] = ['quota/lib.kova#quota.compute_allowed:body']
            if field == 'missing': t['target']['found'] = False
            self.assertEqual(self.co.claim(replace(a, task=t), 'a', field, 0).status, 'invalid_snapshot')

    def test_incomparable_and_needs_review(self):
        a = self.capture(self.a)
        s = copy.deepcopy(a.api_surface)
        s['target']['triple'] = 'x86_64-unknown-linux-gnu'
        d = h.compare_inputs(a, replace(a, api_surface=s))
        self.assertIn('semantic_blocked', d.reasons)
        # Classifier report severity must be honored independent of its overall ok flag.
        original = h.classifier.classify_pair
        try:
            def review(*args):
                report = original(*args)
                report['counts']['needs_review'] = 1
                return report
            h.classifier.classify_pair = review
            self.assertIn('needs_review', h.compare_inputs(a, a).reasons)
        finally:
            h.classifier.classify_pair = original

    def test_invalid_snapshot_fails_closed(self):
        a = self.capture(self.a)
        for mutation in ('target', 'null_target', 'duplicate', 'escape', 'empty_write_set', 'empty_acceptance'):
            bad = copy.deepcopy(a)
            if mutation == 'target': del bad.api_surface['target']
            if mutation == 'null_target': bad.api_surface['target'] = None
            if mutation == 'empty_write_set': bad.task['suggested_lease']['write_set'] = []
            if mutation == 'empty_acceptance': bad.task['acceptance_commands'] = []
            if mutation == 'duplicate': bad.api_surface['symbols'].append(copy.deepcopy(bad.api_surface['symbols'][0]))
            if mutation == 'escape': bad.task['baseline']['file'] = '/tmp/outside.kova'
            self.assertEqual(self.co.claim(bad, 'a', mutation, 0).status, 'invalid_snapshot')

    def test_write_set_entries_must_match_canonical_body_scope(self):
        a = self.capture(self.a)
        grants = {
            'unrelated': 'policy/lib.kova#policy.limit',
            'broad_file': 'quota/lib.kova',
            'contract_scope': 'quota/lib.kova#quota.compute_allowed:contract',
            'all_scope': 'quota/lib.kova#quota.compute_allowed:all',
            'wildcard_symbol': 'quota/lib.kova#quota.*',
            'absolute_escape': str(self.base / 'outside/lib.kova#quota.compute_allowed'),
        }
        for name, grant in grants.items():
            task = copy.deepcopy(a.task)
            task['suggested_lease']['write_set'] = [grant]
            self.assertEqual(self.co.claim(replace(a, task=task), 'a', name, 0).status, 'invalid_snapshot')
        task = copy.deepcopy(a.task)
        task['suggested_lease']['write_set'] = ['quota/lib.kova#quota.compute_allowed:body']
        self.assertIsInstance(self.co.claim(replace(a, task=task), 'a', 'body', 0), h.Lease)

    def test_budget_and_unrun_acceptance(self):
        a = self.capture(self.a)
        lease = self.co.claim(a, 'a', 'id', 0)
        tight = replace(a, task=copy.deepcopy(a.task))
        tight.task['budget']['max_tokens'] = tight.task['budget']['estimated_tokens']
        self.assertEqual(self.publish(lease, tight, tight, runs=tight.task['acceptance_commands'],
                                      tokens=tight.task['budget']['max_tokens'] + 1).status, 'over_budget')
        self.assertEqual(self.publish(lease, a, a, runs=[]).status, 'unrun_acceptance')
        self.assertEqual(self.publish(lease, a, a, tokens=a.task['budget']['max_tokens'] + 1).status, 'over_budget')

    def test_publish_uses_persisted_claim_budget(self):
        a = self.capture(self.a)
        claim_limit = a.task['budget']['estimated_tokens'] + 1
        self.assertLess(claim_limit, a.task['budget']['max_tokens'])
        low = replace(a, task=copy.deepcopy(a.task))
        low.task['budget']['max_tokens'] = claim_limit
        lease = self.co.claim(low, 'a', 'low', 0)
        # A fresh task budget does not enlarge this claim's spending authority.
        self.assertEqual(self.publish(lease, a, a, tokens=claim_limit + 1).status, 'over_budget')
        renewed = self.co.reclaim(lease, a, 'renewed', 'renewed', 10)
        self.assertEqual(renewed.generation, lease.generation + 1)
        self.assertEqual(self.publish(renewed, a, a, op='after-renewal', now=11,
                                      tokens=claim_limit + 1).status, 'published')

    def test_independent_replay(self):
        a = self.capture(self.a)
        # Reconstruct from JSON in a new interpreter, with no shared coordinator state.
        script = '''import importlib.util,json,sys\ns=importlib.util.spec_from_file_location("h",sys.argv[1]); m=importlib.util.module_from_spec(s);sys.modules[s.name]=m;s.loader.exec_module(m)\nx=m.Snapshot(**json.load(sys.stdin));print(m.compare_inputs(x,x).status)'''
        from dataclasses import asdict
        p = subprocess.run([sys.executable, '-B', '-c', script, str(ROOT / 'tools/baselines/worktree-claim-handoff/handoff.py')], input=json.dumps(asdict(a)), capture_output=True, text=True, check=True)
        self.assertEqual(p.stdout.strip(), 'ok')


if __name__ == '__main__':
    unittest.main()
