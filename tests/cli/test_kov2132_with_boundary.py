"""KOV-2132. Check invalid consumers without executing them."""

from pathlib import Path
import sys
import tempfile

from test_kov2131_policy_boundary import probe


def loans(compiler, root):
    header = """import std.mem.{ArenaMgr, ByteSize, ScopeArena, QuotaArenaMgr}
struct Item { value: i64 }
"""
    for name, create, retire in (
        ("reset", 'mut arena = ScopeArena.named(4096, "inner") catch { return }', "arena.reset()"),
        ("destroy", "arena = ArenaMgr.create(ByteSize.b(4096))", "arena.destroy()"),
        ("provider", "arena = QuotaArenaMgr.create(ByteSize.b(4096))", "unsafe { arena.reset() }"),
    ):
        start = header + f"""
fn consumer() {{
    let outer = ArenaMgr.create(ByteSize.b(4096))
    let {create}
    with (mem: outer) {{
        let old = new Item {{ value: 17 }}
        let item = with (mem: arena) {{ new Item {{ value: 42 }} }}
        let restored = new Item {{ value: 23 }}
"""
        end = """
        assert_eq(old.value + restored.value, 40)
    }
    outer.destroy()
}
"""
        read = "        assert_eq(item.value, 42)\n"
        release = "        " + retire + "\n"
        probe(compiler, root, name + "_idle", start + read + release + end)
        probe(compiler, root, name + "_live", start + release + read + end,
              "fn consumer", "E0712")

    probe(compiler, root, "escape", header + """
fn leak() -> ref Item {
    let arena = ArenaMgr.create(ByteSize.b(4096))
    defer arena.destroy()
    return with (mem: arena) { new Item { value: 42 } }
}
""", "return with", "E0712")


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as directory:
        loans(Path(sys.argv[1]).resolve(), Path(directory))
