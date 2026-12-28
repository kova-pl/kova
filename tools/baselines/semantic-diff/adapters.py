"""Lossless extraction of verification goals; proof is not runtime evidence."""


def parse_verify_result(function: str, payload: dict, exit_code: int) -> list[dict]:
    if payload.get('schema') != 'kova.verify.v1' or not isinstance(payload.get('results'), list):
        raise ValueError('unsupported or invalid verification report')
    scope = payload.get('scope', {})
    if scope.get('fn_filter') != function:
        raise ValueError('verification function scope mismatch')
    rows = []
    for result in payload['results']:
        if result.get('function') != function:
            raise ValueError('verification result function mismatch')
        for key in ('goal', 'kind', 'status', 'file', 'line', 'col'):
            if key not in result:
                raise ValueError(f'verification result missing {key}')
        rows.append({'consumer': 'g1_verify', 'function': function,
                     'goal': result['goal'], 'kind': result['kind'],
                     'span': {'file': result['file'], 'line': result['line'], 'col': result['col']},
                     'status': result['status'], 'exit_code': exit_code,
                     'counterexample': result.get('counterexample', []),
                     'reachability': 'unconfirmed', 'replay': result.get('replay'),
                     'raw': result})
    return rows


from dataclasses import asdict
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile


def load_module(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def run(argv, root, env, timeout=90):
    try:
        result = subprocess.run([str(x) for x in argv], cwd=root, env=env,
                                capture_output=True, text=True, errors='replace', timeout=timeout)
        return {'argv': [str(x) for x in argv], 'exit_code': result.returncode,
                'stdout': result.stdout, 'stderr': result.stderr, 'timeout': False}
    except subprocess.TimeoutExpired as exc:
        def text(value):
            return value.decode('utf-8', 'replace') if isinstance(value, bytes) else value or ''
        return {'argv': [str(x) for x in argv], 'exit_code': None,
                'stdout': text(exc.stdout), 'stderr': text(exc.stderr), 'timeout': True}
    except OSError as exc:
        return {'argv': [str(x) for x in argv], 'exit_code': None, 'stdout': '',
                'stderr': str(exc), 'timeout': False}


def sha(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def collect_g1(root, kova, z3, env, cases):
    source = root / 'tests/verify/g1_scalar_bounds_unwrap.kova'
    rows = []
    for case in cases:
        for mapping in case['sources']:
            if not mapping.startswith('g1:'):
                continue
            function = mapping[3:]
            if not z3:
                rows.append({'case_id': case['id'], 'consumer': 'g1', 'status': 'skipped_env', 'reason': 'solver missing'})
                continue
            result = run([kova, 'verify', '--json', '--solver', z3, '--fn', function, source], root, env)
            try:
                payload = json.loads(result['stdout'])
                goals = parse_verify_result(function, payload, result['exit_code'])
                rows.append({'case_id': case['id'], 'consumer': 'g1', 'status': payload['status'],
                             'source_sha256': sha(source), 'goals': goals, 'raw': result})
            except (ValueError, KeyError, TypeError) as exc:
                rows.append({'case_id': case['id'], 'consumer': 'g1', 'status': 'error',
                             'reason': str(exc), 'raw': result})
    return rows


def collect_trace(root, kova, env, cases):
    requested = {s[6:] for case in cases for s in case['sources'] if s.startswith('trace:')}
    rows = []
    with tempfile.TemporaryDirectory(prefix='semantic-trace-') as tmp:
        for mode, flag in (('Debug', '-O0'), ('Release', '--release')):
            for name in sorted(requested):
                source = root / 'tests/cli/eval-order-trace' / (name + '.kova')
                binary = Path(tmp) / (mode + name)
                build = run([kova, 'build', source, flag, '-o', binary], root, env)
                result = run([binary], root, env) if build['exit_code'] == 0 else None
                if build['timeout']:
                    status, reason = 'timeout', 'fixture build timed out'
                elif build['exit_code'] is None:
                    status, reason = 'error', 'fixture build did not complete'
                elif build['exit_code'] != 0:
                    status, reason = 'compile_error', 'fixture build failed'
                else:
                    status, reason = classify_trace_result(name, result)
                for case in cases:
                    if 'trace:' + name in case['sources']:
                        rows.append({'case_id': case['id'], 'consumer': 'trace', 'mode': mode,
                                     'fixture': name, 'source_sha256': sha(source),
                                     'status': status, 'reason': reason,
                                     'events': result['stdout'].splitlines() if result else [],
                                     'build': build, 'raw': result})
    return rows


def classify_trace_result(name, result):
    if result is None:
        return 'error', 'fixture was not executed'
    if result.get('timeout'):
        return 'timeout', 'fixture execution timed out'
    exit_code = result.get('exit_code')
    if exit_code is None:
        return 'error', 'fixture execution did not complete'
    if name == 'trap':
        if exit_code == 0:
            return 'unexpected_success', 'isolated trap fixture exited successfully'
        if 'KOV1894 isolated trap' not in result.get('stderr', ''):
            return 'unexpected_outcome', 'isolated trap diagnostic was not observed'
        return 'executed', None
    if exit_code != 0:
        return 'unexpected_exit', f'fixture exited {exit_code}'
    return 'executed', None


def collect_numeric(root, kova, env, cases, output):
    source = root / 'tests/cli/fixed-width-numeric-trap-matrix'
    oracle_path = source / 'oracle-v1.json'
    schema = source / 'schema-v1.json'
    oracle = json.loads(oracle_path.read_text())
    selected = {s[8:] for c in cases for s in c['sources'] if s.startswith('numeric:')}
    if not selected:
        return [], None
    all_rows = oracle['cases']
    oracle['cases'] = [c for c in all_rows if c['id'] in selected]
    with tempfile.TemporaryDirectory(prefix='semantic-numeric-') as tmp:
        temp = Path(tmp)
        filtered = temp / 'oracle.json'
        filtered.write_text(json.dumps(oracle), encoding='utf-8')
        module = load_module('semantic_numeric', root / 'tools/baselines/fixed-width-numeric-trap-matrix/run_matrix.py')
        old = os.environ.get('KOVA_BIN')
        os.environ['KOVA_BIN'] = str(kova)
        try:
            report = module.build_report(root, filtered, schema, temp / 'output', timeout=90)
        finally:
            if old is None:
                os.environ.pop('KOVA_BIN', None)
            else:
                os.environ['KOVA_BIN'] = old
    index = {s[8:]: c['id'] for c in cases for s in c['sources'] if s.startswith('numeric:')}
    specs = {c['id']: c for c in oracle['cases']}
    targets = {t['id']: t for t in report['targets']}
    rows = []
    for row in report['records']:
        spec = specs[row['case_id']]
        src = source / spec['source']
        evidence = {'source': str(src.relative_to(root)), 'source_sha256': sha(src),
                    'inputs': spec['inputs'], 'operation': spec['operation'],
                    'target_probe': targets[row['backend']]}
        if row['backend'] == 'wasm32':
            companion = source / module.wasm_source_for(spec)
            evidence['companion'] = str(companion.relative_to(root))
            evidence['companion_sha256'] = sha(companion) if companion.is_file() else None
        rows.append({**row, 'source_case_id': row['case_id'], 'case_id': index[row['case_id']],
                     'consumer': 'numeric', 'evidence': evidence})
    return rows, report


def collect_e1(root, kova, z3, cases):
    result = []
    standard = {s[3:]: c['id'] for c in cases for s in c['sources']
                if s.startswith('e1:') and s != 'e1:added_min_rem_neg_one'}
    if standard:
        e1 = load_module('semantic_e1_suite', root / 'tools/fv_verify/e1_four_way_parity.py')
        if not z3:
            result.extend({'case_id': cid, 'consumer': 'e1', 'status': 'skipped_env',
                           'reason': 'solver missing'} for cid in standard.values())
        else:
            suite = e1.run_e1_parity_suite(root, str(kova), str(z3), case_ids=tuple(sorted(standard)))
            for item in suite['results']:
                if item['case_id'] not in standard:
                    continue
                for consumer in ('oracle', 'comptime_vm', 'native_runtime', 'z3_qfbv_wdvc', 'smir_tlc'):
                    verdict = item[consumer]
                    result.append({'case_id': standard[item['case_id']], 'consumer': 'e1.' + consumer,
                                   'status': verdict['status'], 'verdict': verdict,
                                   'source_case_id': item['case_id'], 'smir_digest': item['smir_digest'],
                                   'scope': 'E1 corpus; distinct source'})
    mappings = {c['id'] for c in cases if 'e1:added_min_rem_neg_one' in c['sources']}
    if not mappings:
        return result
    e1 = load_module('semantic_e1', root / 'tools/fv_verify/e1_four_way_parity.py')
    case = e1.E1Case(case_id='semantic_min_rem_neg_one', category='arith_wd_vc',
                     description='i64 minimum remainder minus one',
                     params=(('a', 'i64'), ('b', 'i64')), ret_ty='i64',
                     expr=e1.binop('%', e1.var('a'), e1.var('b'), 'i64'),
                     inputs={'a': e1.I64_MIN, 'b': -1}, expected_kind='ok', expected_value=0)
    verdicts = [e1.eval_reference_oracle(case)]
    verdicts.append(e1.eval_z3_qfbv_wdvc(case, z3) if z3 else e1.ConsumerVerdict('z3_qfbv_wdvc', 'skipped_env', reason='solver missing'))
    java, jar, why = e1.detect_tlc_env(None)
    with tempfile.TemporaryDirectory(prefix='semantic-e1-') as tmp:
        tlc, smir = e1.eval_smir_tlc(case, Path(tmp), java, jar, why)
    verdicts.append(tlc)
    return result + [{'case_id': cid, 'consumer': 'e1.' + v.consumer, 'status': v.status,
             'verdict': asdict(v), 'scope': 'E1 model; equivalent expression, distinct source',
             'smir_digest': (smir or {}).get('smir_digest') if v.consumer == 'smir_tlc' else None}
            for cid in sorted(mappings) for v in verdicts]


def collect_shared_rem(root, kova, z3, env, cases):
    if not any(c['id'] == 'i64.min_rem_neg_one' for c in cases):
        return []
    source = root / 'tests/cli/semantic-diff/fixtures/arithmetic.kova'
    content = source.read_text(encoding='utf-8')
    source_sha256 = sha(source)
    rows = []
    with tempfile.TemporaryDirectory(prefix='semantic-shared-') as tmp:
        temp = Path(tmp)
        for mode, flag in (('Debug', '-O0'), ('Release', '--release')):
            for path in ('comptime', 'runtime'):
                call = 'semantic_rem(-9223372036854775807 - 1, -1)'
                value = 'comptime { ' + call + ' }' if path == 'comptime' else call
                wrapper = ('\nfn main() -> i64 {\n    let v: i64 = ' + value +
                           '\n    if v == 0 { return 0 }\n    return 1\n}\n')
                program = temp / (mode + '-' + path + '.kova')
                binary = temp / (mode + '-' + path)
                program.write_text(content + wrapper, encoding='utf-8')
                build = run([kova, 'build', program, flag, '-o', binary], root, env)
                execution = run([binary], root, env) if build['exit_code'] == 0 else None
                status = ('compile_error' if build['exit_code'] != 0 else
                          'value_zero' if execution and execution['exit_code'] == 0 else
                          'nonzero_or_trap' if execution and execution['exit_code'] is not None else 'error')
                rows.append({'case_id': 'i64.min_rem_neg_one', 'consumer': 'shared.' + path,
                             'mode': mode, 'status': status, 'source_sha256': source_sha256,
                             'wrapper_sha256': hashlib.sha256(wrapper.encode()).hexdigest(),
                             'input': {'a': '-9223372036854775808', 'd': '-1'},
                             'build': build, 'raw': execution})
        if z3:
            proof = run([kova, 'verify', '--json', '--solver', z3, '--fn', 'semantic_rem', source], root, env)
            try:
                payload = json.loads(proof['stdout'])
                goals = parse_verify_result('semantic_rem', payload, proof['exit_code'])
                rows.append({'case_id': 'i64.min_rem_neg_one', 'consumer': 'shared.g1',
                             'status': payload['status'], 'source_sha256': source_sha256,
                             'goals': goals, 'raw': proof})
            except (ValueError, KeyError, TypeError) as exc:
                rows.append({'case_id': 'i64.min_rem_neg_one', 'consumer': 'shared.g1',
                             'status': 'error', 'reason': str(exc), 'source_sha256': source_sha256,
                             'raw': proof})
        else:
            rows.append({'case_id': 'i64.min_rem_neg_one', 'consumer': 'shared.g1',
                         'status': 'skipped_env', 'reason': 'solver missing',
                         'source_sha256': source_sha256})
    return rows
