# Kova W2 UI-Discovered Compiler Bugs Verification & Fix Report (`kova-pl/ui` PRs `#583`–`#586`)

- **Baseline**: `kova-pl/kova@main` (`17bc91a`, self-hosted stage1 `kova 0.5.0`)
- **Reported against**: `kova 0.5.0 (nightly-202612210524)` during `kova-pl/ui` Wave 1 audits:
  - PR `#583` (`docs/perf/ui_w1_c_text_unicode_md.md`)
  - PR `#584` (`docs/perf/ui_w1_a_reactive_vs_signals.md`)
  - PR `#585` (`docs/perf/ui_w1_d_scene_render_perf.md`)
  - PR `#586` (`docs/perf/ui_w1_b_layout_vs_taffy.md`)
- **Branch**: `fix/kova-w2-ui-discovered-compiler-bugs`

---

## 1. Full Triage Matrix (`main@17bc91a` Verification)

All **14** `[KOVA-BUG]` entries across `kova-pl/ui` PRs `#583`–`#586` were reproduced against freshly built `kova-pl/kova@main` (`17bc91a`):
- **7 bugs** were **already fixed on `main`** (verified passing on `main@17bc91a`).
- **7 real compiler bugs** **still reproduced on `main@17bc91a`** — all 7 have been root-caused, fixed, and covered with regression tests in this PR.

| Source PR & ID | Bug Summary | Status on `main@17bc91a` | Resolution |
| :--- | :--- | :--- | :--- |
| `#586` `[KOVA-BUG-2]` | Negative struct field default initializers (`= -1.0`, `= -1`, `= -2.5`) silently evaluate to `0` / `0.0` | **Reproducible on `main`** (`a=1 b=0 c=0 d=0`) | **Fixed in this PR** (`kova_hir_derive.kova`, `kova_hir_check_expr.kova`) |
| `#586` `[KOVA-BUG-3]` | Nested struct default field initializers (`Outer { inner: Inner = Inner {} }`) zero inner struct defaults | **Reproducible on `main`** (`span=0 limit=0`) | **Fixed in this PR** (`kova_hir_derive.kova`, `kova_hir_check_expr.kova`) |
| `#586` `[KOVA-BUG-1]` | Untyped float literal in `f32` enum variant payload (`Dim.Px(40.0)`) silently evaluates to `0.0` | **Reproducible on `main`** (`literal=0`, `typed=40`) | **Fixed in this PR** (`kova_hir_check_call.kova`) |
| `#586` `[KOVA-BUG-4]` | `@repr(.c)` structs with max field alignment 4 are forced to `align=8` | **Reproducible on `main`** (`size=8 align=8`) | **Fixed in this PR** (`kova_hir_resolve.kova`) |
| `#585` `[KOVA-BUG-1]` | Unimported `pub const` from another imported multi-segment module shadows explicitly imported `pub const` (`DIRTY_PAINT: u8` vs `u32`) | **Reproducible on `main`** (`[E0202] u8 vs u32`) | **Fixed in this PR** (`kova_hir_resolve_exports.kova`, `kova_hir_check_expr.kova`) |
| `#585` `[KOVA-BUG-2]` | Import aliasing (`as`) fails to bind `pub const` (`import mod_a.{DIRTY_PAINT as RX_PAINT}`) | **Reproducible on `main`** (`[E0200] unresolved identifier RX_PAINT`) | **Fixed in this PR** (`kova_hir_resolve_exports.kova`, `kova_hir_check_expr.kova`) |
| `#583` `[KOVA-BUG-1]` | Cross-package named enum payload construction fails with `[E0202] invalid named enum payload for <Variant>` | **Reproducible on `main`** (`[E0202]`) | **Fixed in this PR** (`kova_hir_pool.kova`, `kova_hir_resolve.kova`, `kova_hir_resolve_exports.kova`, `kova_query_cache.kova`, `kova_hir_check_expr.kova`) |
| `#583` `[KOVA-BUG-2]` | CBPIR -> LLVM IR cast failure on `String.clone() + String` (`Vec[String].push(a + b)`) | **Already fixed on `main`** (`String` is a copyable text value; `v.push(fffd + acute)` compiles & runs cleanly) | Verified on `main@17bc91a` |
| `#583` `[KOVA-BUG-3]` | Multi-file `package x.ui` type export (`SurfaceRect`) unresolved across files | **Already fixed on `main`** (multi-file package exports resolve & run cleanly) | Verified on `main@17bc91a` |
| `#584` `[KOVA-BUG-1]` | Indirect `fn` call inside generic `apply_value[T]` shifts arguments by 8 bytes (closure `env` mismatch) | **Already fixed on `main`** (fixed by KOV-1796; `kov_1796_indirect_fnptr_abi_test.kova` and repro pass with `ctx=12345`) | Verified on `main@17bc91a` |
| `#584` `[KOVA-BUG-2]` | Same-package named enum payload construction rejected with `[E0202]` | **Already fixed on `main`** (same-package passes; cross-package case fixed under `#583` `[KOVA-BUG-1]`) | Verified on `main@17bc91a` |
| `#584` `[KOVA-BUG-3]` | Capturing closure stored in `Option[@no_suspend fn(...)]` struct field segfaults on call | **Already fixed on `main`** (executes cleanly, returning `123`) | Verified on `main@17bc91a` |
| `#584` `[KOVA-BUG-4]` | CBPIR-to-LLVM lowering fails on `Vec[DeltaEnvelope[D]].index_get` in generic function | **Already fixed on `main`** (compiles & runs cleanly, returning `seq=77`) | Verified on `main@17bc91a` |
| `#586` `[KOVA-BUG-5]` | Non-`@unique` wrapper structs containing `@unique Vec[T]` fields can be silently copied by value out of `self` | **Already fixed on `main`** (fixed by KOV-1792 / `#833`; `let mut ws = self.inner` now fails with `[E0713] cannot move non-Copy field 'inner' out of borrowed parameter 'self'`) | Verified on `main@17bc91a` |

---

## 2. Root-Cause Analysis & Fixes Implemented

### 2.1 Negative Struct Field Default Initializers (`#586` `[KOVA-BUG-2]`)
- **Root Cause**:
  1. In `compiler/kova_hir_derive.kova`, struct field default extraction only matched bare `AST_EXPR_STR`, `AST_EXPR_INT`, `AST_EXPR_FLOAT`, `None`, and `AST_EXPR_BOOL`. Unary signed literals (`-1`, `-1.0`, `-2.5`) are parsed as `AST_EXPR_UNARY(TOK_MINUS, AST_EXPR_INT|AST_EXPR_FLOAT)`, so they fell through to `=expr` instead of `=default` and were silently zero-initialized by CBPIR `make_default_value`.
  2. In `compiler/kova_hir_check_expr.kova`, `meta_literal` only lowered leading-`-` raw strings into `HIR_EXPR_UNARY(TOK_MINUS, ...)` for `is_int(tid)`, not for `is_float(tid)`.
- **Fix**:
  - Extended `compiler/kova_hir_derive.kova` to extract `AST_EXPR_UNARY` (`TOK_MINUS` / `TOK_PLUS`) wrapping `AST_EXPR_INT` or `AST_EXPR_FLOAT` directly into `prefix + "=default"` with the sign preserved.
  - Extended `meta_literal` in `compiler/kova_hir_check_expr.kova` to emit `HIR_EXPR_UNARY(TOK_MINUS, HIR_EXPR_FLOAT|HIR_EXPR_INT)` for negative integer and floating-point defaults.

### 2.2 Nested Struct Default Field Initializers (`#586` `[KOVA-BUG-3]`)
- **Root Cause**:
  - `compiler/kova_hir_derive.kova` did not record empty struct literal defaults (`Inner {}`, i.e., `AST_EXPR_STRUCT_LIT` with `data2 == 0`) in `prefix + "=default"`.
  - `compiler/kova_hir_check_expr.kova` only synthesized primitive/string/`None` defaults in struct literal checking, leaving omitted nested struct fields as `HIR_NONE`, which CBPIR lowered to all-zeroes via `make_default_value`.
- **Fix**:
  - Recorded empty struct literal defaults (`AST_EXPR_STRUCT_LIT && val.data2 == 0`) as `"{}"` in `prefix + "=default"` (which also flows automatically through `ExportedField.literal_default` for cross-package structs).
  - Added recursive `hir_synthesize_default_field_expr(hir, ty, raw, span, depth)` (bounded to depth 16) in `compiler/kova_hir_check_expr.kova` to synthesize nested `HIR_EXPR_STRUCT_LIT` expressions with all inner field defaults recursively populated.

### 2.3 Untyped Float Literal in `f32` Enum Variant Payload (`#586` `[KOVA-BUG-1]`)
- **Root Cause**:
  - In `compiler/kova_hir_check_call.kova`, both single-argument qualified enum constructors (`Dim.Px(40.0)`) and shorthand enum constructors (`.Px(40.0)`) invoked `invoke_check_expr(..., HIR_NONE)` instead of passing the variant's declared payload type as the expected type.
  - Consequently, untyped float literal `40.0` defaulted to `f64` (`0x40440000_00000000`), whose low 32 bits truncated to `0x00000000` (`0.0f`) when stored into the `f32` payload slot.
- **Fix**:
  - Added `hir_enum_payload_expected(hir, enum_tid, vd, idx)` in `compiler/kova_hir_check_call.kova` (supporting generic type-argument substitution via `hir_subst_type_list`) and wired it into qualified single-arg, shorthand single-arg, and multi-arg (`check_multi_enum_ctor`) enum constructors.

### 2.4 `@repr(.c)` Struct Natural Alignment (`#586` `[KOVA-BUG-4]`)
- **Root Cause**:
  - `compiler/kova_hir_resolve.kova` unconditionally set `let al = if ann.align > 0 { ann.align } else { 8 }` for every struct declaration, overriding natural C ABI alignment (`0`, meaning max field alignment) on `@repr(.c)` / `@repr(.packed)` / `@repr(.transparent)` structs without an explicit `@align(N)` attribute.
- **Fix**:
  - Updated `compiler/kova_hir_resolve.kova` so that when `ann.align == 0` and `(ann.cbpir_ty_flags & (CBPIR_TYF_STRUCT_C | CBPIR_TYF_PACKED | CBPIR_TYF_TRANSPARENT)) != 0`, `al` defaults to `0`. Both HIR layout folding and LLVM `PirTypeCache::get_layout` then compute the exact natural C ABI alignment (`align_of[LayoutDimC]() == 4`). Explicit `@repr(C, align(N))` continues to take precedence.

### 2.5 Unimported `pub const` Shadowing & Import Aliasing (`as`) (`#585` `[KOVA-BUG-1]` & `[KOVA-BUG-2]`)
- **Root Cause**:
  - `hir_import_exports` in `compiler/kova_hir_resolve_exports.kova` inserted every exported constant from every imported package under its bare name (`ec.name`) into `ctx.global_by_name` and `ctx.const_ints`, without inserting qualified `pkg_name.name` keys. Later imported packages overwrote earlier bare names even when those constants were never selectively imported.
  - Identifier and const-expression lookups (`compiler/kova_hir_check_expr.kova`, `compiler/kova_hir_resolve_exports.kova`) queried `ctx.global_by_name.get(name)` / `ctx.const_ints.get(name)` directly without first resolving per-file `ctx.resolve_import_alias(arena.file_id, name)`, breaking both selective disambiguation (`import x.ui.rx.{DIRTY_PAINT}`) and `as` aliases (`import mod_a.{DIRTY_PAINT as RX_PAINT}`).
- **Fix**:
  - Registered imported constants in `ctx.global_by_name` and `ctx.const_ints` under both `ec.pkg_name + "." + ec.name` and short-package-qualified `short_pkg + "." + ec.name`, only inserting bare `ec.name` if not already present.
  - Added `HirResolveContext.lookup_global(file_id, raw_name)` and `HirResolveContext.lookup_const_int(file_id, raw_name)` that consult `resolve_import_alias(file_id, raw_name)` first before falling back to bare lookup, and wired them across `kova_hir_check_expr.kova` and `kova_hir_resolve_exports.kova`.

### 2.6 Cross-Package Named Enum Payload Construction (`#583` `[KOVA-BUG-1]`)
- **Root Cause**:
  - `ExportedVariant` in `compiler/kova_hir_pool.kova` did not carry `is_struct_payload` or named payload field names (`=payload.k`), and `hir_import_exports` in `compiler/kova_hir_resolve_exports.kova` hardcoded `is_struct_payload: false` for all imported enum variants.
  - `compiler/kova_hir_check_expr.kova` also looked up the enum owner by raw identifier without resolving per-file import aliases.
- **Fix**:
  - Added `is_struct_payload: bool` to `ExportedVariant` (`compiler/kova_hir_pool.kova`), serialized/deserialized it in `compiler/kova_query_cache.kova` (bumping `KQEX_VERSION` from `3` to `4`), and included it in `PkgExports.compute_digest` and `PkgExports.merge_from`.
  - Exported named payload field names (`=payload.k`) after the payload type keys in `str_pool` (`compiler/kova_hir_resolve.kova`) and restored `is_struct_payload` plus `=payload.k` attributes on import (`compiler/kova_hir_resolve_exports.kova`).
  - Resolved per-file import aliases for the enum owner name in `compiler/kova_hir_check_expr.kova`.

---

## 3. Verification & Regression Test Results

All new and existing compiler/layout/const/derive test suites pass with `KOVA_NO_CACHE=1`:

- **New single-file compiler regression suite**:
  - `tests/compiler/ui_w1_compiler_bugs_test.kova` — **4/4 PASS** (`test_negative_struct_field_defaults`, `test_nested_struct_default_initializers`, `test_untyped_float_literal_in_f32_enum_payload`, `test_repr_c_natural_alignment`)
- **New multi-package CLI regression suite**:
  - `tests/cli/test_ui_w1_compiler_bugs.py` — **4/4 PASS** (`test_cross_package_named_enum_payload_and_alias`, `test_unimported_pub_const_does_not_shadow_explicit_import`, `test_import_alias_binds_pub_const`, `test_cross_package_negative_and_nested_struct_defaults`)
- **Existing compiler / layout / const / derive / ABI suites (zero regressions)**:
  - `tests/compiler/syntax_papercuts_test.kova` — **26/26 PASS**
  - `tests/compiler/unit_tuple_aggregate_test.kova` — **PASS**
  - `tests/compiler/generic_trait_receiver_test.kova` — **PASS**
  - `tests/conformance/layout_repr_cold_assume_prefetch_test.kova` — **4/4 PASS**
  - `tests/conformance/const_fn_rodata_test.kova` — **PASS**
  - `tests/conformance/const_generics_test.kova` — **PASS**
  - `tests/conformance/builtin_offset_of_test.kova` — **PASS**
  - `tests/kov_1796_indirect_fnptr_abi_test.kova` — **PASS**
  - `tests/comptime_derive/none_default_test.kova` — **PASS**
