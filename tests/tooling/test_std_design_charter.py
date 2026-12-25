"""Check the Option A projection and the B0 starting point for each B1 migration."""

from collections import Counter
import copy
import json
from pathlib import Path
import re
import unittest


ROOT = Path(__file__).resolve().parents[2]
CHARTER = (ROOT / "docs/std-design-charter-v050.md").read_text(encoding="utf-8")
EXPERIMENTAL_PACKAGE_RE = re.compile(
    r"^@experimental\(.*\)\s+package (std\.\w+)(?:\.\w+)*$",
    re.M,
)
INTERNAL_PACKAGES = frozenset(
    {"std.sys", "std.internal", "std.contracts", "std.recipes"}
)
# Post-B0 manifest STD_EXPERIMENTAL packages that currently lack package-level
# @experimental(...) source markers in std/. Tracked explicitly for KOV-1653.
TRACKED_UNMARKED_STD_EXPERIMENTAL = frozenset(
    {"std.bits", "std.derive", "std.simd"}
)


def parse_table(text, heading):
    marker = "| " + heading + " |"
    if marker not in text:
        raise ValueError(f"table heading {heading!r} not found")
    body = text.split(marker, 1)[1].split("\n\n", 1)[0]
    return [
        [cell.strip() for cell in row.strip().strip("|").split("|")]
        for row in body.splitlines()[2:]
        if row.strip()
    ]


def table(heading):
    return parse_table(CHARTER, heading)


def scan_experimental_package_markers(std_root):
    experimental = set()
    for source in std_root.rglob("*.kova"):
        experimental.update(
            EXPERIMENTAL_PACKAGE_RE.findall(source.read_text(encoding="utf-8"))
        )
    return experimental


def parse_unmarked_experimental_from_charter(charter_text):
    rows = parse_table(charter_text, "Post-B0 package")
    unmarked = set()
    for package, tier, marker, _ in rows:
        if tier == "STD_EXPERIMENTAL" and marker == "absent":
            unmarked.add(package)
    return unmarked


def validate_charter_manifest_alignment(
    charter_text,
    manifest,
    experimental_markers,
    unmarked_experimental=None,
):
    """Return all consistency errors between the charter, manifest, and std markers."""
    errors = []
    packages = manifest["packages"]

    config_core_tier = packages.get("x.config_core", {}).get("tier")
    if config_core_tier != "MOVE_TO_X":
        errors.append(
            f"x.config_core tier must be MOVE_TO_X, got {config_core_tier!r}"
        )
    if manifest.get("known_scc_cycles") != []:
        errors.append(
            f"known_scc_cycles must be empty, got {manifest.get('known_scc_cycles')!r}"
        )

    internal = {
        name for name, row in packages.items() if row.get("visibility") == "internal"
    }
    if internal != INTERNAL_PACKAGES:
        errors.append(
            f"internal visibility set mismatch: expected {sorted(INTERNAL_PACKAGES)}, "
            f"got {sorted(internal)}"
        )

    manifest_tiers = {}
    for name, row in packages.items():
        manifest_tiers.setdefault(row["tier"], set()).add(name)

    if manifest_tiers.get("INTERNAL_ONLY", set()) != internal:
        errors.append(
            "INTERNAL_ONLY tier does not match internal visibility packages: "
            f"tier={sorted(manifest_tiers.get('INTERNAL_ONLY', set()))}, "
            f"internal={sorted(internal)}"
        )

    tracked_unmarked = (
        parse_unmarked_experimental_from_charter(charter_text)
        if unmarked_experimental is None
        else set(unmarked_experimental)
    )
    manifest_experimental = manifest_tiers.get("STD_EXPERIMENTAL", set())
    stale_unmarked = tracked_unmarked - manifest_experimental
    if stale_unmarked:
        errors.append(
            "unmarked STD_EXPERIMENTAL allowlist contains packages not in "
            f"manifest STD_EXPERIMENTAL: {sorted(stale_unmarked)}"
        )
    now_marked = experimental_markers & tracked_unmarked
    if now_marked:
        errors.append(
            "tracked unmarked STD_EXPERIMENTAL packages now carry @experimental "
            f"markers and must be removed from the gap list: {sorted(now_marked)}"
        )
    unexpected_marked = experimental_markers - manifest_experimental
    if unexpected_marked:
        errors.append(
            "packages carry package-level @experimental outside STD_EXPERIMENTAL: "
            f"{sorted(unexpected_marked)}"
        )
    missing_marked = manifest_experimental - (experimental_markers | tracked_unmarked)
    if missing_marked:
        errors.append(
            "STD_EXPERIMENTAL packages missing package-level @experimental marker "
            f"(not in tracked KOV-1653 gap): {sorted(missing_marked)}"
        )

    rows = parse_table(charter_text, "Tier")
    seen_tiers = set()
    charter_tiers = {}
    package_to_tiers = {}
    declared_counts = {}

    for row in rows:
        if len(row) != 3:
            errors.append(f"malformed Tier table row: {row!r}")
            continue
        tier, count_text, names_text = row
        if tier in seen_tiers:
            errors.append(f"duplicate tier row in charter: {tier}")
            continue
        seen_tiers.add(tier)

        try:
            declared_count = int(count_text)
        except ValueError:
            errors.append(f"tier {tier} has non-integer count: {count_text!r}")
            continue
        declared_counts[tier] = declared_count

        raw_names = [entry.strip() for entry in names_text.split(",")]
        if not raw_names or any(not name for name in raw_names):
            errors.append(f"tier {tier} contains empty package entry: {names_text!r}")
            names = [name for name in raw_names if name]
        else:
            names = raw_names

        counts_in_tier = Counter(names)
        dups_in_tier = sorted(
            name for name, occurrences in counts_in_tier.items() if occurrences > 1
        )
        if dups_in_tier:
            errors.append(
                f"duplicate package(s) within charter tier {tier}: {dups_in_tier}"
            )

        if declared_count != len(names):
            errors.append(
                f"tier {tier} declared count {declared_count} does not match "
                f"listed charter package count {len(names)}"
            )

        tier_set = set(names)
        charter_tiers[tier] = tier_set
        for name in tier_set:
            package_to_tiers.setdefault(name, []).append(tier)

    cross_tier_dups = {
        name: sorted(tiers)
        for name, tiers in package_to_tiers.items()
        if len(tiers) > 1
    }
    if cross_tier_dups:
        errors.append(
            f"duplicate package(s) across charter tiers: {cross_tier_dups}"
        )

    if set(charter_tiers) != set(manifest_tiers):
        errors.append(
            f"tier set mismatch: charter={sorted(charter_tiers)}, "
            f"manifest={sorted(manifest_tiers)}"
        )

    all_charter = set().union(*charter_tiers.values()) if charter_tiers else set()
    all_manifest = set(packages)
    missing_from_charter = sorted(all_manifest - all_charter)
    extra_in_charter = sorted(all_charter - all_manifest)
    if missing_from_charter:
        errors.append(
            f"manifest package(s) missing from charter: {missing_from_charter}"
        )
    if extra_in_charter:
        errors.append(
            f"charter package(s) missing from manifest: {extra_in_charter}"
        )

    if sum(declared_counts.values()) != len(all_manifest):
        errors.append(
            f"charter count total {sum(declared_counts.values())} does not match "
            f"manifest package total {len(all_manifest)}"
        )

    for tier in sorted(set(charter_tiers) & set(manifest_tiers)):
        c_set = charter_tiers[tier]
        m_set = manifest_tiers[tier]
        if c_set != m_set:
            missing_in_tier = sorted(m_set - c_set)
            extra_in_tier = sorted(c_set - m_set)
            errors.append(
                f"tier {tier} set mismatch against manifest: "
                f"missing={missing_in_tier}, unexpected={extra_in_tier}"
            )
        if declared_counts.get(tier) != len(m_set):
            errors.append(
                f"tier {tier} declared count {declared_counts.get(tier)} does not "
                f"match manifest count {len(m_set)}"
            )

    return errors


class CharterTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.manifest = json.loads(
            (ROOT / "contracts/std_core_manifest.json").read_text(encoding="utf-8")
        )
        cls.experimental_markers = scan_experimental_package_markers(ROOT / "std")

    def test_manifest_cutover(self):
        charter_unmarked = parse_unmarked_experimental_from_charter(CHARTER)
        self.assertEqual(charter_unmarked, TRACKED_UNMARKED_STD_EXPERIMENTAL)

        errors = validate_charter_manifest_alignment(
            CHARTER,
            self.manifest,
            self.experimental_markers,
        )
        self.assertEqual(errors, [], "\n".join(errors))

        # Verify derived counts from the curated charter match manifest sets independently.
        rows = table("Tier")
        manifest_by_tier = {}
        for name, row in self.manifest["packages"].items():
            manifest_by_tier.setdefault(row["tier"], set()).add(name)
        self.assertEqual(len(rows), len(manifest_by_tier))
        for tier, count, names in rows:
            with self.subTest(tier=tier):
                listed = [entry.strip() for entry in names.split(",")]
                self.assertEqual(len(listed), len(set(listed)))
                self.assertEqual(int(count), len(listed))
                self.assertEqual(set(listed), manifest_by_tier[tier])

    def test_rejects_deleted_package(self):
        with self.subTest("deleted from charter with matching decremented count"):
            mutated = CHARTER.replace("| TIER1_FREEZE | 27 |", "| TIER1_FREEZE | 26 |", 1)
            mutated = mutated.replace(", std.url |", " |", 1)
            errors = validate_charter_manifest_alignment(
                mutated, self.manifest, self.experimental_markers
            )
            self.assertTrue(
                any("missing from charter" in e and "std.url" in e for e in errors),
                errors,
            )

        with self.subTest("deleted from manifest"):
            mutated_manifest = copy.deepcopy(self.manifest)
            del mutated_manifest["packages"]["std.url"]
            errors = validate_charter_manifest_alignment(
                CHARTER, mutated_manifest, self.experimental_markers
            )
            self.assertTrue(
                any("missing from manifest" in e and "std.url" in e for e in errors),
                errors,
            )

    def test_rejects_duplicate_package(self):
        with self.subTest("duplicate within a tier"):
            mutated = CHARTER.replace("| TIER1_FREEZE | 27 |", "| TIER1_FREEZE | 28 |", 1)
            mutated = mutated.replace(", std.url |", ", std.url, std.url |", 1)
            errors = validate_charter_manifest_alignment(
                mutated, self.manifest, self.experimental_markers
            )
            self.assertTrue(
                any("duplicate package(s) within charter tier TIER1_FREEZE" in e and "std.url" in e for e in errors),
                errors,
            )

        with self.subTest("duplicate within a tier keeping count identical"):
            mutated = CHARTER.replace(", std.time, std.url |", ", std.url, std.url |", 1)
            errors = validate_charter_manifest_alignment(
                mutated, self.manifest, self.experimental_markers
            )
            self.assertTrue(
                any("duplicate package(s) within charter tier TIER1_FREEZE" in e and "std.url" in e for e in errors),
                errors,
            )
            self.assertTrue(
                any("missing from charter" in e and "std.time" in e for e in errors),
                errors,
            )

        with self.subTest("duplicate across tiers"):
            mutated = CHARTER.replace("| MOVE_TO_X | 17 |", "| MOVE_TO_X | 18 |", 1)
            mutated = mutated.replace(", x.yaml |", ", x.yaml, std.url |", 1)
            errors = validate_charter_manifest_alignment(
                mutated, self.manifest, self.experimental_markers
            )
            self.assertTrue(
                any("duplicate package(s) across charter tiers" in e and "std.url" in e for e in errors),
                errors,
            )

    def test_rejects_same_count_swapped_name(self):
        with self.subTest("swapped name in charter with identical count"):
            mutated = CHARTER.replace(", std.url |", ", std.not_in_manifest |", 1)
            errors = validate_charter_manifest_alignment(
                mutated, self.manifest, self.experimental_markers
            )
            self.assertTrue(
                any("tier TIER1_FREEZE set mismatch" in e and "std.url" in e and "std.not_in_manifest" in e for e in errors),
                errors,
            )

        with self.subTest("swapped name in manifest with identical count"):
            mutated_manifest = copy.deepcopy(self.manifest)
            mutated_manifest["packages"]["std.not_in_charter"] = mutated_manifest["packages"].pop("std.url")
            errors = validate_charter_manifest_alignment(
                CHARTER, mutated_manifest, self.experimental_markers
            )
            self.assertTrue(
                any("tier TIER1_FREEZE set mismatch" in e and "std.url" in e and "std.not_in_charter" in e for e in errors),
                errors,
            )

    def test_rejects_wrong_tier(self):
        with self.subTest("package moved to wrong tier in manifest"):
            mutated_manifest = copy.deepcopy(self.manifest)
            mutated_manifest["packages"]["std.par"]["tier"] = "STD_EXPERIMENTAL"
            errors = validate_charter_manifest_alignment(
                CHARTER, mutated_manifest, self.experimental_markers
            )
            self.assertTrue(
                any("tier TIER1_FREEZE set mismatch" in e and "std.par" in e for e in errors),
                errors,
            )
            self.assertTrue(
                any("tier STD_EXPERIMENTAL set mismatch" in e and "std.par" in e for e in errors),
                errors,
            )

        with self.subTest("packages swapped across tiers with unchanged counts and union"):
            mutated = CHARTER.replace(", std.url |", ", std.uuid |", 1)
            mutated = mutated.replace(", std.uuid, std.validate |", ", std.url, std.validate |", 1)
            errors = validate_charter_manifest_alignment(
                mutated, self.manifest, self.experimental_markers
            )
            self.assertTrue(
                any("tier TIER1_FREEZE set mismatch" in e and "std.url" in e and "std.uuid" in e for e in errors),
                errors,
            )
            self.assertTrue(
                any("tier STD_EXPERIMENTAL set mismatch" in e and "std.url" in e and "std.uuid" in e for e in errors),
                errors,
            )

    def test_rejects_charter_count_column_mismatch(self):
        mutated = CHARTER.replace("| MOVE_TO_X | 17 |", "| MOVE_TO_X | 18 |", 1)
        errors = validate_charter_manifest_alignment(
            mutated, self.manifest, self.experimental_markers
        )
        self.assertTrue(
            any("tier MOVE_TO_X declared count 18 does not match listed charter package count 17" in e for e in errors),
            errors,
        )

    def test_rejects_experimental_marker_drift(self):
        with self.subTest("marked experimental package drops @experimental"):
            reduced_markers = set(self.experimental_markers) - {"std.alloc"}
            errors = validate_charter_manifest_alignment(
                CHARTER, self.manifest, reduced_markers
            )
            self.assertTrue(
                any("missing package-level @experimental marker" in e and "std.alloc" in e for e in errors),
                errors,
            )

        with self.subTest("tier1 package gains package-level @experimental"):
            extra_markers = set(self.experimental_markers) | {"std.url"}
            errors = validate_charter_manifest_alignment(
                CHARTER, self.manifest, extra_markers
            )
            self.assertTrue(
                any("outside STD_EXPERIMENTAL" in e and "std.url" in e for e in errors),
                errors,
            )

        with self.subTest("tracked unmarked package gains @experimental"):
            updated_markers = set(self.experimental_markers) | {"std.bits"}
            errors = validate_charter_manifest_alignment(
                CHARTER, self.manifest, updated_markers
            )
            self.assertTrue(
                any("must be removed from the gap list" in e and "std.bits" in e for e in errors),
                errors,
            )

    def test_container_audit(self):
        # Source file, insertion method and result payload.
        cases = {
            "Vec": ("vec", "try_push", "CapacityRejected[T]"),
            "Bytes": ("bytes", "push_byte", "BytesErr"),
            "HashMap": ("map", "insert_reserved", "CapacityRejected[MapEntryView[K, V]]"),
            "IndexMap": ("index_map", "insert_reserved", "CapacityRejected[MapEntryView[K, V]]"),
            "Deque": ("deque_heap", "push_back_reserved", "CapacityRejected[T]"),
            "SlotMap": ("slotmap", "insert_reserved", "CapacityRejected[T]"),
            "PriorityQueue": ("priority", "push_reserved", "CapacityRejected[PriorityItem[T]]"),
            "ArrayVec": ("array_vec", "push", "CapacityRejected[T]"),
            "SmallVec": ("small_vec", "push_reserved", "CapacityRejected[T]"),
            "RingBuf": ("ring_buf/ring_buf", "push", "CapacityRejected[T]"),
        }
        rows = table("Container")
        self.assertCountEqual([row[0] for row in rows], cases.keys())
        for name, _, ownership, _ in rows:
            with self.subTest(container=name):
                path, method, payload = cases[name]
                package = "bytes" if name == "Bytes" else "collections"
                source = (ROOT / "std" / package / (path + ".kova")).read_text(
                    encoding="utf-8"
                )
                impl = re.search(rf"^impl(?:\[[^\n]*?\])? {name}\b.*?^}}", source, re.M | re.S)
                self.assertIsNotNone(impl)
                methods = dict(re.findall(r"^    pub fn (\w+)\(([^\n{]+)", impl.group(), re.M))
                self.assertIn(payload, methods[method])
                self.assertIn(method.split("_reserved")[0], ownership)
                self.assertRegex(source, rf"@unique\s+pub struct {name}\b")
                self.assertTrue(methods["new"].startswith(")"))
                drop = re.search(rf"^impl(?:\[[^\n]*?\])? Drop for {name}\b.*?^}}", source, re.M | re.S)
                self.assertIsNotNone(drop)
                self.assertIn("fn drop(move self) -> void", drop.group())
                self.assertNotIn("destroy", methods)
                self.assertNotIn("release", methods)
                self.assertNotIn("dispose", methods)
                for verb, argument in (("reserve", "additional"), ("reserve_total", "capacity")):
                    signature = f"mut self, {argument}: usize) -> "
                    self.assertTrue(methods[verb].startswith(signature + "void"))
                    self.assertTrue(methods["try_" + verb].startswith(signature + "Result[void,"))


if __name__ == "__main__":
    unittest.main()
