# verify_cmd: ctest --test-dir build -R kova_m24_combined_e2e_mem --output-on-failure && KOVA_BIN="${KOVA_BIN:-./build/kova}" python3 -B -m unittest tests.cli.test_m24_derives.M24DeriveTests.test_derive_json_unique_from_json_forwards_owned_result && git diff --check
"""M24 Track E2 tests: native @derive(Json), @derive(Error), @derive(SqlRow), and kova_hir_derive."""

import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[2]
CONFORMANCE_FIXTURE = ROOT / "tests" / "stage1_conformance" / "m24_derive_json_error_sqlrow_test.kova"


def compiler_bin() -> Path:
    return Path(os.environ.get("KOVA_BIN", ROOT / "build" / "kova")).resolve()


class M24DeriveTests(unittest.TestCase):
    def run_kova(self, args, cwd, *, env=None):
        run_env = dict(os.environ)
        if env:
            run_env.update(env)
        return subprocess.run(
            [str(compiler_bin()), *args],
            cwd=cwd,
            env=run_env,
            capture_output=True,
            text=True,
            timeout=120,
        )

    def test_private_trait_metadata_does_not_overwrite_exported_method(self):
        with tempfile.TemporaryDirectory(prefix="m24-trait-meta-") as tmp:
            root = Path(tmp)
            # Both methods occupy slot zero in their own HIR. The private
            # trait contributes no method to the imported signature table.
            (root / "leaf").mkdir()
            (root / "leaf/leaf.kova").write_text(
                """package leaf
trait Foreign {
    @no_alloc
    fn other[T](self, x: T) -> String
}
pub fn value() -> i64 { return 1 }
""", encoding="utf-8")
            (root / "api").mkdir()
            (root / "api/api.kova").write_text(
                """package api
import leaf.{value}
pub trait Display {
    fn message(self) -> String
}
pub fn id() -> i64 { return value() }
""", encoding="utf-8")
            (root / "main.kova").write_text(
                """package main
import api.{Display}
struct Item { text: String }
impl Display for Item {
    pub fn message(self) -> String { return self.text + "!" }
}
fn main() {}
""", encoding="utf-8")
            res = self.run_kova(["check", "main.kova"], tmp, env={"KOVA_NO_CACHE": "1"})
            self.assertEqual(res.returncode, 0, res.stdout + res.stderr)

    def test_conformance_json_error_sqlrow_e2e(self):
        with tempfile.TemporaryDirectory(prefix="m24-derive-e2e-") as tmp:
            src = Path(tmp) / CONFORMANCE_FIXTURE.name
            shutil.copyfile(CONFORMANCE_FIXTURE, src)
            res = self.run_kova(["run", "--verify-llvm", str(src)], tmp)
            self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
            self.assertEqual(res.stdout.strip(), "m24 derives ok")

    def test_derive_json_unique_from_json_forwards_owned_result(self):
        with tempfile.TemporaryDirectory(prefix="m24-json-unique-") as tmp:
            src = Path(tmp) / "unique_from_json.kova"
            src.write_text(
                '''\
import std.collections.{Vec}
import std.json.{JsonBuilder, JsonCursor, JsonDecodeErr}

@derive(Json)
pub struct Payload {
    pub label: String,
    pub values: Vec[i64],
}

fn main() {
    let decoded = Payload.from_json("{\\"label\\":\\"ok\\",\\"values\\":[1,2]}") catch {
        assert(false)
        return
    }
    assert_eq(decoded.label, "ok")
    assert_eq(decoded.values.len(), 2)
    println("unique from_json ok")
}
''',
                encoding="utf-8",
            )
            res = self.run_kova(["run", str(src)], tmp)
            self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
            self.assertEqual(res.stdout.strip(), "unique from_json ok")

    def test_derive_error_diagnostics(self):
        cases = [
            (
                "error_on_struct.kova",
                "@derive(Error)\nstruct Bad { msg: String }\nfn main() {}\n",
                "E0827",
                "requires a `message: String` field",
            ),
            (
                "from_multi_payload.kova",
                "@derive(Error)\nenum Bad {\n    @from\n    @error(\"bad\", \"{0} {1}\")\n    Pair(i64, String),\n}\nfn main() {}\n",
                "E0827",
                "single-payload",
            ),
            (
                "from_duplicate_type.kova",
                "@derive(Error)\nenum Bad {\n    @from\n    @error(\"a\", \"{0}\")\n    A(String),\n    @from\n    @error(\"b\", \"{0}\")\n    B(String),\n}\nfn main() {}\n",
                "E0827",
                "duplicate `@from`",
            ),
        ]
        for fname, code, expected_code, expected_msg in cases:
            with self.subTest(case=fname), tempfile.TemporaryDirectory(prefix="m24-err-neg-") as tmp:
                src = Path(tmp) / fname
                src.write_text(code, encoding="utf-8")
                res = self.run_kova(["check", "--format=agent", str(src)], tmp)
                self.assertNotEqual(res.returncode, 0, res.stdout + res.stderr)
                records = [json.loads(line) for line in res.stdout.splitlines() if line.strip().startswith("{")]
                self.assertTrue(
                    any(r.get("code") == expected_code and expected_msg in r.get("msg", "") for r in records),
                    records,
                )

    def test_derive_error_single_from_standalone(self):
        with tempfile.TemporaryDirectory(prefix="m24-err-single-") as tmp:
            src = Path(tmp) / "single_from.kova"
            src.write_text(
                '''\
@derive(Error)
pub enum IoErr {
    @error("io_eof", "unexpected eof")
    Eof,
}

@derive(Error)
pub enum ServiceErr {
    @from
    @error("service_io", "io failed: {0}")
    Io(IoErr),
    @error("bad_req", "bad request")
    BadReq,
}

fn main() {
    let e = ServiceErr.from(IoErr.Eof)
    assert_eq(e.error_code(), "service_io")
    assert_eq(e.error_message(), "io failed: unexpected eof")
    assert_eq(ServiceErr.BadReq.error_code(), "bad_req")
    assert_eq(ServiceErr.BadReq.error_message(), "bad request")
    println("single from ok")
}
''',
                encoding="utf-8",
            )
            res = self.run_kova(["run", str(src)], tmp)
            self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
            self.assertEqual(res.stdout.strip(), "single from ok")

    def test_derive_sqlrow_with_sqlrowmapping_contract(self):
        """Exercise the exact x.sql SqlRowMapping + SqlRowView + Null[T] protocol."""
        with tempfile.TemporaryDirectory(prefix="m24-sqlrow-mapping-") as tmp:
            src = Path(tmp) / "sqlrow_mapping.kova"
            src.write_text(
                '''\
import std.collections.{Vec}

pub enum ScanErr {
    IndexOutOfBounds,
    MissingColumn(String),
    AmbiguousColumn(String),
    NullValue,
    TypeMismatch,
    InvalidValue,
}

pub struct Null[T] {
    value: Option[T],
}

impl[T] Null[T] {
    pub fn some(value: T) -> Null[T] { return Null[T] { value: Some(value) } }
    pub fn none() -> Null[T] { return Null[T] { value: None } }
    pub fn value(self) -> Option[T] { return self.value }
}

pub enum SqlValue {
    Null,
    Bool(bool),
    Int(i64),
    Float(f64),
    Text(String),
}

pub trait SqlScanner {
    fn scan_value(value: SqlValue) -> Result[Self, ScanErr]
}

impl SqlScanner for i64 {
    pub fn scan_value(value: SqlValue) -> Result[i64, ScanErr] {
        return match value { SqlValue.Int(n) => Ok(n), SqlValue.Null => Err(ScanErr.NullValue), _ => Err(ScanErr.TypeMismatch) }
    }
}

impl SqlScanner for String {
    pub fn scan_value(value: SqlValue) -> Result[String, ScanErr] {
        return match value { SqlValue.Text(s) => Ok(s), SqlValue.Null => Err(ScanErr.NullValue), _ => Err(ScanErr.TypeMismatch) }
    }
}

pub struct SqlRowField {
    pub name: String,
    pub nullable: bool,
}

pub trait SqlRow {
    fn column_count(self) -> i64
    @io
    fn column_name(self, index: i64) -> Option[String]
    @io
    fn value_at(self, index: i64) -> Result[SqlValue, ScanErr]
}

pub struct SqlRowView[R] {
    row: R,
}

impl[R: SqlRow] SqlRowView[R] {
    pub fn create(row: R) -> SqlRowView[R] { return SqlRowView[R] { row: row } }
    pub fn column_count(self) -> i64 { return self.row.column_count() }
    @io
    pub fn column_name(self, index: i64) -> Option[String] { return self.row.column_name(index) }
    @io
    pub fn value_at(self, index: i64) -> Result[SqlValue, ScanErr] { return self.row.value_at(index) }
}

pub trait SqlRowModel {
    fn sql_fields(mut fields: Vec[SqlRowField]) -> void
    @io
    fn sql_decode(columns: []i64, read: fn(i64) -> Result[SqlValue, ScanErr]) -> Result[Self, ScanErr]
}

pub struct SqlRowMapping[T] {
    columns: Vec[i64],
    width: i64,
}

impl[T: SqlRowModel] SqlRowMapping[T] {
    @io
    pub fn bind[R: SqlRow](header: SqlRowView[R]) -> Result[SqlRowMapping[T], ScanErr] {
        let width = header.column_count()
        let mut fields = Vec[SqlRowField].new()
        defer fields.drop()
        T.sql_fields(mut fields)
        let mut columns = Vec[i64].new()
        let mut fi: i64 = 0
        while fi < fields.len() {
            let want = fields.index_get(fi).name
            let mut found: i64 = -1
            let mut ci: i64 = 0
            while ci < width {
                if header.column_name(ci) == Some(want) { found = ci }
                ci += 1
            }
            if found < 0 { return Err(ScanErr.MissingColumn(want)) }
            columns.push(found)
            fi += 1
        }
        return Ok(SqlRowMapping[T] { columns: move columns, width: width })
    }
    @io
    pub fn decode[R: SqlRow](self, row: SqlRowView[R]) -> Result[T, ScanErr] {
        return T.sql_decode(self.columns.as_slice(), |idx: i64| row.value_at(idx))
    }
    pub fn destroy(move self) -> void { self.columns.drop() }
}

struct DriverRow {
    names: []String,
    values: []SqlValue,
}

impl SqlRow for DriverRow {
    pub fn column_count(self) -> i64 { return self.names.len() }
    @io
    pub fn column_name(self, index: i64) -> Option[String] { return Some(self.names[index]) }
    @io
    pub fn value_at(self, index: i64) -> Result[SqlValue, ScanErr] { return Ok(self.values[index]) }
}

@derive(SqlRow)
pub struct UserModel {
    pub id: i64,
    @sql(name: "full_name")
    pub name: String,
    pub nickname: Null[String],
}

@io
fn main() {
    let names: [3]String = ["full_name", "id", "nickname"]
    let vals: [3]SqlValue = [SqlValue.Text("Ada Lovelace"), SqlValue.Int(101), SqlValue.Null]
    let view = SqlRowView[DriverRow].create(DriverRow { names: names[0..3], values: vals[0..3] })
    let u = UserModel.from_row[DriverRow](view) catch { assert(false); return }
    assert_eq(u.id, 101)
    assert_eq(u.name, "Ada Lovelace")
    assert(u.nickname.value() == None)
    println("sqlrow mapping ok")
}
''',
                encoding="utf-8",
            )
            res = self.run_kova(["run", str(src)], tmp)
            self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
            self.assertEqual(res.stdout.strip(), "sqlrow mapping ok")

    def test_zero_kir_kova_hir_derive_pipeline(self):
        """Verify KOVA_ZERO_KIR=1 exercises kova_hir_derive for Json & Error (run + check)."""
        with tempfile.TemporaryDirectory(prefix="m24-zero-kir-derive-") as tmp:
            src = Path(tmp) / "zero_kir_derive.kova"
            src.write_text(
                '''\
@derive(Json)
pub struct Ping {
    pub id: i64,
    pub ok: bool,
}

@derive(Error)
pub enum PingErr {
    @error("ping_timeout", "request timed out")
    Timeout,
    @error("ping_closed", "connection closed")
    Closed,
}

fn main() {
    let p = Ping { id: 7, ok: true }
    assert(p.to_json() == "{\\"id\\":7,\\"ok\\":true}")
    let e = PingErr.Timeout
    assert(e.error_code() == "ping_timeout")
    assert(e.error_message() == "request timed out")
    println("zero kir derive ok")
}
''',
                encoding="utf-8",
            )
            out_bin = Path(tmp) / "zero_kir_derive"
            build_res = self.run_kova(["build", str(src), "-o", str(out_bin)], tmp, env={"KOVA_ZERO_KIR": "1"})
            self.assertEqual(build_res.returncode, 0, build_res.stdout + build_res.stderr)
            run_res = subprocess.run([str(out_bin)], cwd=tmp, capture_output=True, text=True, timeout=30)
            self.assertEqual(run_res.returncode, 0, run_res.stdout + run_res.stderr)
            self.assertIn("zero kir derive ok", run_res.stdout)

            # Also verify KOVA_ZERO_KIR=1 `check` on payload @error + @from
            src_check = Path(tmp) / "zero_kir_check.kova"
            src_check.write_text(
                '''\
@derive(Error)
pub enum CheckErr {
    @error("bad_input", "invalid: {0}")
    BadInput(String),
    @from
    @error("bad_code", "code {0}")
    Code(i64),
}

fn use_err() -> String {
    let e = CheckErr.from(404)
    return e.error_code() + ":" + e.error_message()
}
''',
                encoding="utf-8",
            )
            chk = self.run_kova(["check", str(src_check)], tmp, env={"KOVA_ZERO_KIR": "1"})
            self.assertEqual(chk.returncode, 0, chk.stdout + chk.stderr)


    def test_derive_sqlrow_flatten_optional_fields_sql_decode_and_from_row(self):
        """Regression test for @derive(SqlRow) @sql(flatten: true) with Option[T] fields."""
        with tempfile.TemporaryDirectory(prefix="m24-sqlrow-flatten-opt-") as tmp:
            src = Path(tmp) / "sqlrow_flatten_opt.kova"
            src.write_text(
                '''\
import std.collections.{Vec}

pub enum ScanErr {
    IndexOutOfBounds,
    MissingColumn(String),
    AmbiguousColumn(String),
    NullValue,
    TypeMismatch,
    InvalidValue,
}

pub enum SqlValue {
    Null,
    Int(i64),
    Text(String),
}

pub trait SqlScanner {
    fn scan_value(value: SqlValue) -> Result[Self, ScanErr]
}

impl SqlScanner for i64 {
    pub fn scan_value(value: SqlValue) -> Result[i64, ScanErr] {
        return match value { SqlValue.Int(n) => Ok(n), SqlValue.Null => Err(ScanErr.NullValue), _ => Err(ScanErr.TypeMismatch) }
    }
}

impl SqlScanner for String {
    pub fn scan_value(value: SqlValue) -> Result[String, ScanErr] {
        return match value { SqlValue.Text(s) => Ok(s), SqlValue.Null => Err(ScanErr.NullValue), _ => Err(ScanErr.TypeMismatch) }
    }
}

pub struct SqlRowField {
    pub name: String,
    pub nullable: bool,
}

pub trait SqlRow {
    fn column_count(self) -> i64
    @io
    fn column_name(self, index: i64) -> Option[String]
    @io
    fn value_at(self, index: i64) -> Result[SqlValue, ScanErr]
}

pub trait SqlRowModel {
    fn sql_fields(mut fields: Vec[SqlRowField]) -> void
    @io
    fn sql_decode(columns: []i64, read: fn(i64) -> Result[SqlValue, ScanErr]) -> Result[Self, ScanErr]
}

struct DriverRow {
    names: []String,
    values: []SqlValue,
}

impl SqlRow for DriverRow {
    pub fn column_count(self) -> i64 { return self.names.len() }
    @io
    pub fn column_name(self, index: i64) -> Option[String] {
        if index < 0 || index >= self.names.len() { return None }
        return Some(self.names[index])
    }
    @io
    pub fn value_at(self, index: i64) -> Result[SqlValue, ScanErr] {
        if index < 0 || index >= self.values.len() { return Err(ScanErr.IndexOutOfBounds) }
        return Ok(self.values[index])
    }
}

pub struct AuditMeta {
    pub note: Option[String],
    pub updated_at: Option[i64],
}

@derive(SqlRow)
pub struct Record {
    pub id: i64,
    @sql(flatten: true)
    pub meta: AuditMeta,
}

@io
fn main() {
    let mut fields = Vec[SqlRowField].new()
    defer fields.drop()
    Record.sql_fields(mut fields)
    assert_eq(fields.len(), 3)
    assert_eq(fields.index_get(0).name, "id")
    assert_eq(fields.index_get(0).nullable, false)
    assert_eq(fields.index_get(1).name, "note")
    assert_eq(fields.index_get(1).nullable, true)
    assert_eq(fields.index_get(2).name, "updated_at")
    assert_eq(fields.index_get(2).nullable, true)

    let names = ["id", "note", "updated_at"]
    let cols = [0, 1, 2]

    // Case 1: .Null values decode to None on both from_row and sql_decode
    let null_vals = [SqlValue.Int(10), SqlValue.Null, SqlValue.Null]
    let null_row = DriverRow { names: names, values: null_vals }
    let r_null_from = Record.from_row(null_row) catch { assert(false); return }
    assert_eq(r_null_from.id, 10)
    assert_eq(r_null_from.meta.note, None)
    assert_eq(r_null_from.meta.updated_at, None)

    let r_null_dec = Record.sql_decode(cols, |idx: i64| null_row.value_at(idx)) catch { assert(false); return }
    assert_eq(r_null_dec.id, 10)
    assert_eq(r_null_dec.meta.note, None)
    assert_eq(r_null_dec.meta.updated_at, None)

    // Case 2: non-null values decode to Some(...) on both from_row and sql_decode
    let some_vals = [SqlValue.Int(20), SqlValue.Text("created"), SqlValue.Int(1700000000)]
    let some_row = DriverRow { names: names, values: some_vals }
    let r_some_from = Record.from_row(some_row) catch { assert(false); return }
    assert_eq(r_some_from.id, 20)
    assert_eq(r_some_from.meta.note, Some("created"))
    assert_eq(r_some_from.meta.updated_at, Some(1700000000))

    let r_some_dec = Record.sql_decode(cols, |idx: i64| some_row.value_at(idx)) catch { assert(false); return }
    assert_eq(r_some_dec.id, 20)
    assert_eq(r_some_dec.meta.note, Some("created"))
    assert_eq(r_some_dec.meta.updated_at, Some(1700000000))

    println("sqlrow-flatten-opt-ok")
}
''',
                encoding="utf-8",
            )
            res = self.run_kova(["run", str(src)], tmp)
            self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
            self.assertEqual(res.stdout.strip(), "sqlrow-flatten-opt-ok")


if __name__ == "__main__":
    unittest.main()
