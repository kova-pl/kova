"""RFC 0044 locked resolution matrix and materialized R22 fixtures."""
import argparse
import difflib
import json
from pathlib import Path
import re
import shutil
import socket
import subprocess
import sys
import tempfile

import test_official_offline_pkg_discovery_kov1826 as offline

sys.path.insert(0, str(offline.ROOT / "scripts"))
import dep_upgrade_report as report

FIX = Path(__file__).parent / "fixtures"
IDENTITY = FIX / "kov2024"
CASES = ("missing_transitive", "source_swap", "capability", "legacy", "corrupt", "withdrawal")
SANDBOX = ["/usr/bin/sandbox-exec", "-p", "(version 1)(allow default)(deny network*)"] \
    if sys.platform == "darwin" and Path("/usr/bin/sandbox-exec").is_file() else []


def require(condition, message):
    if not condition:
        raise AssertionError(message)


def network_isolation():
    if not SANDBOX:
        return "unimplemented"
    # A live loopback listener distinguishes policy denial from a closed port.
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        probe = [sys.executable, "-I", "-B", "-c", """
import socket, sys
try:
    socket.create_connection(("127.0.0.1", int(sys.argv[1])), timeout=3).close()
except PermissionError:
    print("denied")
else:
    print("connected")
""", str(listener.getsockname()[1])]
        for prefix, outcome in (([], "connected"), (SANDBOX, "denied")):
            result = subprocess.run([*prefix, *probe], text=True, capture_output=True, timeout=10)
            require(result.returncode == 0 and result.stdout.strip() == outcome,
                    f"network control expected {outcome}: {result.stdout} {result.stderr}")
    return "verified"


def stamp(lock):
    stat = lock.stat()
    return lock.read_bytes(), stat.st_ino, stat.st_mtime_ns, stat.st_ctime_ns


def manifest(origin, rev, caps=""):
    return (f'Mod {{ name: "consumer", capabilities: [{caps}], deps: {{ '
            f'identity: {{ git: "{origin.as_posix()}", rev: "{rev}" }} }} }}\n')


def pin_for(lock, case):
    packages, edges, unknown = report.inventory({"lock": lock, "reviews": {}})
    expected = {"identity": set()}
    if case == "missing_transitive":
        expected["forward"] = {"identity"}
    require(not unknown and edges == expected, "bad locked graph")
    return packages["identity"]


def matching_identity(alias, direct, package):
    pkg = alias.get("defining_package")
    identity = alias.get("defining_package_id")
    return (isinstance(pkg, str) and pkg == direct.get("defining_package") and
            re.fullmatch(r"(?:ki_[0-9a-f]{64}\.)?" + re.escape(package), pkg) is not None and
            isinstance(identity, str) and bool(identity.strip()) and
            identity == direct.get("defining_package_id"))


def replay(root, row):
    case = row["case"]
    app, repo = root / "app", root / "origin"
    app.mkdir(parents=True)
    lock, mod = app / "kova.lock", app / "mod.kova"
    trace, receipt = root / "git.trace", root / "executed"
    env = offline._clean_env({"GIT_ALLOW_PROTOCOL": "file", "GIT_TRACE2_EVENT": str(trace),
                              "R22_RECEIPT": str(receipt), "KOVA_SOURCE_ROOT": str(offline.ROOT),
                              "KOVA_STD_DIR": str(offline.ROOT / "std")})

    def run(label, *args, error=None, frozen=True):
        before = stamp(lock) if lock.exists() else None
        trace.unlink(missing_ok=True)
        cmd = [*SANDBOX, offline._kova_bin(), *args]
        p = subprocess.run(cmd, cwd=app, env=env, text=True, capture_output=True, timeout=60)
        git = trace.exists() and trace.stat().st_size > 0
        unchanged = lock.exists() and stamp(lock) == before
        row["steps"][label] = dict(argv=args, exit=p.returncode, git=git,
                                   lock_unchanged=unchanged, checker_executed=receipt.exists())
        require(not receipt.exists(), f"{label}: implicit checker execution")
        if frozen:
            require(not git, f"{label}: unexpected Git invocation")
        if frozen or error:
            require(unchanged, f"{label}: lock mutated")
        output = p.stdout + p.stderr
        ok = p.returncode == 0 if not error else p.returncode > 0 and error in output
        require(ok, f"{label}: expected {error or 'success'}, got {p.returncode}: {output[:600]}")
        if error:
            row["steps"][label]["diagnostic"] = error
        return p.stdout

    shutil.copytree(IDENTITY / "origin_a", repo)
    shutil.copy(FIX / "kov2032/checker.py", repo)
    (repo / "mod.kova").write_text('Mod { name: "identity", version: "1.0.0", capabilities: [] }\n')
    offline._git(repo, "init", "-b", "main")

    def commit():
        offline._git(repo, "add", ".")
        offline._git(repo, "commit", "-m", "fixture")
        return offline._git(repo, "rev-parse", "HEAD")

    rev = commit()
    if case == "missing_transitive":
        bridge = app / "forward"
        shutil.copytree(IDENTITY / "forward_b", bridge)
        (bridge / "mod.kova").write_text(manifest(repo, rev).replace('"consumer"', '"forward"'))
        mod.write_text('Mod { name: "consumer", deps: { forward: { path: "./forward" } } }\n')
        (app / "main.kova").write_text("package consumer\nimport forward\nfn main() { let _t = forward.issue() }\n")
    else:
        shutil.copy(IDENTITY / "consumer_c/main.kova", app)
        shutil.copy(IDENTITY / "forward_b/forward.kova", app)
        mod.write_text(manifest(repo, rev))
    run("seed", "fetch", frozen=False)
    require(row["steps"]["seed"]["git"], "Git trace positive control failed")
    canonical = lock.read_bytes()
    old = json.loads(canonical)
    pin = pin_for(old, case)
    cache = app / ".kova-cache" / f"identity@{rev}"
    require(pin["rev"] == rev and (cache / "checker.py").is_file(), "bad seed pin")
    row["checker"] = {"pin": pin, "entry": "checker.py"}
    row["dependency_path"] = ["forward", "identity"] if case == "missing_transitive" else ["identity"]
    require(pin["url"].endswith("/origin") and pin["capabilities"] == [], "bad seed source")
    if case == "source_swap":
        # Only this explicit positive control may execute the payload.
        subprocess.run([sys.executable, "-B", cache / "checker.py"], check=True, env=env)
        require(receipt.is_file(), "checker receipt control failed")
        receipt.unlink()
        for command, flag in (("fetch", "--frozen"), ("build", "--offline"), ("build", "--frozen")):
            label = f"{command} {flag}"
            diagnostic = "invalid fetch argument: " if command == "fetch" else "unknown option: "
            run(label, command, flag, error=diagnostic + flag)
            row["steps"][label]["status"] = "unimplemented"
    run("baseline", "fetch", "--offline")
    run("consumer", "check", "main.kova")
    if case == "source_swap":
        expected = json.loads((IDENTITY / "expected.json").read_text())
        alias = json.loads(run(expected["symbol"], "query", expected["symbol"], "--file", "main.kova", "--json"))
        canonical_symbol = alias["canonical_symbol"]
        require(isinstance(canonical_symbol, str) and
                re.fullmatch(r"(?:ki_[0-9a-f]{64}\.)?" + re.escape(expected["canonical_symbol"]), canonical_symbol)
                and alias["reexport_of"] == canonical_symbol, "unexpected reexport target")
        direct = json.loads(run(expected["canonical_symbol"], "query", canonical_symbol, "--file", "main.kova", "--json"))
        require(Path(direct["file"]).resolve() == cache / "identity.kova" and
                direct["symbol"] == canonical_symbol, "reexport lost identity")
        # Keep the independent build probe observable even on a broken query CLI.
        valid = matching_identity(alias, direct, pin["name"]) and (
            alias["defining_package"] == canonical_symbol.rsplit(".", 1)[0])
        row["query_package_id"] = "pass" if valid else "fail"
        main = app / "main.kova"
        original = main.read_text()
        main.write_text(original + "fn breach() -> i64 { return forward.issue().secret }\n")
        run("visibility", "check", "main.kova", error="is private")
        main.write_text(original)

    reject = update_error = None
    if case == "missing_transitive":
        cache.rename(root / "removed")
        reject = "missing from cache: identity"
    elif case == "source_swap":
        other = root / "other"
        shutil.copytree(repo, other)
        mod.write_text(manifest(other, rev))
        reject = "no lockfile pin: identity"
    elif case == "capability":
        path = repo / "mod.kova"
        path.write_text(path.read_text().replace("[]", "[.net]"))
        rev = commit()
        mod.write_text(manifest(repo, rev))
        reject = "Git rev differs"
    elif case == "legacy":
        lock.write_bytes(b"/* legacy lock */ ." + canonical)
    elif case == "corrupt":
        (cache / "identity.kova").write_text("package identity\n")
        reject, update_error = "digest mismatch", "cache collision"
    elif case == "withdrawal":
        repo.rename(root / "withdrawn")
        update_error = "controlled Git command failed"
        row["revocation_policy"] = "unimplemented"

    # Preserve the exact pre-update replay tree at its original absolute path.
    saved = root / "saved"
    shutil.copytree(app, saved)
    try:
        hit = cache.is_dir()
        run("offline", "fetch", "--offline", error=reject)
        run("locked_build", "build", "main.kova", "-o", "consumer.exe", error=reject)
        require((app / "consumer.exe").is_file() == (reject is None), "unexpected build output state")
        if case == "source_swap":
            require(row["query_package_id"] == "pass", "missing or mismatched package identity")
        if not reject:
            run("locked_check", "check", "main.kova")
        if case == "capability":
            run("denied", "fetch", "--update", error="E0983", frozen=False)
            mod.write_text(manifest(repo, rev, ".net"))
            run("no_grant", "fetch", "--update", error="E0985", frozen=False)
            mod.write_text(manifest(repo, rev, ".net") + 'Grant { via = ["identity"] }\n')
        if case == "legacy":
            preview = {
                "from": "literal-v1", "to": "canonical-json",
                "diff": list(difflib.unified_diff(
                    lock.read_bytes().decode().splitlines(), canonical.decode().splitlines(),
                    fromfile="literal-v1", tofile="canonical-json", lineterm="")),
            }
            require(preview["diff"], "missing lock format change")
            (root / "migration-preview.json").write_text(json.dumps(preview, indent=2) + "\n")
            row["migration_preview"] = preview
        run("update", "fetch", "--update", error=update_error, frozen=False)
        require(row["steps"]["update"]["git"], "explicit update did not consult origin")
        new = json.loads(lock.read_bytes())
        updated = pin_for(new, case)
        if not update_error:
            run("replay", "fetch", "--offline")
            run("updated_check", "check", "main.kova")
        if case == "source_swap":
            require(updated == dict(pin, url=pin["url"].removesuffix("/origin") + "/other"),
                    "swap must change only origin")
        elif case == "capability":
            require(updated["rev"] == rev and updated["capabilities"] == ["net"], "missing net delta")
            granted = mod.read_text()
            mod.write_text(manifest(repo, rev, ".net"))
            run("revoked_grant", "fetch", "--offline", error="E0985")
            mod.write_text(granted)
        else:
            require(lock.read_bytes() == canonical, "unexpected lock drift")
        row["updated_pin"] = updated

        def snapshot(document, present):
            return {"lock": document, "reviews": {"identity": {
                "capabilities_declared": True, "offline_cache_hit": present}}}

        new_cache = app / ".kova-cache" / f"identity@{updated['rev']}"
        diff = report.compare(snapshot(old, hit), snapshot(new, new_cache.is_dir()))
        row["provenance"] = next(p["source_verification"] for p in diff["packages"]
                                 if p["defining_package"] == "identity")
        if case == "capability":
            before, after = (set(row["provenance"][side]["capabilities"]) for side in ("old", "new"))
            row["capability_delta"] = {"added": sorted(after - before), "removed": sorted(before - after)}
            require(row["capability_delta"] == {"added": ["net"], "removed": []}, "invalid permission diff")
    finally:
        app.rename(root / "after")
        saved.rename(app)
    row["status"] = "pass"


def matrix(base):
    rows = []
    for case in CASES:
        row = {"case": case, "steps": {}, "status": "fail", "network_isolation": "unimplemented"}
        rows.append(row)
        try:
            row["network_isolation"] = network_isolation()
            replay(base / case, row)
        except (AssertionError, OSError, ValueError, KeyError, subprocess.SubprocessError) as exc:
            row["error"] = str(exc)
    return {"schema": "kova.locked-replay.v1", "network_sandbox": bool(SANDBOX), "cases": rows}


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    with tempfile.TemporaryDirectory() as tmp:
        base = args.output.resolve() if args.output else Path(tmp).resolve()
        if args.output:
            base.mkdir(parents=True)
        result = matrix(base)
        data = json.dumps(result, indent=2)
        if args.output:
            (base / "outcomes.json").write_text(data + "\n")
        print(data)
        sys.exit(any(r["status"] != "pass" for r in result["cases"]))
