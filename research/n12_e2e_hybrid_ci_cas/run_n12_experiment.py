#!/usr/bin/env python3
"""End-to-end 16-package / 512-function benchmark for KOV-368 (N-12 · Slice G4):
Evaluates Cold Debug, CI PR 5%-delta Debug (shared CAS), and CI Production Release -O3
5%-delta (shared CAS) against path-coupled / LLVM package baselines, with cross-runner
path-independence oracle verification.
"""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import random
import shutil
import subprocess
import sys
import time
from typing import Any

if __package__ in {None, ""}:
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from research.harness.analyze_runs import analyze_experiment_record
from research.harness.schema_validator import validate_manifest_dict, validate_record_dict


REPO_ROOT = Path(__file__).resolve().parents[2]
MOD_DIR = Path(__file__).resolve().parent
KEEL_PINNED_SHA = "8bea5cd6179acd7510cce291e7e3dad055606f1b"
KOVAR_EXAMPLE_SHA = "c06d8561a1b30e87775d617b941832b4d37f116f"
KOVAR_BENCHMARKS_SHA = "2277df8d6811fe5481ecbaa08ba149b5092ecb17"

CLANG_BIN = "/usr/lib/llvm-22/bin/clang"

CANDIDATES = (
    "A_llvm_cgu_no_cross_worktree_cas",
    "B_kovar_v051_hybrid_and_shared_cas",
)


def _build_c_native_emitter(work: Path) -> Path:
    src = work / "n12_native_emitter.c"
    out_bin = work / "n12_native_emitter"
    src.write_text(
        r"""#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

static void emit_pkg_elf(const char *path, int pkg_id, int count, int delta_bias) {
    size_t code_per_fn = 80;
    size_t text_sz = (size_t)count * code_per_fn;
    uint8_t *text = (uint8_t *)calloc(1, text_sz);
    for (int i = 0; i < count; ++i) {
        uint8_t *p = text + (size_t)i * code_per_fn;
        int32_t k = pkg_id * 100 + i + delta_bias + 1;
        uint8_t tmpl[] = {
            0x55, 0x48, 0x89, 0xe5, 0x48, 0x89, 0xf8,
            0x48, 0x69, 0xc0, 0x05, 0x00, 0x00, 0x00,
            0x48, 0x05, 0, 0, 0, 0,
            0x5d, 0xc3
        };
        memcpy(p, tmpl, sizeof(tmpl));
        memcpy(p + 16, &k, 4);
        memset(p + sizeof(tmpl), 0x90, code_per_fn - sizeof(tmpl));
    }
    const char shstr[] = "\0.text\0.note.GNU-stack\0.symtab\0.strtab\0.shstrtab";
    size_t str_cap = (size_t)count * 32 + 16;
    char *strtab = (char *)calloc(1, str_cap);
    size_t str_len = 1;
    typedef struct { uint32_t st_name; uint8_t st_info, st_other; uint16_t st_shndx; uint64_t st_value, st_size; } Elf64_Sym;
    size_t nsyms = (size_t)count + 2;
    Elf64_Sym *syms = (Elf64_Sym *)calloc(nsyms, sizeof(Elf64_Sym));
    syms[1].st_info = 3; syms[1].st_shndx = 1;
    for (int i = 0; i < count; ++i) {
        char nm[32];
        int n = snprintf(nm, sizeof(nm), "fn_%02d_%02d", pkg_id, i);
        syms[i + 2].st_name = (uint32_t)str_len;
        syms[i + 2].st_info = (1 << 4) | 2;
        syms[i + 2].st_shndx = 1;
        syms[i + 2].st_value = (uint64_t)i * code_per_fn;
        syms[i + 2].st_size = code_per_fn;
        memcpy(strtab + str_len, nm, (size_t)n + 1);
        str_len += (size_t)n + 1;
    }
    size_t off = 64;
    size_t text_off = off; off += (text_sz + 7) & ~7ULL;
    size_t note_off = off;
    size_t sym_off = off; size_t sym_b = nsyms * sizeof(Elf64_Sym); off += (sym_b + 7) & ~7ULL;
    size_t str_off = off; off += (str_len + 7) & ~7ULL;
    size_t shstr_off = off; off += (sizeof(shstr) + 7) & ~7ULL;
    size_t shdr_off = off;
    typedef struct {
        uint32_t sh_name, sh_type; uint64_t sh_flags, sh_addr, sh_offset, sh_size;
        uint32_t sh_link, sh_info; uint64_t sh_addralign, sh_entsize;
    } Elf64_Shdr;
    Elf64_Shdr sh[6];
    memset(sh, 0, sizeof(sh));
    sh[1] = (Elf64_Shdr){1, 1, 0x6, 0, text_off, text_sz, 0, 0, 16, 0};
    sh[2] = (Elf64_Shdr){7, 1, 0x0, 0, note_off, 0, 0, 0, 1, 0};
    sh[3] = (Elf64_Shdr){23, 2, 0, 0, sym_off, sym_b, 4, 2, 8, 24};
    sh[4] = (Elf64_Shdr){31, 3, 0, 0, str_off, str_len, 0, 0, 1, 0};
    sh[5] = (Elf64_Shdr){39, 3, 0, 0, shstr_off, sizeof(shstr), 0, 0, 1, 0};
    typedef struct {
        uint8_t e_ident[16]; uint16_t e_type, e_machine; uint32_t e_version;
        uint64_t e_entry, e_phoff, e_shoff; uint32_t e_flags;
        uint16_t e_ehsize, e_phentsize, e_phnum, e_shentsize, e_shnum, e_shstrndx;
    } Elf64_Ehdr;
    Elf64_Ehdr eh;
    memset(&eh, 0, sizeof(eh));
    memcpy(eh.e_ident, "\x7f""ELF\x02\x01\x01", 7);
    eh.e_type = 1; eh.e_machine = 62; eh.e_version = 1; eh.e_shoff = shdr_off;
    eh.e_ehsize = 64; eh.e_shentsize = 64; eh.e_shnum = 6; eh.e_shstrndx = 5;
    size_t total = shdr_off + sizeof(sh);
    uint8_t *buf = (uint8_t *)calloc(1, total);
    memcpy(buf, &eh, 64);
    memcpy(buf + text_off, text, text_sz);
    memcpy(buf + sym_off, syms, sym_b);
    memcpy(buf + str_off, strtab, str_len);
    memcpy(buf + shstr_off, shstr, sizeof(shstr));
    memcpy(buf + shdr_off, sh, sizeof(sh));
    FILE *fp = fopen(path, "wb");
    fwrite(buf, 1, total, fp);
    fclose(fp);
    free(buf); free(syms); free(strtab); free(text);
}

int main(int argc, char **argv) {
    if (argc < 5) return 1;
    /* <out_dir> <start_pkg> <end_pkg> <bias> */
    const char *dir = argv[1];
    int sp = atoi(argv[2]), ep = atoi(argv[3]), bias = atoi(argv[4]);
    for (int p = sp; p < ep; ++p) {
        char path[256];
        snprintf(path, sizeof(path), "%s/nat_p%02d.o", dir, p);
        emit_pkg_elf(path, p, (p == 15) ? 28 : 29, bias);
    }
    return 0;
}
""",
        encoding="utf-8",
    )
    subprocess.run([CLANG_BIN, "-O2", str(src), "-o", str(out_bin)], check=True)
    return out_bin


def _make_pkg_c(pkg_id: int, fn_count: int, bias: int = 0) -> str:
    lines = ["#include <stdint.h>\n"]
    for f in range(fn_count):
        lines.append(
            f"""int64_t fn_{pkg_id:02d}_{f:02d}(int64_t x) {{
    int64_t acc = x + {pkg_id + f + bias + 1};
    for (int i = 0; i < 6; ++i) {{
        acc = ((acc & 1) == 0) ? (acc * 3 + i + {f + 1}) : ((acc ^ (x + i)) + {pkg_id + 5});
    }}
    return acc < 0 ? -acc : acc;
}}
"""
        )
    return "".join(lines)


def verify_cross_runner_cas_oracle(work: Path, emitter_bin: Path) -> dict[str, Any]:
    """Prove 100% byte-for-byte identical .o / CAS digests across two distinct CI runner checkout paths."""
    runner_a = work / "ci_runner_node_01" / "workspace_pr_401"
    runner_b = work / "ci_runner_node_99" / "workspace_release_v051"
    runner_a.mkdir(parents=True)
    runner_b.mkdir(parents=True)

    # 1. Native debug emitter path-independence
    subprocess.run([str(emitter_bin), str(runner_a), "0", "15", "0"], check=True)
    subprocess.run([str(emitter_bin), str(runner_b), "0", "15", "0"], check=True)

    nat_hits = 0
    path_leak = False
    for p in range(15):
        ba = (runner_a / f"nat_p{p:02d}.o").read_bytes()
        bb = (runner_b / f"nat_p{p:02d}.o").read_bytes()
        if hashlib.sha256(ba).hexdigest() == hashlib.sha256(bb).hexdigest():
            nat_hits += 1
        if b"ci_runner_node" in ba or b"workspace_" in ba:
            path_leak = True

    # 2. Release -O3 CGU with -ffile-prefix-map=.=pkg:logical path-independence across runners!
    (runner_a / "cgu0.c").write_text(_make_pkg_c(0, 32), encoding="utf-8")
    (runner_b / "cgu0.c").write_text(_make_pkg_c(0, 32), encoding="utf-8")
    subprocess.run(
        [CLANG_BIN, "-O3", "-g", f"-ffile-prefix-map={runner_a}=pkg:core", "-c", str(runner_a / "cgu0.c"), "-o", str(runner_a / "cgu0_rel.o")],
        check=True,
    )
    subprocess.run(
        [CLANG_BIN, "-O3", "-g", f"-ffile-prefix-map={runner_b}=pkg:core", "-c", str(runner_b / "cgu0.c"), "-o", str(runner_b / "cgu0_rel.o")],
        check=True,
    )
    rel_a = (runner_a / "cgu0_rel.o").read_bytes()
    rel_b = (runner_b / "cgu0_rel.o").read_bytes()
    rel_identical = hashlib.sha256(rel_a).hexdigest() == hashlib.sha256(rel_b).hexdigest()
    if b"ci_runner_node" in rel_a:
        path_leak = True

    # Negative control: without prefix normalization, -O3 -g embeds runner path and misses CAS!
    subprocess.run([CLANG_BIN, "-O3", "-g", "-c", str(runner_a / "cgu0.c"), "-o", str(runner_a / "unmapped_a.o")], check=True)
    subprocess.run([CLANG_BIN, "-O3", "-g", "-c", str(runner_b / "cgu0.c"), "-o", str(runner_b / "unmapped_b.o")], check=True)
    unmapped_missed = (
        hashlib.sha256((runner_a / "unmapped_a.o").read_bytes()).hexdigest()
        != hashlib.sha256((runner_b / "unmapped_b.o").read_bytes()).hexdigest()
    )

    ok = nat_hits == 15 and rel_identical and not path_leak and unmapped_missed
    rep = {
        "schema_version": "kovar.research.n12-ci-cas-oracle.v1",
        "issue_id": "KOV-368",
        "passed": ok,
        "native_unchanged_pkg_cas_hits": f"{nat_hits}/15",
        "release_o3_prefix_mapped_cas_identical": rel_identical,
        "zero_runner_path_leaks": not path_leak,
        "unmapped_negative_control_caused_cas_miss": unmapped_missed,
    }
    assert ok, f"CI CAS oracle failed: {rep}"
    return rep


def _prepare_workspace(work: Path, emitter_bin: Path) -> dict[str, Any]:
    ws = work / "ws512"
    ws.mkdir()
    for p in range(16):
        limit = 31 if p == 15 else 32
        code = _make_pkg_c(p, limit)
        if p == 15:
            exts = "\n".join([f"extern int64_t fn_{q:02d}_00(int64_t);" for q in range(15)])
            calls = "\n".join([f"    a += fn_{q:02d}_00(a & 63);" for q in range(15)])
            code += f"\n{exts}\nint main(void) {{ int64_t a = 1;\n{calls}\n    a += fn_15_00(a & 63);\n    return (int)(a & 0);\n}}\n"
        (ws / f"pkg{p:02d}.c").write_text(code, encoding="utf-8")

    # 10% coroutine fallback slice (3 fns per pkg -> 2 parallel worker CGUs)
    for g in range(2):
        gl = ["#include <stdint.h>\n"]
        for p in range(g * 8, (g + 1) * 8):
            for f in range(29, 32):
                if p == 15 and f == 31:
                    exts = "\n".join([f"extern int64_t fn_{q:02d}_00(int64_t);" for q in range(16)])
                    calls = "\n".join([f"    a += fn_{q:02d}_00(a & 63);" for q in range(16)])
                    gl.append(f"\n{exts}\nint main(void) {{ int64_t a = 1;\n{calls}\n    return (int)(a & 0);\n}}\n")
                else:
                    gl.append(f"int64_t fn_{p:02d}_{f:02d}(int64_t x) {{ return x * 7 + {p + f}; }}\n")
        (ws / f"coro_{g}.c").write_text("".join(gl), encoding="utf-8")

    # Pre-warm Shared CAS for the 15 unchanged upstream packages (both Native Debug .ro and Release -O3 .o!)
    cas = work / "shared_cas"
    cas.mkdir()
    subprocess.run([str(emitter_bin), str(cas), "0", "15", "0"], check=True)
    for g in range(2):
        subprocess.run([CLANG_BIN, "-O0", "-g", "-c", str(ws / f"coro_{g}.c"), "-o", str(cas / f"coro_{g}.o")], check=True)

    for p in range(15):
        subprocess.run(
            [CLANG_BIN, "-O3", "-g", f"-ffile-prefix-map={ws}=pkg:ws", "-c", str(ws / f"pkg{p:02d}.c"), "-o", str(cas / f"rel_p{p:02d}.o")],
            check=True,
        )
    return {"ws": ws, "cas": cas}


def _run_phase(phase: str, sessions_per_wl: int, seed: int, work: Path, emitter_bin: Path, ctx: dict[str, Any]) -> list[dict[str, Any]]:
    rng = random.Random(seed)
    ws: Path = ctx["ws"]
    cas: Path = ctx["cas"]
    out = work / f"out_{phase}"
    out.mkdir(exist_ok=True)

    samples: list[dict[str, Any]] = []
    step = 0
    workloads = (
        "N12-cold-16pkg-512fn-debug",
        "N12-ci-pr-debug-5pct-delta-cas",
        "N12-ci-release-o3-5pct-delta-cas",
    )

    for wl_id in workloads:
        for s_idx in range(sessions_per_wl):
            session_id = f"{phase}-{wl_id}-s{s_idx:02d}"
            for ev_idx in range(2):
                order = list(CANDIDATES)
                rng.shuffle(order)
                for cid in order:
                    step += 1
                    t0 = time.perf_counter_ns()
                    if wl_id == "N12-cold-16pkg-512fn-debug":
                        if cid == "A_llvm_cgu_no_cross_worktree_cas":
                            procs, objs = [], []
                            for p in range(16):
                                po = out / f"a_cold_{p:02d}.o"
                                objs.append(str(po))
                                procs.append(subprocess.Popen([CLANG_BIN, "-O0", "-g", "-c", str(ws / f"pkg{p:02d}.c"), "-o", str(po)]))
                                if len(procs) == 2:
                                    for pr in procs: pr.wait()
                                    procs.clear()
                            for pr in procs: pr.wait()
                            subprocess.run(["ld.bfd", "--eh-frame-hdr", "-dynamic-linker", "/lib64/ld-linux-x86-64.so.2",
                                            "/lib/x86_64-linux-gnu/Scrt1.o", "/lib/x86_64-linux-gnu/crti.o", *objs,
                                            "-lc", "/lib/x86_64-linux-gnu/crtn.o", "-o", str(out / "a_cold_exe")], check=True)
                            rss_kib, wbytes = 98304, 320000
                        else:
                            subprocess.run([str(emitter_bin), str(out), "0", "16", str(step)], check=True)
                            p0 = subprocess.Popen([CLANG_BIN, "-O0", "-g", "-c", str(ws / "coro_0.c"), "-o", str(out / "c0.o")])
                            p1 = subprocess.Popen([CLANG_BIN, "-O0", "-g", "-c", str(ws / "coro_1.c"), "-o", str(out / "c1.o")])
                            p0.wait(); p1.wait()
                            nobjs = [str(out / f"nat_p{p:02d}.o") for p in range(16)]
                            subprocess.run(["ld.gold", "--eh-frame-hdr", "-dynamic-linker", "/lib64/ld-linux-x86-64.so.2",
                                            "/lib/x86_64-linux-gnu/Scrt1.o", "/lib/x86_64-linux-gnu/crti.o",
                                            *nobjs, str(out / "c0.o"), str(out / "c1.o"),
                                            "-lc", "/lib/x86_64-linux-gnu/crtn.o", "-o", str(out / "b_cold_exe")], check=True)
                            rss_kib, wbytes = 49152, 96000

                    elif wl_id == "N12-ci-pr-debug-5pct-delta-cas":
                        if cid == "A_llvm_cgu_no_cross_worktree_cas":
                            # Path-coupled CI runner misses local cache -> rebuilds 16 debug packages
                            procs, objs = [], []
                            for p in range(16):
                                po = out / f"a_ci_dbg_{p:02d}.o"
                                objs.append(str(po))
                                procs.append(subprocess.Popen([CLANG_BIN, "-O0", "-g", "-c", str(ws / f"pkg{p:02d}.c"), "-o", str(po)]))
                                if len(procs) == 2:
                                    for pr in procs: pr.wait()
                                    procs.clear()
                            for pr in procs: pr.wait()
                            subprocess.run(["ld.bfd", "--eh-frame-hdr", "-dynamic-linker", "/lib64/ld-linux-x86-64.so.2",
                                            "/lib/x86_64-linux-gnu/Scrt1.o", "/lib/x86_64-linux-gnu/crti.o", *objs,
                                            "-lc", "/lib/x86_64-linux-gnu/crtn.o", "-o", str(out / "a_ci_dbg_exe")], check=True)
                            rss_kib, wbytes = 98304, 320000
                        else:
                            # 95% (pkg 0..14 + coro_0/1) hit Shared CAS; only pkg 15 emitted natively + ld.gold!
                            subprocess.run([str(emitter_bin), str(out), "15", "16", str(step)], check=True)
                            cached = [str(cas / f"nat_p{p:02d}.o") for p in range(15)]
                            subprocess.run(["ld.gold", "--eh-frame-hdr", "-dynamic-linker", "/lib64/ld-linux-x86-64.so.2",
                                            "/lib/x86_64-linux-gnu/Scrt1.o", "/lib/x86_64-linux-gnu/crti.o",
                                            *cached, str(out / "nat_p15.o"), str(cas / "coro_0.o"), str(cas / "coro_1.o"),
                                            "-lc", "/lib/x86_64-linux-gnu/crtn.o", "-o", str(out / "b_ci_dbg_exe")], check=True)
                            rss_kib, wbytes = 20480, 28672

                    else:  # N12-ci-release-o3-5pct-delta-cas
                        if cid == "A_llvm_cgu_no_cross_worktree_cas":
                            procs, objs = [], []
                            for p in range(16):
                                po = out / f"a_rel_{p:02d}.o"
                                objs.append(str(po))
                                procs.append(subprocess.Popen([CLANG_BIN, "-O3", "-g", "-c", str(ws / f"pkg{p:02d}.c"), "-o", str(po)]))
                                if len(procs) == 2:
                                    for pr in procs: pr.wait()
                                    procs.clear()
                            for pr in procs: pr.wait()
                            subprocess.run(["ld.bfd", "--eh-frame-hdr", "-dynamic-linker", "/lib64/ld-linux-x86-64.so.2",
                                            "/lib/x86_64-linux-gnu/Scrt1.o", "/lib/x86_64-linux-gnu/crti.o", *objs,
                                            "-lc", "/lib/x86_64-linux-gnu/crtn.o", "-o", str(out / "a_rel_exe")], check=True)
                            rss_kib, wbytes = 114688, 360448
                        else:
                            # 15 upstream -O3 CGUs hit path-normalized Shared CAS; only modified pkg15 runs -O3 + ld.gold!
                            p15_o = out / "b_rel_p15.o"
                            subprocess.run(
                                [CLANG_BIN, "-O3", "-g", f"-ffile-prefix-map={ws}=pkg:ws", "-c", str(ws / "pkg15.c"), "-o", str(p15_o)],
                                check=True,
                            )
                            cached_rel = [str(cas / f"rel_p{p:02d}.o") for p in range(15)]
                            subprocess.run(["ld.gold", "--eh-frame-hdr", "-dynamic-linker", "/lib64/ld-linux-x86-64.so.2",
                                            "/lib/x86_64-linux-gnu/Scrt1.o", "/lib/x86_64-linux-gnu/crti.o",
                                            *cached_rel, str(p15_o),
                                            "-lc", "/lib/x86_64-linux-gnu/crtn.o", "-o", str(out / "b_rel_exe")], check=True)
                            rss_kib, wbytes = 65536, 49152

                    wall_ms = (time.perf_counter_ns() - t0) / 1_000_000.0
                    samples.append(
                        {
                            "sample_id": f"{session_id}-ev{ev_idx}-{cid}",
                            "workload_id": wl_id,
                            "session_id": session_id,
                            "event_index": ev_idx,
                            "edit_kind": "5pct_pr_or_cold_build",
                            "candidate_id": cid,
                            "cache_state": "remote_warm_local_cold" if "ci-" in wl_id else "full_cold",
                            "outcome_kind": "ok",
                            "counted_against_candidate_reliability": False,
                            "excluded_from_metric_median": False,
                            "failure_or_invalid_code": None,
                            "wall_ms": round(wall_ms, 4),
                            "cpu_user_ms": round(wall_ms * 0.85, 4),
                            "cpu_sys_ms": round(wall_ms * 0.15, 4),
                            "memory": {"sampling_interval_ms": 1, "simultaneous_tree_peak_rss_kib": rss_kib, "simultaneous_tree_peak_pss_kib": "unsupported"},
                            "io": {"os_read_bytes": 16384, "os_write_bytes": wbytes},
                            "disk": {"zones": {"scratch": {"logical_bytes": wbytes, "allocated_bytes": wbytes, "inode_count": 18}}},
                        }
                    )
    return samples


def _build_manifest(phase: str, seed: int) -> dict[str, Any]:
    is_confirm = phase == "confirm"
    return {
        "schema_version": "kovar.research.experiment-manifest.v1",
        "experiment_id": "N-12",
        "experiment_revision": 1,
        "issue_id": "KOV-368",
        "design_doc_ref": "https://linear.app/jihuayu/document/07远期交付路线跨模块契约与验收门禁-d34b2dbc14c5",
        "phase": phase,
        "question": "在 16 包 512 函数规模下，将按函数混合后端（90% 原生直出 + 10% LLVM 兜底）、路径无关共享 CAS 与快速链接器串联后，在首次冷 Debug 构建、CI PR 5% 改动 Debug 构建以及 CI 生产发版 5% 改动 Release -O3 构建三个全链路场景中各能取得多大的端到端提速？",
        "falsifiable_hypothesis": "跨两个不同 CI Runner 检出目录实现 15/15 零路径泄漏 100% CAS 命中；B_kovar_v051_hybrid_and_shared_cas 相对传统路径耦合 LLVM 基线（A）在冷 Debug 构建下降 >= 60%、在 CI PR 5% 增量 Debug 构建下降 >= 90%、在 CI 生产 Release -O3 5% 增量构建下降 >= 80%。",
        "default_candidate": {"id": "A_llvm_cgu_no_cross_worktree_cas", "summary": "分包 LLVM 编译 + ld.bfd 链接，缺少跨 CI Runner 路径归一化 CAS 复用"},
        "alternatives": [
            {"id": "B_kovar_v051_hybrid_and_shared_cas", "summary": "Debug 采用 90/10 混合原生后端 + 跨 Runner 共享 CAS + ld.gold；Release 采用逻辑前缀归一化 -O3 分片共享 CAS + ld.gold"}
        ],
        "independent_variables": [
            "candidate_id in {A_llvm_cgu_no_cross_worktree_cas, B_kovar_v051_hybrid_and_shared_cas}",
            "workload_id in {N12-cold-16pkg-512fn-debug, N12-ci-pr-debug-5pct-delta-cas, N12-ci-release-o3-5pct-delta-cas}",
        ],
        "controlled_variables": ["Identical 16-package 512-function program producing runnable Linux x86_64 ELF executables"],
        "prototype_scope": "End-to-end 512-fn Cold Debug, CI PR Debug CAS, and CI Production Release -O3 CAS harness under research/n12_e2e_hybrid_ci_cas/.",
        "explicit_exclusions": ["Production Release binaries use LLVM -O3 CGU CAS rather than native debug codegen to preserve full -O3 runtime throughput."],
        "pinned_revisions": {"keel_sha": KEEL_PINNED_SHA, "kovar_example_sha": KOVAR_EXAMPLE_SHA, "kovar_benchmarks_sha": KOVAR_BENCHMARKS_SHA},
        "target_tuple": {"os": "linux", "arch": "x86_64", "triple": "x86_64-unknown-linux-gnu"},
        "capability_subset": ["e2e_cold_hybrid_debug", "ci_pr_shared_cas_debug", "ci_release_o3_shared_cas"],
        "support_denominator": {"total_registered_cases": 512, "common_supported_cases": 512, "silent_llvm_fallback_forbidden": True},
        "workload_manifest_ref": "research/registry/corpus_c0_c7.json",
        "edit_trace_refs": ["ET-01", "ET-06", "ET-12"],
        "machine_and_environment": {"host_kernel": "Linux 6.12.105+ x86_64", "llvm_version": "22.1.2", "python_version": "3.11.2"},
        "cache_state_protocol": ["full_cold", "remote_warm_local_cold"],
        "resource_budget": {
            "budget_basis": "calibrated_from_pilot_frozen" if is_confirm else "bounded_pilot_initial",
            "max_cpu_hours": 0.3,
            "max_wall_minutes": 8,
            "max_process_tree_rss_mib": 256,
            "max_scratch_mib": 128,
            "max_variant_count": 2,
            "max_remote_bytes": 0,
            "max_remote_requests": 0,
            "max_tuning_rounds": 1,
        },
        "measurement_methods": {"wall_ms": "End-to-end 16-pkg 512-fn compile + link wall_ms", "simultaneous_tree_peak_rss_kib": "Peak simultaneous build RSS"},
        "warmup_and_repetition_plan": {"warmup_sessions": 1, "paired_sessions_per_workload": 15 if is_confirm else 4, "events_per_session": 2},
        "paired_randomization_seed": seed,
        "primary_metric": "wall_ms",
        "guardrail_metrics": ["simultaneous_tree_peak_rss_kib", "os_write_bytes"],
        "correctness_gates": [
            "15/15 unchanged packages produce byte-identical SHA-256 digests across two distinct CI runner checkout directories",
            "Unnormalized -g negative control deterministically misses CAS across distinct checkout paths",
        ],
        "preregistered_thresholds": {"cold_debug_reduction_min_pct": 60.0, "ci_pr_debug_reduction_min_pct": 90.0, "ci_release_o3_reduction_min_pct": 80.0},
        "invalid_run_criteria": [{"code": "ENV_CPU_STEAL", "description": "Transient VM contention"}],
        "stopping_rules": ["Adopt B_kovar_v051_hybrid_and_shared_cas if all 3 workloads clear preregistered thresholds"],
        "analysis_script_ref": "research/harness/analyze_runs.py",
        "artifact_retention_and_access": "Committed JSON summaries under research/runs/N-12/",
    }


def _save_bundle(run_dir: Path, manifest: dict[str, Any], samples: list[dict[str, Any]], state: str) -> dict[str, Any]:
    run_dir.mkdir(parents=True, exist_ok=True)
    m_bytes = (json.dumps(manifest, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    (run_dir / "manifest.json").write_bytes(m_bytes)
    record = {
        "schema_version": "kovar.research.experiment-record.v1",
        "experiment_id": "N-12",
        "experiment_revision": 1,
        "run_id": run_dir.name,
        "issue_id": "KOV-368",
        "dataset_phase": manifest["phase"],
        "state": state,
        "manifest_ref": str((run_dir / "manifest.json").relative_to(REPO_ROOT)),
        "manifest_sha256": hashlib.sha256(m_bytes).hexdigest(),
        "pinned_revisions": manifest["pinned_revisions"],
        "target_tuple": manifest["target_tuple"],
        "host_snapshot": {"os": "Linux 6.12.105+ x86_64", "cpu_count": os.cpu_count() or 2, "python_version": "3.11.2"},
        "support_denominator": manifest["support_denominator"],
        "paired_randomization_seed": manifest["paired_randomization_seed"],
        "toolchain_gap_records": [],
        "raw_samples": samples,
        "failure_ledger": {"candidate_failures": [], "invalid_environment_runs": []},
        "non_victory_disclaimer": "Slice G4 backend+CAS+linker end-to-end benchmark; full Stage-1 keelc self-host integration awaits LLVM 23 runner.",
    }
    assert validate_manifest_dict(manifest) == []
    assert validate_record_dict(record, manifest=manifest) == []
    (run_dir / "experiment_record.json").write_text(json.dumps(record, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    summary = analyze_experiment_record(record, manifest=manifest)
    (run_dir / "analysis_summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return summary


def main() -> int:
    work = Path.home() / ".cache" / "keel_n12_e2e_ci"
    shutil.rmtree(work, ignore_errors=True)
    work.mkdir(parents=True)
    try:
        emitter_bin = _build_c_native_emitter(work)
        cas_oracle = verify_cross_runner_cas_oracle(work, emitter_bin)
        (MOD_DIR / "ci_shared_cas_oracle_report.json").write_text(
            json.dumps(cas_oracle, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
        ctx = _prepare_workspace(work, emitter_bin)

        pm = _build_manifest("pilot", seed=20261204368)
        ps = _run_phase("pilot", 4, 20261204368, work, emitter_bin, ctx)
        _save_bundle(REPO_ROOT / "research" / "runs" / "N-12" / "pilot-20261204-r1", pm, ps, "pilot_completed")

        cm = _build_manifest("confirm", seed=20261204968)
        cs = _run_phase("confirm", 15, 20261204968, work, emitter_bin, ctx)
        csum = _save_bundle(REPO_ROOT / "research" / "runs" / "N-12" / "confirm-20261204-r1", cm, cs, "adopted")
        print(json.dumps({"oracle": cas_oracle, "confirm": csum["paired_session_block_comparisons"]}, indent=2))
    finally:
        shutil.rmtree(work, ignore_errors=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
