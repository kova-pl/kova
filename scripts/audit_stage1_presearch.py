#!/usr/bin/env python3
"""Audit W16 import reachability and production call sites from Stage-1 main."""

from collections import defaultdict, deque
from pathlib import Path
import re


ROOT = Path(__file__).resolve().parents[1]
STAGE1 = ROOT / "compiler"
ENTRY = STAGE1 / "keelc_s1.keel"
CENSUS = ("arg_governor", "compile_baseline", "dev_cache", "opt")
EXCLUDED_OPT = {"compiler_pgo_layout", "coro_cgu_unlock", "modal_escape", "outline_tape_dag", "target_layout"}

# Each row pairs an operation exported by a research module with its caller
# at the production boundary. The callback graph below traces each caller to
# main, while the import graph independently checks module resolution.
TARGETS = (
    ("dev_cache/blast_canary", "canary_should_sample_action", "host_artifact_cache_store", "hac_cached_wasm_chunk"),
    ("dev_cache/bundle_range_index", "r24_validate_member_slice", "host_artifact_cache_link", "hac_read_mirror_link"),
    ("dev_cache/cas_singleflight", "cas_singleflight_resolve", "host_artifact_cache_store", "hac_cached_wasm_chunk"),
    ("dev_cache/chunk_kview", "chunk_range_fits", "dev_cache/bundle_range_index", "r24_validate_member_slice"),
    ("dev_cache/feature_gate", "dev_cache_resolve_config", "dev_cache/pipeline_bridge", "pipeline_parse_cli_plan"),
    ("dev_cache/link_action_input", "link_action_key", "host_artifact_cache_link", "hac_closed_link_key"),
    ("dev_cache/pass_fingerprint", "plan_sema_action_key", "dev_cache/pipeline_bridge", "pipeline_frontend_pass_stamp"),
    ("dev_cache/ratchet_enforcer", "verify_declarations_against_ratchet_lock", "host_driver_tools", "host_cache_verify_wire_ratchet"),
    ("dev_cache/remote_cost_selector_kernel", "r23_read_range_or_recompute", "host_artifact_cache_link", "hac_read_mirror_link"),
    ("dev_cache/shm_zero_copy_comptime", "shm_comptime_file_payload", "host_frontend_cache_session", "hfc_read_cached_kir"),
    ("dev_cache/trust_domain_kernel", "r28_mirror_namespace", "host_artifact_cache_link", "hac_read_mirror_link"),
    ("dev_cache/wire_canonical", "wire_append_text_frame", "dev_cache/link_action_input", "link_action_key"),
    ("compile_baseline/c3_cas_quota_audit", "c3_audit_cas_inventory", "host_driver_tools", "host_cache_gc_audit"),
    ("compile_baseline/cgu_partition", "r20_assign_hash_bucket", "llvm_kir_types", "lkp_partition_cgus"),
    ("compile_baseline/s0_perf_baseline", "s0_compile_timing_json", "host_platform_timings", "host_finish_build_timings"),
)

IMPORT = re.compile(r"^import[ \t]+([\w.]*\w)", re.MULTILINE)
DECL = re.compile(r"^(?: {4})?(?:pub )?(?:unsafe )?fn (\w+)(?:\[[^\n]+?\])?\(", re.MULTILINE)
NON_CODE = re.compile(r'//[^\n]*|/\*.*?\*/|f?"(?:\\.|[^"\\])*"', re.DOTALL)
INTERPOLATION = re.compile(r"(?<!\{)\{([^{}]+)\}(?!\})")
TOKENS = re.compile(r"\b[a-zA-Z_]\w*\b")
BRACE = re.compile(r"[{}]")


def source(module):
    return STAGE1 / (module + ".keel")


def clean_code(text):
    def mask(match):
        token = match[0]
        if token.startswith('f"'):
            return " ".join(INTERPOLATION.findall(token))
        return "\n" * token.count("\n") + " "

    return NON_CODE.sub(mask, text)


def import_graph():
    graph = {}
    queue = deque([ENTRY])
    while queue:
        path = queue.popleft()
        if path in graph:
            continue
        graph[path] = set()
        for name in IMPORT.findall(path.read_text()):
            module = name.replace(".", "/") + ".keel"
            for parent in (path.parent, STAGE1, ROOT):
                candidate = parent / module
                if candidate.is_file():
                    if candidate.is_relative_to(STAGE1):
                        graph[path].add(candidate)
                        queue.append(candidate)
                    break
    return graph


def function_bodies(paths):
    bodies = defaultdict(list)
    for path in paths:
        code = clean_code(path.read_text())
        declarations = list(DECL.finditer(code))
        for i, declaration in enumerate(declarations):
            end = declarations[i + 1].start() if i + 1 < len(declarations) else len(code)
            depth = 0
            first = None
            for brace in BRACE.finditer(code, declaration.end(), end):
                if brace[0] == "{":
                    if first is None:
                        first = brace.end()
                    depth += 1
                else:
                    depth -= 1
                    if first is not None and depth == 0:
                        bodies[path, declaration[1]].append(code[first:brace.start()])
                        break
    return {name: "\n".join(text) for name, text in bodies.items()}


def traces_from_main(graph, bodies):
    by_name = defaultdict(set)
    for function in bodies:
        by_name[function[1]].add(function)
    root = (ENTRY, "main")
    seen = {root: None}
    queue = deque([root])
    while queue:
        caller = queue.popleft()
        path, _ = caller
        nearby = graph[path] | {path}
        for name in sorted(set(TOKENS.findall(bodies[caller]))):
            candidates = by_name.get(name, set())
            # Keel shares definitions across sibling files in the same
            # package. Prefer local/imported definitions where names collide.
            direct = {symbol for symbol in candidates if symbol[0] in nearby}
            for callee in sorted(direct or (candidates if len(candidates) == 1 else set())):
                if callee not in seen:
                    seen[callee] = caller
                    queue.append(callee)
    return seen


def audit():
    graph = import_graph()
    bodies = function_bodies(graph)
    traces = traces_from_main(graph, bodies)
    failures = []
    abi = source("target_abi")
    lower = source("llvm_lower_func")
    abi_reached = (
        abi in graph.get(lower, set())
        and (abi, "lil_foreign_declare") in traces
        and (abi, "lil_export") in traces
    )
    print(f"{'PASS' if abi_reached else 'FAIL'} target_abi: C import and export lowering")
    for module, entrypoint, caller_module, caller_name in TARGETS:
        callee = source(module), entrypoint
        caller = source(caller_module), caller_name
        if callee not in bodies or caller not in traces or not re.search(rf"\b{entrypoint}\s*\(", bodies[caller]):
            failures.append(module)
            print(f"FAIL {module} via {caller_name} -> {entrypoint}")
            continue
        chain = [entrypoint, caller_name]
        while traces[caller] is not None:
            caller = traces[caller]
            chain.append(caller[1])
        print(f"PASS {module}: {' -> '.join(reversed(chain))}")

    census = {path for folder in CENSUS for path in (STAGE1 / folder).glob("*.keel")}
    excluded = {source(f"opt/{name}") for name in EXCLUDED_OPT}
    missing = census - graph.keys() - excluded
    print(f"\nW16 live call sites: {len(TARGETS) - len(failures)}/{len(TARGETS)}")
    print(f"Research census import closure: {len(census & graph.keys())}/{len(census)}")
    for path in sorted(missing):
        print(f"Unreached census module: {path.relative_to(ROOT)}")
    lowering = set(STAGE1.glob("llvm_lower_*.keel"))
    missing_lowering = lowering - graph.keys()
    print(f"LLVM lowering import closure: {len(lowering & graph.keys())}/{len(lowering)}")
    for path in sorted(missing_lowering):
        print(f"Unreached LLVM lowering module: {path.relative_to(ROOT)}")
    other = set(STAGE1.rglob("*.keel")) - graph.keys() - census - lowering
    for path in sorted(other):
        print(f"Unreached source outside census: {path.relative_to(ROOT)}")
    return bool(failures or missing_lowering) or not abi_reached


if __name__ == "__main__":
    raise SystemExit(audit())
