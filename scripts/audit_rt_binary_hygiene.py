#!/usr/bin/env python3
"""Audit production runtime archives/binaries for seed_sched_stubs leakage and TLS/section budgets."""

import argparse
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys

# Symbols emitted exclusively by bootstrap/seed_sched_stubs.c (never by production Kova runtime).
# Note: keel_atomic_i64_{load,store,fetch_add} are NOT listed here because
# runtime/coro/c_abi_exports.kova legitimately exports them in production builds.
FORBIDDEN_SEED_ONLY_SYMBOLS = frozenset({
    "keel_fn_keel_vthread_entry",
})

# Archive member patterns that indicate bootstrap stub linkage.
FORBIDDEN_ARCHIVE_MEMBER_RE = re.compile(
    r"(?:^|/)(?:lib)?(?:keel_)?seed_(?:sched|io|net|wait|cancel|causal|obs|cold|mem|types|debug_os|fs_cache|sim)_stubs(?:\.c)?\.obj?$"
    r"|(?:^|/)seed_core_compat(?:\.c)?\.obj?$"
    r"|(?:^|/)seed_sched_stubs(?:\.c)?\.o$",
    re.IGNORECASE,
)

# Minimum plausible code size (bytes) for real Kova scheduler functions in a linked binary.
# bootstrap/seed_sched_stubs.c emits 8-44B trivial/abort bodies for these symbols.
MIN_PROD_SYMBOL_SIZES = {
    "kova_sched_deque_push": 24,
    "kova_sched_deque_pop": 24,
    "kova_sched_deque_steal": 24,
    "kova_sched_edf_repair": 32,
    "kova_mail_consume": 64,
    "kova_sl_runs_here": 24,
}

DEFAULT_MAX_STATIC_TLS_BYTES = 16384  # 16 KiB hard budget for production static TLS


def normalize_symbol(symbol: str) -> str:
    s = symbol.strip()
    if s.startswith("_"):
        s = s[1:]
    s = re.sub(r"@@\d+$", "", s)
    return s


def _decode_gnu_strtab_name(strtab: bytes, offset: int) -> str:
    """Resolve a GNU `ar` long member name from the `//` string table."""
    if offset < 0 or offset >= len(strtab):
        return ""
    end = strtab.find(b"\n", offset)
    raw = strtab[offset:] if end == -1 else strtab[offset:end]
    raw = raw.rstrip(b"\r\0")
    if raw.endswith(b"/"):
        raw = raw[:-1]
    return raw.decode("utf-8", errors="replace")


def read_ar_members(path: Path) -> list[str]:
    """Read member object names from GNU (`//` + `/<off>`) and BSD (`#1/<len>`) static archives."""
    raw_entries: list[tuple[str, bytes]] = []
    gnu_strtab = b""
    with path.open("rb") as f:
        if f.read(8) != b"!<arch>\n":
            return []
        while True:
            hdr = f.read(60)
            if len(hdr) < 60 or hdr[58:60] != b"`\n":
                break
            raw_name = hdr[:16].rstrip(b" ")
            size = int(hdr[48:58].strip())
            body_start = f.tell()
            if raw_name == b"//":
                gnu_strtab = f.read(size)
            elif raw_name.startswith(b"#1/"):
                ext_len = int(raw_name[3:])
                name = f.read(ext_len).rstrip(b"\0").decode("utf-8", errors="replace")
                if name not in ("/", "//", "/SYM64/") and not name.startswith("__.SYMDEF"):
                    raw_entries.append(("bsd", name.rstrip("/").encode("utf-8")))
            else:
                name = raw_name.decode("utf-8", errors="replace")
                if name in ("/", "/SYM64/") or name.startswith("__.SYMDEF"):
                    pass
                elif re.fullmatch(r"/\d+", name):
                    raw_entries.append(("gnu_ref", name[1:].encode("ascii")))
                else:
                    raw_entries.append(("plain", name.rstrip("/").encode("utf-8")))
            next_pos = body_start + size + (size % 2)
            f.seek(next_pos)

    members: list[str] = []
    for kind, payload in raw_entries:
        if kind == "gnu_ref":
            offset = int(payload.decode("ascii"))
            resolved = _decode_gnu_strtab_name(gnu_strtab, offset)
            if not resolved:
                raise RuntimeError(f"invalid GNU ar long-name reference /{offset} in {path}")
            members.append(resolved)
        else:
            members.append(payload.decode("utf-8", errors="replace"))
    return members


def detect_format(path: Path) -> str:
    with path.open("rb") as f:
        magic = f.read(8)
    if magic == b"!<arch>\n":
        return "archive"
    if magic[:4] in (
        b"\xfe\xed\xfa\xce", b"\xfe\xed\xfa\xcf",
        b"\xce\xfa\xed\xfe", b"\xcf\xfa\xed\xfe",
        b"\xca\xfe\xba\xbe", b"\xca\xfe\xba\xbf",
    ):
        return "macho"
    if magic[:4] == b"\x7fELF":
        return "elf"
    if magic[:2] == b"MZ":
        return "pe"
    return "unknown"


def _empty_buckets() -> dict[str, int]:
    return {"text": 0, "rodata": 0, "data": 0, "bss": 0, "tdata": 0, "tbss": 0, "thread_vars": 0}


def parse_macho_size_m(text: str) -> tuple[dict[str, int], int]:
    """Parse `size -m` output into (normalized section buckets, parsed section count)."""
    buckets = _empty_buckets()
    cur_seg = ""
    count = 0
    for line in text.splitlines():
        m_seg = re.match(r"^Segment\s+(\S+):", line)
        if m_seg:
            cur_seg = m_seg.group(1)
            continue
        m_sec = re.match(r"^\s*Section\s+(\S+):\s+(\d+)", line)
        if not m_sec:
            continue
        count += 1
        sec, sz = m_sec.group(1), int(m_sec.group(2))
        if sec == "__text" or sec == "__stubs":
            buckets["text"] += sz
        elif sec in ("__const", "__cstring", "__literals") and cur_seg in ("__TEXT", "__DATA_CONST"):
            buckets["rodata"] += sz
        elif sec == "__data":
            buckets["data"] += sz
        elif sec in ("__bss", "__common"):
            buckets["bss"] += sz
        elif sec == "__thread_data":
            buckets["tdata"] += sz
        elif sec == "__thread_bss":
            buckets["tbss"] += sz
        elif sec == "__thread_vars":
            buckets["thread_vars"] += sz
    buckets["static_tls_total"] = buckets["tdata"] + buckets["tbss"] + buckets["thread_vars"]
    return buckets, count


def parse_elf_readelf_sections(text: str) -> tuple[dict[str, int], int]:
    """Parse `readelf -SW` output into (normalized section buckets, parsed section count)."""
    buckets = _empty_buckets()
    count = 0
    sec_re = re.compile(r"^\s*\[\s*\d+\]\s+(\S+)?\s+([A-Z_]+)\s+[0-9a-fA-F]+\s+[0-9a-fA-F]+\s+([0-9a-fA-F]+)")
    for line in text.splitlines():
        m = sec_re.match(line)
        if not m:
            continue
        name, stype, sz = (m.group(1) or ""), m.group(2), int(m.group(3), 16)
        if stype == "NULL" or name == "NULL":
            continue
        count += 1
        if name == ".text" or name.startswith(".text."):
            buckets["text"] += sz
        elif name == ".rodata" or name.startswith(".rodata."):
            buckets["rodata"] += sz
        elif name == ".data" or name.startswith(".data."):
            buckets["data"] += sz
        elif name == ".bss" or name.startswith(".bss."):
            buckets["bss"] += sz
        elif name == ".tdata" or name.startswith(".tdata."):
            buckets["tdata"] += sz
        elif name == ".tbss" or name.startswith(".tbss."):
            buckets["tbss"] += sz
    buckets["static_tls_total"] = buckets["tdata"] + buckets["tbss"]
    return buckets, count


def parse_elf_objdump_sections(text: str) -> tuple[dict[str, int], int]:
    """Parse ELF `objdump -h` / `llvm-objdump -h` output (including .tdata/.tbss/.rodata)."""
    buckets = _empty_buckets()
    count = 0
    sec_re = re.compile(r"^\s*\d+\s+(\S+)\s+([0-9a-fA-F]+)\s+[0-9a-fA-F]+")
    for line in text.splitlines():
        m = sec_re.match(line)
        if not m:
            continue
        count += 1
        name, sz = m.group(1), int(m.group(2), 16)
        if name == ".text" or name.startswith(".text."):
            buckets["text"] += sz
        elif name == ".rodata" or name.startswith(".rodata."):
            buckets["rodata"] += sz
        elif name == ".data" or name.startswith(".data."):
            buckets["data"] += sz
        elif name == ".bss" or name.startswith(".bss."):
            buckets["bss"] += sz
        elif name == ".tdata" or name.startswith(".tdata."):
            buckets["tdata"] += sz
        elif name == ".tbss" or name.startswith(".tbss."):
            buckets["tbss"] += sz
    buckets["static_tls_total"] = buckets["tdata"] + buckets["tbss"]
    return buckets, count


def parse_pe_objdump_sections(text: str) -> tuple[dict[str, int], int]:
    """Parse PE/COFF `objdump -h` / `llvm-objdump -h` section headers."""
    buckets = _empty_buckets()
    count = 0
    sec_re = re.compile(r"^\s*\d+\s+(\S+)\s+([0-9a-fA-F]+)\s+[0-9a-fA-F]+")
    for line in text.splitlines():
        m = sec_re.match(line)
        if not m:
            continue
        count += 1
        name, sz = m.group(1), int(m.group(2), 16)
        if name == ".text":
            buckets["text"] += sz
        elif name == ".rdata":
            buckets["rodata"] += sz
        elif name == ".data":
            buckets["data"] += sz
        elif name == ".bss":
            buckets["bss"] += sz
        elif name == ".tls" or name.startswith(".tls$"):
            buckets["tdata"] += sz
    buckets["static_tls_total"] = buckets["tdata"] + buckets["tbss"]
    return buckets, count


def collect_symbols_and_sizes(path: Path) -> tuple[set[str], dict[str, int]]:
    """Extract defined global text/data symbols and estimated text symbol sizes."""
    nm = shutil.which("llvm-nm") or shutil.which("nm")
    if not nm:
        raise RuntimeError("neither llvm-nm nor nm is available on PATH")
    env = {**os.environ, "LC_ALL": "C"}
    proc = subprocess.run([nm, "-g", "-n", str(path)], capture_output=True, text=True, errors="replace", env=env)
    if proc.returncode != 0:
        raise RuntimeError(f"nm failed on {path}: {proc.stderr.strip()}")
    defined: set[str] = set()
    text_addrs: list[tuple[int, str]] = []
    for line in proc.stdout.splitlines():
        parts = line.split()
        if len(parts) == 3 and parts[1] in ("T", "t", "D", "d", "B", "b", "S", "s", "R", "r", "C"):
            name = normalize_symbol(parts[2])
            defined.add(name)
            if parts[1] in ("T", "t"):
                try:
                    text_addrs.append((int(parts[0], 16), name))
                except ValueError:
                    pass
    text_addrs.sort()
    sizes: dict[str, int] = {}
    for i, (addr, name) in enumerate(text_addrs):
        if i + 1 < len(text_addrs) and text_addrs[i + 1][0] >= addr:
            sizes[name] = text_addrs[i + 1][0] - addr
    return defined, sizes


def collect_sections(path: Path, fmt: str) -> dict[str, int]:
    """Inspect section headers; fail closed (raise RuntimeError) if unavailable or unparseable."""
    env = {**os.environ, "LC_ALL": "C"}
    if fmt == "macho":
        size_bin = shutil.which("size")
        if not size_bin:
            raise RuntimeError(f"section inspection failed: `size` tool missing for Mach-O {path}")
        proc = subprocess.run([size_bin, "-m", str(path)], capture_output=True, text=True, errors="replace", env=env)
        if proc.returncode != 0:
            raise RuntimeError(f"section inspection failed: size -m failed on {path}: {proc.stderr.strip()}")
        buckets, count = parse_macho_size_m(proc.stdout)
        if count == 0:
            raise RuntimeError(f"section inspection failed: unparseable Mach-O `size -m` output for {path}")
        return buckets

    if fmt == "elf":
        errors: list[str] = []
        readelf = shutil.which("llvm-readelf") or shutil.which("readelf")
        if readelf:
            proc = subprocess.run([readelf, "-SW", str(path)], capture_output=True, text=True, errors="replace", env=env)
            if proc.returncode == 0:
                buckets, count = parse_elf_readelf_sections(proc.stdout)
                if count > 0:
                    return buckets
                errors.append(f"unparseable readelf output for {path}")
            else:
                errors.append(f"readelf failed: {proc.stderr.strip()}")
        objdump = shutil.which("llvm-objdump") or shutil.which("objdump")
        if objdump:
            proc = subprocess.run([objdump, "-h", str(path)], capture_output=True, text=True, errors="replace", env=env)
            if proc.returncode == 0:
                buckets, count = parse_elf_objdump_sections(proc.stdout)
                if count > 0:
                    return buckets
                errors.append(f"unparseable ELF objdump output for {path}")
            else:
                errors.append(f"objdump failed: {proc.stderr.strip()}")
        detail = "; ".join(errors) if errors else "no ELF section inspection tool (readelf/objdump) on PATH"
        raise RuntimeError(f"section inspection failed for ELF {path}: {detail}")

    if fmt == "pe":
        objdump = shutil.which("llvm-objdump") or shutil.which("objdump")
        if not objdump:
            raise RuntimeError(f"section inspection failed: no objdump tool on PATH for PE {path}")
        proc = subprocess.run([objdump, "-h", str(path)], capture_output=True, text=True, errors="replace", env=env)
        if proc.returncode != 0:
            raise RuntimeError(f"section inspection failed: objdump -h failed on PE {path}: {proc.stderr.strip()}")
        buckets, count = parse_pe_objdump_sections(proc.stdout)
        if count == 0:
            raise RuntimeError(f"section inspection failed: unparseable PE objdump output for {path}")
        return buckets

    raise RuntimeError(f"section inspection failed: unsupported binary format {fmt!r} for {path}")


def audit_artifact(
    path: Path,
    max_static_tls_bytes: int,
    allow_seed_stubs: bool = False,
    check_stub_sizes: bool = True,
) -> dict:
    fmt = detect_format(path)
    violations: list[str] = []
    report: dict = {
        "path": str(path),
        "format": fmt,
        "file_bytes": path.stat().st_size,
        "seed_stub_members": [],
        "forbidden_seed_symbols": [],
        "suspicious_stub_sized_symbols": {},
        "sections": {},
        "max_static_tls_bytes": max_static_tls_bytes,
        "violations": violations,
        "ok": True,
    }

    if fmt == "unknown":
        violations.append(f"unsupported or unrecognized binary format for {path}")
        report["ok"] = False
        return report

    if fmt == "archive":
        try:
            members = read_ar_members(path)
        except RuntimeError as err:
            violations.append(str(err))
            members = []
        report["archive_member_count"] = len(members)
        bad_members = [m for m in members if FORBIDDEN_ARCHIVE_MEMBER_RE.search(m)]
        report["seed_stub_members"] = bad_members
        if bad_members and not allow_seed_stubs:
            violations.append(f"forbidden bootstrap stub archive members: {', '.join(bad_members)}")

    try:
        defined, sym_sizes = collect_symbols_and_sizes(path)
    except RuntimeError as err:
        violations.append(str(err))
        defined, sym_sizes = set(), {}

    bad_syms = sorted(defined & FORBIDDEN_SEED_ONLY_SYMBOLS)
    report["forbidden_seed_symbols"] = bad_syms
    if bad_syms and not allow_seed_stubs:
        violations.append(f"forbidden bootstrap seed-only symbols: {', '.join(bad_syms)}")

    if fmt in ("macho", "elf", "pe"):
        try:
            sections = collect_sections(path, fmt)
            report["sections"] = sections
            tls_total = sections.get("static_tls_total", 0)
            if max_static_tls_bytes >= 0 and tls_total > max_static_tls_bytes:
                violations.append(
                    f"static TLS size {tls_total}B exceeds hard budget {max_static_tls_bytes}B"
                )
        except RuntimeError as err:
            violations.append(str(err))

        if check_stub_sizes and not allow_seed_stubs:
            tiny: dict[str, int] = {}
            for sym, min_bytes in sorted(MIN_PROD_SYMBOL_SIZES.items()):
                if sym in sym_sizes and sym_sizes[sym] < min_bytes:
                    tiny[sym] = sym_sizes[sym]
            report["suspicious_stub_sized_symbols"] = tiny
            if tiny:
                detail = ", ".join(f"{k}={v}B" for k, v in tiny.items())
                violations.append(f"scheduler symbols match stub-sized bodies: {detail}")

    report["ok"] = not violations
    return report


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("artifacts", nargs="+", type=Path, help="archive(s) or linked binary/binaries to audit")
    parser.add_argument("--max-static-tls-bytes", type=int, default=DEFAULT_MAX_STATIC_TLS_BYTES)
    parser.add_argument("--allow-seed-stubs", action="store_true", help="do not fail on bootstrap stub linkage")
    parser.add_argument("--no-stub-size-check", action="store_true", help="skip function-size stub heuristic")
    parser.add_argument("--json-out", type=Path, help="write JSON report to file")
    args = parser.parse_args(argv)

    results = []
    overall_ok = True
    for artifact in args.artifacts:
        if not artifact.is_file():
            print(f"ERROR: artifact not found: {artifact}", file=sys.stderr)
            return 2
        rep = audit_artifact(
            artifact,
            max_static_tls_bytes=args.max_static_tls_bytes,
            allow_seed_stubs=args.allow_seed_stubs,
            check_stub_sizes=not args.no_stub_size_check,
        )
        results.append(rep)
        if not rep["ok"]:
            overall_ok = False

    payload = json.dumps({"ok": overall_ok, "artifacts": results}, indent=2) + "\n"
    if args.json_out:
        args.json_out.parent.mkdir(parents=True, exist_ok=True)
        args.json_out.write_bytes(payload.encode("utf-8"))
    sys.stdout.write(payload)
    return 0 if overall_ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
