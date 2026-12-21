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
    def __init__(
        self,
        fn_ast: dict[str, Any],
        enum_names: set[str],
        local_types: dict[str, str],
        struct_fields: dict[str, dict[str, str]] | None = None,
        fn_return_types: dict[str, str] | None = None,
        enum_variants_by_enum: dict[str, dict[str, str]] | None = None,
    ) -> None:
        self.fn_ast = fn_ast
        self.enum_names = enum_names
        self.local_types = dict(local_types)
        self.mutable_locals: set[str] = {
            p["name"] for p in fn_ast.get("params", []) if p.get("is_mut")
        }
        self.struct_fields = struct_fields or {}
        self.fn_return_types = fn_return_types or {}
        self.enum_variants_by_enum = enum_variants_by_enum or {}
        self.temp_counter = 0
        self.uses_vec_set = False
        self.uses_vec_at = False
        self.has_cleanups = any(s["stmt"] in ("defer", "errdefer") for s in fn_ast["body"])

    def fresh_tmp(self) -> str:
        self.temp_counter += 1
        return f"__t{self.temp_counter}"

    @staticmethod
    def _split_generic_args(arg_str: str) -> list[str]:
        parts: list[str] = []
        depth = 0
        start = 0
        for idx, ch in enumerate(arg_str):
            if ch in "[(<":
                depth += 1
            elif ch in "])>":
                depth = max(0, depth - 1)
            elif ch == "," and depth == 0:
                parts.append(arg_str[start:idx].strip())
                start = idx + 1
        tail = arg_str[start:].strip()
        if tail:
            parts.append(tail)
        return parts

    def _resolve_match_payload_type(self, scrut_ty: str, pattern: str) -> str:
        if scrut_ty.startswith("Result[") and scrut_ty.endswith("]"):
            args = self._split_generic_args(scrut_ty[7:-1])
            if pattern == "Ok" and len(args) >= 1:
                return args[0]
            if pattern == "Err" and len(args) >= 2:
                return args[1]
            return "unknown"
        if scrut_ty.startswith("Option[") and scrut_ty.endswith("]"):
            if pattern == "Some":
                return scrut_ty[7:-1].strip()
            return "unknown"
        if scrut_ty in self.enum_variants_by_enum:
            return self.enum_variants_by_enum[scrut_ty].get(pattern, "unknown")
        if scrut_ty == "unknown":
            matches = [vmap[pattern] for vmap in self.enum_variants_by_enum.values() if pattern in vmap]
            if len(matches) == 1:
                return matches[0]
        return "unknown"

    @staticmethod
    def _vec_elem_type(container_ty: str) -> str:
        if container_ty.startswith("[]"):
            return container_ty[2:]
        if container_ty.startswith("Vec[") and container_ty.endswith("]"):
            return container_ty[4:-1]
        return "unknown"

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
        if ek in ("unary", "move"):
            return self.infer_type(expr["operand"])
        if ek == "try":
            op_ty = self.infer_type(expr["operand"])
            if op_ty.startswith("Result[") and op_ty.endswith("]"):
                args = self._split_generic_args(op_ty[7:-1])
                if args:
                    return args[0]
            return "unknown"
        if ek == "binary":
            if expr["op"] in ("==", "!=", "<", "<=", ">", ">=", "&&", "||"):
                return "bool"
            lty = self.infer_type(expr["left"])
            return lty if lty != "unknown" else self.infer_type(expr["right"])
        if ek == "struct_lit":
            return expr["type_name"]
        if ek == "field":
            if expr["operand"]["expr"] == "var" and expr["operand"]["name"] in self.enum_names:
                return expr["operand"]["name"]
            recv_ty = self.infer_type(expr["operand"])
            return self.struct_fields.get(recv_ty, {}).get(expr["field"], "unknown")
        if ek == "index":
            return self._vec_elem_type(self.infer_type(expr["operand"]))
        if ek == "closure":
            p_sig = ",".join(cp["type"] for cp in expr["params"])
            return f"fn({p_sig})->{expr['return_type']}"
        if ek == "call":
            if expr["callee"]["expr"] == "var":
                cname = expr["callee"]["name"]
                if cname == "vec_new" and expr["args"]:
                    elem_ty = self.infer_type(expr["args"][0])
                    if elem_ty != "unknown":
                        return f"Vec[{elem_ty}]"
                if cname == "Ok" and expr["args"]:
                    return f"Result[{self.infer_type(expr['args'][0])},unknown]"
                if cname == "Err" and expr["args"]:
                    return f"Result[unknown,{self.infer_type(expr['args'][0])}]"
                if cname == "Some" and expr["args"]:
                    return f"Option[{self.infer_type(expr['args'][0])}]"
                if cname in self.fn_return_types:
                    return self.fn_return_types[cname]
                callee_ty = self.local_types.get(cname, "")
                if callee_ty.startswith("fn(") and "->" in callee_ty:
                    return callee_ty.split("->", 1)[1]
                return "unknown"
            return "unknown"
        if ek == "method_call":
            if expr["receiver"]["expr"] == "var" and expr["receiver"]["name"] in self.enum_names:
                return expr["receiver"]["name"]
            m = expr["method"]
            if m in ("utf8_len", "len"):
                return "i64"
            if m == "utf8_slice":
                return "String"
            if m == "get":
                return self._vec_elem_type(self.infer_type(expr["receiver"]))
            return "unknown"
        return "unknown"

    def _validate_mutable_place(self, tgt: dict[str, Any]) -> str:
        ek = tgt["expr"]
        if ek == "var":
            vname = tgt["name"]
            if vname == "None" or vname in self.enum_names:
                raise EsmCompileError("KC2_0002", self.fn_ast["name"], f"Invalid assignment target {vname}")
            if vname not in self.mutable_locals:
                raise EsmCompileError("KC2_0002", self.fn_ast["name"], f"Cannot assign to immutable binding {vname}")
            return vname
        if ek == "field":
            if tgt["operand"]["expr"] == "var" and tgt["operand"]["name"] in self.enum_names:
                raise EsmCompileError("KC2_0002", self.fn_ast["name"], "Cannot assign to enum variant")
            return self._validate_mutable_place(tgt["operand"])
        if ek == "index":
            container_ty = self.infer_type(tgt["operand"])
            if not (container_ty.startswith("Vec[") and container_ty.endswith("]")):
                raise EsmCompileError(
                    "KC2_0002",
                    self.fn_ast["name"],
                    f"Cannot index-assign into non-Vec container of type {container_ty}",
                )
            return self._validate_mutable_place(tgt["operand"])
        raise EsmCompileError("KC2_0002", self.fn_ast["name"], f"Cannot assign through non-place expression {ek}")

    def _emit_place_container(self, expr: dict[str, Any], pre_lines: list[str], indent: str) -> str:
        ek = expr["expr"]
        if ek == "var":
            vname = expr["name"]
            if vname == "None" or vname in self.enum_names:
                raise EsmCompileError("KC2_0002", self.fn_ast["name"], f"Cannot assign through non-place {vname}")
            tmp = self.fresh_tmp()
            pre_lines.append(f"{indent}const {tmp} = {vname};")
            return tmp
        if ek == "field":
            if expr["operand"]["expr"] == "var" and expr["operand"]["name"] in self.enum_names:
                raise EsmCompileError("KC2_0002", self.fn_ast["name"], "Cannot assign through enum variant")
            base = self._emit_place_container(expr["operand"], pre_lines, indent)
            tmp = self.fresh_tmp()
            pre_lines.append(f"{indent}const {tmp} = {base}.{expr['field']};")
            return tmp
        if ek == "index":
            container_ty = self.infer_type(expr["operand"])
            if not (container_ty.startswith("Vec[") and container_ty.endswith("]")):
                raise EsmCompileError(
                    "KC2_0002",
                    self.fn_ast["name"],
                    f"Cannot index-assign into non-Vec container of type {container_ty}",
                )
            arr = self._emit_place_container(expr["operand"], pre_lines, indent)
            idx_code = self.emit_expr(expr["index"], pre_lines, indent)
            idx_tmp = self.fresh_tmp()
            pre_lines.append(f"{indent}const {idx_tmp} = {idx_code};")
            elem_tmp = self.fresh_tmp()
            self.uses_vec_at = True
            pre_lines.append(f"{indent}const {elem_tmp} = __kvVecAt({arr}, {idx_tmp});")
            return elem_tmp
        raise EsmCompileError("KC2_0002", self.fn_ast["name"], f"Cannot lower assignment receiver {ek}")

    def _emit_compound_rhs(self, op: str, cur_expr: str, rhs_expr: str, lhs_ty: str, rhs_ty: str) -> str:
        eff_ty = lhs_ty if lhs_ty != "unknown" else rhs_ty
        if eff_ty == "i64":
            helper = {
                "+=": "i64Add",
                "-=": "i64Sub",
                "*=": "i64Mul",
                "/=": "i64Div",
                "%=": "i64Rem",
            }[op]
            return f"__kv.{helper}({cur_expr}, {rhs_expr})"
        if eff_ty == "f64":
            return f"({cur_expr} {op[0]} {rhs_expr})"
        if eff_ty == "u64":
            if op == "+=":
                return f"__kv.u64Add({cur_expr}, {rhs_expr})"
            if op == "-=":
                return f"__kv.u64Sub({cur_expr}, {rhs_expr})"
            raise EsmCompileError("KC2_0002", self.fn_ast["name"], f"Unsupported compound assignment {op} for type u64")
        raise EsmCompileError("KC2_0002", self.fn_ast["name"], f"Unsupported compound assignment {op} for type {eff_ty}")

    def _emit_assign(self, st: dict[str, Any], out: list[str], indent: str) -> None:
        op = st["op"]
        if op not in ("=", "+=", "-=", "*=", "/=", "%="):
            raise EsmCompileError("KC2_0002", self.fn_ast["name"], f"Unsupported assignment operator {op}")
        tgt = st["target"]
        tk = tgt["expr"]
        self._validate_mutable_place(tgt)
        lhs_ty = self.infer_type(tgt)
        rhs_ty = self.infer_type(st["value"])
        pre: list[str] = []

        if tk == "var":
            vname = tgt["name"]
            if op == "=":
                rhs_code = self.emit_expr(st["value"], pre, indent)
                out.extend(pre)
                out.append(f"{indent}{vname} = __kv.mvsClone({rhs_code});")
            else:
                cur_tmp = self.fresh_tmp()
                pre.append(f"{indent}const {cur_tmp} = {vname};")
                rhs_code = self.emit_expr(st["value"], pre, indent)
                out.extend(pre)
                rhs_tmp = self.fresh_tmp()
                out.append(f"{indent}const {rhs_tmp} = {rhs_code};")
                combined = self._emit_compound_rhs(op, cur_tmp, rhs_tmp, lhs_ty, rhs_ty)
                out.append(f"{indent}{vname} = {combined};")
            return

        if tk == "field":
            base = self._emit_place_container(tgt["operand"], pre, indent)
            field = tgt["field"]
            if op == "=":
                rhs_code = self.emit_expr(st["value"], pre, indent)
                out.extend(pre)
                out.append(f"{indent}{base}.{field} = __kv.mvsClone({rhs_code});")
            else:
                cur_tmp = self.fresh_tmp()
                pre.append(f"{indent}const {cur_tmp} = {base}.{field};")
                rhs_code = self.emit_expr(st["value"], pre, indent)
                out.extend(pre)
                rhs_tmp = self.fresh_tmp()
                out.append(f"{indent}const {rhs_tmp} = {rhs_code};")
                combined = self._emit_compound_rhs(op, cur_tmp, rhs_tmp, lhs_ty, rhs_ty)
                out.append(f"{indent}{base}.{field} = {combined};")
            return

        if tk == "index":
            arr = self._emit_place_container(tgt["operand"], pre, indent)
            idx_code = self.emit_expr(tgt["index"], pre, indent)
            idx_tmp = self.fresh_tmp()
            pre.append(f"{indent}const {idx_tmp} = {idx_code};")
            cur_tmp = ""
            if op != "=":
                self.uses_vec_at = True
                cur_tmp = self.fresh_tmp()
                pre.append(f"{indent}const {cur_tmp} = __kvVecAt({arr}, {idx_tmp});")
            rhs_code = self.emit_expr(st["value"], pre, indent)
            out.extend(pre)
            rhs_tmp = self.fresh_tmp()
            out.append(f"{indent}const {rhs_tmp} = {rhs_code};")
            self.uses_vec_set = True
            if op == "=":
                out.append(f"{indent}__kvVecSet({arr}, {idx_tmp}, {rhs_tmp});")
            else:
                combined = self._emit_compound_rhs(op, cur_tmp, rhs_tmp, lhs_ty, rhs_ty)
                out.append(f"{indent}__kvVecSet({arr}, {idx_tmp}, {combined});")
            return

        raise EsmCompileError("KC2_0002", self.fn_ast["name"], f"Unsupported assignment target {tk}")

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
            saved_muts = set(self.mutable_locals)
            for cp in expr["params"]:
                self.local_types[cp["name"]] = cp["type"]
                self.mutable_locals.discard(cp["name"])
            body_lines = self.emit_block(expr["body"], indent + "  ")
            self.local_types = saved_types
            self.mutable_locals = saved_muts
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
                if st["is_mut"]:
                    self.mutable_locals.add(st["name"])
                else:
                    self.mutable_locals.discard(st["name"])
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
                self._emit_assign(st, out, indent)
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
                saved_types = dict(self.local_types)
                saved_muts = set(self.mutable_locals)
                out.extend(self.emit_block(st["then"], indent + "  "))
                self.local_types = saved_types
                self.mutable_locals = saved_muts
                if st["else"]:
                    out.append(f"{indent}}} else {{")
                    saved_types = dict(self.local_types)
                    saved_muts = set(self.mutable_locals)
                    out.extend(self.emit_block(st["else"], indent + "  "))
                    self.local_types = saved_types
                    self.mutable_locals = saved_muts
                out.append(f"{indent}}}")
            elif sk == "while":
                out.append(f"{indent}while (true) {{")
                pre_w: list[str] = []
                wc = self.emit_expr(st["cond"], pre_w, indent + "  ")
                out.extend(pre_w)
                out.append(f"{indent}  if (!({wc})) break;")
                saved_types = dict(self.local_types)
                saved_muts = set(self.mutable_locals)
                out.extend(self.emit_block(st["body"], indent + "  "))
                self.local_types = saved_types
                self.mutable_locals = saved_muts
                out.append(f"{indent}}}")
            elif sk == "break":
                out.append(f"{indent}break;")
            elif sk == "continue":
                out.append(f"{indent}continue;")
            elif sk == "match":
                pre_m: list[str] = []
                scrut_ty = self.infer_type(st["scrutinee"])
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
                    saved_types = dict(self.local_types)
                    saved_muts = set(self.mutable_locals)
                    if arm["binding"]:
                        payload_prop = "err" if arm["pattern"] == "Err" else "val"
                        out.append(f"{indent}  const {arm['binding']} = __kv.mvsClone({stmp}.{payload_prop});")
                        self.local_types[arm["binding"]] = self._resolve_match_payload_type(scrut_ty, arm["pattern"])
                        self.mutable_locals.discard(arm["binding"])
                    out.extend(self.emit_block(arm["body"], indent + "  "))
                    self.local_types = saved_types
                    self.mutable_locals = saved_muts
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
    try:
        analysis = engine.analyze_sources(
            {logical_module_name: kova_source},
            extra_world_symbols=ext_syms,
            mode="clean",
        )
    except SyntaxError as exc:
        raise EsmCompileError("KC2_0001", logical_module_name, f"Syntax error: {exc}") from exc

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
    struct_fields = {
        s["name"]: {f["name"]: f["type"] for f in s["fields"]}
        for s in mod_ast["structs"]
    }
    fn_return_types = {f["name"]: f["return_type"] for f in mod_ast["functions"]}
    enum_variants_by_enum: dict[str, dict[str, str]] = {}
    for e in mod_ast["enums"]:
        vmap: dict[str, str] = {}
        for v in e["variants"]:
            if v.get("payload_type"):
                vmap[v["name"]] = v["payload_type"]
        enum_variants_by_enum[e["name"]] = vmap

    lines = [
        f"// Generated by Kova Web C2 TypedHIR->ESM compiler (module: {logical_module_name})",
        f'import * as __kv from {json.dumps(runtime_import_specifier)};',
    ]
    for sym, spec in sorted((external_imports or {}).items()):
        short = sym.split(".")[-1]
        lines.append(f"import {{ {short} }} from {json.dumps(spec)};")
    lines.append("")

    exported_fns: list[str] = []
    fn_lines: list[str] = []
    needs_vec_at = False
    needs_vec_set = False
    for fn_ast in mod_ast["functions"]:
        p_types = {p["name"]: p["type"] for p in fn_ast["params"]}
        cg = _FnCodegen(
            fn_ast,
            enum_names,
            p_types,
            struct_fields=struct_fields,
            fn_return_types=fn_return_types,
            enum_variants_by_enum=enum_variants_by_enum,
        )
        export_kw = "export " if fn_ast["is_pub"] else ""
        if fn_ast["is_pub"]:
            exported_fns.append(fn_ast["name"])
        # Clone incoming MVS struct/vec args at function boundary
        param_sig = ", ".join(p["name"] for p in fn_ast["params"])
        fn_lines.append(f"{export_kw}function {fn_ast['name']}({param_sig}) {{")
        for p in fn_ast["params"]:
            if not p["is_mut"] and p["type"] not in ("i64", "i32", "u64", "u32", "f64", "bool", "String"):
                fn_lines.append(f"  {p['name']} = __kv.mvsClone({p['name']});")
            elif p["is_mut"]:
                fn_lines.append(f"  {p['name']} = __kv.mvsClone({p['name']});")
        if cg.has_cleanups:
            fn_lines.append("  const __cleanups = [];")
            fn_lines.append('  let __outcome = "normal";')
            fn_lines.append("  try {")
            fn_lines.extend(cg.emit_block(fn_ast["body"], "    "))
            fn_lines.append("  } catch (__err) {")
            fn_lines.append('    __outcome = "err";')
            fn_lines.append("    throw __err;")
            fn_lines.append("  } finally {")
            fn_lines.append("    for (let __i = __cleanups.length - 1; __i >= 0; __i--) {")
            fn_lines.append("      const __c = __cleanups[__i];")
            fn_lines.append('      if ((__outcome === "normal" && __c.onNormal) || (__outcome === "err" && __c.onErr)) __c.run();')
            fn_lines.append("    }")
            fn_lines.append("  }")
        else:
            fn_lines.extend(cg.emit_block(fn_ast["body"], "  "))
        fn_lines.append("}")
        fn_lines.append("")
        needs_vec_at = needs_vec_at or cg.uses_vec_at
        needs_vec_set = needs_vec_set or cg.uses_vec_set

    if needs_vec_at:
        lines.extend([
            "function __kvVecAt(vec, idxBig) {",
            "  const __i = Number(idxBig);",
            "  if (!Array.isArray(vec) || !Number.isSafeInteger(__i) || __i < 0 || __i >= vec.length) {",
            '    __kv.trap("index_out_of_bounds");',
            "  }",
            "  return vec[__i];",
            "}",
            "",
        ])
    if needs_vec_set:
        lines.extend([
            "function __kvVecSet(vec, idxBig, val) {",
            "  const __i = Number(idxBig);",
            "  if (!Array.isArray(vec) || !Number.isSafeInteger(__i) || __i < 0 || __i >= vec.length) {",
            '    __kv.trap("index_out_of_bounds");',
            "  }",
            "  vec[__i] = __kv.mvsClone(val);",
            "}",
            "",
        ])
    lines.extend(fn_lines)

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


_ANN_PREFIX_RE = re.compile(r"^@([A-Za-z_][A-Za-z0-9_]*)(?:\([^)]*\))?\s*")


def _extract_fn_annotations_and_strip(kova_source: str) -> tuple[str, dict[str, set[str]]]:
    ann_by_fn: dict[str, set[str]] = {}
    pending: set[str] = set()
    cleaned_lines: list[str] = []
    for line in kova_source.splitlines():
        stripped = line.strip()
        rest = stripped
        found_ann = False
        while True:
            m_ann = _ANN_PREFIX_RE.match(rest)
            if not m_ann:
                break
            found_ann = True
            pending.add(m_ann.group(1))
            rest = rest[m_ann.end():]
        if found_ann and not rest:
            cleaned_lines.append("")
            continue
        effective = rest if found_ann else stripped
        m_fn = re.match(r"^(?:pub\s+)?fn\s+([A-Za-z_][A-Za-z0-9_]*)", effective)
        if m_fn:
            ann_by_fn[m_fn.group(1)] = set(pending)
            pending.clear()
        elif effective and not effective.startswith("//"):
            pending.clear()
        cleaned_lines.append(rest if found_ann else line)
    return "\n".join(cleaned_lines), ann_by_fn


def verify_c3_host_and_async_contracts(
    kova_source: str,
    target_env: str = "browser_main",
) -> dict[str, Any]:
    cleaned_source, ann_by_fn = _extract_fn_annotations_and_strip(kova_source)
    try:
        mod = hir_facts.Parser(hir_facts.tokenize_kova(cleaned_source)).parse_module()
    except SyntaxError as exc:
        raise EsmCompileError("KC2_0001", target_env, f"Syntax error: {exc}") from exc

    for imp in mod["imports"]:
        if imp.startswith("posix") or imp in ("std.fs", "std.process", "std.net.tcp", "std.os"):
            raise EsmCompileError("KC3_0005", imp, f"Unsupported POSIX/OS host binding {imp} on Web ESM target")
        if imp == "web.dom" and target_env != "browser_main":
            raise EsmCompileError("KC3_0004", imp, f"web.dom is unreachable in {target_env}")
        if imp.startswith("server.") and target_env != "server_esm":
            raise EsmCompileError("KC3_0004", imp, f"{imp} is forbidden outside server_esm")
        if imp.startswith("web.") and imp != "web.dom" and imp not in SUPPORTED_WEB_CAPS:
            raise EsmCompileError("KC3_0005", imp, f"Unknown Web host capability {imp}")

    enum_names = {e["name"] for e in mod["enums"]}
    module_fn_names = {f["name"] for f in mod["functions"]}
    suspend_fns = {
        name for name, anns in ann_by_fn.items() if "may_suspend" in anns or "async_fn" in anns
    } | {"sleep_ms", "fetch_text", "load_lazy_chunk", "sha256_hex"}
    alloc_fns = set(suspend_fns) | {"vec_new", "Ok", "Err", "Some"}

    def closure_body_effects(
        closure_ex: dict[str, Any],
        local_vars: set[str],
        local_closure_suspend: dict[str, bool],
        local_closure_alloc: dict[str, bool],
    ) -> tuple[bool, bool]:
        c_vars = set(local_vars) | {cp["name"] for cp in closure_ex["params"]}
        c_susp = {k: v for k, v in local_closure_suspend.items() if k not in {cp["name"] for cp in closure_ex["params"]}}
        c_alloc = {k: v for k, v in local_closure_alloc.items() if k not in {cp["name"] for cp in closure_ex["params"]}}
        return block_effects(closure_ex["body"], c_vars, c_susp, c_alloc)

    def expr_effects(
        ex: dict[str, Any],
        local_vars: set[str],
        local_closure_suspend: dict[str, bool],
        local_closure_alloc: dict[str, bool],
    ) -> tuple[bool, bool]:
        ek = ex["expr"]
        if ek in ("int", "float", "bool", "var", "str"):
            return False, False
        if ek == "struct_lit":
            s_any, a_any = False, True
            for f in ex["fields"]:
                s, _ = expr_effects(f["value"], local_vars, local_closure_suspend, local_closure_alloc)
                s_any = s_any or s
            return s_any, a_any
        if ek == "closure":
            # Creating a closure allocates; its body is analyzed for soundness when bound/invoked.
            closure_body_effects(ex, local_vars, local_closure_suspend, local_closure_alloc)
            return False, True
        if ek == "call":
            callee = ex["callee"]
            cs_eval, ca_eval = expr_effects(callee, local_vars, local_closure_suspend, local_closure_alloc)
            susp = cs_eval
            alloc = ca_eval
            if callee["expr"] == "closure":
                bs, ba = closure_body_effects(callee, local_vars, local_closure_suspend, local_closure_alloc)
                susp = susp or bs
                alloc = alloc or ba or True
            elif callee["expr"] == "var":
                cname = callee["name"]
                if cname in local_closure_suspend:
                    cs = local_closure_suspend[cname]
                    ca = local_closure_alloc.get(cname, False)
                    susp = susp or cs
                    alloc = alloc or ca or cs
                elif cname in local_vars:
                    # Indirect call through function parameter or unknown local -> fail-closed
                    susp = True
                    alloc = True
                elif cname in suspend_fns:
                    susp = True
                    alloc = True
                elif cname in alloc_fns:
                    alloc = True
                elif cname in module_fn_names:
                    pass
                else:
                    # Unknown external callable -> fail-closed
                    susp = True
                    alloc = True
            else:
                # Indirect call on expression result (e.g. get_cb()()) -> fail-closed
                susp = True
                alloc = True
            for a in ex["args"]:
                sa, aa = expr_effects(a, local_vars, local_closure_suspend, local_closure_alloc)
                susp = susp or sa
                alloc = alloc or aa
            return susp, alloc or susp
        if ek in ("binary", "unary", "move", "try", "field", "index", "method_call"):
            children = []
            s_acc, a_acc = False, False
            if ek == "binary":
                children = [ex["left"], ex["right"]]
            elif ek in ("unary", "move", "try"):
                children = [ex["operand"]]
            elif ek == "field":
                children = [ex["operand"]]
                if ex["operand"]["expr"] == "var" and ex["operand"]["name"] in enum_names:
                    a_acc = True
            elif ek == "index":
                children = [ex["operand"], ex["index"]]
            elif ek == "method_call":
                children = [ex["receiver"], *ex["args"]]
                if ex["receiver"]["expr"] == "var" and ex["receiver"]["name"] in enum_names:
                    a_acc = True
                if ex["method"] in ("push", "utf8_slice", "get"):
                    a_acc = True
            for c in children:
                sc, ac = expr_effects(c, local_vars, local_closure_suspend, local_closure_alloc)
                s_acc = s_acc or sc
                a_acc = a_acc or ac
            return s_acc, a_acc
        return False, False

    def _merge_branch_closures(
        outer_susp: dict[str, bool],
        outer_alloc: dict[str, bool],
        branch_susp: dict[str, bool],
        branch_alloc: dict[str, bool],
    ) -> None:
        for k in list(outer_susp.keys()):
            if k not in branch_susp:
                outer_susp.pop(k, None)
                outer_alloc.pop(k, None)
            else:
                outer_susp[k] = outer_susp[k] or branch_susp[k]
                outer_alloc[k] = outer_alloc.get(k, False) or branch_alloc.get(k, False)

    def block_effects(
        stmts: list[dict[str, Any]],
        local_vars: set[str],
        local_closure_suspend: dict[str, bool],
        local_closure_alloc: dict[str, bool],
    ) -> tuple[bool, bool]:
        susp, alloc = False, False
        for st in stmts:
            sk = st["stmt"]
            if sk == "let":
                s, a = expr_effects(st["value"], local_vars, local_closure_suspend, local_closure_alloc)
                susp, alloc = susp or s, alloc or a
                vname = st["name"]
                local_vars.add(vname)
                if st["value"]["expr"] == "closure":
                    cs, ca = closure_body_effects(st["value"], local_vars, local_closure_suspend, local_closure_alloc)
                    local_closure_suspend[vname] = cs
                    local_closure_alloc[vname] = ca
                else:
                    local_closure_suspend.pop(vname, None)
                    local_closure_alloc.pop(vname, None)
            elif sk in ("expr", "defer", "errdefer"):
                s, a = expr_effects(st["expr"], local_vars, local_closure_suspend, local_closure_alloc)
                susp, alloc = susp or s, alloc or a or (sk in ("defer", "errdefer"))
            elif sk in ("return", "trap") and st.get("value") is not None:
                s, a = expr_effects(st["value"], local_vars, local_closure_suspend, local_closure_alloc)
                susp, alloc = susp or s, alloc or a
            elif sk == "assign":
                st_s, st_a = expr_effects(st["target"], local_vars, local_closure_suspend, local_closure_alloc)
                sv, av = expr_effects(st["value"], local_vars, local_closure_suspend, local_closure_alloc)
                susp = susp or st_s or sv
                alloc = alloc or st_a or av
                if st["target"]["expr"] == "var":
                    vname = st["target"]["name"]
                    if st["value"]["expr"] == "closure":
                        cs, ca = closure_body_effects(st["value"], local_vars, local_closure_suspend, local_closure_alloc)
                        local_closure_suspend[vname] = cs
                        local_closure_alloc[vname] = ca
                    else:
                        local_closure_suspend.pop(vname, None)
                        local_closure_alloc.pop(vname, None)
            elif sk == "if":
                sc, ac = expr_effects(st["cond"], local_vars, local_closure_suspend, local_closure_alloc)
                t_vars, t_susp, t_alloc = set(local_vars), dict(local_closure_suspend), dict(local_closure_alloc)
                e_vars, e_susp, e_alloc = set(local_vars), dict(local_closure_suspend), dict(local_closure_alloc)
                st1, at1 = block_effects(st["then"], t_vars, t_susp, t_alloc)
                st2, at2 = block_effects(st["else"], e_vars, e_susp, e_alloc)
                _merge_branch_closures(local_closure_suspend, local_closure_alloc, t_susp, t_alloc)
                _merge_branch_closures(local_closure_suspend, local_closure_alloc, e_susp, e_alloc)
                susp = susp or sc or st1 or st2
                alloc = alloc or ac or at1 or at2
            elif sk == "while":
                sc, ac = expr_effects(st["cond"], local_vars, local_closure_suspend, local_closure_alloc)
                b_vars, b_susp, b_alloc = set(local_vars), dict(local_closure_suspend), dict(local_closure_alloc)
                sb, ab = block_effects(st["body"], b_vars, b_susp, b_alloc)
                _merge_branch_closures(local_closure_suspend, local_closure_alloc, b_susp, b_alloc)
                susp = susp or sc or sb
                alloc = alloc or ac or ab
            elif sk == "match":
                sm, am = expr_effects(st["scrutinee"], local_vars, local_closure_suspend, local_closure_alloc)
                susp = susp or sm
                alloc = alloc or am
                for arm in st["arms"]:
                    a_vars = set(local_vars)
                    a_susp = dict(local_closure_suspend)
                    a_alloc = dict(local_closure_alloc)
                    if arm["binding"]:
                        a_vars.add(arm["binding"])
                        a_susp.pop(arm["binding"], None)
                        a_alloc.pop(arm["binding"], None)
                    sa, aa = block_effects(arm["body"], a_vars, a_susp, a_alloc)
                    _merge_branch_closures(local_closure_suspend, local_closure_alloc, a_susp, a_alloc)
                    susp = susp or sa
                    alloc = alloc or aa
        return susp, alloc

    def fn_effects(fn_ast: dict[str, Any]) -> tuple[bool, bool]:
        init_vars = {p["name"] for p in fn_ast["params"]}
        return block_effects(fn_ast["body"], init_vars, {}, {})

    changed = True
    while changed:
        changed = False
        for fn_ast in mod["functions"]:
            s, a = fn_effects(fn_ast)
            if s and fn_ast["name"] not in suspend_fns:
                suspend_fns.add(fn_ast["name"])
                changed = True
            if (a or s) and fn_ast["name"] not in alloc_fns:
                alloc_fns.add(fn_ast["name"])
                changed = True

    verified = []
    for fn_ast in mod["functions"]:
        fname = fn_ast["name"]
        anns = ann_by_fn.get(fname, set())
        susp, alloc = fn_effects(fn_ast)
        alloc = alloc or susp
        if "no_suspend" in anns and susp:
            raise EsmCompileError("KC3_0001", fname, "@no_suspend violated by transitive suspend/Promise call")
        if "no_alloc" in anns and alloc:
            raise EsmCompileError("KC3_0002", fname, "@no_alloc violated by heap/Promise allocation")
        if "temp_ro_across_await" in anns and susp:
            raise EsmCompileError("KC3_0003", fname, "TempRo borrow held across suspend boundary")
        verified.append({"fn": fname, "may_suspend": susp, "allocates": alloc})

    return {"target_env": target_env, "functions": verified}
