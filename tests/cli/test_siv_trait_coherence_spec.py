"""Executable reference for KOV-1368 over resolved fixture graphs."""

import json
import re
import unittest
from itertools import combinations, permutations, product
from pathlib import Path
from urllib.parse import unquote, urlsplit


ROOT = Path(__file__).resolve().parents[2]
RFC = ROOT / "docs/rfcs/siv_trait_coherence_rfc.md"
FIXTURES = ROOT / "tests/conformance/coherence_siv"
CASES = {
    "orphan_alias.json": (1, 0, ["E0720"]),
    "orphan_cross_major.json": (1, 0, ["E0720"]),
    "overlap_order.json": (3, 2, ["E0721"]),
    "coexistence_diamond.json": (3, 2, []),
}
ORPHAN = "trait or nominal receiver must be defined in the current package"
OVERLAP = "error[E0721]: overlapping trait implementations"
SPAN_FIELDS = ("file", "line", "column", "end_line", "end_column")


def load_fixture(name):
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


def canonical_json(value):
    if isinstance(value, str):
        def escape(match):
            char = match[0]
            return "\\" + char if char in {'"', "\\"} else f"\\u{ord(char):04x}"

        return '"' + re.sub(r'[\x00-\x1f"\\]', escape, value) + '"'
    if type(value) is int:
        return str(value)
    return "[" + ",".join(map(canonical_json, value)) + "]"


def fingerprint(text):
    value = 14695981039346656037
    for byte in text.encode("utf-8"):
        value = ((value ^ byte) * 1099511628211) % (1 << 64)
    return f"{value:016x}"


def package_symbol(package, name):
    return f"$pkg.{len(package.encode('utf-8'))}_{package}{len(name.encode('utf-8'))}_{name}"


def defining_type(packages, reference):
    package, name = reference
    seen = set()
    while name in packages[package].get("aliases", {}):
        if (package, name) in seen:
            raise ValueError(f"cyclic alias {package}.{name}")
        seen.add((package, name))
        package, name = packages[package]["aliases"][name]
    if name not in packages[package].get("types", []):
        raise ValueError(f"unknown nominal type {package}.{name}")
    return package, name


def canonical_impl(packages, impl_pkg, declaration):
    trait_pkg, trait_name = declaration["trait"]
    if trait_name not in packages[trait_pkg].get("traits", []):
        raise ValueError(f"unknown trait {trait_pkg}.{trait_name}")
    type_pkg, type_name = defining_type(packages, declaration["type"])
    origin = [impl_pkg, *declaration["span"]]
    key = [package_symbol(trait_pkg, trait_name), [package_symbol(type_pkg, type_name), []]]
    encoded_key = canonical_json(key)
    digest = fingerprint(encoded_key)
    return {
        "trait_pkg": trait_pkg,
        "type_pkg": type_pkg,
        "impl_pkg": impl_pkg,
        "origin": dict(zip(SPAN_FIELDS, declaration["span"])),
        "canonical_impl_id": canonical_json(origin),
        "canonical_key": key,
        "canonical_key_hash": digest,
        "sort_key": [digest, encoded_key, *origin],
    }


def receiver_patterns_overlap(left, right):
    """First-order unification with independent binders and an occurs check."""
    def scoped(term, side):
        if isinstance(term, int):
            return side, term
        name, args = term
        return name, tuple(scoped(arg, side) for arg in args)

    bindings = {}

    def resolved(term):
        while term in bindings:
            term = bindings[term]
        return term

    def occurs(var, term):
        head, args = resolved(term)
        if isinstance(head, int):
            return var == (head, args)
        return any(occurs(var, arg) for arg in args)

    pending = [(scoped(left, 0), scoped(right, 1))]
    while pending:
        a, b = map(resolved, pending.pop())
        if a == b:
            continue
        if isinstance(b[0], int):
            a, b = b, a
        if isinstance(a[0], int):
            if occurs(a, b):
                return False
            bindings[a] = b
        else:
            name, args = a
            other_name, other_args = b
            if name != other_name or len(args) != len(other_args):
                return False
            pending.extend(zip(args, other_args))
    return True


def origin_key(record):
    return (record["impl_pkg"], *(record["origin"][field] for field in SPAN_FIELDS))


def origin_text(record):
    package, file, line, col, end_line, end_col = origin_key(record)
    return f"  {package} {file}:{line}:{col}-{end_line}:{end_col}"


def audit_records(records):
    legal = {}
    orphans = set()
    for record in records:
        if record["impl_pkg"] not in (record["trait_pkg"], record["type_pkg"]):
            orphans.add(origin_key(record))
            continue
        previous = legal.setdefault(record["canonical_impl_id"], record)
        if previous != record:
            raise ValueError("E0891: inconsistent canonical impl record")

    lines = [f"{file}:{line}:{col}: error[E0720]: {ORPHAN}"
             for _, file, line, col, _, _ in sorted(orphans)]
    for first, second in combinations(sorted(legal.values(), key=origin_key), 2):
        trait, receiver = first["canonical_key"]
        other_trait, other_receiver = second["canonical_key"]
        if trait == other_trait and receiver_patterns_overlap(receiver, other_receiver):
            lines.extend((OVERLAP, origin_text(first), origin_text(second)))
    diagnostics = "".join(line + "\n" for line in lines).encode("utf-8")
    return diagnostics, sorted(legal.values(), key=lambda record: record["sort_key"])


def encountered_impls(packages, root, dependencies):
    # Walk every route so that the coherence check itself must deduplicate impl IDs.
    for declaration in packages[root].get("impls", []):
        yield canonical_impl(packages, root, declaration)
    for dependency in dependencies[root]:
        yield from encountered_impls(packages, dependency, dependencies)


def markdown_lines(path):
    fence = None
    for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        marker = re.match(r"\s{0,3}(`{3,}|~{3,})(.*)", line)
        if fence is None and marker:
            fence = marker[1]
        elif fence and marker and marker[1].startswith(fence) and not marker[2].strip():
            fence = None
        elif fence is None:
            yield number, line


def markdown_anchors(path):
    anchors = set()
    for _, line in markdown_lines(path):
        for anchor in re.findall(r'<a\s+(?:id|name)="([^"]+)"', line):
            anchors.add(anchor)
        heading = re.match(r"\s{0,3}#{1,6}\s+(.+?)\s*#*\s*$", line)
        if heading:
            base = re.sub(r"[^\w -]", "", heading[1].lower()).replace(" ", "-")
            anchor = base
            occurrence = 0
            while anchor in anchors:
                occurrence += 1
                anchor = f"{base}-{occurrence}"
            anchors.add(anchor)
    return anchors


class SivTraitCoherenceSpecTest(unittest.TestCase):
    def test_rfc_freezes_sections_fields_and_codes(self):
        rfc = RFC.read_text(encoding="utf-8")
        for heading in (
            "1. Canonical ownership and orphan rules",
            "2. SIV cross-major-version isolation",
            "3. Overlap and deterministic diagnostics",
            "4. Generic coverage and `.bmeta` wire schema",
            "一致性验收",
        ):
            self.assertIn("## " + heading, rfc)
        self.assertEqual(set(re.findall(r"^\| `([^`]+)` \| (?:string|array|object) \|", rfc, re.M)), {
            "trait_pkg", "type_pkg", "impl_pkg", "origin", "canonical_impl_id",
            "canonical_key", "canonical_key_hash", "sort_key",
        })
        self.assertEqual(set(re.findall(r"^\| `(E\d{4})` \|", rfc, re.M)),
                         {"E0720", "E0721", "E0724", "E0890", "E0891"})
        for contract in ("KOV-1368", "impl_pkg == trait_pkg || impl_pkg == type_pkg", "siv_trait_coherence_v1",
                         "summary.impls", "occurs check", OVERLAP, ORPHAN):
            self.assertIn(contract, rfc)

    def test_fixture_matrix_under_all_dependency_and_record_orders(self):
        manifest = load_fixture("manifest.json")
        self.assertEqual(manifest, {"version": 1, "fixtures": list(CASES)})
        self.assertEqual({path.name for path in FIXTURES.glob("*.json")}, {*CASES, "manifest.json"})
        for name in manifest["fixtures"]:
            fixture = load_fixture(name)
            packages = fixture["packages"]
            expected = fixture["expected"]
            expected_bytes = "".join(line + "\n" for line in expected["diagnostics"]).encode("utf-8")
            permutations_by_package = [permutations(package.get("deps", [])) for package in packages.values()]
            canonical_records = None
            for edges in product(*permutations_by_package):
                with self.subTest(fixture=name, dependencies=edges):
                    records = list(encountered_impls(packages, fixture["root"], dict(zip(packages, edges))))
                    for record_order in permutations(records):
                        diagnostics, impls = audit_records(record_order)
                        self.assertEqual(diagnostics, expected_bytes)
                        summary = (len(records), len(impls), re.findall(r"error\[(E\d{4})\]", diagnostics.decode()))
                        self.assertEqual(summary, CASES[name])
                        self.assertEqual(summary[:2], (expected["encounters"], expected["unique_legal_impls"]))
                        if canonical_records is None:
                            canonical_records = impls
                        self.assertEqual(impls, canonical_records)

    def test_canonical_wire_vector_preserves_siv_and_origin(self):
        packages = load_fixture("coexistence_diamond.json")["packages"]
        record = canonical_impl(packages, "pkg/v2", packages["pkg/v2"]["impls"][0])
        self.assertEqual(record, {
            "trait_pkg": "pkg/v2", "type_pkg": "pkg/v2", "impl_pkg": "pkg/v2",
            "origin": {"file": "src/lib.kova", "line": 6, "column": 1, "end_line": 6, "end_column": 15},
            "canonical_impl_id": '["pkg/v2","src/lib.kova",6,1,6,15]',
            "canonical_key": ["$pkg.6_pkg/v22_Tr", ["$pkg.6_pkg/v21_T", []]],
            "canonical_key_hash": "64082576fc751726",
            "sort_key": ["64082576fc751726", '["$pkg.6_pkg/v22_Tr",["$pkg.6_pkg/v21_T",[]]]',
                         "pkg/v2", "src/lib.kova", 6, 1, 6, 15],
        })
        self.assertEqual(canonical_json(['源/"\\\n', 12]), '["源/\\"\\\\\\u000a",12]')

    def test_reverse_cross_major_and_alias_reexport_ownership(self):
        fixture = load_fixture("orphan_cross_major.json")
        packages = fixture["packages"]
        decl = {"trait": ["pkg/v2", "Tr"], "type": ["pkg/v2", "T"],
                "span": ["src/lib.kova", 9, 1, 9, 23]}
        record = canonical_impl(packages, "pkg", decl)
        self.assertIn(b"error[E0720]", audit_records([record])[0])

        packages = load_fixture("orphan_alias.json")["packages"]
        packages["bridge"] = {"aliases": {"Export": ["A", "T"]}}
        packages["C"]["aliases"]["LocalAlias"] = ["bridge", "Export"]
        decl = packages["C"]["impls"][0]
        self.assertEqual(canonical_impl(packages, "C", decl)["type_pkg"], "A")
        self.assertIn(b"error[E0720]", audit_records([canonical_impl(packages, "C", decl)])[0])
        self.assertEqual(audit_records([canonical_impl(packages, "B", decl)])[0], b"")

    def test_generic_overlap_uses_first_order_receiver_patterns(self):
        box = "$pkg.1_A3_Box"
        i64 = ["i64", []]
        boolean = ["bool", []]
        for left, right, result in (
            ([box, [0, 0]], [box, [i64, i64]], True),
            ([box, [0, 0]], [box, [i64, boolean]], False),
            ([box, [0, 1]], [box, [1, 0]], True),
            ([box, [0, 0]], [box, [0, ["Option", [0]]]], False),
            ([box, [0]], ["$pkg.4_A/v23_Box", [i64]], False),
        ):
            with self.subTest(left=left, right=right):
                self.assertEqual(receiver_patterns_overlap(left, right), result)
                self.assertEqual(receiver_patterns_overlap(right, left), result)

    def test_equal_heads_in_one_package_still_conflict(self):
        packages = load_fixture("coexistence_diamond.json")["packages"]
        declaration = packages["pkg"]["impls"][0]
        early = canonical_impl(packages, "pkg", declaration)
        late = canonical_impl(packages, "pkg", {**declaration, "span": ["src/lib.kova", 12, 1, 12, 15]})
        diagnostics, impls = audit_records([late, early, early])
        self.assertEqual(impls, [early, late])
        self.assertEqual(diagnostics, (OVERLAP + "\n  pkg src/lib.kova:6:1-6:15\n"
                                      "  pkg src/lib.kova:12:1-12:15\n").encode())

    def test_hash_collision_and_inconsistent_impl_identity(self):
        packages = load_fixture("coexistence_diamond.json")["packages"]
        v1, v2 = (canonical_impl(packages, pkg, packages[pkg]["impls"][0]) for pkg in ("pkg", "pkg/v2"))
        v2["canonical_key_hash"] = v1["canonical_key_hash"]
        v2["sort_key"][0] = v2["canonical_key_hash"]
        diagnostics, impls = audit_records([v1, v2])
        self.assertEqual(diagnostics, b"")
        self.assertEqual(len(impls), 2)
        with self.assertRaisesRegex(ValueError, "E0891"):
            audit_records([v1, {**v1, "canonical_key": v2["canonical_key"]}])

    def test_docs_local_links_and_anchors_resolve(self):
        inline = re.compile(r"\]\(\s*(?:<([^>]+)>|([^\s)]+))(?:\s+[^)]+)?\s*\)")
        reference = re.compile(r"^\s{0,3}\[[^]]+\]:\s*(?:<([^>]+)>|(\S+))")
        for doc in sorted((ROOT / "docs").rglob("*.md")):
            for line_number, line in markdown_lines(doc):
                prose = re.sub(r"(`+).*?\1", "", line)
                for match in (*inline.finditer(prose), *reference.finditer(prose)):
                    destination = match[1] or match[2]
                    url = urlsplit(destination)
                    if url.scheme or url.netloc:
                        continue
                    target = (doc.parent / unquote(url.path)).resolve() if url.path else doc
                    with self.subTest(doc=doc.relative_to(ROOT), line=line_number, destination=destination):
                        self.assertTrue(target.is_relative_to(ROOT) and target.exists())
                        if url.fragment and target.suffix == ".md":
                            self.assertIn(unquote(url.fragment), markdown_anchors(target))


if __name__ == "__main__":
    unittest.main()
