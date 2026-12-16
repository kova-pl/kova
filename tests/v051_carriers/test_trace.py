"""Mutation checks for the migration oracle, separate from native acceptance."""
import unittest

from run import analyze


def event(phase, pc, tid, header="0xa"):
    return f"kova-frame event={phase} handle=0x10 header={header} pc={pc} tid={tid}"


def timer_trace():
    trace = [event("enter", 0, 1)]
    for point in (1, 2) * 4:
        trace.append(event("pending", point, point))
        trace.append(event("enter", point, 3 - point))
    trace += [event("complete", 2, 1), event("destroy", 2, 1)]
    return trace


class TraceTests(unittest.TestCase):
    def check_invalid(self, trace, mode="2"):
        with self.assertRaises(AssertionError):
            analyze("\n".join(trace), owner=7, mode=mode, tasks=1)

    def test_lifetime_boundary(self):
        trace = timer_trace()
        # The allocator may reuse an address only after destruction.
        result = analyze("\n".join(trace + trace), owner=7, mode="2", tasks=2)
        self.assertEqual(result["migrations"], 16)
        self.check_invalid(trace[:-1])
        self.check_invalid(trace + [trace[-1]])
        self.check_invalid(trace[:1] + trace)

    def test_changed_resume_evidence(self):
        for resume in (event("enter", 1, 2, "0xb"), event("enter", 2, 2),
                       event("enter", 1, 2).replace("0x10", "0x11")):
            with self.subTest(resume=resume):
                trace = timer_trace()
                trace[2] = resume
                self.check_invalid(trace)

    def test_non_migrating_frames_cannot_prove_migration(self):
        trace = "\n".join(timer_trace())
        first = trace.replace("tid=2", "tid=1")
        second = trace.replace("tid=1", "tid=2")
        with self.assertRaisesRegex(AssertionError, "no timer frame migrated"):
            analyze(first + "\n" + second, owner=7, mode="2", tasks=2)
        self.check_invalid(first.splitlines(), "local")


if __name__ == "__main__":
    unittest.main()
