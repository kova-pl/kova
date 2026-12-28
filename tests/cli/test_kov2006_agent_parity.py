"""RFC-0060 R1 fixed-script agent. Run directly to print one JSON report.

Each operation costs one indexed lookup and one live contract lookup at the
returned location. No source search, fallback or repair is allowed. Native and
negative checks are oracles, outside the discovery budget.
"""
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
FIX = ROOT / "tests/fixtures"
EXE = ".exe" if os.name == "nt" else ""
BIN = Path(os.environ.get("KOVA_BIN", ROOT / "build" / ("kova" + EXE))).absolute()
ENV = dict(os.environ, KOVA_SOURCE_ROOT=str(ROOT), KOVA_STD_DIR=str(ROOT / "std"),
           KEEL_SOURCE_ROOT=str(ROOT), KEEL_STD_DIR=str(ROOT / "std"))

# Modules, ordered symbols, literal query ceiling and independent native oracle.
TASKS = {
    "iterator": (("std.iter.generic", "ord_iter"),
                 ("filter", "FilterIter.next", "map", "MapIter.next"), 8,
                 64 * sum(3 * i for i in range(1, 7) if i % 2 == 0)),
    "parallel": (("std.par", "ord_par"), ("with_deterministic", "join"), 4,
                 sum((i + 2) * 5 + i * 3 for i in range(64))),
}

# Both calls must produce a transferable worker, independently of the
# qualifiers on the outer join callbacks. Keep the bare capture probe separate.
NEGATIVES = {
    "non_send_worker": ({"E0729": "send sync", "E0713": "closure that borrows"}, """
type Worker = send sync @no_suspend fn() -> i64
@thread_bound struct LocalOnly { v: i64 }
fn bad() {
    let _ = @PACKAGE@.join[Worker, i64](|| {
        let lo = LocalOnly { v: 11 }
        return || lo.v
    }, || 1)
}
"""),
    "borrowed_escape": ({"E0933": "scoped", "E0712": "borrowed"}, """
fn bad() {
    let _ = @PACKAGE@.join[fn() -> i64, i64](|| {
        let values: [2]i64 = [1, 2]
        let view = values[0..2]
        return || view[0]
    }, || 1)
}
"""),
    "suspending_callback": ({"E0971": "no_suspend"}, """
fn bad() {
    let _ = @PACKAGE@.join[i64, i64](|| { yield(); return 1 }, || 1)
}
"""),
}
BARE_CAPTURE = """
@thread_bound struct LocalOnly { v: i64 }
fn bad() {
    let lo = LocalOnly { v: 11 }
    let _ = @PACKAGE@.join[i64, i64](|| lo.v, || 1)
}
"""


def invoke(ws, *args):
    return subprocess.run(list(map(str, args)), cwd=ws, env=ENV, capture_output=True,
                          text=True, encoding="utf-8", errors="replace", timeout=180)


class AgentParity(unittest.TestCase):
    def discover(self, ws, module, names, budget):
        calls = []
        standard = module.startswith("std.")

        def query(*args):
            calls.append(str(args[0]))
            self.assertLessEqual(len(calls), budget, calls)
            result = invoke(ws, BIN, "query", *args, "--json")
            self.assertEqual(result.returncode, 0, result.stderr)
            payload = json.loads(result.stdout)
            self.assertEqual(payload["schema_version"], 3)
            return payload

        contracts = {}
        imports = []
        for name in names:
            symbol = module + "." + name
            rows = query(symbol, "--workspace", "--schema=3")["results"]
            self.assertEqual(len(rows), 1, (symbol, rows))
            row = rows[0]
            self.assertEqual(row["module"], module)
            imports.append(row["import"])
            self.assertEqual(row["symbol"], symbol)
            self.assertEqual(row["scope"], "std" if standard else "workspace")
            if standard and name == "map":
                api = row["api_contract"]
                self.assertEqual((api["stage"], api["ownership"]), ("adapter", "move"))
                self.assertEqual(api["allocation"], {"value": None, "evidence_source": "unknown"})
            path = (ROOT if standard else ws) / row["file"]
            live = query(name, "--file", path)
            self.assertTrue(live["found"])
            self.assertEqual(live["symbol"], symbol)
            self.assertEqual(live["evidence"]["freshness"], "FRESH")
            self.assertEqual(live["evidence"]["analyses"]["effects_public"], "CHECKED")
            params = live["ownership"]["params"]
            contract = {key: row[key] for key in ("kind", "ownership", "data_movement", "failure")}
            contract.update(api_contract=row.get("api_contract"), signature=live["signature"], params=params,
                            effects=live["effects"]["public_guarantees"])
            if name.endswith(".next"):
                self.assertEqual(row["trait"].split(".")[-1], "Iterator")
                self.assertEqual(row["owner"], name.split(".")[0])
                item = "U" if name == "MapIter.next" else "T"
                self.assertEqual(row["failure"], "Option[" + item + "]")
                self.assertEqual(params[0]["mode"], "mut_borrow")
                contract["Iterator.Item"] = item
            else:
                callbacks = [p for p in params if "fn(" in p["type"]]
                self.assertEqual(len(callbacks), 2 if name == "join" else 1)
                for cb in callbacks:
                    self.assertIn("no_suspend", cb["qualifiers"])
                if name in ("filter", "map"):
                    self.assertEqual(params[0]["mode"], "move")
            contracts[name] = contract
        self.assertEqual(len(calls), budget)
        return dict(queries=calls, imports=imports, budget=budget, extra_lookups=max(0, len(calls) - budget),
                    contracts=contracts)

    def diagnostics(self, ws, source, expected):
        probe = ws / "probe.kova"
        probe.write_text(source, encoding="utf-8")
        result = invoke(ws, BIN, "check", "--format=json", probe)
        if expected is None and result.returncode == 0:
            return []
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        if expected is None:
            expected = {"E0729": "send sync"}
        payload = json.loads(result.stdout)
        errors = sorted((d["code"], d["message"])
                        for target in [payload] + payload.get("targets", [])
                        for d in target.get("diagnostics", []) if d["severity"] == "error")
        self.assertEqual({code for code, _ in errors}, set(expected), errors)
        for code, message in errors:
            self.assertIn(expected[code], message)
        return [list(error) for error in errors]

    def measure(self, ws, task, module, names, budget):
        report = self.discover(ws, module, names, budget)
        # The agent obtains its import path from the indexed entrypoints.
        paths = {entry.split()[1].split(".{")[0] for entry in report["imports"]}
        self.assertEqual(paths, {module})
        module = paths.pop()
        package = module.split(".")[-1]
        template = (FIX / "kov2006" / (task + ".kova.in")).read_text(encoding="utf-8")
        source = template.replace("@MODULE@", module).replace("@PACKAGE@", package)
        (ws / "src/main.kova").write_text(source, encoding="utf-8")
        binary = ws / ("probe" + EXE)
        build = invoke(ws, BIN, "build", ".", "--opt=0", "-o", binary)
        self.assertEqual(build.returncode, 0, build.stdout + build.stderr)
        run = invoke(ws, binary)
        self.assertEqual(run.returncode, 0, run.stderr)
        value, allocations = map(int, run.stdout.split())
        # Fail fast above: no second attempt or edited input can enter the report.
        report.update(first_pass=build.returncode == run.returncode == 0, retries=0,
                      result=value, hidden_allocations=allocations)
        # Arena-boxed captures need not show up as individual heap events.
        ir = invoke(ws, BIN, "build", "--emit-llvm", ".")
        self.assertEqual(ir.returncode, 0, ir.stderr)
        llvm = ir.stdout if "define " in ir.stdout else "\n".join(
            p.read_text(encoding="utf-8") for p in ws.rglob("*.ll"))
        hot = re.search(r"^define [^\n]*__hot\(.*?^}", llvm, re.M | re.S)
        self.assertIsNotNone(hot, "missing hot loop caller")
        self.assertNotRegex(hot.group(), r"@(keel_arena_alloc|malloc|calloc|realloc)")

        rejected = {}
        if task == "iterator":
            suspends = source.replace("|x| (x * 3) as i32", "|x| { yield(); return (x * 3) as i32 }")
            rejected["suspending_callback"] = self.diagnostics(ws, suspends, {"E0971": "no_suspend"})
            wrong = source.replace("item: Option[i32]", "item: Option[bool]")
            rejected["wrong_item"] = self.diagnostics(ws, wrong, {"E0202": "Option[i32]"})
        else:
            def check(body, expected):
                code = "package probe\nimport " + module + "\n" + body.replace("@PACKAGE@", package)
                return self.diagnostics(ws, code, expected)

            for label, (expected, body) in NEGATIVES.items():
                rejected[label] = check(body, expected)
            qualifiers = report["contracts"]["join"]["params"][0]["qualifiers"]
            report["direct_thread_bound_capture"] = check(
                BARE_CAPTURE, {"E0729": "send sync"} if "send" in qualifiers else None)
        report["rejections"] = rejected
        return report

    def test_agent_parity(self):
        report = {}
        for task, (modules, names, budget, oracle) in TASKS.items():
            pair = report[task] = {}
            for side, module in zip(("std", "user"), modules):
                with tempfile.TemporaryDirectory(prefix="kov2006-") as td:
                    ws = Path(td)
                    shutil.copy(FIX / "kov1994/mod.kova", ws)
                    shutil.copytree(FIX / "kov1994/src/ord_par", ws / "src/ord_par")
                    shutil.copytree(FIX / "kov2006/src/ord_iter", ws / "src/ord_iter")
                    pair[side] = self.measure(ws, task, module, names, budget)
                    result = pair[side]
                    self.assertEqual((result["result"], result["hidden_allocations"]), (oracle, 0))
                    self.assertEqual((result["extra_lookups"], result["retries"]), (0, 0))
            self.assertEqual(pair["std"]["rejections"], pair["user"]["rejections"])
            left, right = pair["std"]["contracts"], pair["user"]["contracts"]
            for name in names:
                std, user = left[name], right[name]
                if task == "iterator":
                    # Indexed API annotations can differ even for identical live signatures.
                    for key in std.keys() - {"api_contract"}:
                        self.assertEqual(std[key], user[key], (name, key))
                else:
                    self.compare_parallel(name, std, user)
            pair["signature_parity"] = all(left[n]["signature"] == right[n]["signature"] for n in names)
            pair["discovery_metadata_parity"] = all(
                left[n]["api_contract"] == right[n]["api_contract"] for n in names)
            pair["execution_parity"] = all(
                pair["std"][key] == pair["user"][key]
                for key in ("first_pass", "retries", "result", "hidden_allocations"))
            pair["identical_contracts"] = left == right
        parallel = report["parallel"]
        parallel["direct_capture_parity"] = all(
            side["direct_thread_bound_capture"] for side in (parallel["std"], parallel["user"]))
        encoded = json.dumps(report, sort_keys=True)
        self.assertEqual(json.loads(encoded), report)
        print(encoded)

    def compare_parallel(self, name, std, user):
        # KOV-1994 exposes stronger explicit qualifiers in the ordinary package.
        # Verify every difference and keep both unmodified records in the report.
        extra = ["scoped", "send", "sync"] if name == "join" else ["scoped"]
        for key in std.keys() - {"params", "signature"}:
            self.assertEqual(std[key], user[key])

        def qualified(text):
            return text.replace("@no_suspend fn", "@no_suspend " + " ".join(extra) + " fn")

        self.assertEqual(qualified(std["signature"]), user["signature"])
        self.assertEqual(len(std["params"]), len(user["params"]))
        for left, right in zip(std["params"], user["params"]):
            if "qualifiers" in left:
                self.assertEqual(left["qualifiers"], ["no_suspend"])
                left = dict(left, qualifiers=extra + ["no_suspend"], type=qualified(left["type"]))
            self.assertEqual(left, right)


if __name__ == "__main__":
    unittest.main()
