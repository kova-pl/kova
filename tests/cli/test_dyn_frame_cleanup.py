"""Check an imported dynamic value across real cancellation, including its last use."""

import unittest

import test_v051_dyn_clients as clients


def synchronous(source):
    for method in ("read", "tag"):
        source = source.replace(f"    fn {method}", f"    @no_suspend\n    fn {method}")
    return source.replace("pub fn make(", "@no_suspend\npub fn make(")


class DynamicFrame(unittest.TestCase):
    def setUp(self):
        clients.DynClients.setUp(self)
        self.env.update(KOVA_TEST_CARRIERS="local", KOVA_FRAME_TRACE="1",
                        KEEL_CGU_COUNT="1", KEEL_FRONTEND_CACHE="0", KEEL_CGU_CACHE="0")

    invoke = clients.DynClients.invoke

    def compile_pair(self, provider, source, opt):
        obj = self.root / "provider.o"
        self.metadata.unlink(missing_ok=True)
        self.provider.write_text(provider)
        self.invoke(clients.KOVA, "build", self.provider, f"--opt={opt}",
                    "--verify-llvm", "--emit-obj", "-o", obj)
        self.metadata.write_text(self.invoke(clients.KOVA, "check", self.provider, "--emit-bmeta").stdout)
        self.provider.unlink()
        self.client.write_text(source)
        self.invoke(clients.KOVA, "build", self.client, f"--opt={opt}", "--verify-llvm",
                    "--coro-mode=stackless", f"--link-lib={obj}", "-o", self.exe)

    def test_synchronous_slot_after_cancellation(self):
        provider = synchronous(clients.COMPACT.replace("trait Source {", "trait Source: NoDrop {"))
        source = (clients.ROOT / "tests/v051_carriers/cancel.kova").read_text()
        source = source.replace("package carriers.cancel", "package client\nimport provider.{Pair, Source, make}")
        source = source.replace("    // KEEL_IO", "    let value = make()\n    // KEEL_IO")
        source = source.replace('    println("canceled")', """    let row = value.read(2)
    assert_eq(row.left + row.right, 42)
    assert_eq(value.tag(), 1)
    println("final read")""")
        for opt in (0, 2):
            with self.subTest(opt=opt):
                self.compile_pair(provider, source, opt)
                result = self.invoke(self.exe, expected=42)
                self.assertRegex(result.stdout, r"^owner [1-9][0-9]*\ncancel requested\nfinal read\ndrained\n$")
                self.assertIn("kova-frame event=pending", result.stderr)

    def test_imported_optional_owner_drops_after_last_read(self):
        provider = synchronous(clients.owned_provider("Compact", clients.COMPACT)) + """
@io
@no_suspend
pub fn acquire(ticket: i64) -> Option[dyn Source[Item = Pair]] {
    return Some(make(ticket))
}
"""
        source = (clients.ROOT / "tests/v051_carriers/cancel.kova").read_text()
        source = source.replace("package carriers.cancel", "package client\nimport provider.{Pair, Source, acquire}")
        source = source.replace("    // KEEL_IO", """    let item = acquire(n)
    defer {
        match item {
            Some(value) => {
                let row = value.read(2)
                assert_eq(row.left + row.right, 42)
                println("final read")
            },
            None => { assert(false) },
        }
    }
    // KEEL_IO""")
        for opt in (0, 2):
            with self.subTest(opt=opt):
                self.compile_pair(provider, source, opt)
                for mode in ("local", "4"):
                    self.env["KOVA_TEST_CARRIERS"] = mode
                    result = self.invoke(self.exe, expected=42)
                    self.assertRegex(result.stdout, r"^owner [1-9][0-9]*\ncancel requested\ncanceled\nfinal read\ndrop 41\ndrained\n$")
                    self.assertIn("kova-frame event=pending", result.stderr)


if __name__ == "__main__":
    unittest.main()
