"""Dependency-free validator for the keywords used by report.schema.json."""
import math


def validate(instance, schema):
    def check(value, rule, location):
        if '$ref' in rule:
            target = schema
            for part in rule['$ref'][2:].split('/'):
                target = target[part.replace('~1', '/').replace('~0', '~')]
            return check(value, target, location)
        if 'oneOf' in rule:
            matches = 0
            for choice in rule['oneOf']:
                try:
                    check(value, choice, location)
                    matches += 1
                except ValueError:
                    pass
            if matches != 1:
                raise ValueError(f'{location}: expected exactly one matching schema')
        types = rule.get('type', [])
        if isinstance(types, str):
            types = [types]
        tests = {'object': lambda v: isinstance(v, dict), 'array': lambda v: isinstance(v, list),
                 'string': lambda v: isinstance(v, str), 'boolean': lambda v: isinstance(v, bool),
                 'null': lambda v: v is None,
                 'number': lambda v: isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v),
                 'integer': lambda v: isinstance(v, int) and not isinstance(v, bool)}
        if types and not any(tests[t](value) for t in types):
            raise ValueError(f'{location}: invalid type')
        if 'const' in rule and (value != rule['const'] or type(value) is not type(rule['const'])):
            raise ValueError(f'{location}: invalid constant')
        if 'enum' in rule and value not in rule['enum']:
            raise ValueError(f'{location}: invalid enum')
        if isinstance(value, dict):
            properties = rule.get('properties', {})
            if any(k not in value for k in rule.get('required', [])):
                raise ValueError(f'{location}: missing required property')
            for key, child in value.items():
                child_rule = properties.get(key, rule.get('additionalProperties', True))
                if child_rule is False:
                    raise ValueError(f'{location}: unexpected property {key}')
                if isinstance(child_rule, dict):
                    check(child, child_rule, f'{location}.{key}')
        if isinstance(value, list):
            if rule.get('uniqueItems') and any(v in value[:i] for i, v in enumerate(value)):
                raise ValueError(f'{location}: duplicate item')
            if 'items' in rule:
                for i, child in enumerate(value):
                    check(child, rule['items'], f'{location}[{i}]')
        if isinstance(value, str) and len(value) < rule.get('minLength', 0):
            raise ValueError(f'{location}: string too short')
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            if 'minimum' in rule and value < rule['minimum']:
                raise ValueError(f'{location}: below minimum')
            if 'exclusiveMinimum' in rule and value <= rule['exclusiveMinimum']:
                raise ValueError(f'{location}: below exclusive minimum')
    check(instance, schema, '$')
