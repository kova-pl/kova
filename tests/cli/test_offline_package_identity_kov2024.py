"""Shared RFC 0032 identity cases for 190, 246 and 302."""

import json
import os
from pathlib import Path
import shutil
import subprocess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch


FIX = Path(__file__).parent / "fixtures" / "kov2024"
EXPECTED = json.loads((FIX / "expected.json").read_text(encoding="utf-8"))


def stage(work, *groups):
    for group in groups:
        for source in (FIX / group).glob("*.kova"):
            shutil.copy(source, work / source.name)


def cli(work, *args, ok=True):
    result = subprocess.run([os.environ["KOVA_BIN"], *args], cwd=work,
                            capture_output=True, text=True, timeout=120)
    assert result.returncode >= 0 and (result.returncode == 0) == ok, result
    return result.stdout + ("" if ok else result.stderr)


def assert_origin(work):
    record = json.loads(cli(work, "query", EXPECTED["symbol"], "--file", "main.kova", "--json"))
    assert record["reexport_of"] == record["canonical_symbol"] == EXPECTED["canonical_symbol"]
    assert record["defining_package"] == "identity"
    assert record["definition"]["col"] > 0
    assert EXPECTED["definition"].items() <= record["definition"].items()
    direct = json.loads(cli(work, "query", "identity.Token", "--file", "main.kova", "--json"))
    assert record["defining_package_id"] == direct["defining_package_id"]
    return record["defining_package_id"]


def publish(work, out, pkg):
    raw = cli(work, "check", "--emit-bmeta", f"{pkg}.kova")
    header = json.loads(raw)
    assert header["schema_version"] == EXPECTED["schema_version"]
    summary = header["summary"]
    assert summary["package"] == pkg and summary["target"]
    assert len(summary["abi_digest"]) == len(summary["package_instance"]) == 64
    assert "secret" not in raw
    (out / f"{pkg}.bmeta").write_text(raw)
    cli(work, "build", f"{pkg}.kova", "--emit-obj", "-o", str(out / f"{pkg}.o"))
    return summary


def offline_header(work, source):
    producer = work / "producer"
    producer.mkdir()
    (producer / "library.kova").write_text("package library\n" + source)
    raw = cli(producer, "check", "--emit-bmeta", "library.kova")
    shutil.rmtree(producer)
    (work / "library.bmeta").write_text(raw)
    return json.loads(raw)["declarations"]


class OfflinePackageIdentity(unittest.TestCase):
    def workspace(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        return Path(temp.name)

    def test_same_package_multiple_files(self):
        tmp_path = self.workspace()
        stage(tmp_path, "origin_a", "same_package")
        cli(tmp_path, "check", "helper.kova")

    def test_order_and_aliases(self):
        for reverse in [False, True]:
            with self.subTest(case=(reverse)):
                tmp_path = self.workspace()
                stage(tmp_path, "origin_a")
                imports = ["import identity as first", "import identity as second"]
                (tmp_path / "main.kova").write_text(
                    "package app\n" + "\n".join(imports[::-1] if reverse else imports)
                    + "\nfn main() -> i64 {\n    let v: first.Token = second.make()\n"
                    "    let w: second.Token = v\n    return first.read(w) - second.read(v)\n}\n")
                cli(tmp_path, "check", "main.kova")

    def test_query_and_diagnostic_origin(self):
        tmp_path = self.workspace()
        stage(tmp_path, "origin_a", "forward_b", "consumer_c")
        assert assert_origin(tmp_path)

    def test_reexport_visibility(self):
        tmp_path = self.workspace()
        stage(tmp_path, "origin_a", "forward_b", "consumer_c")
        cli(tmp_path, "check", "main.kova")
        for name, expression in [("main", "forward.issue()"), ("forward", "identity.make()")]:
            src = tmp_path / f"{name}.kova"
            original = src.read_text()
            src.write_text(original + f"fn breach() -> i64 {{ return {expression}.secret }}\n")
            err = cli(tmp_path, "check", "--format=json", src.name, ok=False)
            assert "private" in err and "identity.kova:3" in err
            src.write_text(original)

    def test_program_surface_is_checked_when_published(self):
        work = self.workspace()
        source = work / "example.kova"
        source.write_text("package example\nstruct Hidden {}\n"
                          "pub fn make() -> Hidden { return Hidden {} }\nfn main() {}\n")
        cli(work, "check", source.name)
        self.assertIn("E0986", cli(work, "check", "--emit-bmeta", source.name, ok=False))

    def test_private_error_union_member(self):
        work = self.workspace()
        (work / "library.kova").write_text(
            "package library\npub enum Visible { Bad }\nenum Hidden { Other }\n"
            "pub fn read() -> Result[i64, Visible | Hidden] { return Ok(1) }\n",
            encoding="utf-8")
        self.assertIn("E0986", cli(work, "check", "library.kova", ok=False))

    def test_private_representation(self):
        for declaration in [
            "pub type Leak = Hidden",
            "pub trait Leak { fn take(self, x: Hidden) -> i64 }",
            "pub trait Leak { fn give(self) -> Option[Hidden] }",
            "pub struct Leak { pub field: Option[Hidden] }",
            "pub enum Leak { Item(Hidden) }",
            "pub fn leak(t: (Hidden, i64)) -> i64 { return 0 }",
            "pub fn leak(t: fn(Hidden) -> i64) -> i64 { return 0 }",
            "pub fn leak() -> Hidden { return Hidden {} }",
        ]:
            with self.subTest(case=(declaration)):
                tmp_path = self.workspace()
                source = tmp_path / "library.kova"
                opaque = "package library\nstruct Hidden {}\npub struct Opaque { hidden: Hidden }\n"
                source.write_text(opaque)
                cli(tmp_path, "check", source.name)
                source.write_text(opaque + declaration + "\n")
                assert "E0986" in cli(tmp_path, "check", source.name, ok=False)

    def test_distinct_origins(self):
        for reverse in [False, True]:
            with self.subTest(case=(reverse)):
                tmp_path = self.workspace()
                for name, group in [("left", "origin_a"), ("right", EXPECTED["distinct_origin"])]:
                    (tmp_path / name).mkdir()
                    stage(tmp_path / name, group)
                imports = ["import left.identity as a", "import right.identity as b"]
                header = "package app\n" + "\n".join(imports[::-1] if reverse else imports)
                src = tmp_path / "main.kova"
                for expr, ok in [("a.read(a.make()) + b.read(b.make())", True),
                                 ("a.read(b.make())", False), ("b.read(a.make())", False),
                                 ("read(a.make())", False)]:
                    src.write_text(header + f"\nfn main() -> i64 {{ return {expr} }}\n")
                    cli(tmp_path, "check", "--format=json", src.name, ok=ok)

    def test_ambiguous_project_import(self):
        for paths in [["left", "right"], ["right", "left"]]:
            with self.subTest(case=(paths)):
                tmp_path = self.workspace()
                for name, group in [("left", "origin_a"), ("right", EXPECTED["distinct_origin"])]:
                    (tmp_path / name).mkdir()
                    stage(tmp_path / name, group)
                (tmp_path / "mod.kova").write_text(
                    f'Mod {{ name: "app", version: "0.1.0", paths: {json.dumps(paths)} }}\n')
                (tmp_path / "main.kova").write_text(
                    "package app\nimport identity\nfn main() -> i64 { return 0 }\n")
                assert "ambiguous project import" in cli(tmp_path, "check", "main.kova", ok=False)

    def test_hydrated_experimental_provider(self):
        work = self.workspace()
        provider = work / "preview.kova"
        provider.write_text("@experimental\npackage std.pack_preview\npub fn sample() -> i64 { return 42 }\n")
        bundle = work / "std.sysroot"
        cli(work, "sysroot", "build", "--strict", "-o", str(bundle), str(provider))
        provider.unlink()
        (work / "main.kova").write_text(
            "package app\nimport std.pack_preview as p\nfn main() -> i64 { return p.sample() }\n")
        for mode in ("0", "1"):
            with self.subTest(query_check=mode), patch.dict(
                    os.environ, KOVA_QUERY_CHECK=mode, KOVA_STD_SYSROOT=str(bundle)):
                for selection in ("std.pack", "std.pack_preview"):
                    (work / "mod.kova").write_text(
                        f'Mod {{ name: "app", version: "0.1.0", allow_experimental: ["{selection}"] }}\n')
                    exact = selection == "std.pack_preview"
                    result = cli(work, "check", "main.kova", ok=exact)
                    if not exact:
                        self.assertIn("E0987", result)
                        self.assertIn("std.pack_preview", result)

    def test_experimental_header_whitespace(self):
        work = self.workspace()
        (work / "labs").mkdir()
        (work / "labs/preview.kova").write_bytes(
            b"  @experimental  \t\r\n  package labs.preview  \r\npub fn sample() -> i64 { return 42 }\n")
        (work / "main.kova").write_text(
            "package app\nimport labs.preview as p\nfn main() -> i64 { return p.sample() }\n")
        self.assertIn("E0987", cli(work, "check", "main.kova", ok=False))

    def test_exact_experimental_opt_in(self):
        for selection in ["x.labs", "x.labs.sibling", "x.labs.preview"]:
            with self.subTest(case=(selection)):
                tmp_path = self.workspace()
                (tmp_path / "x" / "labs").mkdir(parents=True)
                stage(tmp_path / "x" / "labs", "experimental")
                (tmp_path / "mod.kova").write_text(
                    f'Mod {{ name: "app", version: "0.1.0", allow_experimental: ["{selection}"] }}\n')
                src = tmp_path / "main.kova"
                header = '@allow(experimental, reason: "migration")\npackage app\nimport x.labs.preview as p\n'
                src.write_text(header + "fn main() -> i64 { return 0 }\n")
                cli(tmp_path, "check", src.name)
                src.write_text(header + "fn main() -> i64 { return p.sample() }\n")
                exact = selection == EXPECTED["experimental"]
                for mode in ("0", "1"):
                    with patch.dict(os.environ, KOVA_QUERY_CHECK=mode):
                        result = cli(tmp_path, "check", src.name, ok=exact)
                        if not exact:
                            assert "E0987" in result and "x.labs.preview" in result

    def test_untrusted_origin(self):
        tmp_path = self.workspace()
        env = patch.dict(os.environ)
        env.start()
        self.addCleanup(env.stop)
        root = tmp_path / "sdk"
        (root / "std").mkdir(parents=True)
        os.environ["KOVA_SOURCE_ROOT"] = str(root)
        os.environ["KOVA_INSTALLED_ROOT"] = str(root)
        os.environ["KOVA_STD_DIR"] = str(root / "std")
        src = root / "std" / "contracts.kova"
        src.write_text("package std.contracts\npub fn forall_range() -> i64 { return 1 }\n")
        assert "E0925" in cli(tmp_path, "check", str(src), ok=False)

    def test_standalone_library_filename_differs_from_package(self):
        producer, consumer = self.workspace(), self.workspace()
        (producer / "impl.kova").write_text(
            "package library\npub fn answer() -> i64 { return 42 }\n", encoding="utf-8")
        header = cli(producer, "check", "--emit-bmeta", "impl.kova")
        (consumer / "library.bmeta").write_text(header, encoding="utf-8")
        cli(producer, "build", "impl.kova", "--emit-obj", "-o", str(consumer / "library.o"))
        (consumer / "main.kova").write_text(
            "package app\nimport library\nfn main() -> i64 { return library.answer() - 42 }\n",
            encoding="utf-8")
        cli(consumer, "run", "main.kova", "--link-lib=library.o")

    def test_offline_metadata_object(self):
        tmp_path = self.workspace()
        producer, consumer, other = [tmp_path / p for p in ("producer", "consumer", "other")]
        for path in (producer, consumer, other):
            path.mkdir()
        stage(producer, "origin_a", "forward_b", "consumer_c")
        source_id = assert_origin(producer)
        summary = publish(producer, consumer, "identity")
        assert summary["package_instance"] == source_id
        assert {f["name"] for f in summary["fns"]} == {"make", "read"}
        stage(other, "origin_other")
        alternate = publish(other, other, "identity")
        assert alternate["package_instance"] != source_id
        alternate_header = (other / "identity.bmeta").read_bytes()
        shutil.copy(other / "identity.o", consumer / "wrong.o")
        shutil.rmtree(other)
        shutil.rmtree(producer)
        main = consumer / "main.kova"
        main.write_text("package app\nimport identity\nfn main() -> i64 { return identity.read(identity.make()) - 42 }\n")
        cli(consumer, "check", main.name)
        cli(consumer, "run", main.name, "--link-lib=identity.o")
        cli(consumer, "run", main.name, ok=False)
        cli(consumer, "run", main.name, "--link-lib=wrong.o", ok=False)

        forward = tmp_path / "relay"
        forward.mkdir()
        stage(forward, "forward_b")
        shutil.copy(consumer / "identity.bmeta", forward)
        relay = publish(forward, consumer, "forward")
        assert relay["reexports"]["Token"] == EXPECTED["canonical_symbol"]
        shutil.rmtree(forward)
        stage(consumer, "consumer_c")
        assert assert_origin(consumer) == source_id
        cli(consumer, "check", main.name)
        cli(consumer, "run", main.name, "--link-lib=identity.o", "--link-lib=forward.o")
        cli(consumer, "run", main.name, "--link-lib=forward.o", ok=False)
        cli(consumer, "run", main.name, "--link-lib=identity.o", ok=False)
        metadata = consumer / "identity.bmeta"
        original = json.loads(metadata.read_text())
        metadata.write_bytes(alternate_header)
        assert "identity mismatch" in cli(consumer, "check", main.name, ok=False)
        for key in ("package_instance", "required_features", "abi_digest", "definition_locations", "dependencies"):
            broken = dict(original, summary=dict(original["summary"]))
            del broken["summary"][key]
            metadata.write_text(json.dumps(broken))
            assert "metadata" in cli(consumer, "check", main.name, ok=False).lower()

    def test_cache_isolation(self):
        tmp_path = self.workspace()
        stage(tmp_path, "origin_a", "forward_b", "consumer_c")
        original = assert_origin(tmp_path)
        cli(tmp_path, "check", "main.kova")
        assert assert_origin(tmp_path) == original
        stage(tmp_path, "origin_other")
        assert assert_origin(tmp_path) != original
        src = tmp_path / "identity.kova"
        src.write_text(src.read_text().replace("pub fn read", "fn read"))
        cli(tmp_path, "check", "main.kova", ok=False)
        stage(tmp_path, "origin_a")
        cli(tmp_path, "check", "main.kova")
        assert assert_origin(tmp_path) == original

    def test_internal_dispatch(self):
        for entry in [
            "import api.{hidden}\nfn main() -> i64 { return 0 }",
            "import api as a\nfn main() -> i64 { return a.hidden() }",
            "import api\nfn main() -> i64 { return api.Visible {}.reveal() }",
            "import api.{Visible, Secret}\nfn main() -> i64 { let v: dyn Secret = Visible {}\n return v.reveal() }",
        ]:
            with self.subTest(case=(entry)):
                tmp_path = self.workspace()
                (tmp_path / "api.kova").write_text("""package api
            @internal
            pub fn hidden() -> i64 { return 7 }
            pub trait Secret {
                @internal
                pub fn reveal(self) -> i64
            }
            pub struct Visible {}
            impl Secret for Visible {
                pub fn reveal(self) -> i64 { return 42 }
            }
            """)
                (tmp_path / "main.kova").write_text("package app\n" + entry + "\n")
                assert "E0925" in cli(tmp_path, "check", "--format=json", "main.kova", ok=False)

    def test_file_local_alias(self):
        tmp_path = self.workspace()
        stage(tmp_path, "origin_a")
        (tmp_path / "main.kova").write_text(
            "package app\nimport identity as first\nfn main() -> i64 { return first.read(first.make()) }\n")
        cli(tmp_path, "check", "main.kova")
        (tmp_path / "sibling.kova").write_text(
            "package app\nfn bad() -> i64 { return first.read(first.make()) }\n")
        diagnostics = json.loads(cli(tmp_path, "check", "--format=json", "main.kova", ok=False))
        assert any(d["file"].endswith("sibling.kova") and d["line"] == 2 and "first" in d["message"]
                   for d in diagnostics["targets"][0]["diagnostics"])

    def test_import_location(self):
        tmp_path = self.workspace()
        (tmp_path / "main.kova").write_text(
            "// import std.internal.rt\npackage app\n    import std.internal.rt\n")
        report = json.loads(cli(tmp_path, "check", "--format=json", "main.kova", ok=False))
        [diag] = report["targets"][0]["diagnostics"]
        assert (diag["code"], diag["line"], diag["col"]) == ("E0925", 3, 5)

    def test_offline_layout(self):
        tmp_path = self.workspace()
        decls = offline_header(tmp_path, """
    @repr(.packed)
    pub struct Packed { pub tag: u8, pub value: u64 }
    @repr(.c, align: 32)
    pub struct Aligned {
        @repr(align: 16)
        hidden: u8,
        @repr(align: 8)
        pub value: u64,
    }
    """)
        assert "@repr(.packed)" in decls and "@repr(.c, align: 32)" in decls
        assert "@repr(align: 16)\n__slot0" in decls
        assert "@repr(align: 8)\npub value" in decls
        (tmp_path / "main.kova").write_text(
            "package app\nimport library\nfn main() -> i64 { return "
            "builtin.size_of[library.Packed]() - 9 + builtin.align_of[library.Aligned]() - 32 }\n")
        cli(tmp_path, "run", "main.kova")

    def test_offline_capabilities(self):
        for hidden in [False, True]:
            with self.subTest(case=(hidden)):
                tmp_path = self.workspace()
                source = "@unique\n@thread_bound\n"
                if hidden:
                    source += "struct Inner { value: i64 }\npub struct Token { inner: Inner }\n"
                else:
                    source += "pub struct Token { pub value: i64 }\n"
                decls = offline_header(tmp_path, source)
                assert "@unique" in decls and "@thread_bound" in decls and "Inner" not in decls
                main = tmp_path / "main.kova"
                main.write_text("""package app
            import library
            fn consume(move x: library.Token) -> void {}
            fn duplicate(move t: library.Token) -> void {
                consume(move t)
                consume(move t)
            }
            """)
                assert "moved" in cli(tmp_path, "check", main.name, ok=False)

    def test_qualified_alias_access(self):
        for modifier, code in [("", "E0986"), ("@internal\npub ", "E0925")]:
            with self.subTest(case=(modifier, code)):
                tmp_path = self.workspace()
                provider = tmp_path / "api.kova"
                main = tmp_path / "main.kova"
                main.write_text("package app\nimport api as a\nfn use_it(x: a.Handle) -> void {}\n")
                for prefix in ["pub ", modifier]:
                    provider.write_text("package api\npub struct Visible {}\n" + prefix + "type Handle = Visible\n")
                    result = cli(tmp_path, "check", main.name, ok=prefix == "pub ")
                    if prefix == modifier:
                        assert code in result and "Handle" in result

    def test_restricted_function_value(self):
        for code in ["E0925", "E0987"]:
            with self.subTest(case=(code)):
                tmp_path = self.workspace()
                provider = tmp_path / "api.kova"
                (tmp_path / "main.kova").write_text(
                    "package app\nimport api\nfn main() -> i64 {\n    let f = sample\n    return f()\n}\n")
                for restricted in [False, True]:
                    header = "package api\n"
                    if restricted:
                        header = (header + "@internal\n" if code == "E0925" else
                                  '@experimental(reason: "test")\n' + header)
                    provider.write_text(header + "pub fn sample() -> i64 { return 0 }\n")
                    out = cli(tmp_path, "check", "main.kova", ok=not restricted)
                    if restricted:
                        assert code in out

    def test_locked_query_excludes_unscoped_cache(self):
        tmp_path = self.workspace()
        app, dep = tmp_path / "app", tmp_path / "dep"
        cache = app / ".kova-cache" / "stray"
        cache.mkdir(parents=True)
        dep.mkdir()
        (dep / "mod.kova").write_text('Mod { name: "dep", version: "0.1.0" }\n')
        (dep / "dep.kova").write_text("package dep\npub struct Valid {}\n")
        (app / "mod.kova").write_text(
            'Mod { name: "app", version: "0.1.0", deps: { dep: { path: "../dep" } } }\n')
        (cache / "stray.kova").write_text("package stray\npub struct Cached {}\n")
        (app / "main.kova").write_text("package app\nimport stray\nfn take(x: stray.Cached) -> void {}\n")
        args = ["query", "stray.Cached", "--file", "main.kova", "--json"]
        assert json.loads(cli(app, *args))["defining_package"] == "stray"
        cli(app, "fetch")
        assert (app / "kova.lock").exists()
        cli(app, "check", "main.kova", ok=False)
        result = subprocess.run([os.environ["KOVA_BIN"], *args], cwd=app, capture_output=True,
                                text=True, timeout=120)
        assert result.returncode >= 0
        assert "symbol_not_found" in result.stdout or (result.returncode and "stray" in result.stderr)

    def test_workspace_lock_uses_workspace_root_not_first_entry(self):
        tmp_path = self.workspace()
        ws, inner, dep = tmp_path / "ws", tmp_path / "ws" / "a_inner", tmp_path / "dep"
        inner.mkdir(parents=True)
        dep.mkdir()
        (dep / "mod.kova").write_text('Mod { name: "dep", version: "0.1.0" }\n')
        (dep / "dep.kova").write_text("package dep\npub struct Valid {}\n")
        (ws / "mod.kova").write_text(
            'Mod {\n'
            '    name: "ws_root",\n'
            '    version: "0.1.0",\n'
            '    deps: { dep: { path: "../dep" } },\n'
            '}\n'
            'Workspace { members: ["a_inner"] }\n')
        (ws / "root.kova").write_text(
            "package ws_root\nimport dep\npub fn use_dep(x: dep.Valid) -> void {}\n")
        (inner / "mod.kova").write_text(
            'Mod { name: "inner", version: "0.1.0" }\nWorkspace { members: [] }\n')
        (inner / "lib.kova").write_text(
            "package inner\nimport stray\npub type Leaked = stray.Cached\n")
        cli(ws, "fetch")
        assert (ws / "kova.lock").exists()
        cache = ws / ".kova-cache" / "stray"
        cache.mkdir(parents=True)
        (cache / "stray.kova").write_text("package stray\npub struct Cached {}\n")
        leaked = json.loads(cli(ws, "query", "inner.Leaked", "--workspace", "--json"))["results"][0]
        assert "<error>" in leaked["signature"]
        assert leaked.get("reexport_of") is None
        use_dep = json.loads(cli(ws, "query", "ws_root.use_dep", "--workspace", "--json"))["results"][0]
        assert "<error>" not in use_dep["signature"]
        assert "Valid" in use_dep["signature"]

    def test_publish_after_cached_build(self):
        tmp_path = self.workspace()
        env = patch.dict(os.environ)
        env.start()
        self.addCleanup(env.stop)
        os.environ["KOVA_GLOBAL_CACHE_DIR"] = str(tmp_path / "cache")
        stage(tmp_path, "origin_a")
        cli(tmp_path, "build", "--emit-obj", "identity.kova", "-o", "identity.o")
        raw = cli(tmp_path, "check", "--emit-bmeta", "identity.kova")
        assert json.loads(raw)["summary"]["package"] == "identity"

    def test_transitive_republication_invalidates_pin(self):
        tmp_path = self.workspace()
        origin = tmp_path / "origin"
        origin.mkdir()
        stage(tmp_path, "forward_b")

        def emit(work, name):
            raw = cli(work, "check", "--emit-bmeta", f"{name}.kova")
            (tmp_path / f"{name}.bmeta").write_text(raw)
            return json.loads(raw)["summary"]

        stage(origin, "origin_a")
        emit(origin, "identity")
        before = emit(tmp_path, "forward")
        relay = tmp_path / "forward.kova"
        source = relay.read_text()
        relay.unlink()
        client = tmp_path / "client.kova"
        client.write_text("package client\nimport forward\npub fn call() -> void { let x = forward.issue() }\n")
        emit(tmp_path, "client")
        client.unlink()
        (tmp_path / "main.kova").write_text("package app\nimport client\nfn main() -> i64 { return 0 }\n")
        cli(tmp_path, "check", "main.kova")
        stage(origin, "origin_other")
        emit(origin, "identity")
        relay.write_text(source)
        after = emit(tmp_path, "forward")
        relay.unlink()
        assert before["package_instance"] != after["package_instance"]
        assert "identity mismatch for forward" in cli(tmp_path, "check", "main.kova", ok=False)

    def test_nested_local_origin_survives_publication(self):
        tmp_path = self.workspace()
        src, offline = tmp_path / "project", tmp_path / "offline"
        (src / "nested").mkdir(parents=True)
        offline.mkdir()
        (src / "mod.kova").write_text('Mod { name: "project", version: "0.1.0" }\n')
        stage(src / "nested", "origin_a")
        (src / "relay.kova").write_text("""package relay
    import nested.identity as dep
    pub type Token = dep.Token
    pub fn answer() -> i64 { return dep.read(dep.make()) }
    """)
        raw = cli(src, "check", "--emit-bmeta", "nested/identity.kova")
        direct = json.loads(raw)["summary"]
        assert direct["package"] == "identity" and len(direct["local_origin"]) == 64
        (offline / "nested.identity.bmeta").write_text(raw)
        raw = cli(src, "check", "--emit-bmeta", "relay.kova")
        [pin] = json.loads(raw)["summary"]["dependencies"]
        assert pin["package"] == "nested.identity"
        assert pin["instance"] == direct["package_instance"]
        assert "import nested.identity\n" in json.loads(raw)["declarations"]
        (offline / "relay.bmeta").write_text(raw)
        shutil.rmtree(src)
        (offline / "main.kova").write_text(
            "package app\nimport relay\nfn main() -> i64 { return relay.answer() - 42 }\n")
        cli(offline, "check", "main.kova")

    def test_offline_sync_capture(self):
        for bound in [False, True]:
            with self.subTest(case=(bound)):
                tmp_path = self.workspace()
                annotation = "@thread_bound\n" if bound else ""
                offline_header(tmp_path, annotation + "pub struct Token { pub value: i64 }\n")
                (tmp_path / "main.kova").write_text("""package app
            import library
            fn invoke(work: sync fn() -> i64) -> i64 { return work() }
            fn run_it(t: library.Token) -> i64 {
                return invoke(|| { return t.value })
            }
            """)
                result = cli(tmp_path, "check", "main.kova", ok=not bound)
                if bound:
                    assert "E0729" in result and "sync fn" in result


if __name__ == "__main__":
    unittest.main()
