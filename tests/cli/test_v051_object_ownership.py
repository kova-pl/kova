"""Link separately built packages against a single runtime and shared SDK."""

import re
import shutil
import unittest

import test_v051_dyn_clients as dyn


class ObjectOwnership(unittest.TestCase):
    def setUp(self):
        self.t = dyn.DynClients()
        self.addCleanup(self.t.doCleanups)
        self.t.setUp()
        self.nm = shutil.which("llvm-nm") or shutil.which("nm")
        self.assertTrue(self.nm, "inspect native definitions with llvm-nm or nm")

    def definitions(self, path):
        out = self.t.invoke(self.nm, "-g", path).stdout
        return re.findall(r"(?m)^[0-9a-fA-F]+\s+\w\s+_?(kova_fn_\S+)$", out)

    def test_shared_mem_from_metadata_and_independent_objects(self):
        t = self.t
        provider, client = t.root / "provider.o", t.root / "client.o"
        runner = t.root / "runner.kova"
        runner.write_text('extern "C" fn consume_arena() -> i64\n'
                          'fn main() -> i64 { return unsafe { consume_arena() } }\n')
        # Same private name, different behavior. This must not be resolved
        # by an arbitrary linker choice of the first weak definition.
        source = dyn.ARENA_PROVIDER.replace("copied: self.arena.limit_bytes()",
                                            "copied: self.arena.limit_bytes() + local_delta()")
        source += "fn local_delta() -> i64 { return 2 }\n"
        entry = dyn.ARENA_CLIENT.replace("fn main()", '@export("consume_arena")\nfn consume_arena()')
        entry = entry.replace("let n = row.copied", "let n = row.copied + local_delta()")
        entry += "fn local_delta() -> i64 { return -2 }\n"
        for level in (0, 2):
            with self.subTest(opt=level):
                flag = f"--opt={level}"
                t.env["KEEL_FRONTEND_CACHE"] = "1" if level == 0 else "0"
                t.provider.write_text(source)
                t.metadata.write_text(t.invoke(dyn.KOVA, "check", t.provider, "--emit-bmeta").stdout)
                t.invoke(dyn.KOVA, "build", t.provider, "--verify-llvm", "--emit-obj", flag, "-o", provider)
                t.provider.unlink()
                t.client.write_text(entry)
                t.invoke(dyn.KOVA, "build", t.client, "--verify-llvm", "--emit-obj", flag, "-o", client)
                definitions = self.definitions(provider)
                self.assertTrue(any(name.startswith("kova_fn_bind$dynabi$") for name in definitions))
                self.assertFalse(any("local_delta" in name or "$pattern." in name for name in definitions))
                overlap = set(definitions) & set(self.definitions(client))
                self.assertTrue(overlap)
                for name in overlap:
                    self.assertRegex(name, r"\$instance\$[0-9a-f]{64}$")
                # Exercise a normal executable consumer as well as two
                # frozen .o files plus a third, SDK-independent runner.
                t.client.write_text(dyn.ARENA_CLIENT.replace("let n = row.copied", "let n = row.copied - 2"))
                t.native([], flag, f"--link-lib={provider}")
                t.metadata.unlink()
                t.client.unlink()
                for left, right in ((provider, client), (client, provider)):
                    t.invoke(dyn.KOVA, "build", runner, "--verify-llvm", flag,
                             f"--link-lib={left}", f"--link-lib={right}", "-o", t.exe)
                    t.invoke(t.exe, expected=42)
                    if level == 0:
                        # Hidden package definitions can become local in the
                        # final binary. Count all symbols at this point.
                        symbol = next(name for name in overlap if ".ArenaMgr.limit_bytes$" in name)
                        linked = t.invoke(self.nm, t.exe).stdout
                        self.assertEqual(sum(row.endswith(symbol) for row in linked.splitlines()), 1)

    def test_unqualified_metadata_distinguishes_native_from_c_entries(self):
        t = self.t
        t.provider.write_text('package provider\npub fn answer() -> i64 { return 40 }\n'
                              'pub extern "C" fn extra() -> i64\n')
        t.client.write_text('package client\nimport provider.{answer, extra}\n'
                            'fn main() -> i64 { return answer() + unsafe { extra() } }\n')
        bridge = t.root / "bridge.kova"
        bridge.write_text('@export("extra")\nfn exported_extra() -> i64 { return 2 }\n')
        host, obj, kir = t.root / "host.o", t.root / "provider.o", t.root / "consumer.kir"
        t.invoke(dyn.KOVA, "build", bridge, "--emit-obj", "-o", host)
        t.invoke(dyn.KOVA, "build", t.provider, "--emit-obj", "-o", obj)
        t.metadata.write_text(t.invoke(dyn.KOVA, "check", t.provider, "--emit-bmeta").stdout)
        t.provider.unlink()
        t.native([], f"--link-lib={obj}", f"--link-lib={host}", f"--emit-cbpir={kir}")
        lines = kir.read_text().splitlines()
        self.assertIn("IMPORT answer i64", lines)
        self.assertIn("EXT extra i64", lines)

    def test_conflicting_public_definition_is_not_coalesced(self):
        t = self.t
        args = []
        for n in (40, 41):
            t.provider.write_text(dyn.COMPACT.replace("value: 40", f"value: {n}"))
            obj = t.root / f"provider-{n}.o"
            t.invoke(dyn.KOVA, "build", t.provider, "--verify-llvm", "--emit-obj", "-o", obj)
            args.append(f"--link-lib={obj}")
        t.metadata.write_text(t.invoke(dyn.KOVA, "check", t.provider, "--emit-bmeta").stdout)
        t.provider.unlink()
        report = t.invoke(dyn.KOVA, "build", t.client, *args, "-o", t.exe, expected=4)
        self.assertIn("make$dynabi$", report.stderr)
        self.assertFalse(t.exe.exists())


if __name__ == "__main__":
    unittest.main()
