#!/usr/bin/env python3
"""Bidirectional CLI interoperability gate for KOV-71 `std.compress`.

Verifies pure-Kovar codecs and archives in BOTH directions against host tools:
  - RFC 1951 / 1952: `/usr/bin/gzip` (`-1`, `-6`, `-9` Dynamic Huffman) & Python `zlib`
  - RFC 8878: `/usr/bin/zstd` (`-1`, `-3`, `-9`, `-19` FSE + 1/4-stream Huffman)
  - LZ4 Frame: `/usr/bin/lz4` (`-1`, `-9`)
  - RFC 7932: `/usr/bin/brotli` (`-q 0`, `-q 1`, `-q 5`, `-q 9`, `-q 11`)
  - POSIX USTAR / PAX Tar: GNU `/usr/bin/tar --format=posix`
  - PKWARE Zip: `/usr/bin/unzip` & Python `zipfile` (`ZIP_STORED`, `ZIP_DEFLATED`)
"""

import io
import os
import shutil
import subprocess
import tarfile
import tempfile
import unittest
import zipfile
import zlib


TOOL_BIN = os.environ.get("KEEL_COMPRESS_INTEROP_BIN", "")


def run_kovar(op: str, fmt: str, payload: bytes, workdir: str) -> bytes:
    in_file = os.path.join(workdir, "in.bin")
    out_file = os.path.join(workdir, "out.bin")
    with open(in_file, "wb") as f:
        f.write(payload)
    subprocess.run([TOOL_BIN, op, fmt, workdir, "in.bin", "out.bin"], check=True)
    with open(out_file, "rb") as f:
        return f.read()


@unittest.skipUnless(TOOL_BIN and os.path.exists(TOOL_BIN), "KEEL_COMPRESS_INTEROP_BIN not set")
class StdCompressCliInteropTest(unittest.TestCase):
    PAYLOADS = [
        b"",
        b"hello kovar std.compress!",
        (b'{"svc":"gateway","status":200,"codec":"pure-kovar-zero-dlopen"}\n' * 120),
        bytes((i * 37) & 0xFF for i in range(2048)) + b"\x00\xff" * 512,
    ]

    def test_deflate_and_zlib_bidirectional(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            for data in self.PAYLOADS:
                # Kovar -> Python zlib
                kc_zl = run_kovar("encode", "zlib", data, tmp)
                self.assertEqual(zlib.decompress(kc_zl), data)
                kc_df = run_kovar("encode", "deflate", data, tmp)
                self.assertEqual(zlib.decompress(kc_df, -15), data)

                # Python zlib (levels 1, 6, 9 Dynamic Huffman) -> Kovar
                for level in (1, 6, 9):
                    py_zl = zlib.compress(data, level)
                    self.assertEqual(run_kovar("decode", "zlib", py_zl, tmp), data)
                    co = zlib.compressobj(level, zlib.DEFLATED, -15)
                    py_df = co.compress(data) + co.flush()
                    self.assertEqual(run_kovar("decode", "deflate", py_df, tmp), data)

    def test_gzip_cli_bidirectional(self) -> None:
        if not shutil.which("gzip"):
            self.skipTest("gzip CLI not installed")
        with tempfile.TemporaryDirectory() as tmp:
            for data in self.PAYLOADS:
                kc_gz = run_kovar("encode", "gzip", data, tmp)
                sys_dec = subprocess.check_output(["gzip", "-d", "-c"], input=kc_gz)
                self.assertEqual(sys_dec, data)

                for flag in ("-1", "-6", "-9"):
                    # Include filename header via temp file on -9 as well
                    src_p = os.path.join(tmp, "sample.bin")
                    with open(src_p, "wb") as f:
                        f.write(data)
                    sys_gz = subprocess.check_output(["gzip", flag, "-c", src_p])
                    self.assertEqual(run_kovar("decode", "gzip", sys_gz, tmp), data)

    def test_zstd_cli_bidirectional(self) -> None:
        if not shutil.which("zstd"):
            self.skipTest("zstd CLI not installed")
        with tempfile.TemporaryDirectory() as tmp:
            for data in self.PAYLOADS:
                kc_zs = run_kovar("encode", "zstd", data, tmp)
                sys_dec = subprocess.check_output(["zstd", "-d", "-q", "-c"], input=kc_zs)
                self.assertEqual(sys_dec, data)

                for level in ("-1", "-3", "-9", "-19"):
                    sys_zs = subprocess.check_output(["zstd", level, "--check", "-q", "-c"], input=data)
                    self.assertEqual(run_kovar("decode", "zstd", sys_zs, tmp), data)

    def test_lz4_cli_bidirectional(self) -> None:
        if not shutil.which("lz4"):
            self.skipTest("lz4 CLI not installed")
        with tempfile.TemporaryDirectory() as tmp:
            for data in self.PAYLOADS:
                kc_l4 = run_kovar("encode", "lz4", data, tmp)
                sys_dec = subprocess.check_output(["lz4", "-d", "-q", "-c"], input=kc_l4)
                self.assertEqual(sys_dec, data)

                for level in ("-1", "-9"):
                    sys_l4 = subprocess.check_output(["lz4", level, "-q", "-c"], input=data)
                    self.assertEqual(run_kovar("decode", "lz4", sys_l4, tmp), data)

    def test_brotli_cli_bidirectional(self) -> None:
        if not shutil.which("brotli"):
            self.skipTest("brotli CLI not installed")
        # Non-dictionary structured payloads exercise pure RFC 7932 LZ77 + Simple/Complex prefix trees
        samples = [
            b"",
            b"0123456789" * 40,
            bytes((65 + (i % 12)) for i in range(600)),
            b"\x00\x01\x02\x03\xfe\xff" * 200,
        ]
        with tempfile.TemporaryDirectory() as tmp:
            for data in samples:
                kc_br = run_kovar("encode", "brotli", data, tmp)
                sys_dec = subprocess.check_output(["brotli", "-d", "-c"], input=kc_br)
                self.assertEqual(sys_dec, data)

                for q in ("0", "1", "5", "9", "11"):
                    sys_br = subprocess.check_output(["brotli", "-q", q, "-c"], input=data)
                    self.assertEqual(run_kovar("decode", "brotli", sys_br, tmp), data)

    def test_tar_cli_bidirectional(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sample = b"binary-\x00-\xff-tar-payload" * 30
            kc_tar = run_kovar("encode", "tar", sample, tmp)
            tar_path = os.path.join(tmp, "kovar.tar")
            with open(tar_path, "wb") as f:
                f.write(kc_tar)
            out_dir = os.path.join(tmp, "untar")
            os.makedirs(out_dir, exist_ok=True)
            subprocess.run(["tar", "-xf", tar_path, "-C", out_dir], check=True)
            with open(os.path.join(out_dir, "sub/hello.txt"), "rb") as f:
                self.assertEqual(f.read(), b"hello from kovar tar\n")
            long_rel = "nested/deep_pax_path_for_gnu_tar_verification_0123456789_0123456789_0123456789_0123456789_0123456789_0123456789.bin"
            with open(os.path.join(out_dir, long_rel), "rb") as f:
                self.assertEqual(f.read(), sample)

            # System PAX tar -> Kovar TarReader
            buf = io.BytesIO()
            with tarfile.open(fileobj=buf, mode="w", format=tarfile.PAX_FORMAT) as tf:
                for name, body in [("a/one.txt", b"first"), ("b/深层路径_pax_utf8.txt", b"second-pax")]:
                    ti = tarfile.TarInfo(name)
                    ti.size = len(body)
                    tf.addfile(ti, io.BytesIO(body))
            decoded = run_kovar("decode", "tar", buf.getvalue(), tmp)
            self.assertEqual(decoded, "a/one.txt:first|b/深层路径_pax_utf8.txt:second-pax|".encode("utf-8"))

    def test_ustar_prefix_is_joined_with_name(self) -> None:
        prefix = "a" * 110
        path = prefix + "/payload.txt"
        payload = b"prefixed USTAR entry"
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w", format=tarfile.USTAR_FORMAT) as archive:
            entry = tarfile.TarInfo(path)
            entry.size = len(payload)
            archive.addfile(entry, io.BytesIO(payload))
        wire = buf.getvalue()
        self.assertEqual(wire[345:345 + len(prefix)], prefix.encode())
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(run_kovar("decode", "tar", wire, tmp), path.encode() + b":" + payload + b"|")

    def test_zip_cli_bidirectional(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sample = b"zip-deflate-payload-" * 80
            kc_zip = run_kovar("encode", "zip", sample, tmp)
            zip_path = os.path.join(tmp, "kovar.zip")
            with open(zip_path, "wb") as f:
                f.write(kc_zip)
            if shutil.which("unzip"):
                out_dir = os.path.join(tmp, "unzip")
                subprocess.run(["unzip", "-q", zip_path, "-d", out_dir], check=True)
                with open(os.path.join(out_dir, "meta/stored.txt"), "rb") as f:
                    self.assertEqual(f.read(), b"stored entry payload\n")
                with open(os.path.join(out_dir, "data/deflated.bin"), "rb") as f:
                    self.assertEqual(f.read(), sample)

            # System zipfile (Stored + Deflated) -> Kovar ZipReader
            zbuf = io.BytesIO()
            with zipfile.ZipFile(zbuf, "w") as zf:
                zf.writestr("dir/plain.txt", b"plain-bytes", compress_type=zipfile.ZIP_STORED)
                zf.writestr("dir/comp.txt", b"compressed-" * 50, compress_type=zipfile.ZIP_DEFLATED)
            decoded = run_kovar("decode", "zip", zbuf.getvalue(), tmp)
            expected = b"dir/plain.txt:plain-bytes|dir/comp.txt:" + (b"compressed-" * 50) + b"|"
            self.assertEqual(decoded, expected)


if __name__ == "__main__":
    unittest.main()
