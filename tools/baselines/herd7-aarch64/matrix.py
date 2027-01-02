"""KOV-1943 independent inventory for handwritten AArch64 tests."""
import hashlib
import json
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]
SUITE = ROOT / "tests/herd7"
VISIBILITY = ROOT / "tests/cli/sync-visibility/expected-outcomes.json"


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8"))


def inventory():
    # The FV tier and rt053 suites have their own oracles. Account for exactly
    # their declared files so an unregistered litmus in any suite is still an
    # inventory error.
    tier = SUITE / "fv_tier1"
    declared = {tier / row["file"] for row in read_json(tier / "manifest.json")["cases"]}
    if declared != set(tier.glob("*.litmus")):
        raise ValueError("incomplete FV tier 1 inventory")
    rt053 = SUITE / "rt053"
    rt053_declared = {rt053 / row["file"] for row in read_json(rt053 / "manifest.json")}
    if rt053_declared != set(rt053.glob("*.litmus")):
        raise ValueError("incomplete rt053 inventory")
    excluded = declared | rt053_declared
    return {path.relative_to(ROOT).as_posix() for path in SUITE.rglob("*.litmus")
            if path not in excluded}


def digest(path):
    return hashlib.sha256(path.read_text(encoding="utf-8").encode("utf-8")).hexdigest()


def indexed(rows):
    result = {row["name"]: row for row in rows}
    if len(result) != len(rows) or not all(result):
        raise ValueError("missing or duplicate case ID")
    return result


def specifications():
    expected = {"MP+dmb.sy": "Never"}
    for row in read_json(SUITE / "atomic/spec/cases.json")["cases"]:
        expected[row["name"]] = {"allowed": "Sometimes", "forbidden": "Never"}[row["verdict"]]
    # The failed comparison and the following read are deterministic.
    if expected.get("CAS-failure-no-write-payload") == "Sometimes":
        expected["CAS-failure-no-write-payload"] = "Always"
    for row in read_json(SUITE / "once_lock/manifest.json")["variants"]:
        expected[row["name"]] = {"Allow": "Sometimes", "Forbid": "Never"}[row["expect"]]
    for row in read_json(SUITE / "locks/manifest.json")["specs"]:
        expected[row["name"]] = row["expected"]
    return expected


def validate(data):
    cases = indexed(data["cases"])
    expected = specifications()
    paths = inventory() | {"tests/cli/herd7-aarch64/MP-dmb-sy.litmus"}
    if (data["schema"] != "kova.herd7.matrix.v1" or cases.keys() != expected.keys()
            or len(paths) != len(cases) or paths != {r["file"] for r in cases.values()}):
        raise ValueError("incomplete M1 inventory")
    if data["model"] != "AArch64" or digest(HERE / "manifest-v1.json") != data["lock_sha256"]:
        raise ValueError("model lock drift")
    criteria = indexed(read_json(VISIBILITY)["cases"])
    mapped = {"same-lock-handoff-release-acquire": "mutex-handoff",
              "different-locks-no-edge": "mutex-other",
              "failed-trylock-with-atomic-proxy": "try-lock-failed"}
    if sorted(criteria.keys() - set(mapped.values())) != data["unmapped"]:
        raise ValueError("visibility coverage drift")
    for name, row in cases.items():
        path = ROOT / row["file"]
        text = path.read_text(encoding="utf-8")
        events = " ".join(text.split("}")[1].split("locations")[0].split("exists")[0].strip("~").split())
        if (digest(path) != row["sha256"] or text.splitlines()[0] != "AArch64 " + name
                or text.split("{")[1].split("}")[0].split() != row["initial"].split()
                or text.strip().splitlines()[-1] != row["predicate"]
                or not row["predicate"].startswith(("exists (", "~exists ("))
                or row["events"] != events or not row["gap"] or not row["reachable"]):
            raise ValueError(f"{name}: incomplete or stale litmus binding")
        source = data["sources"][row["source"]]
        if digest(ROOT / source["path"]) != source["sha256"]:
            raise ValueError(f"{name}: source drift")
        if row["expected"] != expected[name] or row["visibility"] != mapped.get(name):
            raise ValueError(f"{name}: expectation or visibility ID conflict")
        if name in mapped:
            rule = criteria[mapped[name]]
            if row["visibility"] == "try-lock-failed":
                # Both outcomes must observe the held gate, without acquiring it.
                if (rule["events"] != ["a:write:x", "a:unlock:m", "b:try_lock_failed:m", "b:read:x"]
                        or rule["sync"] or row["initial"] != "m=1; 0:X1=m; 0:X2=p; 1:X1=m; 1:X2=p;"
                        or events != ("P0 | P1 ; MOV W0,#1 | LDXR W3,[X1] ; STR W0,[X2] | "
                                      "LDR W4,[X2] ; MOV W0,#0 | ; STLR W0,[X1] | ;")
                        or row["predicate"] != r"exists (1:X3=1 /\ 1:X4=0)"
                        or row["reachable"] != r"1:X3=1 /\ 1:X4=1"):
                    raise ValueError(f"{name}: failed trial visibility conflict")
            forbidden = row["expected"] == "Never"
            if ("fresh" not in rule["allowed"] or ("stale" in rule["forbidden"]) != forbidden
                    or ("stale" in rule["allowed"]) == forbidden):
                raise ValueError(f"{name}: visibility conflict")
    return cases


if __name__ == "__main__":
    print(len(validate(read_json(HERE / "matrix-v1.json"))), "validated cases")
