"""Inventory consuming destructors on every compilable stdlib @unique struct."""

import re
from pathlib import Path


STDLIB = Path(__file__).resolve().parents[2] / "std"
UNIQUE = re.compile(r"(?m)^\s*@unique\b\s+(?:@[^\n]+\n\s*)*(?:pub\s+)?struct\s+(\w+)")
IMPL = re.compile(r"(?m)^(?:pub\s+)?impl\s*(?:\[[^\n]+?\]\s*)?(\w+)[^\n]*\{")
DESTROY = re.compile(r"\bpub\s+fn\s+destroy\s*\(\s*move\s+self\s*\)\s*->\s*void\b")

# Existing signatures outside the KOV-1460 write set.
EXISTING_EXCEPTIONS = {
    ("collections/inline_vec/small_vec.keel", "SmallVec"),
    ("compress/bounded_stream/deflate_stream.keel", "DeflateReader"),
    ("compress/bounded_stream/deflate_stream.keel", "DeflateWriter"),
    ("compress/bounded_stream/gzip_stream.keel", "GzipReader"),
    ("compress/bounded_stream/gzip_stream.keel", "GzipWriter"),
    ("crypto/crypto.keel", "SecretBytes"),
    ("fs/fs.keel", "File"),
    ("fs/fs.keel", "ScopedTempFile"),
    ("mem/mem.keel", "FrozenIsland"),
    ("mem/mem.keel", "MutIsland"),
    ("net/udp.keel", "UdpSocket"),
    ("sync/channel.keel", "SendPermit"),
}


def test_stdlib_unique_destructors():
    missing = set()
    for path in sorted(STDLIB.rglob("*")):
        if path.suffix not in {".keel", ".kova"}:
            continue
        source = path.read_text(encoding="utf-8")
        if (
            path.suffix == ".kova"
            and path.with_suffix(".keel").is_file()
            and source.startswith(("// Reference-only ", "// Keel public API reference "))
        ):
            continue
        source = re.sub(r"/\*.*?\*/|//[^\n]*", "", source, flags=re.S)
        impls = IMPL.split(source)
        destructors = {
            name for name, body in zip(impls[1::2], impls[2::2]) if DESTROY.search(body)
        }
        missing.update(
            (path.relative_to(STDLIB).as_posix(), name)
            for name in UNIQUE.findall(source)
            if name not in destructors
        )

    assert not missing - EXISTING_EXCEPTIONS, sorted(missing - EXISTING_EXCEPTIONS)
