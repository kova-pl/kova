import argparse
import json
import re
from pathlib import Path


HERE = Path(__file__).resolve().parent
COMPILER = HERE.parents[2] / 'compiler'
BASELINE = HERE / 'inventory.json'
ROW = 'UnifiedProvenancePermRow'
VALUE = 'HirValueFacts'
DIMENSIONS = {
    'identity': ('place_id', 'interval.root interval.field_path',
                 'Local place only; neither carries a runtime generation.'),
    'provenance': ('provenance disjoint_interval', 'storage interval.root interval.field_path interval.lo interval.hi',
                   'Storage class and range are not provenance proof.'),
    'initialization': ('init_state', 'lifecycle.initialized_prefix',
                       'A prefix count is not a complete initialization state.'),
    'ownership': ('uniqueness', 'capabilities.known capabilities.flags',
                  'FACT_UNIQUE_LINEAR is a capability, not an owner identity.'),
    'keepalive': ('keepalive_domain escape_ceiling_scope', 'modality.keepalive',
                  'No explicit escape ceiling on the value.'),
    'access': ('access_perm', 'modality.access', 'Access does not establish lifetime.'),
    'validity': ('', 'layout.size layout.alignment layout.repr_c layout.in_bounds layout.aligned layout.bit_valid layout.frozen_backing lifecycle.frozen',
                 'Layout and positive witnesses do not establish generation liveness.'),
    'cleanup': ('', 'lifecycle.cleanup_edges lifecycle.cancel_quiescent',
                'Neither identifies the responsible cleanup owner.'),
}


KEYS = {
    'runtime': ['build', 'domain', 'resource', 'generation'],
    'site': ['package_path', 'item_kind', 'canonical_name', 'signature_digest_hex',
             'ir_schema_version', 'projection'],
    'local': ['owner_item_key', 'source_revision_sha256', 'scope_ordinal', 'decl_ordinal'],
}


def identity_key(kind, record):
    values = tuple(record.get(field) for field in KEYS[kind])
    return None if None in values else (kind, *values)


def capability(known, flags, required):
    if not required or known & required != required:
        return 'unknown'
    return 'positive' if flags & required == required else 'negative'


def option(value):
    if value is None:
        return 'unknown'
    return 'positive' if value else 'negative'


def source(path):
    return re.sub(r'//[^\n]*|/\*[\s\S]*?\*/|"(?:\\.|[^"\\])*"',
                  ' ', path.read_text(encoding='utf-8'))


def inventory():
    contract = source(COMPILER / 'hir_facts/fact_contract.kova')
    wire = source(COMPILER / 'hir_facts/fact_wire.kova')
    structs = {name: dict(re.findall(r'\bpub\s+(\w+):\s*([^,\n=]+)', body))
               for name, body in re.findall(r'\bstruct\s+(\w+)\s*\{(.*?)\n\}', contract, re.S)}
    dimensions = {}
    for dimension, (row, value, limit) in DIMENSIONS.items():
        dimensions[dimension] = {ROW: row.split(), VALUE: value.split(), 'limit': limit}
    consumers = {}
    symbols = set(re.findall(r'\bpub\s+(?:struct|enum|fn|const)\s+(\w+)', contract + '\n' + wire))
    symbols.update(('ExecutionFacts', 'fact_contract', 'fact_wire'))
    for path in sorted(COMPILER.rglob('*.kova')):
        text = source(path)
        if path.name == 'fact_contract.kova':
            continue
        uses = {}
        pieces = re.split(r'(?m)^(?:pub\s+)?(?:fn|struct|enum)\s+(\w+)', text)
        for scope, body in zip(['module'] + pieces[1::2], pieces[::2]):
            hits = symbols.intersection(re.findall(r'\b\w+\b', body))
            if hits:
                uses[scope] = sorted(hits)
        if uses:
            consumers[path.relative_to(COMPILER).as_posix()] = uses
    return {'dimensions': dimensions, 'contract_fields': structs, 'references': consumers,
            'v4_value_slots': ['capabilities.known', 'capabilities.flags', 'storage',
                               'modality.access', 'modality.keepalive', 'interval.hi',
                               'layout.size', 'layout.alignment', 'layout.repr_c',
                               'witness_bits', 'lifecycle.frozen', 'lifecycle.initialized_prefix'],
            'identity_keys': KEYS}


def render():
    return json.dumps(inventory(), indent=2, sort_keys=True) + '\n'


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--write', action='store_true')
    if parser.parse_args().write:
        BASELINE.write_bytes(render().encode())
    else:
        print(render(), end='')
