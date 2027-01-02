"""Run with KOVA_BIN set to a Stage-1 compiler, from any working directory."""

import os
from pathlib import Path
import struct
import subprocess
import tempfile
import unittest

import z3 as z

if __package__:
    from .cbpir import AUX, Frame, Module, Structured
    from .model import K, MUTANTS, OPS, Machine
else:
    from cbpir import AUX, Frame, Module, Structured
    from model import K, MUTANTS, OPS, Machine

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]
KOVA = Path(os.environ.get("KOVA_BIN", ROOT / "build" / ("kova.exe" if os.name == "nt" else "kova"))).resolve()


def invoke(tmp, *args, **settings):
    env = dict(os.environ, KOVA_SOURCE_ROOT=str(ROOT), KEEL_SOURCE_ROOT=str(ROOT),
               KOVA_STD_DIR=str(ROOT / "std"), KEEL_STD_DIR=str(ROOT / "std"),
               KOVA_NO_CACHE="1", KEEL_NO_CACHE="1", KOVA_CLEANUP_VERIFY="1")
    log = tmp / "compiler.log"
    with log.open("wb") as stream:
        result = subprocess.run([KOVA, *args], cwd=ROOT, env=env | settings,
                                stdout=stream, stderr=subprocess.STDOUT, timeout=270)
    if result.returncode:
        tail = log.read_text(encoding="utf-8", errors="replace").splitlines()[-80:]
        raise AssertionError("\n".join(tail))


class BoundedTests(unittest.TestCase):
    def test_all_prefixes(self):
        self.assertGreaterEqual(K, 8)
        m = Machine()
        result = m.solver.check(m.violation())
        self.assertEqual(result, z.unsat, m.trace(m.solver.model()) if result == z.sat
                         else m.solver.reason_unknown())

    def test_missing_errdefer(self):
        path = ["errdefer", "error"]
        clean = Machine()
        self.assertEqual(clean.replay(path)[-1][2], [("defer", "", 0)])
        for fault in ("skip_defer", "skip_errdefer"):
            with self.subTest(fault=fault):
                m = Machine(mutant=fault)
                self.assertEqual(m.solver.check(m.path(path), m.violation("errdefer")), z.sat)
                self.assertEqual(m.replay(path)[-1][2], [])
        for path in (["errdefer", "return"], ["loop", "errdefer", "break", "error"]):
            self.assertEqual(clean.replay(path)[-1][2], [])
            self.assertEqual(clean.solver.check(clean.path(path), clean.violation()), z.unsat)

    def test_unwind_order(self):
        path = ["init x", "defer", "init y", "fall"]
        m = Machine(mutant="out_of_order")
        self.assertEqual(m.solver.check(m.path(path), m.violation("order")), z.sat)
        self.assertEqual(m.replay(path)[-1][2],
                         [("drop", "x", 1), ("defer", "", 0), ("drop", "y", 3)])
        self.assertEqual(Machine().replay(path)[-1][2],
                         [("drop", "y", 3), ("defer", "", 0), ("drop", "x", 1)])

    def test_temporary_termination(self):
        path = ["init tmp", "fall"]
        drop, dead = ("drop", "tmp", 1), ("dead", "tmp", 1)
        self.assertEqual(Machine().replay(path)[-1][2], [drop, dead])
        for fault, edges in (("skip_dead", [drop]), ("early_dead", [dead, drop]),
                             ("double_dead", [drop, dead, dead])):
            with self.subTest(fault=fault):
                m = Machine(mutant=fault)
                self.assertEqual(m.solver.check(m.path(path), m.violation("storage")), z.sat)
                self.assertEqual(m.replay(path)[-1][2], edges)

    def test_mutants(self):
        clean = Machine()
        for fault, property_name in MUTANTS.items():
            with self.subTest(fault=fault):
                m = Machine(mutant=fault)
                # Ask for the shortest completed witness. The action sequence
                # itself is unconstrained, including the fault's trigger.
                for length in range(1, K + 1):
                    suffix = [a == OPS.index("idle") for a in m.actions[length:]]
                    result = m.solver.check(m.done, m.violation(property_name), *suffix)
                    self.assertNotEqual(result, z.unknown, m.solver.reason_unknown())
                    if result == z.sat:
                        break
                self.assertEqual(result, z.sat)
                witness = m.trace(m.solver.model())
                names = [step[0] for step in witness]
                self.assertNotEqual(witness, clean.replay(names))
                self.assertEqual(clean.solver.check(clean.path(names), clean.violation()), z.unsat)
                if os.environ.get("FV_TRACE"):
                    print(f"{fault} ({property_name}) SAT {witness}")


# Source actions are specified independently of the blob. Bind model tokens
# to the literal Item.id payloads in construction order (including TRY success).
CASES = [
    ("normal", {}, ["init x", "defer", "init y", "fall"], [1, 2]),
    ("replace", {}, ["init x", "set x", "set x", "return"], [1, 2, 3]),
    ("reinit", {"take": False}, ["init x", "set x", "return"], [1, 2]),
    ("reinit", {"take": True}, ["init x", "move x", "set x", "return"], [1, 2]),
    ("transfer", {}, ["init p.a", "init p.b", "move p.a", "give p.b"], [1, 2]),
    ("field", {}, ["init p.a", "init p.b", "move p.a", "return"], [1, 2]),
    ("partial", {"fail": True}, ["errdefer", "init x", "init p.a", "error"], [1, 2]),
    ("partial", {"fail": False},
     ["errdefer", "init x", "init p.a", "init p.b", "return"], [1, 2, 4]),
    ("iteration", {"again": False}, ["init x", "return"], [1]),
    ("iteration", {"again": True, "stop": True},
     ["init x", "loop", "init y", "break", "return"], [1, 2]),
    ("iteration", {"again": True, "stop": False},
     ["init x", "loop", "init y", "continue", "return"], [1, 2]),
    ("rebuild", {"change": True}, ["init p.a", "init p.b", "set p.a", "give p"], [1, 2, 3]),
    ("rebuild", {"change": False}, ["init p.a", "init p.b", "error"], [1, 2]),
    ("temporary", {}, ["init tmp", "fall"], [5]),
]


# Static sites by (whole, field, rollback). An Item has an outer and
# a field guard. A Pair adds a second field and a construction rollback.
# Each replacement repeats the outer guard and the affected field guard.
GUARD_COUNTS = {
    "consume": (1, 1, 0),
    "normal": (2, 2, 0),
    "replace": (3, 3, 0),
    "reinit": (2, 2, 0),
    "transfer": (1, 2, 1),
    "field": (1, 2, 1),
    "partial": (2, 3, 1),
    "iteration": (2, 2, 0),
    "rebuild": (2, 3, 1),
    "temporary": (0, 0, 0),
}


def expected(machine, path, ids):
    writes = [i for i, op in enumerate(path, 1) if op.startswith(("init ", "set "))]
    numbers = {0: 0, **dict(zip(writes, ids, strict=True))}
    events = []
    for op, _, edges in machine.replay(path):
        if op in ("break", "continue"):
            events.append((op, "", 0))
        events.extend((kind, place, numbers[token]) for kind, place, token in edges)
    return events


class CompilerTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        directory = tempfile.TemporaryDirectory()
        cls.addClassCleanup(directory.cleanup)
        cls.tmp = Path(directory.name)
        cls.machine = Machine()
        cls.modules = {}
        for opt in (0, 2):
            output = cls.tmp / f"probe{opt}.cbpir"
            invoke(cls.tmp, "check", HERE / "probe.kova", f"--opt={opt}", f"--emit-cbpir={output}")
            cls.modules[opt] = Module(output.read_bytes())

    def check_guards(self, module, name, visited):
        pod = module.pods[name]
        sites = {i: kind for i, ins in enumerate(pod.inst)
                 if (kind := module.guard_kind(pod, ins))}
        kinds = list(sites.values())
        counts = tuple(kinds.count(k) for k in ("whole", "field", "rollback"))
        self.assertEqual(counts, GUARD_COUNTS[name], name)
        annotated = {i for i, ins in enumerate(pod.inst) if ins.op == 19 and ins.flags & AUX}
        # A replacement can test the parent without consuming it. Identify
        # consuming guards by the disarm in their body, independently of AUX.
        consuming = set()
        for index in sites:
            branch = pod.inst[index]
            guard = pod.inst[branch.a].a
            first = pod.inst[pod.blocks[branch.b].roots[0]]
            if first.op == 52 and module.args(first)[:2] == [4, guard]:
                consuming.add(index)
        self.assertEqual(annotated, consuming, f"{name} drop.obligation metadata")
        self.assertEqual({i for fn, i in visited if fn == name}, set(sites), name)

    def test_structured(self):
        self.assertEqual(set(GUARD_COUNTS), {name for name, *_ in CASES} | {"consume"})
        for opt, module in self.modules.items():
            seen = set()
            for name, inputs, actions, ids in CASES:
                with self.subTest(opt=opt, function=name, inputs=inputs):
                    run = Structured(module, name, **inputs)
                    run.run()
                    seen.update(run.guards)
                    self.assertEqual(run.exit, "return" if actions[-1].startswith("give ") else actions[-1])
                    self.assertEqual(run.edges, expected(self.machine, actions, ids))
            for name in GUARD_COUNTS:
                with self.subTest(opt=opt, function=name):
                    self.check_guards(module, name, seen)

    def test_missing_guard_metadata(self):
        for opt, module in self.modules.items():
            with self.subTest(opt=opt):
                blob = bytearray((self.tmp / f"probe{opt}.cbpir").read_bytes())
                pod = module.pods["normal"]
                i = next(i for i, ins in enumerate(pod.inst) if module.guard_kind(pod, ins) == "field")
                self.assertTrue(pod.inst[i].flags & AUX)
                struct.pack_into("<H", blob, pod.offset + 32*i + 2, pod.inst[i].flags & ~AUX)
                mutated = Module(blob)
                original, run = Structured(module, "normal"), Structured(mutated, "normal")
                original.run()
                run.run()
                self.assertEqual((run.exit, run.edges, run.guards),
                                 (original.exit, original.edges, original.guards))
                with self.assertRaisesRegex(AssertionError, "drop.obligation metadata"):
                    self.check_guards(mutated, "normal", run.guards)

    def test_frame(self):
        paths = [
            ["unstarted"],
            ["init x", "suspend", "cancel"],
            ["init x", "suspend", "resume", "init y", "suspend", "cancel"],
            ["init x", "suspend", "resume", "init y", "suspend", "resume", "init z", "return"],
        ]
        for opt, module in self.modules.items():
            for count, path in enumerate(paths):
                with self.subTest(opt=opt, resumes=count):
                    frame = Frame(module)
                    for step in range(1, count + 1):
                        frame.resume(step)
                    frame.destroy()
                    self.assertEqual(frame.edges, expected(self.machine, path, range(1, count + 1)))

    def test_emitted_mutants(self):
        # Patch actual CALL_RESOLVED instructions to VOID_VAL in a private copy.
        # Only x is active at the first yield. On TRY failure the aggregate
        # rollback arm must still run, so preserve its separate temporary.
        blob = bytearray((self.tmp / "probe0.cbpir").read_bytes())
        module = self.modules[0]
        for name in ("partial", "frame$sl_destroy"):
            pod = module.pods[name]
            patched = 0
            for i, ins in enumerate(pod.inst):
                if ins.op != 26 or module.fn[ins.c][0] != "Item.drop":
                    continue
                arg = pod.inst[module.args(ins)[0]]
                if name == "partial" and (arg.op != 50 or not module.sym[arg.a].startswith("x$")):
                    continue
                struct.pack_into("<H", blob, pod.offset + 32 * i, 116)
                patched += 1
            self.assertEqual(patched, 1 if name == "partial" else 3)
        mutated = Module(blob)
        run = Structured(mutated, "partial", fail=True)
        run.run()
        frame = Frame(mutated)
        frame.resume(1)
        frame.destroy()
        for fault, actions, ids, actual in [
            ("skip_error", ["errdefer", "init x", "init p.a", "error"], [1, 2], run.edges),
            ("skip_cancel", ["init x", "suspend", "cancel"], [1], frame.edges),
        ]:
            with self.subTest(fault=fault):
                mutant = Machine(mutant=fault)
                self.assertEqual(mutant.solver.check(mutant.path(actions), mutant.violation()), z.sat)
                self.assertEqual(actual, expected(mutant, actions, ids))
                self.assertNotEqual(actual, expected(self.machine, actions, ids))

    def test_reserved_field_store(self):
        # The bootstrap binary predates the fix. Run the checkout's verifier
        # directly on its output and on each corrupted store.
        with tempfile.TemporaryDirectory() as directory:
            tmp = Path(directory)
            output = tmp / "fields.cbpir"
            invoke(tmp, "check", HERE / "replacement.kova", f"--emit-cbpir={output}",
                   KOVA_CLEANUP_VERIFY="0")
            blob = bytearray(output.read_bytes())
            good, bad = tmp / "good.hex", tmp / "bad.hex"
            good.write_text(blob.hex(), encoding="utf-8", newline="\n")
            module = Module(blob)
            run = Structured(module, "replace_fields")
            run.run()
            path = ["init p.a", "init p.b", "set p.a", "set p.b", "return"]
            self.assertEqual(run.edges, expected(self.machine, path, [1, 2, 3, 4]))
            pod = run.pod
            block = pod.blocks[pod.entry]
            roots = block.roots.copy()
            first, second = [i for i in roots if pod.inst[i].op == 52 and module.args(pod.inst[i])[0] == 1]
            missing = blob.copy()
            struct.pack_into("<H", missing, pod.offset + 32*first, 0)  # NOP
            bad.write_text(missing.hex(), encoding="utf-8", newline="\n")

            fmt = f"<{len(roots)}I"
            late = blob.copy()
            late_roots = roots.copy()
            target = pod.inst[module.args(pod.inst[first])[1]]
            if target.op == 71:
                # A stable FIELD needs no address reservation. Delay its SET
                # past return, then independently redirect just the write.
                late_roots.remove(first)
                late_roots.append(first)
                other = module.args(pod.inst[second])[1]
                self.assertEqual(pod.inst[other].op, 71)
                struct.pack_into("<I", blob, module.extra_offset + 4*(pod.inst[first].a + 1), other)
            else:
                self.assertEqual(target.op, 43)
                # Reuse the spare SET to redirect the shared DEREF after dropping
                # p.a. Leave both guard updates and the store itself intact.
                def reservation(store):
                    deref = pod.inst[module.args(pod.inst[store])[1]]
                    sym = pod.inst[deref.a].a
                    self.assertTrue(module.sym[sym].startswith("$assign_place_"))
                    return next(i for i in roots if pod.inst[i].op == 51 and pod.inst[i].a == sym)

                a, b = reservation(first), reservation(second)
                spare, = [i for i in roots if pod.inst[i].op == 52 and module.args(pod.inst[i])[0] == 4
                          and module.sym[module.args(pod.inst[i])[1]].startswith("spare$")]
                late_roots.remove(a)
                late_roots.insert(late_roots.index(first) + 1, a)
                roots.remove(spare)
                roots.insert(roots.index(first), spare)
                struct.pack_into(fmt, blob, block.roots_offset, *roots)
                struct.pack_into("<4I", blob, module.extra_offset + 4*pod.inst[spare].a,
                                 4, pod.inst[a].a, 1, pod.inst[b].b)
            struct.pack_into(fmt, late, block.roots_offset, *late_roots)
            late_file = tmp / "late.hex"
            late_file.write_text(late.hex(), encoding="utf-8", newline="\n")

            redirected = Structured(Module(blob), "replace_fields")
            redirected.run()
            self.assertIn(("store", "p.b", 3), redirected.edges)
            self.assertEqual(redirected.edges.count(("drop", "p.a", 1)), 2)
            redirected_file = tmp / "redirected.hex"
            redirected_file.write_text(blob.hex(), encoding="utf-8", newline="\n")
            invoke(tmp, "test", "--opt=0", HERE / "replacement_test.kova",
                   FV_INPUT=str(good), FV_NO_STORE=str(bad), FV_LATE=str(late_file),
                   FV_REDIRECT=str(redirected_file), KOVA_CLEANUP_VERIFY="0")


if __name__ == "__main__":
    unittest.main()
