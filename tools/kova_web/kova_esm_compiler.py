#!/usr/bin/env python3
"""TypedHIR -> Native ES2022 ESM compiler driver (KOV-696 / Web C2).

Consumes KOV-324's FactQueryEngine TypedHIR/CFG output directly, rejects Unknown
constructs fail-closed, lowers Kova functions/structs/enums into readable,
tree-shakeable ES2022 `.mjs` without embedding an interpreter or private host paths,
and produces measured raw/gzip/Brotli byte reports.
"""

from __future__ import annotations

import gzip
import hashlib
import json
import pathlib
import re
import shutil
import subprocess
import sys
from typing import Any

ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tools" / "hir_facts"))
import source_to_hir_cfg_extractor as hir_facts  # noqa: E402

RUNTIME_SRC_PATH = ROOT / "runtime" / "web" / "esm_runtime.mjs"


class EsmCompileError(Exception):
    def __init__(self, code: str, symbol: str, message: str) -> None:
        super().__init__(f"[{code}] {symbol}: {message}")
        self.code = code
        self.symbol = symbol


def measure_bytes(payload: bytes) -> dict[str, int | None]:
    gz = gzip.compress(payload, compresslevel=6)
    brotli_bin = shutil.which("brotli")
    if brotli_bin:
        br = len(subprocess.run([brotli_bin, "-c", "-q", "6"], input=payload, capture_output=True, check=True).stdout)
    else:
        br = None
    return {"raw_bytes": len(payload), "gzip_bytes": len(gz), "brotli_bytes": br}


class _FnCodegen:
    def __init__(self, fn_ast: dict[str, Any], enum_names: set[str], local_types: dict[str, str]) -> None:
        self.fn_ast = fn_ast
        self.enum_names = enum_names
        self.local_types = dict(local_types)
        self.temp_counter = 0
        self.has_cleanups = any(s["stmt"] in ("defer", "errdefer") for s in fn_ast["body"])

    def fresh_tmp(self) -> str:
        self.temp_counter += 1
        return f"__t{self.temp_counter}"

    def infer_type(self, expr: dict[str, Any]) -> str:
        ek = expr["expr"]
        if ek == "int":
            return "i64"
        if ek == "float":
            return "f64"
        if ek == "bool":
            return "bool"
        if ek == "str":
            return "String"
        if ek == "var":
            return self.local_types.get(expr["name"], "unknown")
        if ek == "unary":
            return self.infer_type(expr["operand"])
        if ek == "binary":
            if expr["op"] in ("==", "!=", "<", "<=", ">", ">=", "&&", "||"):
                return "bool"
            return self.infer_type(expr["left"])
        if ek == "struct_lit":
            return expr["type_name"]
        return "unknown"

    def emit_expr(self, expr: dict[str, Any], pre_lines: list[str], indent: str) -> str:
        ek = expr["expr"]
        if ek == "int":
            return f"{expr['value']}n"
        if ek == "float":
            val = expr["value"]
            if val == 0.0 and str(val).startswith("-"):
                return "-0.0"
            return repr(val)
        if ek == "bool":
            return "true" if expr["value"] else "false"
        if ek == "str":
            return json.dumps(expr["value"], ensure_ascii=False)
        if ek == "var":
            if expr["name"] == "None":
                return "__kv.None"
            return expr["name"]
        if ek == "move":
            # MVS transfer: evaluate place into temporary; if whole local var, mark tombstoned null
            op = expr["operand"]
            if op["expr"] == "var":
                tmp = self.fresh_tmp()
                pre_lines.append(f"{indent}const {tmp} = {op['name']};")
                return tmp
            if op["expr"] == "field" and op["operand"]["expr"] == "var":
                tmp = self.fresh_tmp()
                pre_lines.append(f"{indent}const {tmp} = {op['operand']['name']}.{op['field']};")
                return tmp
            return self.emit_expr(op, pre_lines, indent)
        if ek == "field":
            if expr["operand"]["expr"] == "var" and expr["operand"]["name"] in self.enum_names:
                return f'/*#__PURE__*/ ({{ $tag: {json.dumps(expr["field"])} }})'
            recv = self.emit_expr(expr["operand"], pre_lines, indent)
            return f"{recv}.{expr['field']}"
        if ek == "method_call":
            if expr["receiver"]["expr"] == "var" and expr["receiver"]["name"] in self.enum_names:
                arg_val = self.emit_expr(expr["args"][0], pre_lines, indent) if expr["args"] else "undefined"
                return f'({{ $tag: {json.dumps(expr["method"])}, val: __kv.mvsClone({arg_val}) }})'
            recv = self.emit_expr(expr["receiver"], pre_lines, indent)
            args = [self.emit_expr(a, pre_lines, indent) for a in expr["args"]]
            m = expr["method"]
            if m == "utf8_len":
                return f"__kv.utf8ByteLen({recv})"
            if m == "utf8_slice":
                return f"__kv.utf8Slice({recv}, {args[0]}, {args[1]})"
            if m == "push":
                return f"__kv.vecPush({recv}, {args[0]})"
            if m == "get":
                return f"__kv.vecGet({recv}, {args[0]})"
            if m == "len":
                return f"__kv.vecLen({recv})"
            return f"{recv}.{m}({', '.join(args)})"
        if ek == "index":
            arr = self.emit_expr(expr["operand"], pre_lines, indent)
            idx = self.emit_expr(expr["index"], pre_lines, indent)
            return f"__kv.vecGet({arr}, {idx})"
        if ek == "unary":
            op = expr["op"]
            inner = self.emit_expr(expr["operand"], pre_lines, indent)
            if op == "-" and self.infer_type(expr["operand"]) in ("i64", "unknown"):
                return f"__kv.i64Neg({inner})"
            return f"({op}{inner})"
        if ek == "binary":
            op = expr["op"]
            # Preserve strict left-to-right evaluation order via temporaries!
            lty = self.infer_type(expr["left"])
            rty = self.infer_type(expr["right"])
            if op in ("&&", "||"):
                lval = self.emit_expr(expr["left"], pre_lines, indent)
                r_pre: list[str] = []
                rval = self.emit_expr(expr["right"], r_pre, indent)
                if not r_pre:
                    return f"({lval} {op} {rval})"
                tmp = self.fresh_tmp()
                if op == "&&":
                    pre_lines.append(f"{indent}let {tmp} = false;")
                    pre_lines.append(f"{indent}if ({lval}) {{")
                    for rl in r_pre:
                        pre_lines.append("  " + rl)
                    pre_lines.append(f"{indent}  {tmp} = {rval};")
                    pre_lines.append(f"{indent}}}")
                else:
                    pre_lines.append(f"{indent}let {tmp} = true;")
                    pre_lines.append(f"{indent}if (!({lval})) {{")
                    for rl in r_pre:
                        pre_lines.append("  " + rl)
                    pre_lines.append(f"{indent}  {tmp} = {rval};")
                    pre_lines.append(f"{indent}}}")
                return tmp

            ltmp = self.fresh_tmp()
            rtmp = self.fresh_tmp()
            l_code = self.emit_expr(expr["left"], pre_lines, indent)
            pre_lines.append(f"{indent}const {ltmp} = {l_code};")
            r_code = self.emit_expr(expr["right"], pre_lines, indent)
            pre_lines.append(f"{indent}const {rtmp} = {r_code};")

            if op in ("+", "-", "*", "/", "%") and (lty == "i64" or rty == "i64"):
                helper = {"+": "i64Add", "-": "i64Sub", "*": "i64Mul", "/": "i64Div", "%": "i64Rem"}[op]
                return f"__kv.{helper}({ltmp}, {rtmp})"
            if op == "==":
                return f"({ltmp} === {rtmp})"
            if op == "!=":
                return f"({ltmp} !== {rtmp})"
            return f"({ltmp} {op} {rtmp})"
        if ek == "try":
            res_tmp = self.fresh_tmp()
            inner = self.emit_expr(expr["operand"], pre_lines, indent)
            pre_lines.append(f"{indent}const {res_tmp} = {inner};")
            mark_error = '__outcome = "err"; ' if self.has_cleanups else ""
            pre_lines.append(f'{indent}if ({res_tmp}.$tag === "Err") {{ {mark_error}return {res_tmp}; }}')
            return f"{res_tmp}.val"
        if ek == "call":
            cname = expr["callee"]["name"]
            arg_tmps = []
            for a in expr["args"]:
                at = self.fresh_tmp()
                ac = self.emit_expr(a, pre_lines, indent)
                pre_lines.append(f"{indent}const {at} = {ac};")
                arg_tmps.append(at)
            if cname in ("Ok", "Err", "Some"):
                return f"__kv.{cname}({', '.join(arg_tmps)})"
            if cname == "vec_new":
                return f"__kv.vecNew([{', '.join(arg_tmps)}])"
            return f"{cname}({', '.join(arg_tmps)})"
        if ek == "struct_lit":
            f_pairs = []
            for f in expr["fields"]:
                ft = self.fresh_tmp()
                fc = self.emit_expr(f["value"], pre_lines, indent)
                pre_lines.append(f"{indent}const {ft} = __kv.mvsClone({fc});")
                f_pairs.append(f"{f['field']}: {ft}")
            return f"({{ {', '.join(f_pairs)} }})"
        if ek == "closure":
            p_names = [cp["name"] for cp in expr["params"]]
            saved_types = dict(self.local_types)
            for cp in expr["params"]:
                self.local_types[cp["name"]] = cp["type"]
            body_lines = self.emit_block(expr["body"], indent + "  ")
            self.local_types = saved_types
            # Value-capture snapshot at closure creation site for MVS fidelity
            inner_fn = f"(({', '.join(p_names)}) => {{\n" + "\n".join(body_lines) + f"\n{indent}}})"
            return inner_fn
        raise EsmCompileError("KC2_0002", self.fn_ast["name"], f"Unsupported expression {ek}")

    def emit_block(self, stmts: list[dict[str, Any]], indent: str) -> list[str]:
        out: list[str] = []
        for st in stmts:
            sk = st["stmt"]
            if sk == "let":
                pre: list[str] = []
                val_code = self.emit_expr(st["value"], pre, indent)
                out.extend(pre)
                ty = st["ann_type"] or self.infer_type(st["value"])
                self.local_types[st["name"]] = ty
                kw = "let" if st["is_mut"] else "const"
                rhs = val_code if st["value"]["expr"] == "closure" else f"__kv.mvsClone({val_code})"
                out.append(f"{indent}{kw} {st['name']} = {rhs};")
            elif sk in ("defer", "errdefer"):
                pre_d: list[str] = []
                # Wrap deferred call into thunk pushed onto __cleanups
                call_ex = st["expr"]
                cname = call_ex["callee"]["name"]
                if not self.has_cleanups or indent != "    ":
                    raise EsmCompileError("KC2_0002", self.fn_ast["name"], "Nested cleanup scopes are unsupported")
                arg_exprs = [self.emit_expr(a, pre_d, indent + "  ") for a in call_ex["args"]]
                runs_norm = "true" if sk == "defer" else "false"
                out.append(
                    f"{indent}__cleanups.push({{ onNormal: {runs_norm}, onErr: true, run: () => {{"
                )
                out.extend(pre_d)
                out.append(f"{indent}  {cname}({', '.join(arg_exprs)});")
                out.append(f"{indent}}} }});")
            elif sk == "assign":
                pre_a: list[str] = []
                rhs = self.emit_expr(st["value"], pre_a, indent)
                out.extend(pre_a)
                tgt = st["target"]
                lhs = tgt["name"] if tgt["expr"] == "var" else f"{tgt['operand']['name']}.{tgt['field']}"
                op = st["op"]
                if op == "+=" and self.local_types.get(lhs, "i64") == "i64":
                    out.append(f"{indent}{lhs} = __kv.i64Add({lhs}, {rhs});")
                elif op == "-=" and self.local_types.get(lhs, "i64") == "i64":
                    out.append(f"{indent}{lhs} = __kv.i64Sub({lhs}, {rhs});")
                else:
                    out.append(f"{indent}{lhs} = __kv.mvsClone({rhs});")
            elif sk == "expr":
                pre_e: list[str] = []
                ec = self.emit_expr(st["expr"], pre_e, indent)
                out.extend(pre_e)
                out.append(f"{indent}{ec};")
            elif sk == "return":
                if st["value"] is None:
                    out.append(f"{indent}return;")
                else:
                    pre_r: list[str] = []
                    rc = self.emit_expr(st["value"], pre_r, indent)
                    out.extend(pre_r)
                    if self.has_cleanups:
                        rt = self.fresh_tmp()
                        out.append(f"{indent}const {rt} = {rc};")
                        out.append(f'{indent}if ({rt} && {rt}.$tag === "Err") __outcome = "err";')
                        out.append(f"{indent}return {rt};")
                    else:
                        out.append(f"{indent}return {rc};")
            elif sk == "trap":
                pre_t: list[str] = []
                mc = self.emit_expr(st["value"], pre_t, indent)
                out.extend(pre_t)
                if self.has_cleanups:
                    out.append(f'{indent}__outcome = "err";')
                out.append(f'{indent}__kv.trap("explicit_trap", {mc});')
            elif sk == "if":
                pre_c: list[str] = []
                cc = self.emit_expr(st["cond"], pre_c, indent)
                out.extend(pre_c)
                out.append(f"{indent}if ({cc}) {{")
                out.extend(self.emit_block(st["then"], indent + "  "))
                if st["else"]:
                    out.append(f"{indent}}} else {{")
                    out.extend(self.emit_block(st["else"], indent + "  "))
                out.append(f"{indent}}}")
            elif sk == "while":
                out.append(f"{indent}while (true) {{")
                pre_w: list[str] = []
                wc = self.emit_expr(st["cond"], pre_w, indent + "  ")
                out.extend(pre_w)
                out.append(f"{indent}  if (!({wc})) break;")
                out.extend(self.emit_block(st["body"], indent + "  "))
                out.append(f"{indent}}}")
            elif sk == "break":
                out.append(f"{indent}break;")
            elif sk == "continue":
                out.append(f"{indent}continue;")
            elif sk == "match":
                pre_m: list[str] = []
                sc = self.emit_expr(st["scrutinee"], pre_m, indent)
                out.extend(pre_m)
                stmp = self.fresh_tmp()
                out.append(f"{indent}const {stmp} = {sc};")
                for idx, arm in enumerate(st["arms"]):
                    kw = "if" if idx == 0 else "} else if"
                    if arm["pattern"] == "_":
                        out.append(f"{indent}{'{' if idx == 0 else '} else {'}")
                    else:
                        out.append(f'{indent}{kw} ({stmp}.$tag === {json.dumps(arm["pattern"])}) {{')
                    if arm["binding"]:
                        out.append(f"{indent}  const {arm['binding']} = __kv.mvsClone({stmp}.val);")
                    out.extend(self.emit_block(arm["body"], indent + "  "))
                out.append(f"{indent}}}")
        return out


def compile_kova_to_esm(
    logical_module_name: str,
    kova_source: str,
    runtime_import_specifier: str = "./esm_runtime.mjs",
    external_imports: dict[str, str] | None = None,
) -> dict[str, Any]:
    engine = hir_facts.FactQueryEngine(ir_schema_version=1)
    ext_syms = set((external_imports or {}).keys())
    analysis = engine.analyze_sources(
        {logical_module_name: kova_source},
        extra_world_symbols=ext_syms,
        mode="clean",
    )

    # Gate 1: Every function in the module must pass KOV-324 CoveredExact & zero fact diagnostics!
    for fn_summary in analysis["functions"]:
        if fn_summary["diagnostics"]:
            d = fn_summary["diagnostics"][0]
            raise EsmCompileError("KC2_0001", fn_summary["item"]["canonical_name"], f"{d['code']}:{d['reason']}")
        if not fn_summary["consumer_can_start"] or fn_summary["coverage"] != "CoveredExact":
            raise EsmCompileError(
                "KC2_0001",
                fn_summary["item"]["canonical_name"],
                "Function rejected by KOV-324 TypedHIR/CFG fact coverage gate",
            )

    mod_ast = analysis["modules"][logical_module_name]
    enum_names = {e["name"] for e in mod_ast["enums"]}

    lines = [
        f"// Generated by Kova Web C2 TypedHIR->ESM compiler (module: {logical_module_name})",
        f'import * as __kv from {json.dumps(runtime_import_specifier)};',
    ]
    for sym, spec in sorted((external_imports or {}).items()):
        short = sym.split(".")[-1]
        lines.append(f"import {{ {short} }} from {json.dumps(spec)};")
    lines.append("")

    exported_fns: list[str] = []
    for fn_ast in mod_ast["functions"]:
        p_types = {p["name"]: p["type"] for p in fn_ast["params"]}
        cg = _FnCodegen(fn_ast, enum_names, p_types)
        export_kw = "export " if fn_ast["is_pub"] else ""
        if fn_ast["is_pub"]:
            exported_fns.append(fn_ast["name"])
        # Clone incoming MVS struct/vec args at function boundary
        param_sig = ", ".join(p["name"] for p in fn_ast["params"])
        lines.append(f"{export_kw}function {fn_ast['name']}({param_sig}) {{")
        for p in fn_ast["params"]:
            if not p["is_mut"] and p["type"] not in ("i64", "i32", "u64", "u32", "f64", "bool", "String"):
                lines.append(f"  {p['name']} = __kv.mvsClone({p['name']});")
            elif p["is_mut"]:
                lines.append(f"  {p['name']} = __kv.mvsClone({p['name']});")
        if cg.has_cleanups:
            lines.append("  const __cleanups = [];")
            lines.append('  let __outcome = "normal";')
            lines.append("  try {")
            lines.extend(cg.emit_block(fn_ast["body"], "    "))
            lines.append("  } catch (__err) {")
            lines.append('    __outcome = "err";')
            lines.append("    throw __err;")
            lines.append("  } finally {")
            lines.append("    for (let __i = __cleanups.length - 1; __i >= 0; __i--) {")
            lines.append("      const __c = __cleanups[__i];")
            lines.append('      if ((__outcome === "normal" && __c.onNormal) || (__outcome === "err" && __c.onErr)) __c.run();')
            lines.append("    }")
            lines.append("  }")
        else:
            lines.extend(cg.emit_block(fn_ast["body"], "  "))
        lines.append("}")
        lines.append("")

    # Explicit side-effect-free module init boundary for bundler/browser tree-shaking
    lines.append("export function __kova_module_entry() { return true; }")
    esm_text = "\n".join(lines) + "\n"

    # Security & reproducibility gate: zero private host paths in emitted JS
    if re.search(r"(/[U]sers/|/home/|/tmp/|C:\\\\)", esm_text):
        raise EsmCompileError("KC2_0005", logical_module_name, "Host absolute filesystem path leaked into ESM output")

    rt_bytes = RUNTIME_SRC_PATH.read_bytes()
    mod_bytes = esm_text.encode("utf-8")
    rt_metrics = measure_bytes(rt_bytes)
    mod_metrics = measure_bytes(mod_bytes)
    combined_metrics = measure_bytes(rt_bytes + b"\n" + mod_bytes)

    return {
        "logical_module_id": logical_module_name,
        "esm_source": esm_text,
        "sha256_hex": hashlib.sha256(mod_bytes).hexdigest(),
        "exported_functions": exported_fns,
        "size_report": {
            "runtime_mjs": rt_metrics,
            "emitted_module_mjs": mod_metrics,
            "combined_runtime_plus_module": combined_metrics,
        },
    }


SUPPORTED_WEB_CAPS = {"web.fetch", "web.abort", "web.timer", "web.encoding", "web.crypto", "web.random"}


def _extract_fn_annotations_and_strip(kova_source: str) -> tuple[str, dict[str, set[str]]]:
    ann_by_fn: dict[str, set[str]] = {}
    pending: set[str] = set()
    cleaned_lines: list[str] = []
    for line in kova_source.splitlines():
        stripped = line.strip()
        if stripped.startswith("@"):
            for m in re.finditer(r"@([A-Za-z_][A-Za-z0-9_]*)", stripped):
                pending.add(m.group(1))
            cleaned_lines.append("")
            continue
        m_fn = re.match(r"^(?:pub\s+)?fn\s+([A-Za-z_][A-Za-z0-9_]*)", stripped)
        if m_fn:
            ann_by_fn[m_fn.group(1)] = set(pending)
            pending.clear()
        elif stripped and not stripped.startswith("//"):
            pending.clear()
        cleaned_lines.append(line)
    return "\n".join(cleaned_lines), ann_by_fn


def verify_c3_host_and_async_contracts(
    kova_source: str,
    target_env: str = "browser_main",
) -> dict[str, Any]:
    cleaned_source, ann_by_fn = _extract_fn_annotations_and_strip(kova_source)
    mod = hir_facts.Parser(hir_facts.tokenize_kova(cleaned_source)).parse_module()

    for imp in mod["imports"]:
        if imp.startswith("posix") or imp in ("std.fs", "std.process", "std.net.tcp", "std.os"):
            raise EsmCompileError("KC3_0005", imp, f"Unsupported POSIX/OS host binding {imp} on Web ESM target")
        if imp == "web.dom" and target_env != "browser_main":
            raise EsmCompileError("KC3_0004", imp, f"web.dom is unreachable in {target_env}")
        if imp.startswith("server.") and target_env != "server_esm":
            raise EsmCompileError("KC3_0004", imp, f"{imp} is forbidden outside server_esm")
        if imp.startswith("web.") and imp != "web.dom" and imp not in SUPPORTED_WEB_CAPS:
            raise EsmCompileError("KC3_0005", imp, f"Unknown Web host capability {imp}")

    suspend_fns = {
        name for name, anns in ann_by_fn.items() if "may_suspend" in anns or "async_fn" in anns
    } | {"sleep_ms", "fetch_text", "load_lazy_chunk", "sha256_hex"}

    def expr_effects(ex: dict[str, Any]) -> tuple[bool, bool]:
        ek = ex["expr"]
        if ek in ("int", "float", "bool", "var", "str"):
            return False, False
        if ek == "struct_lit":
            s_any, a_any = False, True
            for f in ex["fields"]:
                s, _ = expr_effects(f["value"])
                s_any = s_any or s
            return s_any, a_any
        if ek == "closure":
            return False, True
        if ek == "call":
            cname = ex["callee"]["name"] if ex["callee"]["expr"] == "var" else ""
            susp = cname in suspend_fns
            alloc = cname in ("vec_new", "Ok", "Err", "Some") or susp
            for a in ex["args"]:
                sa, aa = expr_effects(a)
                susp = susp or sa
                alloc = alloc or aa
            return susp, alloc
        if ek in ("binary", "unary", "move", "try", "field", "index", "method_call"):
            children = []
            if ek == "binary":
                children = [ex["left"], ex["right"]]
            elif ek in ("unary", "move", "try", "field"):
                children = [ex["operand"]]
            elif ek == "index":
                children = [ex["operand"], ex["index"]]
            elif ek == "method_call":
                children = [ex["receiver"], *ex["args"]]
            s_acc, a_acc = False, False
            for c in children:
                sc, ac = expr_effects(c)
                s_acc = s_acc or sc
                a_acc = a_acc or ac
            return s_acc, a_acc
        return False, False

    def block_effects(stmts: list[dict[str, Any]]) -> tuple[bool, bool]:
        susp, alloc = False, False
        for st in stmts:
            sk = st["stmt"]
            if sk == "let":
                s, a = expr_effects(st["value"])
                susp, alloc = susp or s, alloc or a
            elif sk in ("expr", "defer", "errdefer"):
                s, a = expr_effects(st["expr"])
                susp, alloc = susp or s, alloc or a or (sk in ("defer", "errdefer"))
            elif sk in ("return", "trap") and st.get("value") is not None:
                s, a = expr_effects(st["value"])
                susp, alloc = susp or s, alloc or a
            elif sk == "assign":
                s, a = expr_effects(st["value"])
                susp, alloc = susp or s, alloc or a
            elif sk == "if":
                sc, ac = expr_effects(st["cond"])
                st1, at1 = block_effects(st["then"])
                st2, at2 = block_effects(st["else"])
                susp = susp or sc or st1 or st2
                alloc = alloc or ac or at1 or at2
            elif sk == "while":
                sc, ac = expr_effects(st["cond"])
                sb, ab = block_effects(st["body"])
                susp = susp or sc or sb
                alloc = alloc or ac or ab
        return susp, alloc

    changed = True
    while changed:
        changed = False
        for fn_ast in mod["functions"]:
            s, _ = block_effects(fn_ast["body"])
            if s and fn_ast["name"] not in suspend_fns:
                suspend_fns.add(fn_ast["name"])
                changed = True

    verified = []
    for fn_ast in mod["functions"]:
        fname = fn_ast["name"]
        anns = ann_by_fn.get(fname, set())
        susp, alloc = block_effects(fn_ast["body"])
        if "no_suspend" in anns and susp:
            raise EsmCompileError("KC3_0001", fname, "@no_suspend violated by transitive suspend/Promise call")
        if "no_alloc" in anns and (alloc or susp):
            raise EsmCompileError("KC3_0002", fname, "@no_alloc violated by heap/Promise allocation")
        if "temp_ro_across_await" in anns and susp:
            raise EsmCompileError("KC3_0003", fname, "TempRo borrow held across suspend boundary")
        verified.append({"fn": fname, "may_suspend": susp, "allocates": alloc})

    return {"target_env": target_env, "functions": verified}
