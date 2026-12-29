"""Conservative, deterministic comparison of explicitly scoped evidence."""
from dataclasses import dataclass
from itertools import zip_longest


@dataclass(frozen=True)
class CaseKey:
    case_id: str
    target: str
    ty: str
    operand_bits: tuple[str, ...]
    path_id: str


@dataclass(frozen=True)
class Observation:
    key: CaseKey
    consumer: str
    status: str
    value_bits: str | None
    first_failure: dict | None
    reachability: dict
    events: tuple[str, ...]
    support: dict
    evidence: dict


def normalize_bits(value: str, width: int) -> str:
    if width <= 0:
        raise ValueError('width must be positive')
    number = int(value, 0) if value.lower().startswith(('0x', '-0x')) else int(value, 10)
    if not -(1 << (width - 1)) <= number < (1 << width):
        raise ValueError('value outside representable bit pattern')
    return f'{number & ((1 << width) - 1):0{(width + 3) // 4}x}'


def first_event_diff(expected: tuple[str, ...], actual: tuple[str, ...]) -> dict | None:
    sentinel = object()
    for index, (left, right) in enumerate(zip_longest(expected, actual, fillvalue=sentinel)):
        if left != right:
            return {'index': index, 'expected': None if left is sentinel else left,
                    'actual': None if right is sentinel else right}
    return None


def validate_cases(document: dict) -> list[str]:
    errors = []
    seen = set()
    cases = document.get('cases')
    if not isinstance(cases, list):
        return ['cases must be a list']
    for case in cases:
        if not isinstance(case, dict) or not isinstance(case.get('id'), str) or not case['id']:
            errors.append('case missing id')
            continue
        if case['id'] in seen:
            errors.append(f"duplicate case id: {case['id']}")
        seen.add(case['id'])
        if not case.get('sources'):
            errors.append(f"{case['id']}: missing sources")
    return errors


def compare_case(case: dict, observations: list[Observation]) -> dict:
    if not observations:
        return {'case_id': case['id'], 'classification': 'BACKEND_GAP', 'reason': 'no observations'}
    if any(o.key.case_id != case['id'] for o in observations):
        return {'case_id': case['id'], 'classification': 'INVALID_EVIDENCE', 'reason': 'case id mismatch'}
    if len({o.key for o in observations}) != 1:
        return {'case_id': case['id'], 'classification': 'INVALID_EVIDENCE', 'reason': 'identity mismatch'}
    if any(o.status not in {'ok', 'trap', 'err'} or not o.support.get('executed')
           or o.support.get('fallback') or o.reachability.get('reached') is not True
           for o in observations):
        return {'case_id': case['id'], 'classification': 'BACKEND_GAP', 'reason': 'incomplete or unreachable evidence'}
    if len(observations) < 2:
        return {'case_id': case['id'], 'classification': 'BACKEND_GAP', 'reason': 'only one observation'}
    baseline = observations[0]
    for other in observations[1:]:
        event_diff = first_event_diff(baseline.events, other.events)
        left = (baseline.status, baseline.value_bits, baseline.first_failure)
        right = (other.status, other.value_bits, other.first_failure)
        if left != right or event_diff:
            classification = 'IMPLEMENTATION_ERROR' if case.get('rule_confirmed') else 'UNRESOLVED'
            return {'case_id': case['id'], 'classification': classification,
                    'consumers': [baseline.consumer, other.consumer], 'event_diff': event_diff}
    return {'case_id': case['id'], 'classification': 'MATCH'}


def build_gap_table(rows: list[dict]) -> list[dict]:
    return [row for row in rows if row['classification'] in {'BACKEND_GAP', 'INVALID_EVIDENCE'}]


def check_reachability(bindings: dict, conditions: list[dict]) -> str:
    """Check explicitly supplied simple path predicates; unknown is never reached."""
    for condition in conditions:
        name, op = condition.get('name'), condition.get('op')
        if name not in bindings or op not in {'eq', 'ne', 'lt', 'le', 'gt', 'ge'} or 'value' not in condition:
            return 'unknown'
        left, right = bindings[name], condition['value']
        try:
            if op in {'lt', 'le', 'gt', 'ge'}:
                left, right = int(left), int(right)
            tests = {'eq': lambda: left == right, 'ne': lambda: left != right,
                     'lt': lambda: left < right, 'le': lambda: left <= right,
                     'gt': lambda: left > right, 'ge': lambda: left >= right}
            if not tests[op]():
                return 'unreached'
        except (ValueError, TypeError):
            return 'unknown'
    return 'reached' if conditions else 'unknown'


def float_bits_equal(left: str, right: str, width: int, mode: str = 'exact') -> bool:
    """Compare float bit patterns exactly or by IEEE-754 category."""
    if width not in (32, 64) or mode not in ('exact', 'category'):
        raise ValueError('unsupported floating point comparison')
    a, b = int(normalize_bits(left, width), 16), int(normalize_bits(right, width), 16)
    if mode == 'exact':
        return a == b
    expbits, fractionbits = (8, 23) if width == 32 else (11, 52)
    def category(bits):
        sign = bits >> (width - 1)
        exponent = (bits >> fractionbits) & ((1 << expbits) - 1)
        fraction = bits & ((1 << fractionbits) - 1)
        if exponent == (1 << expbits) - 1:
            return 'nan' if fraction else ('-inf' if sign else '+inf')
        if exponent == 0 and fraction == 0:
            return '-zero' if sign else '+zero'
        return 'finite'
    return category(a) == category(b)
