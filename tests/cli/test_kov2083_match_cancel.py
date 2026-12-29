"""Repeat the parked KOV-2081 cancellation and drop oracle under LLVM O2."""

from . import test_kov2081_match_cancel as baseline


class OptimizedMatchCancellation(baseline.MatchCancellation):
    optimization = "--opt=2"
