import unittest

from .engine import Protocol, explore, symbolic, verify
from .once import Once
from .progress import workload


class SyncTests(unittest.TestCase):
    def test_depth_boundary(self):
        def steps(s, mutant):
            yield "advance", s.x < 6, dict(x=s.x + 1)
            yield "reset", s.x >= 2, dict(x=0)

        protocol = Protocol(dict(x=0), steps, lambda s: dict(limit=s.x < 6),
                            lambda s: {}, {}, {}, depth=6)
        self.assertEqual(explore(protocol, None)[0], {"limit": 6})
        trace = symbolic(protocol, None)["limit"]
        self.assertEqual([v["x"] for _, v in trace], list(range(1, 7)))

    def test_atomic_once_progress(self):
        verify(self, workload(Once(atomic=True)))

    def test_lazy_once_progress(self):
        verify(self, workload(Once(atomic=False)))

    def test_quota(self):
        from .quota import Quota
        for limit in (2, 3):
            with self.subTest(limit=limit):
                verify(self, workload(Quota(limit)))

    def test_recursive_flight(self):
        from .retries import Flight
        verify(self, workload(Flight()))

    def test_watch_snapshots(self):
        from .watch import Watch
        verify(self, workload(Watch()))

    def test_ring_lag_and_retirement(self):
        from .ring import Ring
        verify(self, workload(Ring()))
