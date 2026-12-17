"""M14.8–M14.9: General-purpose field projection `field(Root.a.b) -> Field[Root, Leaf]`
and nested field provenance, ownership & borrow verification."""

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_diag_agent_format import Compiler


def kova_bin() -> Path:
    env = os.environ.get("KOVA_BIN")
    if env:
        return Path(env).resolve()
    root = Path(__file__).resolve().parents[2]
    for candidate in (root / "build-iter" / "kova", root / "build" / "kova"):
        if candidate.exists():
            return candidate.resolve()
    raise RuntimeError("Set KOVA_BIN to the kova compiler executable")


BASIC_PROJECTION = """
struct Profile {
    pub name: String,
    pub age: i64,
    secret: i64,
}

struct AppState {
    pub profile: Profile,
    pub count: i64,
}

struct Wrapper[T] {
    pub inner: T,
}

type NameProj = Field[AppState, String]

@no_suspend
@no_alloc
@pure
fn read_generic[R, L](f: Field[R, L], root: R) -> L {
    return f.get(root)
}

@no_suspend
@no_alloc
fn update_generic[R, L](f: Field[R, L], mut root: R, value: L) -> R {
    f.set(mut root, value)
    return root
}

fn read_name_alias(f: NameProj, s: AppState) -> String {
    return f.get(s)
}

fn main() -> i64 {
    let mut state = AppState {
        profile: Profile { name: "Alice", age: 30, secret: 99 },
        count: 7,
    }
    let f_name: Field[AppState, String] = field(AppState.profile.name)
    let f_age: Field[AppState, i64] = field(AppState.profile.age)
    let f_count: Field[AppState, i64] = field(AppState.count)
    let f_secret = field(AppState.profile.secret)
    let f_wrap = field(Wrapper[Profile].inner.name)

    // Metadata checks
    assert(f_name.path == "profile.name")
    assert(f_name.field_name == "name")
    assert(f_name.root_type == "AppState")
    assert(f_name.leaf_type == "String")
    assert(f_name.index_chain == "0.0")
    assert(f_name.depth == 2)
    assert(f_name.is_pub)
    assert(f_name.is_mut)
    assert(!f_name.is_unique)
    assert(!f_secret.is_pub)
    assert(f_count.depth == 1)
    assert(f_count.path == "count")
    assert(f_count.path_id != f_age.path_id)
    assert(f_name.path_id != 0)
    assert(f_wrap.path == "inner.name")

    // Direct and generic get/set/with/replace
    assert(f_name.get(state) == "Alice")
    assert(read_name_alias(f_name, state) == "Alice")
    assert(read_generic(f_age, state) == 30)
    assert(read_generic(f_count, state) == 7)

    f_name.set(mut state, "Bob")
    assert(state.profile.name == "Bob")
    assert(f_name.get(state) == "Bob")

    let state2 = update_generic(f_age, mut state, 31)
    assert(state2.profile.age == 31)

    let state3 = f_count.with(state2, 42)
    assert(state3.count == 42)
    assert(state2.count == 7)

    let mut mut_state = state3
    let prev_name = f_name.replace(mut mut_state, "Carol")
    assert(prev_name == "Bob")
    assert(mut_state.profile.name == "Carol")

    let w = Wrapper[Profile] { inner: Profile { name: "Wrapped", age: 1, secret: 0 } }
    assert(f_wrap.get(w) == "Wrapped")

    println(f"{f_name.path_id}")
    println(mut_state.profile.name)
    return mut_state.count
}
"""


COMPOSE_PROJECTION = """
struct Leaf {
    pub label: String,
    pub score: i64,
}

struct Mid {
    pub leaf: Leaf,
}

struct Root {
    pub mid: Mid,
}

fn main() -> i64 {
    let f_mid = field(Root.mid)
    let f_leaf = field(Mid.leaf)
    let f_label = field(Leaf.label)
    let f_score = field(Leaf.score)

    let f_direct_label = field(Root.mid.leaf.label)
    let f_direct_score = field(Root.mid.leaf.score)

    // Left-associated and right-associated 3-level composition
    let f_left_label = f_mid.compose(f_leaf).compose(f_label)
    let f_right_label = f_mid.compose(f_leaf.compose(f_label))
    let f_comp_score = f_mid.compose(f_leaf.compose(f_score))

    // Deterministic associative path IDs match direct projection bit-for-bit
    assert(f_left_label.path_id == f_direct_label.path_id)
    assert(f_right_label.path_id == f_direct_label.path_id)
    assert(f_comp_score.path_id == f_direct_score.path_id)
    assert(f_left_label.path == "mid.leaf.label")
    assert(f_left_label.index_chain == "0.0.0")
    assert(f_left_label.depth == 3)
    assert(f_left_label.root_type == "Root")
    assert(f_left_label.leaf_type == "String")
    assert(f_left_label.field_name == "label")
    assert(f_left_label.is_pub)
    assert(f_left_label.is_mut)
    assert(!f_left_label.is_unique)

    let mut r = Root { mid: Mid { leaf: Leaf { label: "init", score: 10 } } }
    assert(f_left_label.get(r) == "init")
    assert(f_comp_score.get(r) == 10)

    f_left_label.set(mut r, "updated")
    assert(r.mid.leaf.label == "updated")

    let old_score = f_comp_score.replace(mut r, 99)
    assert(old_score == 10)
    assert(r.mid.leaf.score == 99)

    let r2 = f_right_label.with(r, "final")
    assert(r2.mid.leaf.label == "final")
    assert(r.mid.leaf.label == "updated")
    return r2.mid.leaf.score
}
"""


UNIQUE_SAFE_OPS = """
@unique
struct Token {
    pub id: i64,
}

struct Vault {
    pub tok: Token,
    pub tag: i64,
}

struct Outer {
    pub vault: Vault,
}

fn consume_token(move t: Token) -> i64 {
    let Token { id } = move t
    return id
}

fn main() -> i64 {
    let f_direct = field(Outer.vault.tok)
    let f_comp = field(Outer.vault).compose(field(Vault.tok))

    assert(f_direct.is_unique)
    assert(f_comp.is_unique)
    assert(f_direct.path_id == f_comp.path_id)

    let mut o = Outer { vault: Vault { tok: Token { id: 10 }, tag: 1 } }

    // Scoped borrow via read/borrow works safely on @unique leaves (including capturing closures)
    let bias: i64 = 5
    let v1 = f_direct.read(o, |t| t.id + bias)
    let v2 = f_comp.borrow(o, |t| t.id * 2)
    assert(v1 == 15)
    assert(v2 == 20)

    // Atomic ownership-safe replace transfers new @unique in and old @unique out
    let next1 = Token { id: 42 }
    let old1 = f_direct.replace(mut o, move next1)
    assert(consume_token(move old1) == 10)
    assert(f_direct.read(o, |t| t.id) == 42)

    let next2 = Token { id: 77 }
    let old2 = f_comp.replace(mut o, move next2)
    assert(consume_token(move old2) == 42)
    let final_id = f_comp.read(o, |t| t.id)

    // Consume the remaining owned container cleanly
    let Outer { vault: Vault { tok: move final_tok, tag: _ } } = move o
    let _ = consume_token(move final_tok)
    return final_id
}
"""


UNIQUE_DROP_SET = """
@unique
struct Resource {
    pub id: i64,
}

impl Drop for Resource {
    pub fn drop(move self) -> void {
        println(f"dropped:{self.id}")
    }
}

struct Holder {
    pub res: Resource,
}

fn main() -> i64 {
    let mut h = Holder { res: Resource { id: 100 } }
    let f = field(Holder.res)
    assert(f.is_unique)
    f.set(mut h, Resource { id: 200 })
    let cur = f.read(h, |r| r.id)
    assert(cur == 200)
    return 0
}
"""


USER_FIELD_FN_NOT_SHADOWED = """
fn field(x: i64) -> i64 {
    return x + 1
}

fn main() -> i64 {
    return field(41)
}
"""


UNIQUE_PRELUDE = """
@unique
struct Token {
    pub id: i64,
}

struct Vault {
    pub tok: Token,
}

struct Outer {
    pub vault: Vault,
}

fn consume_token(move t: Token) -> i64 {
    let Token { id } = move t
    return id
}
"""


class M16FieldProjectionTests(unittest.TestCase):
    def setUp(self):
        self.exe = kova_bin()
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_single_and_nested_field_projection_runtime_and_determinism(self):
        for opt in (0, 2):
            with self.subTest(opt=opt):
                d1 = self.dir / f"basic_1_opt{opt}"
                d1.mkdir()
                c1 = Compiler(self.exe, d1)
                src1 = c1.source("basic_proj.kova", BASIC_PROJECTION)
                c1.run("check", src1)
                r1 = c1.run("run", src1, "--verify-llvm", f"--opt={opt}", status=42)
                lines1 = r1.stdout.decode("utf-8").splitlines()
                self.assertEqual(len(lines1), 2, lines1)
                self.assertEqual(lines1[1], "Carol", lines1)

                d2 = self.dir / f"basic_2_opt{opt}"
                d2.mkdir()
                c2 = Compiler(self.exe, d2)
                src2 = c2.source("basic_proj.kova", BASIC_PROJECTION)
                r2 = c2.run("run", src2, f"--opt={opt}", status=42)
                lines2 = r2.stdout.decode("utf-8").splitlines()
                self.assertEqual(lines1, lines2)

    def test_field_compose_nested_provenance_and_runtime(self):
        for opt in (0, 2):
            with self.subTest(opt=opt):
                d = self.dir / f"compose_opt{opt}"
                d.mkdir()
                compiler = Compiler(self.exe, d)
                src = compiler.source("compose_proj.kova", COMPOSE_PROJECTION)
                compiler.run("check", src)
                compiler.run("run", src, "--verify-llvm", f"--opt={opt}", status=99)

    def test_unique_leaf_safe_read_and_replace(self):
        for opt in (0, 2):
            with self.subTest(opt=opt):
                d = self.dir / f"unique_opt{opt}"
                d.mkdir()
                compiler = Compiler(self.exe, d)
                src = compiler.source("unique_safe.kova", UNIQUE_SAFE_OPS)
                compiler.run("check", src)
                compiler.run("run", src, "--verify-llvm", f"--opt={opt}", status=77)

    def test_unique_drop_field_set_runs_drop_on_displaced_owner(self):
        d = self.dir / "unique_drop"
        d.mkdir()
        compiler = Compiler(self.exe, d)
        src = compiler.source("unique_drop.kova", UNIQUE_DROP_SET)
        compiler.run("check", src)
        res = compiler.run("run", src, "--verify-llvm", status=0)
        lines = res.stdout.decode("utf-8").splitlines()
        self.assertEqual(lines, ["dropped:100", "dropped:200"], lines)

    def test_user_defined_field_function_not_shadowed(self):
        d = self.dir / "user_fn"
        d.mkdir()
        compiler = Compiler(self.exe, d)
        src = compiler.source("user_field_fn.kova", USER_FIELD_FN_NOT_SHADOWED)
        compiler.run("run", src, status=42)

    def test_invalid_field_projection_diagnostics(self):
        cases = [
            ("empty", "fn main() { let _ = field() }", "E0202"),
            ("no_segment", "struct S { pub x: i64 }\nfn main() { let _ = field(S) }", "E0202"),
            ("scalar_root", "fn main() { let _ = field(i64.x) }", "E0202"),
            ("enum_root", "enum Color { Red, Blue }\nfn main() { let _ = field(Color.Red) }", "E0202"),
            ("non_struct_type_arg", "fn bad(f: Field[i64, String]) {}", "E0202"),
            ("unknown_field", "struct S { pub x: i64 }\nfn main() { let _ = field(S.missing) }", "E0201"),
            (
                "unknown_nested",
                "struct A { pub x: i64 }\nstruct B { pub a: A }\nfn main() { let _ = field(B.a.missing) }",
                "E0201",
            ),
            ("through_scalar", "struct S { pub x: i64 }\nfn main() { let _ = field(S.x.sub) }", "E0202"),
            (
                "compose_mismatch",
                "struct A { pub x: i64 }\nstruct B { pub name: String }\n"
                "fn main() { let _ = field(A.x).compose(field(B.name)) }",
                "E0202",
            ),
        ]
        compiler = Compiler(self.exe, self.dir)
        for label, source, expected_code in cases:
            with self.subTest(case=label):
                errors = compiler.diagnostics(compiler.source(f"invalid_{label}.kova", source))
                self.assertTrue(any(row["code"] == expected_code for row in errors), (label, errors))

    def test_cross_package_private_field_visibility_enforcement(self):
        pkg_root = self.dir / "vis_project"
        pkg_root.mkdir()
        (pkg_root / "kova.toml").write_text(
            '[package]\nname = "vis_project"\nversion = "0.1.0"\n',
            encoding="utf-8",
        )
        (pkg_root / "models").mkdir()
        (pkg_root / "models" / "models.kova").write_text(
            """package models

pub struct Account {
    pub name: String,
    secret: i64,
}

pub struct Container {
    pub acct: Account,
}

pub fn internal_secret_field() -> Field[Account, i64] {
    return field(Account.secret)
}

pub fn make_container(name: String, secret: i64) -> Container {
    return Container { acct: Account { name: name, secret: secret } }
}
""",
            encoding="utf-8",
        )

        (pkg_root / "app_ok.kova").write_text(
            """package app_ok

import models.{Account, Container, internal_secret_field, make_container}

fn main() -> i64 {
    let mut c = make_container("Ada", 55)
    let f_pub = field(Container.acct.name)
    assert(f_pub.is_pub)
    assert(f_pub.get(c) == "Ada")
    f_pub.set(mut c, "Grace")
    assert(f_pub.get(c) == "Grace")
    let f_int = internal_secret_field()
    assert(!f_int.is_pub)
    return f_int.get(c.acct)
}
""",
            encoding="utf-8",
        )
        compiler = Compiler(self.exe, pkg_root)
        compiler.run("check", "app_ok.kova")
        compiler.run("run", "app_ok.kova", "--verify-llvm", status=55)

        (pkg_root / "app_priv.kova").write_text(
            """package app_priv

import models.{Account}

fn main() {
    let _ = field(Account.secret)
}
""",
            encoding="utf-8",
        )
        errors_direct = compiler.diagnostics("app_priv.kova")
        self.assertTrue(any(row["code"] == "E0212" for row in errors_direct), errors_direct)

        (pkg_root / "app_nested_priv.kova").write_text(
            """package app_nested_priv

import models.{Container}

fn main() {
    let _ = field(Container.acct.secret)
}
""",
            encoding="utf-8",
        )
        errors_nested = compiler.diagnostics("app_nested_priv.kova")
        self.assertTrue(any(row["code"] == "E0212" for row in errors_nested), errors_nested)

    def test_unique_and_borrow_safety_rejections(self):
        cases = [
            (
                "direct_unique_get",
                """fn main() -> i64 {
                    let o = Outer { vault: Vault { tok: Token { id: 1 } } }
                    let f = field(Outer.vault.tok)
                    let dup = f.get(o)
                    let _ = consume_token(move dup)
                    let Outer { vault: Vault { tok: move orig } } = move o
                    return consume_token(move orig)
                }""",
                "E0713",
            ),
            (
                "composed_unique_get",
                """fn main() -> i64 {
                    let o = Outer { vault: Vault { tok: Token { id: 1 } } }
                    let f = field(Outer.vault).compose(field(Vault.tok))
                    let dup = f.get(o)
                    let _ = consume_token(move dup)
                    let Outer { vault: Vault { tok: move orig } } = move o
                    return consume_token(move orig)
                }""",
                "E0713",
            ),
            (
                "param_unique_get",
                """fn bad(f: Field[Outer, Token], o: Outer) -> Token {
                    return f.get(o)
                }""",
                "E0713",
            ),
            (
                "read_consuming_callback",
                """fn main() -> i64 {
                    let o = Outer { vault: Vault { tok: Token { id: 1 } } }
                    let f = field(Outer.vault.tok)
                    let id = f.read(o, consume_token)
                    let Outer { vault: Vault { tok: move orig } } = move o
                    let _ = consume_token(move orig)
                    return id
                }""",
                "E0713",
            ),
            (
                "read_escape_unique",
                """fn main() -> i64 {
                    let o = Outer { vault: Vault { tok: Token { id: 1 } } }
                    let f = field(Outer.vault.tok)
                    let leaked = f.read(o, |t| t)
                    let _ = consume_token(move leaked)
                    let Outer { vault: Vault { tok: move orig } } = move o
                    return consume_token(move orig)
                }""",
                "E0713",
            ),
            (
                "set_overwrites_manual_unique",
                """fn main() -> i64 {
                    let mut o = Outer { vault: Vault { tok: Token { id: 1 } } }
                    let f = field(Outer.vault.tok)
                    let next = Token { id: 2 }
                    f.set(mut o, move next)
                    let Outer { vault: Vault { tok: move orig } } = move o
                    return consume_token(move orig)
                }""",
                "E0709",
            ),
            (
                "replace_use_after_move",
                """fn main() -> i64 {
                    let mut o = Outer { vault: Vault { tok: Token { id: 1 } } }
                    let f = field(Outer.vault.tok)
                    let next = Token { id: 2 }
                    let old = f.replace(mut o, move next)
                    let _ = consume_token(move old)
                    let _ = consume_token(move next)
                    let Outer { vault: Vault { tok: move orig } } = move o
                    return consume_token(move orig)
                }""",
                "E0208",
            ),
            (
                "set_immutable_root",
                """struct S { pub x: i64 }
                fn main() {
                    let s = S { x: 1 }
                    let f = field(S.x)
                    f.set(mut s, 2)
                }""",
                "E0203",
            ),
            (
                "set_missing_mut_kw",
                """struct S { pub x: i64 }
                fn main() {
                    let mut s = S { x: 1 }
                    let f = field(S.x)
                    f.set(s, 2)
                }""",
                "E0203",
            ),
            (
                "get_after_move_root",
                """struct S { pub tok: Token, pub x: i64 }
                fn drop_s(move s: S) -> i64 {
                    let S { tok: move t, x: x } = move s
                    let _ = consume_token(move t)
                    return x
                }
                fn main() -> i64 {
                    let s = S { tok: Token { id: 1 }, x: 9 }
                    let _ = drop_s(move s)
                    let f = field(S.x)
                    return f.get(s)
                }""",
                "E0208",
            ),
            (
                "with_unique_root_without_move",
                """struct S { pub tok: Token, pub x: i64 }
                fn drop_s(move s: S) -> i64 {
                    let S { tok: move t, x: x } = move s
                    let _ = consume_token(move t)
                    return x
                }
                fn main() -> i64 {
                    let s = S { tok: Token { id: 1 }, x: 9 }
                    let f = field(S.x)
                    let s2 = f.with(s, 10)
                    let _ = drop_s(move s)
                    return drop_s(move s2)
                }""",
                "E0713",
            ),
            (
                "set_in_match_guard",
                """struct S { pub x: i64 }
                fn bad(mut s: S, n: i64) -> i64 {
                    let f = field(S.x)
                    return match n {
                        v if { f.set(mut s, v); true } => s.x,
                        _ => 0,
                    }
                }""",
                "E0845",
            ),
            (
                "read_callback_mutates_root_field",
                """@unique
                struct Res { pub id: i64 }
                impl Drop for Res { pub fn drop(move self) -> void {} }
                struct Boxed { pub res: Res }
                fn main() -> i64 {
                    let mut b = Boxed { res: Res { id: 1 } }
                    let f = field(Boxed.res)
                    return f.read(b, |r| {
                        b.res = Res { id: 2 }
                        return r.id
                    })
                }""",
                "E0712",
            ),
            (
                "read_callback_mutates_root_via_field_set",
                """@unique
                struct Res { pub id: i64 }
                impl Drop for Res { pub fn drop(move self) -> void {} }
                struct Boxed { pub res: Res }
                fn main() -> i64 {
                    let mut b = Boxed { res: Res { id: 1 } }
                    let f = field(Boxed.res)
                    return f.read(b, |r| {
                        f.set(mut b, Res { id: 2 })
                        return r.id
                    })
                }""",
                "E0712",
            ),
            (
                "read_callback_moves_root",
                """fn drop_outer(move o: Outer) -> i64 {
                    let Outer { vault: Vault { tok: move t } } = move o
                    return consume_token(move t)
                }
                fn main() -> i64 {
                    let o = Outer { vault: Vault { tok: Token { id: 1 } } }
                    let f = field(Outer.vault.tok)
                    return f.read(o, |t| {
                        let _ = drop_outer(move o)
                        return t.id
                    })
                }""",
                "E0712",
            ),
            (
                "read_unbound_temporary_unique_root",
                """fn make_outer() -> Outer {
                    return Outer { vault: Vault { tok: Token { id: 9 } } }
                }
                fn main() -> i64 {
                    let f = field(Outer.vault.tok)
                    return f.read(make_outer(), |t| t.id)
                }""",
                "E0713",
            ),
        ]
        compiler = Compiler(self.exe, self.dir)
        for label, body, expected_code in cases:
            with self.subTest(case=label):
                errors = compiler.diagnostics(
                    compiler.source(f"bad_own_{label}.kova", UNIQUE_PRELUDE + "\n" + body)
                )
                self.assertTrue(any(row["code"] == expected_code for row in errors), (label, errors))

    def test_readonly_ref_field_projection_rejects_mutation(self):
        compiler = Compiler(self.exe, self.dir)
        direct_src = """
struct Inner { pub count: i64 }
struct Holder { pub target: ref frozen Inner }

fn bad(mut h: Holder) {
    let f = field(Holder.target.count)
    f.set(mut h, 10)
}
"""
        errors_direct = compiler.diagnostics(compiler.source("frozen_direct.kova", direct_src))
        self.assertTrue(any(row["code"] == "E0902" for row in errors_direct), errors_direct)

        composed_src = """
struct Inner { pub count: i64 }
struct Holder { pub target: ref frozen Inner }
struct Outer { pub holder: Holder }

fn bad(mut o: Outer) {
    let f1 = field(Outer.holder)
    let f2 = field(Holder.target.count)
    let f = f1.compose(f2)
    f.set(mut o, 10)
}
"""
        errors_composed = compiler.diagnostics(compiler.source("frozen_composed.kova", composed_src))
        self.assertTrue(any(row["code"] == "E0902" for row in errors_composed), errors_composed)


if __name__ == "__main__":
    unittest.main()
