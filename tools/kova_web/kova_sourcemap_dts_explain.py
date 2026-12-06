#!/usr/bin/env python3
"""ECMA-426 SourceMap v3 (including minified VLQ remapping & cross-worktree canonical paths),
strict TypeScript .d.ts generator, and IR-backed Web compile explain report (KOV-700 / Web C6).
"""

from __future__ import annotations

import hashlib
import json
import pathlib
import re
import sys
from typing import Any

ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tools" / "kova_web"))
sys.path.insert(0, str(ROOT / "tools" / "hir_facts"))
import kova_esm_compiler as c2_c3  # noqa: E402
import source_to_hir_cfg_extractor as hir_facts  # noqa: E402

VLQ_CHARS = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/"
CHAR_TO_VLQ = {ch: idx for idx, ch in enumerate(VLQ_CHARS)}


def encode_vlq(value: int) -> str:
    vlq = ((-value) << 1) | 1 if value < 0 else (value << 1)
    out = []
    while True:
        digit = vlq & 0x1F
        vlq >>= 5
        if vlq > 0:
            digit |= 0x20
        out.append(VLQ_CHARS[digit])
        if vlq == 0:
            break
    return "".join(out)


def decode_vlq_segment(seg: str) -> list[int]:
    vals: list[int] = []
    idx = 0
    while idx < len(seg):
        shift = 0
        acc = 0
        while True:
            digit = CHAR_TO_VLQ[seg[idx]]
            idx += 1
            acc |= (digit & 0x1F) << shift
            shift += 5
            if not (digit & 0x20):
                break
        neg = bool(acc & 1)
        mag = acc >> 1
        vals.append(-mag if neg else mag)
    return vals


def resolve_generated_pos_in_sourcemap(smap: dict[str, Any], gen_line_1based: int, gen_col_0based: int) -> dict[str, Any]:
    """Standard ECMA-426 SourceMap v3 lookup resolving (line, col) -> canonical Kova file/line/name."""
    lines = smap["mappings"].split(";")
    src_idx = 0
    orig_line = 0
    orig_col = 0
    name_idx = 0
    best_match = None

    for l_idx, line_str in enumerate(lines):
        gen_col = 0
        if line_str:
            for seg in line_str.split(","):
                fields = decode_vlq_segment(seg)
                gen_col += fields[0]
                if len(fields) >= 4:
                    src_idx += fields[1]
                    orig_line += fields[2]
                    orig_col += fields[3]
                    has_name = len(fields) >= 5
                    if has_name:
                        name_idx += fields[4]
                    if (l_idx + 1) == gen_line_1based and gen_col <= gen_col_0based:
                        best_match = {
                            "source": smap["sourceRoot"] + smap["sources"][src_idx],
                            "kova_line_1based": orig_line + 1,
                            "kova_col_1based": orig_col + 1,
                            "symbol": smap["names"][name_idx] if has_name else None,
                        }
    if best_match is None:
        raise LookupError(f"No SourceMap mapping for {gen_line_1based}:{gen_col_0based}")
    return best_match


def _kova_type_to_ts(kova_ty: str) -> str:
    t = kova_ty.strip()
    if t in ("i64", "u64"):
        return "bigint"
    if t in ("i32", "u32", "u8", "f64", "f32"):
        return "number"
    if t == "bool":
        return "boolean"
    if t == "String":
        return "string"
    if t == "Bytes":
        return "Uint8Array"
    if t == "void":
        return "void"
    m_res = re.fullmatch(r"Result\[(.+),([^,\[\]]+)\]", t)
    if m_res:
        ok_t = _kova_type_to_ts(m_res.group(1))
        err_t = _kova_type_to_ts(m_res.group(2))
        return f"KovaResult<{ok_t}, {err_t}>"
    m_opt = re.fullmatch(r"Option\[(.+)\]", t)
    if m_opt:
        return f"KovaOption<{_kova_type_to_ts(m_opt.group(1))}>"
    m_vec = re.fullmatch(r"(?:Vec\[(.+)\]|\[](.+))", t)
    if m_vec:
        elem = m_vec.group(1) or m_vec.group(2)
        return f"ReadonlyArray<{_kova_type_to_ts(elem)}>"
    return t


def emit_dts_for_kova_module(kova_source: str) -> str:
    cleaned, ann_by_fn = c2_c3._extract_fn_annotations_and_strip(kova_source)
    mod = hir_facts.Parser(hir_facts.tokenize_kova(cleaned)).parse_module()

    lines = [
        "// Auto-generated strict TypeScript declarations for Kova Web ESM (KOV-700 / Web C6)",
        'export type KovaResult<T, E> = { readonly $tag: "Ok"; readonly val: T } | { readonly $tag: "Err"; readonly err: E };',
        'export type KovaOption<T> = { readonly $tag: "Some"; readonly val: T } | { readonly $tag: "None" };',
        "",
    ]

    for s in mod["structs"]:
        if not s["is_pub"]:
            continue
        lines.append(f"export interface {s['name']} {{")
        for f in s["fields"]:
            lines.append(f"  readonly {f['name']}: {_kova_type_to_ts(f['type'])};")
        lines.append("}")
        lines.append("")

    for e in mod["enums"]:
        if not e["is_pub"]:
            continue
        union_arms = []
        for v in e["variants"]:
            if v["payload_type"]:
                union_arms.append(f'{{ readonly $tag: "{v["name"]}"; readonly val: {_kova_type_to_ts(v["payload_type"])} }}')
            else:
                union_arms.append(f'{{ readonly $tag: "{v["name"]}" }}')
        lines.append(f"export type {e['name']} = {' | '.join(union_arms)};")
        lines.append("")

    for fn_ast in mod["functions"]:
        if not fn_ast["is_pub"]:
            continue
        anns = ann_by_fn.get(fn_ast["name"], set())
        is_async = "may_suspend" in anns or "async_fn" in anns
        params_ts = ", ".join(f"{p['name']}: {_kova_type_to_ts(p['type'])}" for p in fn_ast["params"])
        ret_ts = _kova_type_to_ts(fn_ast["return_type"])
        if is_async:
            ret_ts = f"Promise<{ret_ts}>"
        lines.append(f"export declare function {fn_ast['name']}({params_ts}): {ret_ts};")

    lines.append("export declare function __kova_module_entry(): boolean;")
    dts = "\n".join(lines) + "\n"
    if re.search(r"(/[U]sers/|/home/|/tmp/)", dts):
        raise ValueError("Host path leaked into .d.ts")
    return dts


def compile_with_sourcemap_and_minify(
    logical_rel_path: str,
    kova_source: str,
    worktree_abs_hint: str = "/tmp/worktree-ignored",
    sourcemap_policy: str = "linked_public",
    minify: bool = False,
) -> dict[str, Any]:
    """Compiles Kova -> ESM + ECMA-426 SourceMap v3 (normal or minified), stripping worktree paths."""
    # Note: worktree_abs_hint is intentionally ignored in public artifacts so any two worktrees
    # produce byte-identical SourceMap v3 and ESM outputs!
    _ = worktree_abs_hint
    canonical_rel = logical_rel_path.lstrip("/").replace("\\", "/")
    cleaned, _ = c2_c3._extract_fn_annotations_and_strip(kova_source)
    mod = hir_facts.Parser(hir_facts.tokenize_kova(cleaned)).parse_module()
    compiled = c2_c3.compile_kova_to_esm(canonical_rel, cleaned)

    esm_lines = compiled["esm_source"].splitlines()
    names = [fn["name"] for fn in mod["functions"]]
    name_to_idx = {n: i for i, n in enumerate(names)}

    # Map every generated function header and body line back to its Kova function & statement line!
    def _collect_stmt_lines(stmts: list[dict[str, Any]], out_lns: list[int]) -> None:
        for st in stmts:
            if "line" in st:
                out_lns.append(st["line"])
            for sub_key in ("then", "else", "body"):
                if isinstance(st.get(sub_key), list):
                    _collect_stmt_lines(st[sub_key], out_lns)
            for arm in st.get("arms", []):
                _collect_stmt_lines(arm.get("body", []), out_lns)

    fn_line_spans: dict[str, tuple[int, list[int]]] = {}
    for fn in mod["functions"]:
        stmt_lines: list[int] = []
        _collect_stmt_lines(fn["body"], stmt_lines)
        fn_line_spans[fn["name"]] = (fn["line"], stmt_lines or [fn["line"]])

    raw_line_anchors: list[tuple[int, int, int] | None] = []  # (kova_line_0based, kova_col_0based, name_idx)
    current_fn: str | None = None
    stmt_cursor = 0
    for line in esm_lines:
        m_decl = re.match(r"^(?:export\s+)?function\s+([A-Za-z_][A-Za-z0-9_]*)\(", line)
        if m_decl and m_decl.group(1) in fn_line_spans:
            current_fn = m_decl.group(1)
            stmt_cursor = 0
            fn_ln, _ = fn_line_spans[current_fn]
            raw_line_anchors.append((fn_ln - 1, 0, name_to_idx[current_fn]))
        elif line.startswith("}"):
            current_fn = None
            raw_line_anchors.append(None)
        elif current_fn is not None:
            fn_ln, s_lines = fn_line_spans[current_fn]
            mapped_ln = s_lines[min(len(s_lines) - 1, stmt_cursor)]
            if "if (" in line and stmt_cursor == 0:
                mapped_ln = s_lines[0]
            elif "__kv.trap(" in line and len(s_lines) > 1:
                mapped_ln = s_lines[1]
                stmt_cursor = 2
            elif "return " in line:
                mapped_ln = s_lines[-1]
            raw_line_anchors.append((mapped_ln - 1, 4, name_to_idx[current_fn]))
        else:
            raw_line_anchors.append(None)

    debug_id = hashlib.sha256((canonical_rel + "\0" + kova_source).encode("utf-8")).hexdigest()[:32]
    map_filename = pathlib.PurePosixPath(canonical_rel).with_suffix(".mjs.map").name

    if not minify:
        # Multi-line VLQ encoding
        prev_src = 0
        prev_orig_line = 0
        prev_orig_col = 0
        prev_name = 0
        vlq_lines = []
        for anchor in raw_line_anchors:
            if anchor is None:
                vlq_lines.append("")
                continue
            ol, oc, ni = anchor
            seg = (
                encode_vlq(0)
                + encode_vlq(0 - prev_src)
                + encode_vlq(ol - prev_orig_line)
                + encode_vlq(oc - prev_orig_col)
                + encode_vlq(ni - prev_name)
            )
            prev_orig_line, prev_orig_col, prev_name = ol, oc, ni
            vlq_lines.append(seg)
        final_js = "\n".join(esm_lines) + "\n"
        mappings_str = ";".join(vlq_lines)
    else:
        # Single-line minified output with exact column-offset VLQ segments!
        pieces = []
        col_cursor = 0
        prev_gen_col = 0
        prev_orig_line = 0
        prev_orig_col = 0
        prev_name = 0
        segs = []
        for line, anchor in zip(esm_lines, raw_line_anchors):
            stripped = line.strip()
            if not stripped or stripped.startswith("//"):
                continue
            if anchor is not None:
                ol, oc, ni = anchor
                segs.append(
                    encode_vlq(col_cursor - prev_gen_col)
                    + encode_vlq(0)
                    + encode_vlq(ol - prev_orig_line)
                    + encode_vlq(oc - prev_orig_col)
                    + encode_vlq(ni - prev_name)
                )
                prev_gen_col = col_cursor
                prev_orig_line, prev_orig_col, prev_name = ol, oc, ni
            chunk = stripped + " "
            pieces.append(chunk)
            col_cursor += len(chunk)
        final_js = "".join(pieces).strip() + "\n"
        mappings_str = ",".join(segs)

    smap = {
        "version": 3,
        "file": pathlib.PurePosixPath(canonical_rel).with_suffix(".min.mjs" if minify else ".mjs").name,
        "sourceRoot": "kova://workspace/",
        "sources": [canonical_rel],
        "sourcesContent": [kova_source] if sourcemap_policy != "private_detached" else [],
        "names": names,
        "mappings": mappings_str,
        "debugId": debug_id,
    }

    if sourcemap_policy == "linked_public":
        final_js += f"//# sourceMappingURL={map_filename}\n"
    elif sourcemap_policy == "inline_dev":
        import base64

        b64 = base64.b64encode(json.dumps(smap, separators=(",", ":")).encode("utf-8")).decode("ascii")
        final_js += f"//# sourceMappingURL=data:application/json;base64,{b64}\n"
    elif sourcemap_policy == "private_detached":
        # Public JS carries only opaque debugId comment, no sourceMappingURL or sourcesContent
        final_js += f"//# debugId={debug_id}\n"
    else:
        raise ValueError(f"Unknown sourcemap_policy: {sourcemap_policy}")

    return {"esm": final_js, "sourcemap": smap, "debug_id": debug_id}


def generate_web_compile_explain_report(
    build_id: str,
    route_id: str,
    module_inputs: list[dict[str, Any]],
) -> dict[str, Any]:
    """Generates machine-readable explain report strictly from IR/capability facts (never scanning comments/strings)."""
    report_modules = []
    first_screen_chain = [f"route:{route_id}"]

    for entry in module_inputs:
        logical_path = entry["logical_path"]
        src = entry["source"]
        reach = entry["reachability"]  # "client_first_screen" | "client_lazy_island" | "server_only"
        src_rev = hashlib.sha256(src.encode("utf-8")).hexdigest()

        # Analyze strictly through AST/TypedHIR + C3 capability gates (ignoring comments & string literals!)
        rejections: list[dict[str, str]] = []
        partition_target = "js-esm"
        partition_reason = "js_esm_light_interaction"
        req_gzip = 0

        if entry.get("ir_uses_simd128_or_heavy_linear_mem"):
            partition_target = "wasm32"
            partition_reason = "wasm32_simd128_or_linear_numeric_kernel"
            if reach == "client_first_screen" and not entry.get("explicit_eager_wasm_budget_approved"):
                rejections.append(
                    {
                        "code": "KC6_FIRST_SCREEN_WASM_BLOCKED",
                        "detail": "Heavy Wasm kernel cannot block initial first-screen HTML/light interaction without explicit budget",
                    }
                )

        target_env = "server_esm" if reach == "server_only" else "browser_main"
        try:
            c2_c3.verify_c3_host_and_async_contracts(src, target_env=target_env)
        except c2_c3.EsmCompileError as e:
            rejections.append({"code": e.code, "detail": str(e)})

        cleaned, _ = c2_c3._extract_fn_annotations_and_strip(src)
        try:
            comp = c2_c3.compile_kova_to_esm(logical_path, cleaned)
            req_gzip = comp["size_report"]["emitted_module_mjs"]["gzip_bytes"]
        except c2_c3.EsmCompileError as e:
            rejections.append({"code": e.code, "detail": str(e)})

        if reach == "client_first_screen" and not rejections:
            first_screen_chain.append(f"module:{logical_path}({partition_target},{req_gzip}B_gzip)")
        elif reach == "server_only":
            partition_reason = "server_only_loader_isolated_from_client_bundle"

        if rejections:
            partition_target = "rejected"
            partition_reason = "rejected_unsupported_capability"

        report_modules.append(
            {
                "module_id": entry["module_id"],
                "logical_path": logical_path,
                "source_revision_sha256": src_rev,
                "island_id": entry.get("island_id"),
                "handler_id": entry.get("handler_id"),
                "reachable_from_server": reach in ("server_only", "client_first_screen"),
                "reachable_from_client_first_screen": reach == "client_first_screen",
                "partition_target": partition_target,
                "partition_reason": partition_reason,
                "required_gzip_bytes": req_gzip,
                "rejections": rejections,
            }
        )

    out = {
        "schema_version": "kova-web-explain.v1",
        "build_id": build_id,
        "compiler_baseline_sha": "ffa00842cd1f8b085ea75c797a48b40ec6a33988",
        "route_id": route_id,
        "first_screen_chain": first_screen_chain,
        "modules": report_modules,
    }
    serialized = json.dumps(out, ensure_ascii=False)
    if re.search(r"(/[U]sers/|/home/|/tmp/|SECRET_KEY=)", serialized):
        raise ValueError("Secret or host path leaked into public explain report")
    return out
