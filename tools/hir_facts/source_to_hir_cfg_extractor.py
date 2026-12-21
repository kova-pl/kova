#!/usr/bin/env python3
"""Real Kova/Keel source -> TypedHIR + ScopeTree + Place + CFG fact extractor &
clean/incremental/parallel CAS query engine (KOV-324).

Directly parses real source text (no hand-synthesized mock nodes) into structured
TypedHIR items, lexical ScopeTree, Place projections (including partial struct field
moves), CFG basic blocks with diamond merges, early Error/Cancel exits, closure
captures, LIFO defer/errdefer cleanup edges, and Unknown fail-closed diagnostics.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import pathlib
import re
from typing import Any

TOKEN_SPEC = [
    ("COMMENT", r"//[^\n]*"),
    ("WS", r"\s+"),
    ("ARROW", r"->"),
    ("FAT_ARROW", r"=>"),
    ("OP3", r"<<=|>>="),
    ("OP2", r"==|!=|<=|>=|&&|\|\||\+=|-=|\*=|/=|%=|\^=|&=|\|="),
    ("STR", r'"(?:\\.|[^"\\])*"'),
    ("FLOAT", r"\d+\.\d+"),
    ("INT", r"\d+"),
    ("IDENT", r"[A-Za-z_][A-Za-z0-9_]*"),
    ("SYM", r"[{}()\[\],:;.<>=+\-*/%!&|^?]"),
]
MASTER_RE = re.compile("|".join(f"(?P<{k}>{v})" for k, v in TOKEN_SPEC))


class Tok:
    __slots__ = ("kind", "text", "line", "col")

    def __init__(self, kind: str, text: str, line: int, col: int) -> None:
        self.kind = kind
        self.text = text
        self.line = line
        self.col = col


def tokenize_kova(source: str) -> list[Tok]:
    tokens: list[Tok] = []
    line = 1
    line_start = 0
    pos = 0
    while pos < len(source):
        m = MASTER_RE.match(source, pos)
        if not m:
            raise SyntaxError(f"Unexpected character {source[pos]!r} at line {line}")
        kind = m.lastgroup or "SYM"
        txt = m.group()
        col = pos - line_start + 1
        if kind not in ("WS", "COMMENT"):
            tokens.append(Tok(kind, txt, line, col))
        newlines = txt.count("\n")
        if newlines:
            line += newlines
            line_start = pos + txt.rfind("\n") + 1
        pos = m.end()
    tokens.append(Tok("EOF", "", line, 1))
    return tokens


class Parser:
    def __init__(self, tokens: list[Tok]) -> None:
        self.toks = tokens
        self.i = 0

    def peek(self, delta: int = 0) -> Tok:
        idx = min(len(self.toks) - 1, self.i + delta)
        return self.toks[idx]

    def eat(self, expected_text: str | None = None, expected_kind: str | None = None) -> Tok:
        t = self.peek()
        if expected_text is not None and t.text != expected_text:
            raise SyntaxError(f"Expected {expected_text!r}, got {t.text!r} at {t.line}:{t.col}")
        if expected_kind is not None and t.kind != expected_kind:
            raise SyntaxError(f"Expected {expected_kind}, got {t.kind} ({t.text!r}) at {t.line}:{t.col}")
        self.i += 1
        return t

    def match_text(self, txt: str) -> bool:
        if self.peek().text == txt:
            self.i += 1
            return True
        return False

    def parse_type(self) -> str:
        parts: list[str] = []
        if self.match_text("["):
            self.eat("]")
            parts.append("[]")
        if self.peek().text == "dyn":
            self.eat("dyn")
            parts.append("dyn " + self.eat(expected_kind="IDENT").text)
            return "".join(parts)
        if self.peek().text == "fn":
            self.eat("fn")
            self.eat("(")
            params = []
            while self.peek().text != ")":
                params.append(self.parse_type())
                self.match_text(",")
            self.eat(")")
            ret = "void"
            if self.match_text("->"):
                ret = self.parse_type()
            return f"fn({','.join(params)})->{ret}"
        base = self.eat(expected_kind="IDENT").text
        while self.match_text("."):
            base += "." + self.eat(expected_kind="IDENT").text
        if self.match_text("["):
            args = []
            while self.peek().text != "]":
                args.append(self.parse_type())
                self.match_text(",")
            self.eat("]")
            base += f"[{','.join(args)}]"
        return "".join(parts) + base

    def parse_module(self) -> dict[str, Any]:
        pkg = "default"
        imports: list[str] = []
        structs: list[dict[str, Any]] = []
        enums: list[dict[str, Any]] = []
        functions: list[dict[str, Any]] = []

        while self.peek().kind != "EOF":
            while self.peek().text == "@":
                self.eat("@")
                self.eat(expected_kind="IDENT")
                if self.match_text("("):
                    depth = 1
                    while depth > 0:
                        tk = self.eat().text
                        if tk == "(":
                            depth += 1
                        elif tk == ")":
                            depth -= 1
            is_pub = self.match_text("pub")
            t = self.peek()
            if t.text == "package":
                self.eat("package")
                pkg = self.eat(expected_kind="IDENT").text
                while self.match_text("."):
                    pkg += "." + self.eat(expected_kind="IDENT").text
            elif t.text == "import":
                self.eat("import")
                imp = self.eat(expected_kind="IDENT").text
                while self.match_text("."):
                    if self.match_text("{"):
                        while self.peek().text != "}":
                            self.eat()
                        self.eat("}")
                        break
                    imp += "." + self.eat(expected_kind="IDENT").text
                imports.append(imp)
            elif t.text == "struct":
                structs.append(self.parse_struct(is_pub))
            elif t.text == "enum":
                enums.append(self.parse_enum(is_pub))
            elif t.text == "extern":
                self.eat("extern")
                abi = self.eat(expected_kind="STR").text.strip('"')
                fn_decl = self.parse_fn(is_pub=is_pub, is_extern=True, extern_abi=abi)
                functions.append(fn_decl)
            elif t.text == "fn":
                functions.append(self.parse_fn(is_pub=is_pub, is_extern=False, extern_abi=""))
            else:
                raise SyntaxError(f"Unexpected top-level token {t.text!r} at {t.line}:{t.col}")

        return {
            "package": pkg,
            "imports": imports,
            "structs": structs,
            "enums": enums,
            "functions": functions,
        }

    def parse_struct(self, is_pub: bool) -> dict[str, Any]:
        tok = self.eat("struct")
        name = self.eat(expected_kind="IDENT").text
        self.eat("{")
        fields = []
        while self.peek().text != "}":
            f_pub = self.match_text("pub")
            fname = self.eat(expected_kind="IDENT").text
            self.eat(":")
            ftype = self.parse_type()
            default_expr = None
            if self.match_text("="):
                default_expr = self.parse_expr()
            self.match_text(",")
            fields.append({"name": fname, "type": ftype, "is_pub": f_pub, "default": default_expr})
        self.eat("}")
        return {"name": name, "is_pub": is_pub, "fields": fields, "line": tok.line, "col": tok.col}

    def parse_enum(self, is_pub: bool) -> dict[str, Any]:
        tok = self.eat("enum")
        name = self.eat(expected_kind="IDENT").text
        self.eat("{")
        variants = []
        while self.peek().text != "}":
            vname = self.eat(expected_kind="IDENT").text
            payload_type = None
            if self.match_text("("):
                payload_type = self.parse_type()
                self.eat(")")
            self.match_text(",")
            variants.append({"name": vname, "payload_type": payload_type})
        self.eat("}")
        return {"name": name, "is_pub": is_pub, "variants": variants, "line": tok.line, "col": tok.col}

    def parse_fn(self, is_pub: bool, is_extern: bool, extern_abi: str) -> dict[str, Any]:
        tok = self.eat("fn")
        name = self.eat(expected_kind="IDENT").text
        self.eat("(")
        params = []
        while self.peek().text != ")":
            is_mut = self.match_text("mut")
            pname = self.eat(expected_kind="IDENT").text
            ptype = "Self"
            if self.match_text(":"):
                ptype = self.parse_type()
            self.match_text(",")
            params.append({"name": pname, "type": ptype, "is_mut": is_mut})
        self.eat(")")
        ret_type = "void"
        if self.match_text("->"):
            ret_type = self.parse_type()
        body = [] if is_extern else self.parse_block()
        return {
            "name": name,
            "is_pub": is_pub,
            "is_extern": is_extern,
            "extern_abi": extern_abi,
            "params": params,
            "return_type": ret_type,
            "body": body,
            "line": tok.line,
            "col": tok.col,
        }

    def parse_block(self) -> list[dict[str, Any]]:
        self.eat("{")
        stmts = []
        while self.peek().text != "}":
            stmts.append(self.parse_stmt())
            self.match_text(";")
        self.eat("}")
        return stmts

    def parse_stmt(self) -> dict[str, Any]:
        t = self.peek()
        if t.text == "let":
            self.eat("let")
            is_mut = self.match_text("mut")
            name = self.eat(expected_kind="IDENT").text
            ann_type = None
            if self.match_text(":"):
                ann_type = self.parse_type()
            self.eat("=")
            val = self.parse_expr()
            return {"stmt": "let", "name": name, "is_mut": is_mut, "ann_type": ann_type, "value": val, "line": t.line}
        if t.text in ("defer", "errdefer"):
            kw = self.eat().text
            call_expr = self.parse_expr()
            return {"stmt": kw, "expr": call_expr, "line": t.line}
        if t.text == "return":
            self.eat("return")
            if self.peek().text in ("}", ";"):
                return {"stmt": "return", "value": None, "line": t.line}
            return {"stmt": "return", "value": self.parse_expr(), "line": t.line}
        if t.text == "if":
            self.eat("if")
            cond = self.parse_expr()
            then_b = self.parse_block()
            else_b: list[dict[str, Any]] = []
            if self.match_text("else"):
                if self.peek().text == "if":
                    else_b = [self.parse_stmt()]
                else:
                    else_b = self.parse_block()
            return {"stmt": "if", "cond": cond, "then": then_b, "else": else_b, "line": t.line}
        if t.text == "while":
            self.eat("while")
            cond = self.parse_expr()
            body = self.parse_block()
            return {"stmt": "while", "cond": cond, "body": body, "line": t.line}
        if t.text == "break":
            self.eat("break")
            return {"stmt": "break", "line": t.line}
        if t.text == "continue":
            self.eat("continue")
            return {"stmt": "continue", "line": t.line}
        if t.text == "trap":
            self.eat("trap")
            msg = self.parse_expr()
            return {"stmt": "trap", "value": msg, "line": t.line}
        if t.text == "match":
            return self.parse_match_stmt()

        lhs = self.parse_expr()
        if self.peek().text in ("=", "+=", "-=", "*=", "/=", "%=", "&=", "|=", "^=", "<<=", ">>="):
            op = self.eat().text
            rhs = self.parse_expr()
            return {"stmt": "assign", "op": op, "target": lhs, "value": rhs, "line": t.line}
        return {"stmt": "expr", "expr": lhs, "line": t.line}

    def parse_match_stmt(self) -> dict[str, Any]:
        t = self.eat("match")
        scrutinee = self.parse_expr()
        self.eat("{")
        arms = []
        while self.peek().text != "}":
            self.match_text(".")
            pat = self.eat().text
            bind = None
            if self.match_text("("):
                bind = self.eat(expected_kind="IDENT").text
                self.eat(")")
            self.eat("=>")
            if self.peek().text == "{":
                arm_body = self.parse_block()
            else:
                arm_body = [{"stmt": "expr", "expr": self.parse_expr(), "line": t.line}]
            self.match_text(",")
            arms.append({"pattern": pat, "binding": bind, "body": arm_body})
        self.eat("}")
        return {"stmt": "match", "scrutinee": scrutinee, "arms": arms, "line": t.line}

    def parse_expr(self) -> dict[str, Any]:
        return self.parse_or()

    def parse_or(self) -> dict[str, Any]:
        left = self.parse_and()
        while self.peek().text == "||":
            op = self.eat().text
            left = {"expr": "binary", "op": op, "left": left, "right": self.parse_and()}
        return left

    def parse_and(self) -> dict[str, Any]:
        left = self.parse_cmp()
        while self.peek().text == "&&":
            op = self.eat().text
            left = {"expr": "binary", "op": op, "left": left, "right": self.parse_cmp()}
        return left

    def parse_cmp(self) -> dict[str, Any]:
        left = self.parse_add()
        while self.peek().text in ("==", "!=", "<", "<=", ">", ">="):
            op = self.eat().text
            left = {"expr": "binary", "op": op, "left": left, "right": self.parse_add()}
        return left

    def parse_add(self) -> dict[str, Any]:
        left = self.parse_mul()
        while self.peek().text in ("+", "-"):
            op = self.eat().text
            left = {"expr": "binary", "op": op, "left": left, "right": self.parse_mul()}
        return left

    def parse_mul(self) -> dict[str, Any]:
        left = self.parse_unary()
        while self.peek().text in ("*", "/", "%"):
            op = self.eat().text
            left = {"expr": "binary", "op": op, "left": left, "right": self.parse_unary()}
        return left

    def parse_unary(self) -> dict[str, Any]:
        t = self.peek()
        if t.text in ("-", "!"):
            op = self.eat().text
            return {"expr": "unary", "op": op, "operand": self.parse_unary()}
        if t.text == "move":
            self.eat("move")
            return {"expr": "move", "operand": self.parse_unary()}
        if t.text == "try":
            self.eat("try")
            return {"expr": "try", "operand": self.parse_unary()}
        return self.parse_postfix()

    def parse_postfix(self) -> dict[str, Any]:
        node = self.parse_primary()
        while True:
            if self.match_text("."):
                member = self.eat(expected_kind="IDENT").text
                if self.match_text("("):
                    args = self._parse_arg_list()
                    node = {"expr": "method_call", "receiver": node, "method": member, "args": args}
                else:
                    node = {"expr": "field", "operand": node, "field": member}
            elif self.match_text("("):
                args = self._parse_arg_list()
                node = {"expr": "call", "callee": node, "args": args}
            elif self.match_text("["):
                idx = self.parse_expr()
                self.eat("]")
                node = {"expr": "index", "operand": node, "index": idx}
            else:
                break
        return node

    def _parse_arg_list(self) -> list[dict[str, Any]]:
        args = []
        while self.peek().text != ")":
            args.append(self.parse_expr())
            self.match_text(",")
        self.eat(")")
        return args

    def parse_primary(self) -> dict[str, Any]:
        t = self.peek()
        if t.kind == "INT":
            self.eat()
            return {"expr": "int", "value": int(t.text)}
        if t.kind == "FLOAT":
            self.eat()
            return {"expr": "float", "value": float(t.text)}
        if t.kind == "STR":
            self.eat()
            return {"expr": "str", "value": json.loads(t.text)}
        if t.text in ("true", "false"):
            self.eat()
            return {"expr": "bool", "value": t.text == "true"}
        if t.text in ("|", "||"):
            delimiter = self.eat().text
            cparams = []
            if delimiter == "|":
                while self.peek().text != "|":
                    cp_name = self.eat(expected_kind="IDENT").text
                    cp_ty = self.parse_type() if self.match_text(":") else "i64"
                    cparams.append({"name": cp_name, "type": cp_ty})
                    if not self.match_text(","):
                        break
                self.eat("|")
            cret = "void"
            if self.match_text("->"):
                cret = self.parse_type()
            cbody = self.parse_block()
            return {"expr": "closure", "params": cparams, "return_type": cret, "body": cbody}
        if t.text == "(":
            self.eat("(")
            inner = self.parse_expr()
            self.eat(")")
            return inner
        if t.kind == "IDENT":
            ident = self.eat().text
            if self.peek().text == "{" and ident[0].isupper():
                self.eat("{")
                inits = []
                while self.peek().text != "}":
                    fk = self.eat(expected_kind="IDENT").text
                    self.eat(":")
                    fv = self.parse_expr()
                    self.match_text(",")
                    inits.append({"field": fk, "value": fv})
                self.eat("}")
                return {"expr": "struct_lit", "type_name": ident, "fields": inits}
            return {"expr": "var", "name": ident}
        raise SyntaxError(f"Unexpected expression token {t.text!r} at {t.line}:{t.col}")


def _sha256_json(obj: Any) -> str:
    return hashlib.sha256(json.dumps(obj, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()


def _without_positions(node: Any) -> Any:
    if isinstance(node, dict):
        return {key: _without_positions(value) for key, value in node.items() if key not in ("line", "col")}
    if isinstance(node, list):
        return [_without_positions(value) for value in node]
    return node


def _extract_place_path(expr: dict[str, Any]) -> tuple[str | None, list[str]]:
    if expr["expr"] == "var":
        return expr["name"], []
    if expr["expr"] == "field":
        root, rest = _extract_place_path(expr["operand"])
        return root, [*rest, f".{expr['field']}"]
    if expr["expr"] == "index":
        root, rest = _extract_place_path(expr["operand"])
        return root, [*rest, "[]"]
    return None, []


def lower_function_to_hir_cfg_facts(
    pkg: str,
    fn_ast: dict[str, Any],
    known_symbols: set[str],
    ir_schema_version: int = 1,
) -> dict[str, Any]:
    sig_str = f"{pkg}.{fn_ast['name']}({','.join(p['type'] for p in fn_ast['params'])})->{fn_ast['return_type']}"
    sig_digest = hashlib.sha256(sig_str.encode("utf-8")).hexdigest()[:16]
    stable_item_id = {
        "package_path": pkg,
        "item_kind": "fn",
        "canonical_name": fn_ast["name"],
        "signature_digest_hex": sig_digest,
        "ir_schema_version": ir_schema_version,
    }
    item_key = f"{pkg}::{fn_ast['name']}@{sig_digest}:v{ir_schema_version}"

    diagnostics: list[dict[str, Any]] = []
    coverage = "CoveredExact"
    if fn_ast["is_extern"]:
        coverage = "UnknownConservative"
        diagnostics.append({"code": "KFCT0001", "reason": "extern_abi_unverified", "item": fn_ast["name"]})
    for p in fn_ast["params"]:
        if p["type"].startswith("dyn ") or "UnsafeCell" in p["type"]:
            coverage = "UnknownConservative"
            diagnostics.append({"code": "KFCT0001", "reason": f"unsupported_param_type:{p['type']}", "item": fn_ast["name"]})

    locals_table: dict[str, dict[str, Any]] = {}
    moved_subplaces: set[str] = set()
    cleanup_stack: list[dict[str, Any]] = []
    closure_captures: list[str] = []
    place_projections: list[dict[str, Any]] = []
    negative_lookups: set[str] = set()
    exit_edges: set[str] = set()
    blocks: list[dict[str, Any]] = []
    has_diamond_merge = False
    has_partial_move = False
    scope_counter = 0
    decl_counter = 0

    for p in fn_ast["params"]:
        decl_counter += 1
        locals_table[p["name"]] = {
            "local_id": f"{item_key}#s0.d{decl_counter}",
            "name": p["name"],
            "type": p["type"],
            "scope_ordinal": 0,
        }

    def new_block(label: str, scope_ord: int) -> int:
        bid = len(blocks)
        blocks.append({"id": bid, "label": label, "scope": scope_ord, "ops": [], "term": None, "succs": []})
        return bid

    def check_prefixes_not_moved(root: str, sub: list[str], line: int, include_full: bool = True) -> None:
        full_key = root + "".join(sub)
        if root in moved_subplaces:
            diagnostics.append({"code": "KFCT0002", "line": line, "place": full_key, "reason": "use_after_move"})
            return
        prefix = root
        limit = len(sub) if include_full else max(0, len(sub) - 1)
        for seg in sub[:limit]:
            prefix += seg
            if prefix in moved_subplaces:
                diagnostics.append({"code": "KFCT0002", "line": line, "place": full_key, "reason": "use_after_move"})
                return

    def clear_moved_place(key: str) -> None:
        to_remove = [mp for mp in moved_subplaces if mp == key or mp.startswith(key + ".")]
        for mp in to_remove:
            moved_subplaces.discard(mp)

    def check_place_readable(root: str, sub: list[str], line: int) -> None:
        check_prefixes_not_moved(root, sub, line, include_full=True)
        # If reading whole struct when a field was partially moved:
        if not sub:
            for mp in moved_subplaces:
                if mp.startswith(root + "."):
                    diagnostics.append(
                        {"code": "KFCT0002", "line": line, "place": root, "reason": f"use_after_partial_move:{mp}"}
                    )

    def scan_expr(expr: dict[str, Any], cur_blk: int, line: int, outer_locals: set[str] | None = None) -> None:
        nonlocal coverage, has_partial_move
        ek = expr["expr"]
        if ek == "var":
            name = expr["name"]
            if outer_locals is not None and name in outer_locals:
                return
            if outer_locals is not None and name in locals_table:
                if name not in closure_captures:
                    closure_captures.append(name)
            if name in locals_table:
                check_place_readable(name, [], line)
            elif name not in ("Ok", "Err", "Some", "None") and name not in known_symbols and f"{pkg}.{name}" not in known_symbols:
                negative_lookups.add(f"{pkg}.{name}")
        elif ek in ("field", "index"):
            root, path = _extract_place_path(expr)
            if root and root in locals_table:
                if outer_locals is not None and root not in outer_locals:
                    if root not in closure_captures:
                        closure_captures.append(root)
                check_place_readable(root, path, line)
                place_projections.append({"root": root, "path": path, "transfer": "ReadProjection", "partial": True})
                cur_node = expr
                while cur_node["expr"] in ("field", "index"):
                    if cur_node["expr"] == "index":
                        scan_expr(cur_node["index"], cur_blk, line, outer_locals)
                    cur_node = cur_node["operand"]
            else:
                scan_expr(expr["operand"], cur_blk, line, outer_locals)
                if ek == "index":
                    scan_expr(expr["index"], cur_blk, line, outer_locals)
        elif ek == "move":
            root, path = _extract_place_path(expr["operand"])
            if root:
                check_place_readable(root, path, line)
                key = root + "".join(path)
                moved_subplaces.add(key)
                if path:
                    has_partial_move = True
                place_projections.append(
                    {"root": root, "path": path, "transfer": "MoveSubplace" if path else "MoveWhole", "partial": bool(path)}
                )
        elif ek == "try":
            scan_expr(expr["operand"], cur_blk, line, outer_locals)
            exit_edges.add("ErrorReturn")
            blocks[cur_blk]["ops"].append(
                {
                    "op": "try_check_error",
                    "unwinds_cleanups": [c["hook_symbol"] for c in reversed(cleanup_stack)],
                }
            )
        elif ek in ("binary", "unary"):
            if ek == "binary":
                scan_expr(expr["left"], cur_blk, line, outer_locals)
                scan_expr(expr["right"], cur_blk, line, outer_locals)
            else:
                scan_expr(expr["operand"], cur_blk, line, outer_locals)
        elif ek == "call":
            callee = expr["callee"]
            if callee["expr"] == "var":
                cname = callee["name"]
                is_c_local = outer_locals is not None and cname in outer_locals
                if not is_c_local and cname in locals_table and outer_locals is not None:
                    if cname not in closure_captures:
                        closure_captures.append(cname)
                if not is_c_local and cname not in locals_table and cname not in ("Ok", "Err", "Some", "None") and cname not in known_symbols and f"{pkg}.{cname}" not in known_symbols:
                    negative_lookups.add(f"{pkg}.{cname}")
            else:
                coverage = "UnknownConservative"
                diagnostics.append({"code": "KFCT0001", "line": line, "reason": "indirect_callee_unknown"})
            for a in expr["args"]:
                scan_expr(a, cur_blk, line, outer_locals)
        elif ek == "method_call":
            scan_expr(expr["receiver"], cur_blk, line, outer_locals)
            for a in expr["args"]:
                scan_expr(a, cur_blk, line, outer_locals)
        elif ek == "struct_lit":
            for f in expr["fields"]:
                scan_expr(f["value"], cur_blk, line, outer_locals)
        elif ek == "closure":
            c_locals = (set(outer_locals) if outer_locals is not None else set()) | {
                cp["name"] for cp in expr["params"]
            }
            scan_closure_stmts(expr["body"], cur_blk, line, c_locals)

    def scan_assign(st: dict[str, Any], cur_blk: int, ln: int, outer_locals: set[str] | None = None) -> None:
        tgt = st["target"]
        tk = tgt["expr"]
        if st["op"] != "=" or tk == "index":
            scan_expr(tgt, cur_blk, ln, outer_locals)
            scan_expr(st["value"], cur_blk, ln, outer_locals)
        elif tk == "var":
            scan_expr(st["value"], cur_blk, ln, outer_locals)
            root = tgt["name"]
            if outer_locals is not None and root in locals_table and root not in outer_locals:
                if root not in closure_captures:
                    closure_captures.append(root)
            if outer_locals is None:
                clear_moved_place(root)
        elif tk == "field":
            root, path = _extract_place_path(tgt)
            if root and root in locals_table:
                if outer_locals is not None and root not in outer_locals:
                    if root not in closure_captures:
                        closure_captures.append(root)
                check_prefixes_not_moved(root, path, ln, include_full=False)
                cur_node = tgt
                while cur_node["expr"] in ("field", "index"):
                    if cur_node["expr"] == "index":
                        scan_expr(cur_node["index"], cur_blk, ln, outer_locals)
                    cur_node = cur_node["operand"]
            else:
                scan_expr(tgt["operand"], cur_blk, ln, outer_locals)
            scan_expr(st["value"], cur_blk, ln, outer_locals)
            if outer_locals is None and root and "[]" not in path:
                clear_moved_place(root + "".join(path))
        else:
            scan_expr(tgt, cur_blk, ln, outer_locals)
            scan_expr(st["value"], cur_blk, ln, outer_locals)

    def scan_closure_stmts(c_stmts: list[dict[str, Any]], cur_blk: int, fallback_line: int, c_locals: set[str]) -> None:
        for cst in c_stmts:
            csk = cst["stmt"]
            cln = cst.get("line", fallback_line)
            if csk == "let":
                scan_expr(cst["value"], cur_blk, cln, c_locals)
                c_locals.add(cst["name"])
            elif csk == "assign":
                scan_assign(cst, cur_blk, cln, c_locals)
            elif csk in ("expr", "defer", "errdefer"):
                scan_expr(cst["expr"], cur_blk, cln, c_locals)
            elif csk in ("return", "trap") and cst.get("value") is not None:
                scan_expr(cst["value"], cur_blk, cln, c_locals)
            elif csk == "if":
                scan_expr(cst["cond"], cur_blk, cln, c_locals)
                scan_closure_stmts(cst["then"], cur_blk, cln, set(c_locals))
                scan_closure_stmts(cst["else"], cur_blk, cln, set(c_locals))
            elif csk == "while":
                scan_expr(cst["cond"], cur_blk, cln, c_locals)
                scan_closure_stmts(cst["body"], cur_blk, cln, set(c_locals))
            elif csk == "match":
                scan_expr(cst["scrutinee"], cur_blk, cln, c_locals)
                for arm in cst["arms"]:
                    arm_locals = set(c_locals)
                    if arm["binding"]:
                        arm_locals.add(arm["binding"])
                    scan_closure_stmts(arm["body"], cur_blk, cln, arm_locals)

    def lower_stmts(stmts: list[dict[str, Any]], cur_blk: int, scope_ord: int) -> int | None:
        nonlocal scope_counter, decl_counter, has_diamond_merge
        for st in stmts:
            if cur_blk is None:
                break
            sk = st["stmt"]
            ln = st.get("line", 0)
            if sk == "let":
                scan_expr(st["value"], cur_blk, ln)
                decl_counter += 1
                locals_table[st["name"]] = {
                    "local_id": f"{item_key}#s{scope_ord}.d{decl_counter}",
                    "name": st["name"],
                    "type": st["ann_type"] or "inferred",
                    "scope_ordinal": scope_ord,
                }
                blocks[cur_blk]["ops"].append({"op": "declare_init", "local": st["name"]})
            elif sk in ("defer", "errdefer"):
                hook_sym = "anon_cleanup"
                ex = st["expr"]
                if ex["expr"] == "call" and ex["callee"]["expr"] == "var":
                    hook_sym = ex["callee"]["name"]
                cleanup_stack.append(
                    {
                        "scope_ordinal": scope_ord,
                        "hook_kind": sk,
                        "hook_symbol": hook_sym,
                        "runs_on_normal": sk == "defer",
                        "runs_on_error_or_cancel": True,
                    }
                )
                blocks[cur_blk]["ops"].append({"op": "register_cleanup", "kind": sk, "symbol": hook_sym})
            elif sk == "assign":
                scan_assign(st, cur_blk, ln, None)
                root, path = _extract_place_path(st["target"])
                blocks[cur_blk]["ops"].append({"op": "assign", "target_root": root, "path": path})
            elif sk == "expr":
                scan_expr(st["expr"], cur_blk, ln)
                blocks[cur_blk]["ops"].append({"op": "eval"})
            elif sk == "return":
                is_err_ret = False
                if st["value"] is not None:
                    scan_expr(st["value"], cur_blk, ln)
                    if st["value"]["expr"] == "call" and st["value"]["callee"].get("name") == "Err":
                        is_err_ret = True
                active_cleanups = [
                    c["hook_symbol"]
                    for c in reversed(cleanup_stack)
                    if (c["runs_on_error_or_cancel"] if is_err_ret else c["runs_on_normal"])
                ]
                for sym in active_cleanups:
                    blocks[cur_blk]["ops"].append({"op": "HIR_CFG_CLEANUP", "symbol": sym})
                exit_kind = "ErrorReturn" if is_err_ret else "NormalReturn"
                exit_edges.add(exit_kind)
                blocks[cur_blk]["term"] = {"kind": "HIR_TERM_RETURN", "exit_reason": exit_kind}
                return None
            elif sk == "trap":
                if st["value"] is not None:
                    scan_expr(st["value"], cur_blk, ln)
                exit_edges.add("TrapAbort")
                blocks[cur_blk]["term"] = {"kind": "HIR_TERM_TRAP", "exit_reason": "TrapAbort"}
                return None
            elif sk == "if":
                scan_expr(st["cond"], cur_blk, ln)
                scope_counter += 1
                then_blk = new_block("if_then", scope_counter)
                scope_counter += 1
                else_blk = new_block("if_else", scope_counter)
                blocks[cur_blk]["term"] = {"kind": "HIR_TERM_BRANCH"}
                blocks[cur_blk]["succs"] = [then_blk, else_blk]
                then_end = lower_stmts(st["then"], then_blk, blocks[then_blk]["scope"])
                else_end = lower_stmts(st["else"], else_blk, blocks[else_blk]["scope"])
                if then_end is None and else_end is None:
                    return None
                join_blk = new_block("if_join", scope_ord)
                if then_end is not None and else_end is not None:
                    has_diamond_merge = True
                for branch_end in (then_end, else_end):
                    if branch_end is not None:
                        blocks[branch_end]["term"] = {"kind": "HIR_TERM_GOTO"}
                        blocks[branch_end]["succs"] = [join_blk]
                cur_blk = join_blk
            elif sk == "while":
                hdr_blk = new_block("while_header", scope_ord)
                blocks[cur_blk]["term"] = {"kind": "HIR_TERM_GOTO"}
                blocks[cur_blk]["succs"] = [hdr_blk]
                scan_expr(st["cond"], hdr_blk, ln)
                scope_counter += 1
                body_blk = new_block("while_body", scope_counter)
                after_blk = new_block("while_exit", scope_ord)
                blocks[hdr_blk]["term"] = {"kind": "HIR_TERM_BRANCH"}
                blocks[hdr_blk]["succs"] = [body_blk, after_blk]
                body_end = lower_stmts(st["body"], body_blk, blocks[body_blk]["scope"])
                if body_end is not None:
                    blocks[body_end]["term"] = {"kind": "HIR_TERM_GOTO"}
                    blocks[body_end]["succs"] = [hdr_blk]
                cur_blk = after_blk
            elif sk == "match":
                scan_expr(st["scrutinee"], cur_blk, ln)
                join_blk = new_block("match_join", scope_ord)
                arm_succs = []
                any_open = False
                for idx, arm in enumerate(st["arms"]):
                    scope_counter += 1
                    ab = new_block(f"match_arm_{idx}", scope_counter)
                    arm_succs.append(ab)
                    if arm["binding"]:
                        decl_counter += 1
                        locals_table[arm["binding"]] = {
                            "local_id": f"{item_key}#s{scope_counter}.d{decl_counter}",
                            "name": arm["binding"],
                            "type": "variant_payload",
                            "scope_ordinal": scope_counter,
                        }
                    end_ab = lower_stmts(arm["body"], ab, scope_counter)
                    if end_ab is not None:
                        any_open = True
                        blocks[end_ab]["term"] = {"kind": "HIR_TERM_GOTO"}
                        blocks[end_ab]["succs"] = [join_blk]
                blocks[cur_blk]["term"] = {"kind": "HIR_TERM_SWITCH"}
                blocks[cur_blk]["succs"] = arm_succs
                cur_blk = join_blk if any_open else None
        return cur_blk

    entry_blk = new_block("entry", 0)
    tail_blk = lower_stmts(fn_ast["body"], entry_blk, 0)
    if tail_blk is not None:
        for c in reversed(cleanup_stack):
            if c["runs_on_normal"]:
                blocks[tail_blk]["ops"].append({"op": "HIR_CFG_CLEANUP", "symbol": c["hook_symbol"]})
        exit_edges.add("NormalReturn")
        blocks[tail_blk]["term"] = {"kind": "HIR_TERM_RETURN", "exit_reason": "NormalReturn"}

    # Semantic body digest ignores line/col spans; span_map_digest captures exact line/col mapping!
    semantic_payload = {
        "item": stable_item_id,
        "body": _without_positions(fn_ast["body"]),
        "blocks": blocks,
        "closure_captures": closure_captures,
        "place_projections": place_projections,
        "cleanup_edges": cleanup_stack,
        "exit_edges": sorted(exit_edges),
        "coverage": coverage,
    }
    span_payload = {"fn_name": fn_ast["name"], "line": fn_ast["line"], "col": fn_ast["col"]}

    return {
        "item": stable_item_id,
        "item_cas_key": item_key,
        "body_semantic_digest": _sha256_json(semantic_payload),
        "source_span_map_digest": _sha256_json(span_payload),
        "negative_lookup_symbols": sorted(negative_lookups),
        "block_count": len(blocks),
        "blocks": blocks,
        "has_diamond_merge": has_diamond_merge,
        "has_early_error_exit": "ErrorReturn" in exit_edges,
        "has_partial_move": has_partial_move,
        "closure_captures": closure_captures,
        "place_projections": place_projections,
        "cleanup_edges": cleanup_stack,
        "exit_edges": sorted(exit_edges),
        "diagnostics": diagnostics,
        "coverage": coverage,
        "consumer_can_start": coverage == "CoveredExact" and len(diagnostics) == 0,
        "capability_ready_for_release": False,
        "ast_snapshot": fn_ast,
    }


class FactQueryEngine:
    """Supports clean, incremental (CAS with negative-lookup/span/schema invalidation), and parallel modes."""

    def __init__(self, ir_schema_version: int = 1) -> None:
        self.ir_schema_version = ir_schema_version
        self._cas_cache: dict[str, dict[str, Any]] = {}
        self.stats = {"hits": 0, "misses": 0}

    def analyze_sources(
        self,
        files: dict[str, str],
        extra_world_symbols: set[str] | None = None,
        mode: str = "clean",
    ) -> dict[str, Any]:
        world_syms = set(extra_world_symbols or set())
        parsed_mods: dict[str, dict[str, Any]] = {}

        for logical_path in sorted(files):
            mod = Parser(tokenize_kova(files[logical_path])).parse_module()
            parsed_mods[logical_path] = mod
            for s in mod["structs"]:
                world_syms.add(s["name"])
                world_syms.add(f"{mod['package']}.{s['name']}")
            for e in mod["enums"]:
                world_syms.add(e["name"])
                world_syms.add(f"{mod['package']}.{e['name']}")
            for f in mod["functions"]:
                world_syms.add(f["name"])
                world_syms.add(f"{mod['package']}.{f['name']}")

        if mode == "clean":
            self._cas_cache.clear()

        tasks: list[tuple[str, str, dict[str, Any]]] = []
        for logical_path in sorted(parsed_mods):
            mod = parsed_mods[logical_path]
            for fn_ast in mod["functions"]:
                tasks.append((logical_path, mod["package"], fn_ast))

        def eval_one(entry: tuple[str, str, dict[str, Any]]) -> dict[str, Any]:
            logical_path, pkg, fn_ast = entry
            cache_id = f"{logical_path}::{pkg}::{fn_ast['name']}"
            if mode == "incremental" and cache_id in self._cas_cache:
                cached = self._cas_cache[cache_id]
                # Check 3 mandatory invalidation edges:
                # 1) schema version
                schema_ok = cached["item"]["ir_schema_version"] == self.ir_schema_version
                # 2) negative lookup set: if any previously missing symbol now exists in world_syms -> invalidate!
                neg_ok = not any(sym in world_syms for sym in cached["negative_lookup_symbols"])
                # 3) source span / AST identity
                ast_digest = _sha256_json(fn_ast)
                if schema_ok and neg_ok and cached["_raw_fn_ast_digest"] == ast_digest:
                    self.stats["hits"] += 1
                    return cached

            self.stats["misses"] += 1
            summary = lower_function_to_hir_cfg_facts(pkg, fn_ast, world_syms, self.ir_schema_version)
            summary["logical_path"] = logical_path
            summary["_raw_fn_ast_digest"] = _sha256_json(fn_ast)
            if mode == "incremental":
                self._cas_cache[cache_id] = summary
            return summary

        if mode == "parallel":
            with ThreadPoolExecutor(max_workers=4) as pool:
                fn_results = list(pool.map(eval_one, tasks))
        else:
            fn_results = [eval_one(t) for t in tasks]

        # Strip internal cache helper before computing canonical contract digest
        public_summaries = []
        for r in fn_results:
            clean_r = {k: v for k, v in r.items() if not k.startswith("_") and k != "ast_snapshot"}
            public_summaries.append(clean_r)

        return {
            "ir_schema_version": self.ir_schema_version,
            "mode": mode,
            "modules": parsed_mods,
            "functions": public_summaries,
            "raw_functions": fn_results,
            "contract_digest": _sha256_json(public_summaries),
        }
