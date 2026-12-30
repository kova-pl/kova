"""Build cache GC reclaims frontend-v1 entries, preserves live blobs, and drops nested refs."""

import hashlib
import json
import os
import re
import subprocess
from pathlib import Path


REPO_ROOT = Path(__file__).resolve().parents[2]
HOST_CACHE_GC = REPO_ROOT / "compiler" / "host_cache_gc.kova"


def _digest(seed: str) -> str:
    return hashlib.sha256(seed.encode("utf-8")).hexdigest()


def _write_file(root: Path, rel: str, data: bytes, mtime: int) -> Path:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    os.utime(path, (mtime, mtime))
    return path


def _frame_record(rel: str, payload: str) -> bytes:
    payload_bytes = payload.encode("utf-8")
    checksum = hashlib.sha256(f"{rel}\n{payload}".encode("utf-8")).hexdigest()
    header = f"keel.cache.v2\t{len(payload_bytes)}\t{checksum}\n".encode("utf-8")
    return header + payload_bytes


def _write_cas_blob(root: Path, seed: str, data: bytes, mtime: int) -> tuple[str, Path]:
    digest = _digest(seed)
    rel = f"cas/{digest[:2]}/{digest}"
    return digest, _write_file(root, rel, data, mtime)


def _write_frontend_kir(root: Path, seed: str, data: bytes, mtime: int, ext: str = ".kbir") -> tuple[str, Path]:
    digest = _digest(seed)
    rel = f"frontend-v1/kir/{digest[:2]}/{digest}{ext}"
    return digest, _write_file(root, rel, data, mtime)


def _write_frontend_bmeta(root: Path, seed: str, data: bytes, mtime: int) -> tuple[str, Path]:
    digest = _digest(seed)
    rel = f"frontend-v1/bmeta/{digest[:2]}/{digest}.bmeta"
    return digest, _write_file(root, rel, data, mtime)


def _write_frontend_check_report(root: Path, seed: str, data: bytes, mtime: int) -> tuple[str, Path]:
    digest = _digest(seed)
    rel = f"frontend-v1/check-reports/{digest[:2]}/{digest}.kchk"
    return digest, _write_file(root, rel, data, mtime)


def _write_frontend_check_ref(
    root: Path,
    seed: str,
    report_digest: str,
    mtime: int,
    *,
    framed: bool = False,
    eol: str = "\n",
) -> tuple[str, Path]:
    key = _digest(seed)
    rel = f"frontend-v1/checks/{key[:2]}/{key}.ref"
    body = f"{report_digest}{eol}"
    raw = _frame_record(rel, body) if framed else body.encode("utf-8")
    return key, _write_file(root, rel, raw, mtime)


def _write_frontend_entry(
    root: Path,
    seed: str,
    record: dict,
    mtime: int,
    *,
    framed: bool = False,
) -> tuple[str, Path]:
    key = _digest(seed)
    rel = f"frontend-v1/entries/{key[:2]}/{key}.json"
    body = json.dumps({"key": key, **record})
    raw = _frame_record(rel, body) if framed else body.encode("utf-8")
    return key, _write_file(root, rel, raw, mtime)


def _write_ac_manifest(
    root: Path,
    seed: str,
    meta_digest: str,
    meta_size: int,
    artifact_digest: str,
    artifact_size: int,
    mtime: int,
) -> Path:
    key = _digest(seed)
    rel = f"ac/{key[:2]}/{key}"
    body = f"keel.action.v2\n{meta_digest}\t{meta_size}\n{artifact_digest}\tmodule.o\t{artifact_size}\n"
    return _write_file(root, rel, body.encode("utf-8"), mtime)


def _run_gc(kova, cache: Path, high: int, low: int, *, json_output: bool = False) -> subprocess.CompletedProcess:
    args = [
        "cache",
        "gc",
        "--global-cache-dir",
        str(cache),
        "--max-bytes",
        str(high),
        "--target-bytes",
        str(low),
        "--min-free-bytes",
        "0",
    ]
    if json_output:
        args.append("--json")
    return kova.run(*args)


def _run_opportunistic_gc(kova, cache: Path, high: int, low: int) -> subprocess.CompletedProcess:
    env = {
        **os.environ,
        "KOVA_CACHE_MAX_BYTES": str(high),
        "KOVA_CACHE_TARGET_BYTES": str(low),
        "KOVA_CACHE_MIN_FREE_BYTES": "0",
        "KOVA_CACHE_GC_INTERVAL_SECONDS": "0",
    }
    result = subprocess.run(
        [kova.executable, "__internal_cache_gc", str(cache)],
        cwd=kova.directory,
        env=env,
        capture_output=True,
        text=True,
        timeout=90,
    )
    assert result.returncode == 0, (result.returncode, result.stdout, result.stderr)
    return result


def _extract_brace_block(text: str, open_index: int) -> str:
    depth = 0
    for idx in range(open_index, len(text)):
        ch = text[idx]
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return text[open_index + 1 : idx]
    raise AssertionError("unclosed brace block")


def test_host_cache_gc_sweep_drops_nested_action_refs_on_exit():
    """Verify host_cache_gc_sweep releases every HostCacheGcAction.refs before actions.drop()."""
    source = HOST_CACHE_GC.read_text(encoding="utf-8")
    match = re.search(r"fn host_cache_gc_sweep\b[\s\S]*?\n\}\n", source)
    assert match is not None, "host_cache_gc_sweep not found"
    sweep = match.group(0)

    defer_match = re.search(r"defer\s*\{", sweep)
    assert defer_match is not None, "host_cache_gc_sweep must release state via defer"
    defer_body = _extract_brace_block(sweep, defer_match.end() - 1)

    drop_refs = defer_body.find("action.refs.drop()")
    drop_actions = defer_body.find("actions.drop()")
    assert drop_refs != -1, "defer block must drop each action.refs"
    assert drop_actions != -1, "defer block must drop actions"
    assert drop_refs < drop_actions, "action.refs.drop() must run before actions.drop()"

    # Both explicit and opportunistic GC share host_cache_gc_sweep and count frontend-v1 space.
    assert "host_cache_gc_frontend_manifest" in source
    assert "host_cache_gc_frontend_blob" in source
    assert "host_cache_gc_frontend_standalone" in source
    assert "FRONTEND_CACHE_MANIFEST_LIMIT" in source
    assert '"checks"' in source
    assert '"check-reports"' in source


def test_frontend_v1_reclaimed_above_high_watermark(kova):
    cache = kova.directory / "cache-watermark"
    cache.mkdir()

    # Older v2 entry with .kbir + CAS bmeta
    meta1_digest, meta1_path = _write_cas_blob(cache, "meta-1", b"m" * 4096, mtime=1000)
    kir1_digest, kir1_path = _write_frontend_kir(cache, "kir-1", b"k" * 8192, mtime=1000, ext=".kbir")
    _, entry1_path = _write_frontend_entry(
        cache,
        "entry-1",
        {"format": "keel.frontend.v2", "kir": kir1_digest, "packages": [{"bmeta": meta1_digest}]},
        mtime=1000,
    )

    # Newer v1 entry with .kir + frontend-v1/bmeta
    bmeta2_digest, bmeta2_path = _write_frontend_bmeta(cache, "bmeta-2", b"b" * 2048, mtime=2000)
    kir2_digest, kir2_path = _write_frontend_kir(cache, "kir-2", b"j" * 2048, mtime=2000, ext=".kir")
    _, entry2_path = _write_frontend_entry(
        cache,
        "entry-2",
        {"format": "keel.frontend.v1", "kir": kir2_digest, "bmeta": bmeta2_digest},
        mtime=2000,
    )

    group1 = (entry1_path, kir1_path, meta1_path)
    group2 = (entry2_path, kir2_path, bmeta2_path)
    size1 = sum(p.stat().st_size for p in group1)
    size2 = sum(p.stat().st_size for p in group2)
    total = size1 + size2

    # Below high watermark: everything is kept and frontend-v1 bytes are counted.
    res = _run_gc(kova, cache, high=total + 4096, low=total + 4096, json_output=True)
    audit = json.loads(res.stdout.decode("utf-8"))
    assert audit["total_bytes"] >= total, audit
    assert all(p.is_file() for p in (*group1, *group2))

    # Exceeding high watermark: older frontend-v1 entry and its blobs are reclaimed, newer survives.
    _run_gc(kova, cache, high=size2 + 1024, low=size2 + 512)
    assert not any(p.exists() for p in group1), [p for p in group1 if p.exists()]
    assert all(p.is_file() for p in group2), [p for p in group2 if not p.is_file()]

    # Zero watermark reclaims remaining frontend-v1 entry and payloads.
    _run_gc(kova, cache, high=0, low=0)
    assert not any(p.exists() for p in group2), [p for p in group2 if p.exists()]


def test_frontend_v1_preserves_shared_blob_referenced_by_surviving_manifest(kova):
    cache = kova.directory / "cache-shared-ref"
    cache.mkdir()

    shared_cas_digest, shared_cas = _write_cas_blob(cache, "shared-bmeta", b"S" * 4096, mtime=1500)
    shared_kir_digest, shared_kir = _write_frontend_kir(cache, "shared-kir", b"K" * 4096, mtime=1500)
    exclusive_digest, exclusive_cas = _write_cas_blob(cache, "exclusive-old", b"X" * 8192, mtime=1000)
    _, orphan_kir = _write_frontend_kir(cache, "orphan-kir", b"O" * 1024, mtime=3000)

    _, old_entry = _write_frontend_entry(
        cache,
        "old-shared",
        {
            "format": "keel.frontend.v2",
            "kir": shared_kir_digest,
            "packages": [{"bmeta": shared_cas_digest}, {"bmeta": exclusive_digest}],
        },
        mtime=1000,
    )
    _, new_entry = _write_frontend_entry(
        cache,
        "new-shared",
        {
            "format": "keel.frontend.v2",
            "kir": shared_kir_digest,
            "packages": [{"bmeta": shared_cas_digest}],
        },
        mtime=2000,
    )

    surviving_size = new_entry.stat().st_size + shared_cas.stat().st_size + shared_kir.stat().st_size
    _run_gc(kova, cache, high=surviving_size + 512, low=surviving_size + 256)

    # Orphan blob and evicted old entry + its exclusive blob are removed.
    assert not orphan_kir.exists()
    assert not old_entry.exists()
    assert not exclusive_cas.exists()
    # Shared CAS blob and shared .kbir remain because new_entry still references them.
    assert new_entry.is_file()
    assert shared_cas.is_file()
    assert shared_kir.is_file()


def test_frontend_v1_preserves_cas_blob_referenced_by_ac_manifest(kova):
    cache = kova.directory / "cache-cross-area"
    cache.mkdir()

    shared_meta_digest, shared_meta = _write_cas_blob(cache, "cross-meta", b"M" * 4096, mtime=1500)
    artifact_digest, artifact_blob = _write_cas_blob(cache, "ac-obj", b"A" * 2048, mtime=2000)
    old_kir_digest, old_kir = _write_frontend_kir(cache, "old-fe-kir", b"F" * 12288, mtime=1000)

    _, old_fe_entry = _write_frontend_entry(
        cache,
        "old-fe",
        {"format": "keel.frontend.v2", "kir": old_kir_digest, "packages": [{"bmeta": shared_meta_digest}]},
        mtime=1000,
    )
    new_ac = _write_ac_manifest(
        cache,
        "new-ac",
        shared_meta_digest,
        shared_meta.stat().st_size,
        artifact_digest,
        artifact_blob.stat().st_size,
        mtime=2000,
    )

    keep_size = new_ac.stat().st_size + shared_meta.stat().st_size + artifact_blob.stat().st_size
    _run_gc(kova, cache, high=keep_size + 512, low=keep_size + 256)

    assert not old_fe_entry.exists()
    assert not old_kir.exists()
    assert new_ac.is_file()
    assert artifact_blob.is_file()
    assert shared_meta.is_file()


def test_opportunistic_gc_matches_explicit_frontend_v1_watermark_rules(kova):
    cache = kova.directory / "cache-opportunistic"
    cache.mkdir()

    kir1_digest, kir1 = _write_frontend_kir(cache, "opp-kir-1", b"1" * 8192, mtime=1000)
    _, entry1 = _write_frontend_entry(
        cache,
        "opp-entry-1",
        {"format": "keel.frontend.v2", "kir": kir1_digest},
        mtime=1000,
        framed=True,
    )
    kir2_digest, kir2 = _write_frontend_kir(cache, "opp-kir-2", b"2" * 2048, mtime=2000)
    _, entry2 = _write_frontend_entry(
        cache,
        "opp-entry-2",
        {"format": "keel.frontend.v2", "kir": kir2_digest},
        mtime=2000,
        framed=True,
    )
    link_dep_digest = _digest("opp-link-dep")
    link_dep = _write_file(
        cache,
        f"frontend-v1/link-dep-digests/{link_dep_digest[:2]}/{link_dep_digest}.ref",
        b"L" * 1024,
        mtime=1500,
    )

    keep_size = entry2.stat().st_size + kir2.stat().st_size + link_dep.stat().st_size
    total = keep_size + entry1.stat().st_size + kir1.stat().st_size

    # Below watermark: opportunistic GC is a no-op.
    _run_opportunistic_gc(kova, cache, high=total + 4096, low=total + 4096)
    assert all(p.is_file() for p in (entry1, kir1, entry2, kir2, link_dep))

    # Above watermark (driven solely by frontend-v1 bytes): evicts oldest entry1 + kir1.
    _run_opportunistic_gc(kova, cache, high=keep_size + 512, low=keep_size + 256)
    assert not entry1.exists()
    assert not kir1.exists()
    assert entry2.is_file()
    assert kir2.is_file()
    assert link_dep.is_file()

    # Zero watermark reclaims remaining standalone and manifested frontend-v1 files.
    _run_opportunistic_gc(kova, cache, high=0, low=0)
    assert not entry2.exists()
    assert not kir2.exists()
    assert not link_dep.exists()


def test_gc_repeated_sweeps_release_nested_refs_cleanly(kova):
    cache = kova.directory / "cache-nested-refs"
    cache.mkdir()

    shared_digest, shared_blob = _write_cas_blob(cache, "repeat-shared", b"Z" * 1024, mtime=5000)
    entries = []
    for i in range(24):
        kir_digest, kir_path = _write_frontend_kir(cache, f"repeat-kir-{i}", b"K" * 512, mtime=1000 + i)
        _, entry_path = _write_frontend_entry(
            cache,
            f"repeat-entry-{i}",
            {
                "format": "keel.frontend.v2",
                "kir": kir_digest,
                "packages": [{"bmeta": shared_digest}],
            },
            mtime=1000 + i,
            framed=(i % 2 == 0),
        )
        entries.append((entry_path, kir_path))

    # Repeated below-watermark sweeps exercise allocation + defer release of HostCacheGcAction.refs.
    for _ in range(3):
        _run_gc(kova, cache, high=1024 * 1024, low=1024 * 1024)
    assert shared_blob.is_file()
    assert all(entry.is_file() and kir.is_file() for entry, kir in entries)

    # Full reclaim drops all entries and finally the shared blob when its refcount reaches 0.
    _run_gc(kova, cache, high=0, low=0)
    assert not shared_blob.exists()
    assert not any(entry.exists() or kir.exists() for entry, kir in entries)


def test_frontend_v1_checks_ref_preserves_kchk_and_reclaims_orphan_kchk(kova):
    cache = kova.directory / "cache-checks-ref"
    cache.mkdir()

    # Orphan .kchk with newest mtime must be reclaimed immediately even below watermark.
    _, orphan_kchk = _write_frontend_check_report(cache, "orphan-kchk", b"O" * 1024, mtime=4000)

    # Shared .kchk has the oldest mtime, referenced by an older unframed .ref and a newer framed .ref.
    shared_digest, shared_kchk = _write_frontend_check_report(cache, "shared-kchk", b"S" * 4096, mtime=1000)
    _, old_shared_ref = _write_frontend_check_ref(cache, "old-shared-ref", shared_digest, mtime=1200, framed=False, eol="\n")
    _, new_shared_ref = _write_frontend_check_ref(cache, "new-shared-ref", shared_digest, mtime=3000, framed=True, eol="\r\n")

    # Older exclusive pair to be evicted first under watermark pressure.
    old_digest, old_kchk = _write_frontend_check_report(cache, "old-kchk", b"E" * 4096, mtime=1000)
    _, old_ref = _write_frontend_check_ref(cache, "old-ref", old_digest, mtime=1100, framed=False, eol="")

    all_live = (shared_kchk, old_shared_ref, new_shared_ref, old_kchk, old_ref)
    live_total = sum(p.stat().st_size for p in all_live)

    # Below high watermark: orphan .kchk is immediately collected, all referenced .kchk survive.
    _run_gc(kova, cache, high=live_total + 4096, low=live_total + 4096)
    assert not orphan_kchk.exists()
    assert all(p.is_file() for p in all_live)

    # Above high watermark: evicts old_ref (+ old_kchk) and old_shared_ref,
    # while shared_kchk (despite oldest mtime=1000) survives because new_shared_ref still references it.
    keep_size = new_shared_ref.stat().st_size + shared_kchk.stat().st_size
    _run_gc(kova, cache, high=keep_size + 512, low=keep_size + 256)
    assert not old_ref.exists()
    assert not old_kchk.exists()
    assert not old_shared_ref.exists()
    assert new_shared_ref.is_file()
    assert shared_kchk.is_file()

    # Zero watermark reclaims remaining ref and shared .kchk.
    _run_gc(kova, cache, high=0, low=0)
    assert not new_shared_ref.exists()
    assert not shared_kchk.exists()


def test_frontend_v1_preserves_large_manifest_over_1mib_below_watermark(kova):
    cache = kova.directory / "cache-large-manifest"
    cache.mkdir()

    meta_digest, meta_path = _write_cas_blob(cache, "large-meta", b"M" * 4096, mtime=1000)
    kir_digest, kir_path = _write_frontend_kir(cache, "large-kir", b"K" * 4096, mtime=1000)
    # Build a valid >1 MiB frontend-v1 entry manifest (exceeding BUILD_CACHE_RECORD_LIMIT = 1 MiB).
    big_projection = "fn exported_symbol_" + ("x" * 1024) + "()\n"
    _, entry_path = _write_frontend_entry(
        cache,
        "large-entry",
        {
            "format": "keel.frontend.v2",
            "kir": kir_digest,
            "packages": [{"bmeta": meta_digest, "projection": big_projection * 1200}],
        },
        mtime=2000,
        framed=False,
    )
    assert entry_path.stat().st_size > 1048576

    total = entry_path.stat().st_size + kir_path.stat().st_size + meta_path.stat().st_size
    _run_gc(kova, cache, high=total + 65536, low=total + 65536)
    assert entry_path.is_file()
    assert kir_path.is_file()
    assert meta_path.is_file()

    _run_gc(kova, cache, high=0, low=0)
    assert not entry_path.exists()
    assert not kir_path.exists()
    assert not meta_path.exists()


def test_frontend_v1_reclaims_truncated_manifest_and_preserves_dual_path_blobs(kova):
    cache = kova.directory / "cache-strict-and-dual-path"
    cache.mkdir()

    # 1. Truncated unframed JSON after a valid "kir" field must be forced-reclaimed below watermark.
    trunc_kir_digest, trunc_kir = _write_frontend_kir(cache, "trunc-kir", b"T" * 2048, mtime=2000)
    trunc_key = _digest("trunc-entry")
    trunc_rel = f"frontend-v1/entries/{trunc_key[:2]}/{trunc_key}.json"
    trunc_payload = (
        f'{{"format":"keel.frontend.v2","key":"{trunc_key}","kir":"{trunc_kir_digest}","packages":[{{"bmeta":"abc'
    ).encode("utf-8")
    trunc_entry = _write_file(cache, trunc_rel, trunc_payload, mtime=2000)

    # 2. v2 manifest missing required "key" must also be forced-reclaimed below watermark.
    nokey_kir_digest, nokey_kir = _write_frontend_kir(cache, "nokey-kir", b"N" * 2048, mtime=2000)
    nokey_id = _digest("nokey-entry")
    nokey_rel = f"frontend-v1/entries/{nokey_id[:2]}/{nokey_id}.json"
    nokey_entry = _write_file(
        cache,
        nokey_rel,
        json.dumps({"format": "keel.frontend.v2", "kir": nokey_kir_digest}).encode("utf-8"),
        mtime=2000,
    )

    # 3. Same digest present in both cas/ and frontend-v1/bmeta/ referenced by surviving v1 + v2 entries.
    dual_digest = _digest("dual-bmeta")
    dual_cas = _write_file(cache, f"cas/{dual_digest[:2]}/{dual_digest}", b"C" * 2048, mtime=1000)
    dual_fe = _write_file(
        cache,
        f"frontend-v1/bmeta/{dual_digest[:2]}/{dual_digest}.bmeta",
        b"B" * 2048,
        mtime=1000,
    )
    v1_kir_digest, v1_kir = _write_frontend_kir(cache, "dual-v1-kir", b"1" * 1024, mtime=1500, ext=".kir")
    _, v1_entry = _write_frontend_entry(
        cache,
        "dual-v1-entry",
        {"format": "keel.frontend.v1", "kir": v1_kir_digest, "bmeta": dual_digest},
        mtime=2000,
    )
    v2_kir_digest, v2_kir = _write_frontend_kir(cache, "dual-v2-kir", b"2" * 1024, mtime=1500, ext=".kbir")
    _, v2_entry = _write_frontend_entry(
        cache,
        "dual-v2-entry",
        {"format": "keel.frontend.v2", "kir": v2_kir_digest, "packages": [{"bmeta": dual_digest}]},
        mtime=2000,
    )

    _run_gc(kova, cache, high=1024 * 1024, low=1024 * 1024)

    # Corrupt/invalid manifests and their unreferenced blobs are forced-reclaimed.
    assert not trunc_entry.exists()
    assert not trunc_kir.exists()
    assert not nokey_entry.exists()
    assert not nokey_kir.exists()

    # Both cas/ and frontend-v1/bmeta/ paths for the shared digest survive.
    assert v1_entry.is_file()
    assert v1_kir.is_file()
    assert v2_entry.is_file()
    assert v2_kir.is_file()
    assert dual_cas.is_file()
    assert dual_fe.is_file()

    # Zero watermark reclaims everything cleanly.
    _run_gc(kova, cache, high=0, low=0)
    assert not any(p.exists() for p in (v1_entry, v1_kir, v2_entry, v2_kir, dual_cas, dual_fe))


def _write_early_manifest(root: Path, seed: str, ac_key: str, mtime: int) -> Path:
    key = _digest(seed)
    rel = f"early/{key[:2]}/{key}"
    body = f"keel.early.v1\n{ac_key}\n0\n"
    return _write_file(root, rel, _frame_record(rel, body), mtime)


def test_gc_reclaims_corrupt_or_expired_ac_pinned_by_early(kova, tmp_path):
    """Valid early/ records must not pin corrupt or expired ac/ manifests."""
    # Case 1 & 4a/4b: corrupt ac/ (missing CAS blob) with early/ both older and newer than ac/.
    for label, ac_mtime, early_mtime in (
        ("early_older", 2000, 1000),
        ("early_newer", 1000, 2000),
    ):
        cache = tmp_path / f"corrupt_{label}"
        ac_key = _digest(f"corrupt-ac-{label}")
        missing_meta = _digest(f"missing-meta-{label}")
        missing_obj = _digest(f"missing-obj-{label}")
        ac_rel = f"ac/{ac_key[:2]}/{ac_key}"
        ac_body = f"keel.action.v2\n{missing_meta}\t16\n{missing_obj}\tmodule.o\t32\n"
        ac_path = _write_file(cache, ac_rel, _frame_record(ac_rel, ac_body), mtime=ac_mtime)
        early_path = _write_early_manifest(cache, f"early-{label}", ac_key, mtime=early_mtime)

        proc = _run_gc(kova, cache, high=1024 * 1024, low=1024 * 1024)
        assert proc.returncode == 0, proc.stderr
        assert "0 AC records" in proc.stdout, proc.stdout
        assert not ac_path.exists(), f"corrupt ac/ survived for {label}"
        assert not early_path.exists(), f"dangling early/ survived for {label}"

    # Case 2: expired ac/ + non-expired early/ under --max-age must reclaim both.
    cache_exp = tmp_path / "expired_ac"
    now = int(os.path.getmtime(tmp_path))
    meta_d, meta_p = _write_cas_blob(cache_exp, "exp-meta", b"M" * 64, mtime=now - 7200)
    obj_d, obj_p = _write_cas_blob(cache_exp, "exp-obj", b"O" * 128, mtime=now - 7200)
    ac_key = _digest("exp-ac")
    ac_rel = f"ac/{ac_key[:2]}/{ac_key}"
    ac_body = f"keel.action.v2\n{meta_d}\t64\n{obj_d}\tmodule.o\t128\n"
    ac_path = _write_file(cache_exp, ac_rel, _frame_record(ac_rel, ac_body), mtime=now - 7200)
    early_path = _write_early_manifest(cache_exp, "exp-early", ac_key, mtime=now)

    proc = kova.run(
        "cache",
        "gc",
        "--global-cache-dir",
        str(cache_exp),
        "--max-bytes",
        str(1024 * 1024),
        "--target-bytes",
        str(1024 * 1024),
        "--min-free-bytes",
        "0",
        "--max-age",
        "60s",
    )
    assert proc.returncode == 0, proc.stderr
    assert not ac_path.exists()
    assert not early_path.exists()
    assert not meta_p.exists()
    assert not obj_p.exists()

    # Case 3: valid non-expired ac/ + valid non-expired early/ survive below watermark.
    cache_live = tmp_path / "live_ac"
    l_meta_d, l_meta_p = _write_cas_blob(cache_live, "live-meta", b"M" * 64, mtime=now)
    l_obj_d, l_obj_p = _write_cas_blob(cache_live, "live-obj", b"O" * 128, mtime=now)
    l_ac_key = _digest("live-ac")
    l_ac_rel = f"ac/{l_ac_key[:2]}/{l_ac_key}"
    l_ac_body = f"keel.action.v2\n{l_meta_d}\t64\n{l_obj_d}\tmodule.o\t128\n"
    l_ac_path = _write_file(cache_live, l_ac_rel, _frame_record(l_ac_rel, l_ac_body), mtime=now)
    l_early_path = _write_early_manifest(cache_live, "live-early", l_ac_key, mtime=now)

    proc = _run_gc(kova, cache_live, high=1024 * 1024, low=1024 * 1024)
    assert proc.returncode == 0, proc.stderr
    assert l_ac_path.is_file()
    assert l_early_path.is_file()
    assert l_meta_p.is_file()
    assert l_obj_p.is_file()


def test_cache_clean_clears_all_known_cache_areas(kova, tmp_path):
    """kova cache clean removes all 15 known global cache areas while preserving gc.lock, daemon, and toolchains."""
    cache = tmp_path / "clean_all"
    now = 2000
    samples = [
        _write_file(cache, "cas/aa/sample", b"cas", mtime=now),
        _write_file(cache, "ac/bb/sample.ac", b"ac", mtime=now),
        _write_file(cache, "p/cc/sample.p", b"p", mtime=now),
        _write_file(cache, "rt/dd/sample.rt", b"rt", mtime=now),
        _write_file(cache, "locks/sample.lock", b"lock", mtime=now),
        _write_file(cache, "early/ee/sample.early", b"early", mtime=now),
        _write_file(cache, "link-actions-v2/ff/sample.link", b"link", mtime=now),
        _write_file(cache, "macho-hotpatch-v1/sample.bin", b"hotpatch", mtime=now),
        _write_file(cache, "projection-v1/sample.proj", b"proj", mtime=now),
        _write_file(cache, "frontend-v1/entries/bb/sample.json", b"{}", mtime=now),
        _write_file(cache, "kpir/cc/sample.kpir", b"kpir", mtime=now),
        _write_file(cache, "compiler-digest/sample.digest", b"digest", mtime=now),
        _write_file(cache, "std-kbm3/sample.kbm3", b"kbm3", mtime=now),
        _write_file(cache, "native/sample.o", b"obj", mtime=now),
        _write_file(cache, "sysroot/std.sysroot", b"sysroot", mtime=now),
    ]
    lock_file = _write_file(cache, "gc.lock", b"", mtime=now)
    daemon_file = _write_file(cache, "daemon/active.pid", b"1234", mtime=now)
    toolchain_file = _write_file(cache, "toolchains/nightly/bin/kova", b"bin", mtime=now)

    proc = kova.run("cache", "clean", "--global-cache-dir", str(cache))
    assert proc.returncode == 0, proc.stderr
    for sample in samples:
        assert not sample.exists(), f"cache clean left residue: {sample}"
    assert lock_file.is_file()
    assert daemon_file.is_file()
    assert toolchain_file.is_file()
