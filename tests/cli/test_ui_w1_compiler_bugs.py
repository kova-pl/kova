"""Regression tests for multi-package compiler bugs discovered in kova-pl/ui Wave 1 (#583-#586)."""

import os
from pathlib import Path
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
KOVA = Path(os.environ.get("KOVA_BIN", ROOT / "build/kova")).resolve()


def run_kova(args: list[str], cwd: Path) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    env.setdefault("KOVA_NO_CACHE", "1")
    return subprocess.run(
        [str(KOVA), *args],
        cwd=cwd,
        env=env,
        text=True,
        capture_output=True,
    )


class UiW1CompilerBugsTests(unittest.TestCase):
    def test_cross_package_named_enum_payload_and_alias(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "mod.kova").write_text('module "xpkg_enum"\n', encoding="utf-8")
            (root / "pkg_a").mkdir()
            (root / "pkg_a" / "a.kova").write_text(
                """\
package pkg_a

pub enum Kind {
    Heading { level: u8 },
    Range { start: i64, end: i64 },
}
""",
                encoding="utf-8",
            )
            (root / "main.kova").write_text(
                """\
package main

import pkg_a.{Kind}
import pkg_a.{Kind as AliasedKind}

fn main() {
    let k1 = Kind.Heading { level: 3 }
    match k1 {
        .Heading { level } => assert_eq(level, 3),
        _ => assert(false),
    }
    let k2 = AliasedKind.Range { start: 10, end: 25 }
    match k2 {
        .Range { start, end } => {
            assert_eq(start, 10)
            assert_eq(end, 25)
        },
        _ => assert(false),
    }
    println("ok_xpkg_named_enum")
}
""",
                encoding="utf-8",
            )
            res = run_kova(["run", "main.kova"], cwd=root)
            self.assertEqual(res.returncode, 0, msg=res.stderr)
            self.assertIn("ok_xpkg_named_enum", res.stdout)

    def test_unimported_pub_const_does_not_shadow_explicit_import(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "mod.kova").write_text('module "const_shadow"\n', encoding="utf-8")
            (root / "x" / "ui").mkdir(parents=True)
            (root / "x" / "infra").mkdir(parents=True)
            (root / "x" / "ui" / "rx.kova").write_text(
                """\
package x.ui.rx

pub const DIRTY_PAINT: u8 = 1
pub const DIRTY_LAYOUT: u8 = 2
""",
                encoding="utf-8",
            )
            (root / "x" / "infra" / "scene.kova").write_text(
                """\
package x.infra.scene

pub const DIRTY_PAINT: u32 = 16
pub const DIRTY_LAYOUT: u32 = 32
pub struct SceneGraph { pub nodes: i64 = 0 }
""",
                encoding="utf-8",
            )
            (root / "main.kova").write_text(
                """\
package main

import x.ui.rx.{DIRTY_PAINT, DIRTY_LAYOUT}
import x.infra.scene.{SceneGraph}

fn main() {
    let g = SceneGraph {}
    let mask: u8 = DIRTY_PAINT | DIRTY_LAYOUT
    assert_eq(g.nodes, 0)
    assert_eq(mask, 3)
    println("ok_no_shadow")
}
""",
                encoding="utf-8",
            )
            res = run_kova(["run", "main.kova"], cwd=root)
            self.assertEqual(res.returncode, 0, msg=res.stderr)
            self.assertIn("ok_no_shadow", res.stdout)

    def test_import_alias_binds_pub_const(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "mod.kova").write_text('module "const_alias"\n', encoding="utf-8")
            (root / "mod_a").mkdir()
            (root / "mod_a" / "a.kova").write_text(
                """\
package mod_a

pub const DIRTY_PAINT: u8 = 7
""",
                encoding="utf-8",
            )
            (root / "main.kova").write_text(
                """\
package main

import mod_a.{DIRTY_PAINT as RX_PAINT}

fn main() {
    let x: u8 = RX_PAINT
    assert_eq(x, 7)
    println("ok_const_alias")
}
""",
                encoding="utf-8",
            )
            res = run_kova(["run", "main.kova"], cwd=root)
            self.assertEqual(res.returncode, 0, msg=res.stderr)
            self.assertIn("ok_const_alias", res.stdout)

    def test_cross_package_negative_and_nested_struct_defaults(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "mod.kova").write_text('module "xpkg_defaults"\n', encoding="utf-8")
            (root / "layout").mkdir()
            (root / "layout" / "types.kova").write_text(
                """\
package layout

pub struct Placement {
    pub col_span: i64 = 1,
    pub limit: f64 = -1.0,
}

pub struct GridItem {
    pub placement: Placement = Placement {},
    pub gap: i32 = -1,
}
""",
                encoding="utf-8",
            )
            (root / "main.kova").write_text(
                """\
package main

import layout.{GridItem}

fn main() {
    let item = GridItem {}
    assert_eq(item.placement.col_span, 1)
    assert(item.placement.limit == -1.0)
    assert_eq(item.gap, -1)
    println("ok_xpkg_defaults")
}
""",
                encoding="utf-8",
            )
            res = run_kova(["run", "main.kova"], cwd=root)
            self.assertEqual(res.returncode, 0, msg=res.stderr)
            self.assertIn("ok_xpkg_defaults", res.stdout)


if __name__ == "__main__":
    unittest.main()
