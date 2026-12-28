#!/usr/bin/env python3
"""Collect scoped semantic evidence and validate a saved report offline."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import platform
import shutil
import subprocess
import sys
import copy

import adapters
import compare

ROOT = Path(__file__).resolve().parents[3]
CATALOG = 'tests/cli/semantic-diff/cases-v1.json'
SCHEMA = 'tests/cli/semantic-diff/schema-v1.json'


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':'), ensure_ascii=False).encode()


def digest(value):
    return hashlib.sha256(canonical(value)).hexdigest()


def command(argv, root):
    r = subprocess.run(argv, cwd=root, capture_output=True, text=True, errors='replace', timeout=30)
    return r.stdout.strip() if r.returncode == 0 else 'unavailable'


def compare_numeric_modes(rows):
    """Compare actual LLVM mode outcomes from one numeric source and input."""
    chosen = {r.get('backend'): r for r in rows if r.get('consumer') == 'numeric'
              and r.get('backend') in ('llvm', 'llvm-rel')}
    if set(chosen) != {'llvm', 'llvm-rel'}:
        return None
    a, b = chosen['llvm'], chosen['llvm-rel']
    ae, be = a.get('evidence', {}), b.get('evidence', {})
    if (ae.get('source_sha256') != be.get('source_sha256') or not ae.get('source_sha256')
            or ae.get('inputs') != be.get('inputs') or a.get('width') != b.get('width')):
        return {'status': 'invalid_evidence', 'reason': 'source or input identity mismatch'}
    ao, bo = a.get('observed', {}), b.get('observed', {})
    if (ae.get('target_probe', {}).get('status') != 'executed'
            or be.get('target_probe', {}).get('status') != 'executed'
            or ao.get('kind') not in ('value', 'trap') or bo.get('kind') not in ('value', 'trap')):
        return {'status': 'gap', 'reason': 'mode unavailable or no observed outcome'}
    def normalize_trap_message(value):
        return ' '.join(value.strip().lower().split()) if isinstance(value, str) and value.strip() else None

    def outcome(value):
        if value['kind'] == 'value':
            return {'kind': 'value', 'value': value.get('value'), 'ty': value.get('ty')}
        return {'kind': 'trap', 'trap_kind': value.get('trap_kind'),
                'trap_message': normalize_trap_message(value.get('trap_message'))}
    left, right = outcome(ao), outcome(bo)
    if any(value['kind'] == 'trap' and value['trap_kind'] is None for value in (left, right)):
        return {'status': 'gap', 'reason': 'trap kind was not observed'}
    if any(value['kind'] == 'trap' and value['trap_message'] is None for value in (left, right)):
        return {'status': 'gap', 'reason': 'trap message was not observed'}
    return {'status': 'same_observed_outcome' if left == right else 'different_observed_outcome',
            'consumers': ['llvm', 'llvm-rel'], 'outcomes': [left, right],
            'scope': 'numeric fixture, same input; path equivalence not established'}


def classify(case, rows):
    if not rows:
        return {'case_id': case['id'], 'classification': 'BACKEND_GAP', 'reason': 'no observations'}
    if case['id'] == 'i64.min_rem_neg_one':
        g1 = [g for r in rows if r.get('consumer') == 'g1' for g in r.get('goals', [])
              if g['status'] == 'failed' and {b['name']: b['value'] for b in g['counterexample']}.get('a') == '-9223372036854775808'
              and {b['name']: b['value'] for b in g['counterexample']}.get('d') == '-1']
        if g1:
            return {'case_id': case['id'], 'classification': 'DRAFT_DIFFERENCE',
                    'reason': 'draft expects zero; G1 rejects the explicitly bound input; replay not confirmed'}
    return {'case_id': case['id'], 'classification': 'UNRESOLVED',
            'reason': 'independent sources are not automatically paired as identical executions'}


def collect(root, kova, z3, cases, args):
    env = os.environ.copy()
    env.update(KOVA_BIN=str(kova), KOVA_SOURCE_ROOT=str(root), KOVA_STD_DIR=str(root / 'std'))
    rows, failures = [], []
    def get(name, callback):
        try:
            return callback()
        except (OSError, ValueError, RuntimeError, KeyError, TypeError, subprocess.SubprocessError) as exc:
            failures.append({'consumer': name, 'status': 'error', 'reason': str(exc)})
            return None
    rows.extend(get('shared', lambda: adapters.collect_shared_rem(root, kova, z3, env, cases)) or [])
    rows.extend(get('g1', lambda: adapters.collect_g1(root, kova, z3, env, cases)) or [])
    rows.extend(get('trace', lambda: adapters.collect_trace(root, kova, env, cases)) or [])
    rows.extend(get('e1', lambda: adapters.collect_e1(root, kova, z3, cases)) or [])
    numeric = get('numeric', lambda: adapters.collect_numeric(root, kova, env, cases, None))
    if numeric:
        rows.extend(numeric[0])
    differences = []
    for case in cases:
        evidence = [r for r in rows if r['case_id'] == case['id']]
        result = classify(case, evidence)
        pair = compare_numeric_modes(evidence)
        if pair is not None:
            result['numeric_mode_comparison'] = pair
        differences.append(result)
    gaps = failures[:]
    for r in rows:
        if (r.get('status') in ('unknown', 'unsupported', 'skipped_env', 'error', 'timeout', 'compile_error',
                                'nonzero_or_trap', 'unexpected_exit', 'unexpected_success', 'unexpected_outcome')
                or r.get('verdict') == 'SKIPPED' or r.get('observed', {}).get('kind') in ('unavailable', 'crash')):
            gaps.append({'case_id': r['case_id'], 'consumer': r['consumer'],
                         'status': r.get('status', r.get('verdict')), 'reason': r.get('reason') or (r.get('verdict', {}).get('reason', '') if isinstance(r.get('verdict'), dict) else '')})
    compiler = {'path': str(kova), 'sha256': adapters.sha(kova), 'version': command([str(kova), '--version'], root)}
    inputs = {p: adapters.sha(root / p) for p in (CATALOG, SCHEMA)}
    report = {'schema_version': 1,
              'provenance': {'commit': command(['git', 'rev-parse', 'HEAD'], root),
                             'dirty': bool(command(['git', 'status', '--porcelain'], root)),
                             'compiler': compiler, 'solver': {'path': str(z3) if z3 else None,
                             'version': command([str(z3), '--version'], root) if z3 else None},
                             'host': platform.platform(), 'target': platform.machine(), 'inputs': inputs,
                             'argv': args},
              'cases': cases, 'observations': rows, 'differences': differences, 'gaps': gaps,
              'summary': {'cases': len(cases), 'observations': len(rows), 'gaps': len(gaps)},
              'replay': {'method': 'validate saved report integrity; collection is not re-executed'}}
    report['replay']['sha256'] = digest(report)
    return report


def build_catalogue(root, document):
    mapped = {s for c in document['cases'] for s in c['sources']}
    expanded = copy.deepcopy(document)
    numeric_path = root / 'tests/cli/fixed-width-numeric-trap-matrix/oracle-v1.json'
    numeric = json.loads(numeric_path.read_text(encoding='utf-8'))
    for row in numeric['cases']:
        source = 'numeric:' + row['id']
        if source not in mapped:
            expanded['cases'].append({'id': 'numeric.' + row['id'], 'sources': [source]})
    e1_path = root / 'tools/fv_verify/e1_four_way_parity.py'
    e1 = adapters.load_module('semantic_catalog_e1', e1_path)
    for row in e1.build_e1_corpus():
        source = 'e1:' + row.case_id
        if source not in mapped:
            expanded['cases'].append({'id': 'e1.' + row.case_id, 'sources': [source]})
    return expanded


def validate(report):
    keys = {'schema_version', 'provenance', 'cases', 'observations', 'differences', 'gaps', 'summary', 'replay'}
    if not isinstance(report, dict) or set(report) != keys or report['schema_version'] != 1:
        raise ValueError('invalid report shape or schema version')
    errors = compare.validate_cases({'cases': report['cases']})
    if errors:
        raise ValueError('; '.join(errors))
    prov = report['provenance']
    if not isinstance(prov, dict) or not all(prov.get(k) for k in ('commit', 'compiler', 'inputs', 'argv')):
        raise ValueError('missing provenance')
    def valid_hash(value):
        return isinstance(value, str) and len(value) == 64 and all(c in '0123456789abcdef' for c in value)
    if not isinstance(prov.get('compiler'), dict) or not valid_hash(prov['compiler'].get('sha256')):
        raise ValueError('missing compiler hash')
    if not isinstance(prov.get('inputs'), dict) or not {CATALOG, SCHEMA} <= prov['inputs'].keys():
        raise ValueError('missing input hashes')
    if not all(valid_hash(x) for x in prov['inputs'].values()):
        raise ValueError('invalid input hash')
    if not all(isinstance(report[k], list) for k in ('observations', 'differences', 'gaps')):
        raise ValueError('invalid report arrays')
    for key in ('observations', 'differences', 'gaps'):
        if any(not isinstance(row, dict) for row in report[key]):
            raise ValueError(f'invalid {key} entry')
    ids = {c['id'] for c in report['cases']}
    if any(row.get('case_id') not in ids for row in report['observations'] + report['differences']):
        raise ValueError('unknown case identity')
    if not isinstance(report['summary'], dict) or not isinstance(report['replay'], dict):
        raise ValueError('invalid summary or replay')
    if report['summary'].get('cases') != len(report['cases']) or report['summary'].get('observations') != len(report['observations']) or report['summary'].get('gaps') != len(report['gaps']):
        raise ValueError('summary counts do not match report')
    expected = report['replay'].get('sha256')
    copy = dict(report)
    copy['replay'] = dict(report['replay'])
    copy['replay'].pop('sha256', None)
    if not expected or digest(copy) != expected:
        raise ValueError('report integrity mismatch')


def render_markdown(report):
    lines = ['# Semantic differential evidence', '',
             'Report generation does not establish semantic agreement.', '',
             '| Case | Classification | Reason |', '| --- | --- | --- |']
    for d in report['differences']:
        lines.append(f"| {d['case_id']} | {d['classification']} | {d.get('reason', '')} |")
    lines += ['', f"Observations: {len(report['observations'])}; capability gaps: {len(report['gaps'])}.",
              '', 'See JSON for raw commands, outputs, proof goals and provenance.', '']
    return '\n'.join(lines)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--repo-root', type=Path, default=ROOT)
    parser.add_argument('--kova', default=os.environ.get('KOVA_BIN'))
    parser.add_argument('--z3', default=os.environ.get('Z3_BIN') or shutil.which('z3'))
    parser.add_argument('--case')
    parser.add_argument('--output-dir', type=Path)
    parser.add_argument('--input-dir', type=Path)
    parser.add_argument('--validate-only', action='store_true')
    args = parser.parse_args(argv)
    try:
        if args.validate_only:
            if not args.input_dir:
                raise ValueError('--validate-only requires --input-dir')
            report = json.loads((args.input_dir / 'semantic-diff.v1.json').read_text(encoding='utf-8'))
            validate(report)
            print('report valid')
            return 0
        if args.input_dir or not args.output_dir or not args.kova:
            raise ValueError('collection requires --kova and --output-dir; --input-dir requires --validate-only')
        root = args.repo_root.resolve()
        kova = Path(args.kova).resolve()
        if not kova.is_file() or not os.access(kova, os.X_OK):
            raise ValueError('compiler is not executable')
        document = json.loads((root / CATALOG).read_text(encoding='utf-8'))
        errors = compare.validate_cases(document)
        if errors:
            raise ValueError('; '.join(errors))
        # Dynamic IDs must remain selectable even when only one case is requested.
        document = build_catalogue(root, document)
        cases = [c for c in document['cases'] if not args.case or c['id'] == args.case]
        if not cases:
            raise ValueError('unknown case')
        report = collect(root, kova, args.z3, cases, sys.argv[1:] if argv is None else argv)
        validate(report)
        args.output_dir.mkdir(parents=True, exist_ok=True)
        (args.output_dir / 'semantic-diff.v1.json').write_text(json.dumps(report, indent=2, ensure_ascii=False) + '\n', encoding='utf-8')
        (args.output_dir / 'semantic-diff.v1.md').write_text(render_markdown(report), encoding='utf-8')
        if not report['observations']:
            return 3
        return 0
    except (OSError, ValueError, KeyError, TypeError, json.JSONDecodeError) as exc:
        print(f'semantic-diff: {exc}', file=sys.stderr)
        return 2


if __name__ == '__main__':
    raise SystemExit(main())
