"""Offline snapshot invariants independent of a compiler or host SDK."""
import copy
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))
from dep_upgrade_report import compare


def snapshot():
    pins, reviews = [], {}
    for name, deps, chain, callers in [
        ("adapter", {}, ["wrapper", "adapter"], ["app.run", "wrapper.read"]),
        ("wrapper", {"adapter": "1.0.0"}, ["wrapper"], ["app.run"]),
    ]:
        pin = {"name": name, "vers": "1.0.0", "deps": deps, "capabilities": [],
               "url": "git+file:///" + name, "rev": "a" * 40, "hash": "blake3-" + "b" * 64}
        pins.append(pin)
        symbol = name + ".read"
        reviews[name] = {
            "pin": copy.deepcopy(pin), "offline_cache_hit": True, "frozen_provenance": "verified",
            "capabilities_declared": True, "targets": ["linux-x86_64"],
            "apis": [{"api": symbol, "package_path": chain, "callers": callers,
                      "manual": {}, "paths": []}],
            "surface": {"schema": "kova.substitutability.snapshot.v1",
                        "declarations": [{"symbol": symbol, "kind": "fn", "signature": "fn read() -> i64"}]},
        }
    return {"lock": {"lock_version": 1, "packages": pins}, "reviews": reviews}


class ReportTests(unittest.TestCase):
    def test_no_caller_evidence_retains_defining_package(self):
        new = snapshot()
        api = new["reviews"]["adapter"]["apis"][0]
        api["paths"] = [{"kind": "unsafe", "via": ["adapter.read"]}]
        del api["callers"]
        first = compare(snapshot(), new)["first_introduced"]
        self.assertEqual((first["package"], first["call_path"]), ("adapter", "unknown"))

    def test_invalid_containers(self):
        for field in ("apis", "targets", "surface"):
            new = snapshot()
            new["reviews"]["adapter"][field] = [] if field == "surface" else {}
            with self.assertRaisesRegex(ValueError, field):
                compare(snapshot(), new)
        with self.assertRaisesRegex(ValueError, "reviews"):
            compare(snapshot(), dict(snapshot(), reviews=[]))

    def test_evidence_order_is_irrelevant(self):
        old = snapshot()
        old["reviews"]["adapter"]["apis"][0]["unknown"] = [{"reason": "z"}, {"reason": "a"}]
        shuffled = copy.deepcopy(old)
        shuffled["reviews"]["adapter"]["apis"][0]["unknown"].reverse()
        self.assertEqual(compare(old, old), compare(shuffled, shuffled))

    def test_diamond_aliases_require_importer_specific_resolution(self):
        old = snapshot()
        old["lock"]["packages"][1]["deps"] = {"sh_a": "1.0.0"}
        old["lock"]["packages"].append({"name": "other", "vers": "1.0.0", "deps": {"sh_b": "1.0.0"}})
        old["resolutions"] = {"wrapper": {"sh_a": "adapter"}, "other": {"sh_b": "adapter"}}
        new = copy.deepcopy(old)
        new["reviews"]["adapter"]["apis"][0]["paths"] = [{"kind": "unsafe", "via": ["adapter.read"]}]
        self.assertEqual(compare(old, new)["first_introduced"]["package"], "adapter")
        del new["resolutions"]["wrapper"]
        result = compare(old, new)
        self.assertEqual(result["unresolved_edges"]["new"][0]["alias"], "sh_a")
        self.assertIn("adapter", result["missing_reviews"])
        self.assertEqual(result["first_introduced"], "unknown")
        new["resolutions"]["wrapper"] = {"sh_a": "absent"}
        with self.assertRaisesRegex(ValueError, "invalid resolution"):
            compare(old, new)

    def test_partial_review_does_not_remove_unsafe(self):
        old = snapshot()
        old["reviews"]["adapter"]["apis"][0]["paths"] = [{"kind": "unsafe", "via": ["adapter.read"]}]
        new = copy.deepcopy(old)
        new["reviews"]["adapter"]["apis"][0].update(api="adapter.other", paths=[])
        result = compare(old, new)
        self.assertEqual(result["missing_reviews"], ["adapter"])
        delta = result["packages"][0]["trust_delta"]
        self.assertIn("adapter.read", delta["unknown"])
        self.assertEqual(delta["removed"], [])
        new["reviews"]["adapter"]["surface"]["declarations"] = []
        self.assertEqual(compare(old, new)["packages"][0]["trust_delta"]["removed"][0]["kind"], "unsafe")

    def test_native_is_independent_of_api_coverage(self):
        old = snapshot()
        apis = old["reviews"]["adapter"]["apis"]
        apis.append(dict(apis[0], api="adapter.version", callers=["app.info"]))
        new = copy.deepcopy(old)
        new["lock"]["packages"][0]["links_native"] = "sqlite3"
        for _ in range(2):
            result = compare(old, new)
            native, = result["packages"][0]["trust_delta"]["added"]
            self.assertEqual(native["call_path"], "unknown")
            self.assertEqual(result["first_by_kind"]["native"]["package"], "adapter")
            new["reviews"].pop("adapter", None)

    def test_attribute_changes_do_not_introduce_boundaries(self):
        old = snapshot()
        old["reviews"]["adapter"]["apis"][0]["paths"] = [
            {"via": ["adapter.read"], "kind": "ffi", "native": {"export": "open"},
             "phase": "call", "external_summary": "unknown"},
            {"via": ["adapter.read"], "kind": "manager", "slot": "mem", "type": "ArenaMgr"}]
        new = copy.deepcopy(old)
        ffi, manager = new["reviews"]["adapter"]["apis"][0]["paths"]
        ffi["external_summary"] = "reviewed"
        manager["type"] = "OtherMgr"
        result = compare(old, new)
        self.assertIsNone(result["first_introduced"])
        delta = result["packages"][0]["trust_delta"]
        self.assertEqual(delta["added"] + delta["removed"], [])
        changes = {c["new"]["kind"]: c["new"]["detail"] for c in delta["changed"]}
        self.assertEqual(changes["manager"], {"slot": "mem", "type": "OtherMgr"})
        self.assertEqual(changes["ffi"]["external_summary"], "reviewed")

    def test_matching_receipt_requires_valid_git_identity(self):
        def sources(**fields):
            new = snapshot()
            pin = new["lock"]["packages"][0]
            pin.update(fields)
            new["reviews"]["adapter"]["pin"] = copy.deepcopy(pin)
            return compare(snapshot(), new)["packages"][0]["source_verification"]

        for field, value in [("url", "git+"), ("url", "git+file://host/x"),
                             ("url", "git+https://host/x?q"), ("url", "git+http://host/x"),
                             ("rev", "HEAD"), ("rev", "z" * 40), ("hash", "?"),
                             ("hash", "blake3-" + "a" * 63), ("object_format", "sha256"),
                             ("object_format", "sha512"), ("subdir", "../x")]:
            with self.subTest(field=field, value=value):
                self.assertEqual(sources(**{field: value})["new"]["frozen_provenance"], "unknown")
        for base in ("git+file:///repo", "git+https://host/repo"):
            for suffix in ("%00", "%ZZ", "%", "%A", "%0a", "%7F", "\t"):
                with self.subTest(url=base + suffix):
                    self.assertEqual(sources(url=base + suffix)["new"]["frozen_provenance"], "unknown")
            self.assertEqual(sources(url=base + "%20name")["new"]["frozen_provenance"], "verified")
        valid = sources(url="git+https://host/x", rev="a" * 64, object_format="sha256")
        self.assertEqual(valid["new"]["frozen_provenance"], "verified")
        moved = sources(subdir="lib", object_format="sha1")
        self.assertEqual(moved["new"]["subdir"], "lib")
        self.assertEqual(moved["new"]["object_format"], "sha1")
        self.assertNotEqual(moved["old"], moved["new"])

    def test_last_declaration_deleted_or_snapshot_missing(self):
        new = snapshot()
        surface = new["reviews"]["adapter"]["surface"]
        surface["declarations"] = []
        result = compare(snapshot(), new)["packages"][0]["behavioral_guarantees"]
        self.assertEqual(result["declarations"][0]["classification"], "breaking")
        del surface["declarations"]
        self.assertEqual(compare(snapshot(), new)["packages"][0]["behavioral_guarantees"], "unknown")

    def test_conflicting_package(self):
        for field in ("package", "package_name"):
            new = snapshot()
            new["reviews"]["adapter"]["surface"]["declarations"][0][field] = "other"
            with self.assertRaisesRegex(ValueError, "wrong defining package"):
                compare(snapshot(), new)

    def test_first_is_by_dependency_depth_and_excludes_existing_edges(self):
        old = snapshot()
        old["lock"]["packages"][1]["links_native"] = "existing"
        new = copy.deepcopy(old)
        new["lock"]["packages"].reverse()
        new["lock"]["packages"][1]["links_native"] = "sqlite3"
        new["reviews"]["wrapper"]["apis"][0]["manual"]["layout"] = "check alignment"
        result = compare(old, new)
        self.assertEqual(result["first_introduced"]["package"], "wrapper")
        self.assertEqual(result["first_by_kind"]["native"]["package"], "adapter")
        self.assertEqual(result["packages"][0]["behavioral_guarantees"]["declarations"][0]["classification"],
                         "compatible")
        reverse = compare(new, old)
        self.assertIsNone(reverse["first_introduced"])
        self.assertEqual(reverse["packages"][0]["trust_delta"]["removed"][0]["detail"], "sqlite3")

    def test_hit_does_not_imply_frozen_or_authorized(self):
        old, new = snapshot(), snapshot()
        pin = new["lock"]["packages"][0]
        for key in ("capabilities", "rev", "hash", "url"):
            del pin[key]
        review = new["reviews"]["adapter"]
        del review["targets"]
        review["update_authorized"] = None
        row = compare(old, new)["packages"][0]
        self.assertEqual(row["target_support"], "unknown")
        source = row["source_verification"]["new"]
        self.assertIs(source["offline_cache_hit"], True)
        for key in ("capabilities", "revision", "digest", "url", "frozen_provenance", "update_authorized"):
            self.assertEqual(source[key], "unknown")
        self.assertEqual(row["source_verification"]["old"]["capabilities"], [])
        self.assertTrue(row["behavioral_guarantees"]["ok"])

    def test_changed_pin_invalidates_receipt_and_missing_review_is_unknown(self):
        old, new = snapshot(), snapshot()
        new["lock"]["packages"][0]["rev"] = "c" * 40
        new["reviews"]["adapter"]["update_authorized"] = False
        del new["reviews"]["wrapper"]
        result = compare(old, new)
        adapter, wrapper = result["packages"]
        source = adapter["source_verification"]["new"]
        self.assertEqual(source["frozen_provenance"], "unknown")
        self.assertIs(source["update_authorized"], False)
        self.assertEqual(result["first_introduced"], "unknown")
        self.assertEqual(wrapper["trust_delta"], "unknown")
        self.assertEqual(wrapper["behavioral_guarantees"], "unknown")

    def test_refuse_ambiguous_identity_and_disconnected_path(self):
        old, new = snapshot(), snapshot()
        declarations = new["reviews"]["adapter"]["surface"]["declarations"]
        declarations.append(declarations[0])
        with self.assertRaisesRegex(ValueError, "ambiguous declaration"):
            compare(old, new)
        declarations.pop()
        new["lock"]["packages"][1]["deps"].clear()
        with self.assertRaisesRegex(ValueError, "invalid dependency path"):
            compare(old, new)


if __name__ == "__main__":
    unittest.main()
