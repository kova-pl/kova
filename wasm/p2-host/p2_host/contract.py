"""Resolve the pinned command and proxy worlds with the binding generator."""

from collections import defaultdict
from functools import cache
import sys

from . import REPO_ROOT


BINDGEN = REPO_ROOT / "wasm" / "wit-bindgen"
sys.path.insert(0, str(BINDGEN))
try:
    from wit_bindgen import load_registry
    from wit_bindgen.lowering import WorldPlan
    from wit_bindgen.model import TypeExpr
finally:
    sys.path.pop(0)


@cache
def contracts():
    registry = load_registry(BINDGEN / "wit")
    imports, exports, types = (defaultdict(dict) for _ in range(3))
    resources = {}
    for world in ("wasi:cli@0.2.0/command", "wasi:http@0.2.0/proxy"):
        plan = WorldPlan(registry, registry.resolve_world(world))
        for resource in plan.resources:
            resources[resource.named.name] = resource.type_id
        for direction in (plan.import_functions, plan.export_functions):
            for function in direction:
                name = function.wit_id.split("#", 1)[1]
                target = imports if function.direction == "import" else exports
                target[function.module][name] = function
        for interface in plan.import_interfaces:
            types[interface.component_id].update(registry.type_map(interface))
    return registry, dict(imports), dict(exports), dict(types), resources


def result_type(plan):
    if plan.is_constructor:
        return TypeExpr.named(plan.resource.name)
    return plan.function.result
