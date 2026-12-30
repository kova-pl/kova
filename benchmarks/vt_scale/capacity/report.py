"""Reverse sizing for already measured fixed configurations.

The selector never infers missing measurements. All debt dimensions must be
provided at three or more complete post-warm-up cycle boundaries.
"""
import json
from pathlib import Path

from core import sustainable


def select(cases, sla):
    passing = [c for c in cases if sustainable(c['summary'], c['generator_valid'],
               c['cycles'], c['debt_dimensions'], sla)]
    if not passing:
        return None
    return min(passing, key=lambda c: (c['configuration']['memory_bytes'],
               c['configuration']['concurrency'], c['configuration']['compaction_budget']))['configuration']


def make_report(cases, sla):
    return {'schema_version': 1, 'evidence': 'measured' if cases else 'unknown',
            'sla': sla, 'cases': cases, 'selected': select(cases, sla)}


def markdown(report):
    chosen = report['selected']
    return ('# Reverse sizing\n\nEvidence: ' + report['evidence'] + '\n\n' +
            ('No measured configuration meets the SLA with complete debt evidence.\n' if chosen is None
             else 'Selected configuration: `' + json.dumps(chosen, sort_keys=True) + '`.\n'))


def write_report(report, json_path, markdown_path):
    # Schema validation is required at the serialization boundary.
    try:
        import jsonschema
    except ImportError as exc:
        raise RuntimeError('install jsonschema to validate reverse-sizing output') from exc
    schema = json.loads((Path(__file__).parent / 'report.schema.json').read_text())
    jsonschema.validate(report, schema)
    Path(json_path).write_text(json.dumps(report, indent=2, allow_nan=False) + '\n')
    Path(markdown_path).write_text(markdown(report))
