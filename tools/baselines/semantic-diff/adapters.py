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
