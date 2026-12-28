"""Read-only comparison of two offline lock and reviewed manifest snapshots."""
import argparse
import json
from pathlib import Path
import re
import runpy
from urllib.parse import unquote, urlsplit

ROOT = Path(__file__).resolve().parents[1]
semantic = runpy.run_path(str(ROOT / "tools/baselines/substitutability-semantic-diff/classify.py"))
UNKNOWN = "unknown"


def mapping(value, field):
    if not isinstance(value, dict):
        raise ValueError(f"{field} must be an object")
    return value


def array(value, field, item_type=None):
    if not isinstance(value, list) or (item_type and not all(isinstance(x, item_type) for x in value)):
        raise ValueError(f"invalid {field} array")
    return value


def validate_review(review):
    mapping(review, "review")
    if review.get("targets") is not None:
        array(review["targets"], "targets", str)
    if review.get("surface") is not None:
        mapping(review["surface"], "surface")
    for api in array(review.get("apis", []), "apis", dict):
        if not isinstance(api["api"], str):
            raise ValueError("invalid api")
        array(api["package_path"], "package_path", str)
        array(api.get("callers", []), "callers", str)
        mapping(api["manual"], "manual")
        array(api.get("unknown", []), "unknown")
        for path in array(api["paths"], "paths", dict):
            array(path["via"], "via", str)
            if not isinstance(path["kind"], str):
                raise ValueError("invalid boundary kind")
            if path["kind"] == "ffi":
                mapping(path["native"], "native")


def inventory(snapshot):
    mapping(snapshot, "snapshot")
    for review in mapping(snapshot["reviews"], "reviews").values():
        validate_review(review)
    mapping(snapshot["lock"], "lock")
    lock = snapshot["lock"]
    if lock["lock_version"] != 1:
        raise ValueError("unsupported lock version")
    packages = {}
    for pin in array(lock["packages"], "packages", dict):
        mapping(pin["deps"], "deps")
        if pin.get("capabilities") is not None:
            array(pin["capabilities"], "capabilities", str)
        name = pin["name"]
        if (not isinstance(name, str) or not name or name in packages
                or not isinstance(pin["vers"], str) or not pin["vers"]):
            raise ValueError(f"ambiguous package identity: {name}")
        packages[name] = pin
    resolutions = mapping(snapshot.get("resolutions", {}), "resolutions")
    edges = {name: set() for name in packages}
    unresolved = []
    if resolutions.keys() - packages.keys():
        raise ValueError("unknown importer")
    for name, pin in packages.items():
        aliases = mapping(resolutions.get(name, {}), "aliases")
        if aliases.keys() - pin["deps"].keys():
            raise ValueError("unknown dependency alias")
        for alias, version in sorted(pin["deps"].items()):
            target = aliases.get(alias, alias)
            if not isinstance(target, str) or not isinstance(version, str):
                raise ValueError("invalid dependency resolution")
            if packages.get(target, {}).get("vers") == version:
                edges[name].add(target)
            elif alias in aliases:
                raise ValueError(f"invalid resolution: {name} -> {alias}")
            else:
                unresolved.append({"importer": name, "alias": alias, "version": version})
    if snapshot["reviews"].keys() - packages.keys():
        raise ValueError("review without locked package")
    return packages, edges, sorted(unresolved, key=lambda e: (e["importer"], e["alias"]))


def valid_git_pin(url, rev, digest, pin):
    if not all(isinstance(v, str) for v in (url, rev, digest)):
        return False
    if not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", rev):
        return False
    expected = "sha1" if len(rev) == 40 else "sha256"
    if pin.get("object_format", expected) != expected or not re.fullmatch(r"(?:blake3[-:])?[0-9a-f]{64}", digest):
        return False
    if "subdir" in pin:
        subdir = pin["subdir"]
        if (not isinstance(subdir, str) or len(subdir.encode()) > 1024 or
                re.search(r"[\\:\x00-\x1f\x7f]", subdir) or
                any(part in ("", ".", "..") for part in subdir.split("/"))):
            return False
    if re.search(r"[\\?#\x00-\x1f\x7f]", url):
        return False
    if re.search(r"%(?![0-9a-fA-F]{2})", url) or re.search(r"[\x00-\x1f\x7f]", unquote(url)):
        return False
    if url.startswith("git+file:///"):
        path = re.sub(r"^[A-Za-z]:/", "", url[len("git+file:///"):])
        parts = path.split("/")
        depth = 0
        for part in parts:
            if part == "..":
                depth -= 1
            elif part not in ("", "."):
                depth += 1
            if depth < 0:
                return False
        return depth > 0 and ":" not in path
    if not url.startswith("git+https://") or not re.fullmatch(r"[!-~]+", url):
        return False
    try:
        remote = urlsplit(url)
        host = remote.hostname
        return bool(host and remote.username is None and not remote.netloc.endswith(":")
                    and remote.port != 0 and not host.startswith(".") and ".." not in host
                    and (":" in host or re.fullmatch(r"[a-z0-9.-]+", host)))
    except ValueError:
        return False


def source(pin, review):
    if pin is None:
        return None
    url = pin.get("url") or UNKNOWN
    rev = pin.get("rev") or UNKNOWN
    digest = pin.get("hash") or UNKNOWN
    frozen = review.get("frozen_provenance") or UNKNOWN
    # Cached bytes and a lock digest alone do not attest the source or grant updates.
    if not valid_git_pin(url, rev, digest, pin) or review.get("pin") != pin:
        frozen = UNKNOWN

    def flag(key):
        value = review.get(key)
        return value if isinstance(value, bool) else UNKNOWN

    # build_fetch serializes an omitted capability list as [] too.
    caps = pin.get("capabilities")
    known = isinstance(caps, list) and (caps or review.get("capabilities_declared") is True)
    return {"url": url, "revision": rev, "digest": digest,
            "subdir": pin.get("subdir"), "object_format": pin.get("object_format"),
            "locked_capabilities": sorted(caps) if isinstance(caps, list) else UNKNOWN,
            "capabilities": sorted(caps) if known else UNKNOWN,
            "offline_cache_hit": flag("offline_cache_hit"),
            "frozen_provenance": frozen,
            "update_authorized": flag("update_authorized")}


def boundaries(name, packages, review, edges, unresolved):
    """Join reviewed caller prefixes to KOV-1905 paths. Ignore line-number churn."""
    result = {}
    uncertain = set()
    native = packages.get(name, {}).get("links_native")
    if native:
        result[json.dumps([None, native])] = {
            "package": name, "package_path": UNKNOWN, "kind": "native",
            "call_path": UNKNOWN, "detail": native}
    for api in review.get("apis", []):
        chain = api["package_path"]
        if not chain or chain[-1] != name or any(node not in packages for node in chain):
            raise ValueError(f"invalid dependency path to {name}")
        for importer, target in zip(chain, chain[1:]):
            if target not in edges[importer]:
                if not any(edge["importer"] == importer for edge in unresolved):
                    raise ValueError(f"invalid dependency path to {name}")
                uncertain.add(api["api"])
        if api["api"] in uncertain:
            continue
        prefix = api.get("callers", [])
        if not all(prefix) or not api["api"].startswith(name + "."):
            raise ValueError(f"invalid caller or defining package: {name}")

        def add(kind, via, detail, discriminator=None):
            if not via or via[0] != api["api"]:
                raise ValueError("invalid trust path entry")
            row = {"package": name, "api": api["api"], "package_path": chain, "kind": kind,
                   "call_path": prefix + via if prefix else UNKNOWN, "detail": detail}
            key = json.dumps([api["api"], chain, prefix, kind, via, discriminator], sort_keys=True)
            if key in result and result[key] != row:
                raise ValueError("conflicting boundary evidence")
            result[key] = row

        for key, premise in api["manual"].items():
            add("manual", [api["api"]], {key: premise}, key)
        for path in api["paths"]:
            if path["kind"] == "ffi":
                add("ffi", path["via"], {"export": path["native"]["export"],
                                         "phase": path["phase"],
                                         "external_summary": path.get("external_summary", UNKNOWN)},
                    path["native"]["export"])
            elif path["kind"] == "manager":
                add("manager", path["via"], {"slot": path["slot"], "type": path["type"]}, path["slot"])
            else:
                add(path["kind"], path["via"], path.get("premise", path.get("slot", UNKNOWN)))
    return result, uncertain


def declared_symbols(name, surface):
    if surface is None or surface.get("declarations") is None:
        return None
    declarations = surface["declarations"]
    if not isinstance(declarations, list) or not all(isinstance(d, dict) for d in declarations):
        raise ValueError("expected declaration objects")
    if any(d.get(field, name) != name for d in declarations for field in ("package", "package_name")):
        raise ValueError(f"wrong defining package: {name}")
    records = semantic["normalize_snapshot"](surface)["declarations"]
    keys = [r["key"] for r in records]
    if len(set(keys)) != len(keys) or not all(keys):
        raise ValueError(f"missing or ambiguous declaration in {name}")
    if any(not r["symbol"].startswith(name + ".") for r in records):
        raise ValueError(f"wrong defining package: {name}")
    return {r["symbol"] for r in records}


def unknowns(review):
    entries = [u for api in review.get("apis", []) for u in api.get("unknown", [])]
    return sorted(entries, key=lambda u: json.dumps(u, sort_keys=True))


def target_delta(old, new):
    if not isinstance(old, list) or not isinstance(new, list):
        return UNKNOWN
    return {"old": sorted(old), "new": sorted(new), "lost": sorted(set(old) - set(new)),
            "gained": sorted(set(new) - set(old))}


def compare(old, new):
    before, old_edges, old_unknown = inventory(old)
    after, new_edges, new_unknown = inventory(new)
    rows, introduced, incomplete = [], [], []
    for name in sorted(before.keys() | after.keys()):
        a, b = before.get(name), after.get(name)
        left, right = (s["reviews"].get(name, {}) for s in (old, new))
        prev, old_missing = boundaries(name, before, left, old_edges, old_unknown)
        curr, new_missing = boundaries(name, after, right, new_edges, new_unknown)
        coverage = [{api["api"] for api in review.get("apis", [])} for review in (left, right)]
        missing = old_missing | new_missing
        surfaces = (left.get("surface"), right.get("surface"))
        old_symbols, new_symbols = (declared_symbols(name, surface) for surface in surfaces)
        guarantees = UNKNOWN
        unmatched = coverage[0] ^ coverage[1]
        if old_symbols is not None and new_symbols is not None:
            guarantees = semantic["classify_pair"](*surfaces)
            unmatched -= (old_symbols - new_symbols) & coverage[0]
            unmatched -= (new_symbols - old_symbols) & coverage[1]
        if a and b:
            missing.update(unmatched)
        absent = any(pin and not apis for pin, apis in zip((a, b), coverage))
        if missing or absent:
            incomplete.append(name)
        added = [curr[k] for k in sorted(curr.keys() - prev.keys()) if curr[k].get("api") not in missing]
        removed = [prev[k] for k in sorted(prev.keys() - curr.keys()) if prev[k].get("api") not in missing]
        changed = [{"old": prev[k], "new": curr[k]} for k in sorted(prev.keys() & curr.keys())
                   if prev[k] != curr[k] and prev[k].get("api") not in missing]
        introduced.extend(added)
        delta = {"added": added, "removed": removed, "changed": changed, "unknown": sorted(missing)}
        if absent and not (added or removed or changed):
            delta = UNKNOWN
        rows.append({
            "defining_package": name, "old_version": a and a["vers"], "new_version": b and b["vers"],
            "source_verification": {"old": source(a, left), "new": source(b, right)},
            "links_native": {"old": a and a.get("links_native"), "new": b and b.get("links_native")},
            "behavioral_guarantees": guarantees,
            "target_support": target_delta(left.get("targets"), right.get("targets")),
            "trust_delta": delta,
            "unknowns": {side: unknowns(review)
                         for side, review in (("old", left), ("new", right))},
        })
    # First observed frontier, independent of lock order or package spelling.
    introduced.sort(key=lambda r: (r["call_path"] == UNKNOWN, len(r["package_path"]), len(r["call_path"]),
                                   r["call_path"], r["kind"]))
    first = introduced[0] if introduced else None
    by_kind = {}
    for boundary in introduced:
        by_kind.setdefault(boundary["kind"], boundary)
    return {"schema": "kova.dep-upgrade.v1", "packages": rows,
            "unresolved_edges": {"old": old_unknown, "new": new_unknown},
            "first_introduced": first if first or not (incomplete or old_unknown or new_unknown) else UNKNOWN,
            "first_by_kind": by_kind, "missing_reviews": incomplete}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("old", type=Path)
    parser.add_argument("new", type=Path)
    args = parser.parse_args()
    try:
        report = compare(*(json.loads(p.read_text(encoding="utf-8")) for p in (args.old, args.new)))
    except (OSError, KeyError, TypeError, ValueError, AttributeError, semantic["ClassifierError"]) as error:
        parser.error(str(error))
    print(json.dumps(report, indent=2, sort_keys=True))


if __name__ == "__main__":
    main()
