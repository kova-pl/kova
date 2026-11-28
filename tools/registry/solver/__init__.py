"""Deterministic dependency resolution for Kovar registry snapshots.

The solver consumes ``tools.registry.index_format.Snapshot`` values and
returns a stable package-to-version selection. Unsatisfiable requests raise
``UnsatisfiableError`` with a structured PubGrub-style incompatibility chain.
"""

from __future__ import annotations

from .conflict import ConflictExplanation, Incompatibility, Term
from .errors import (
    DependencyCycleError,
    InvalidRequestError,
    InvalidSnapshotError,
    MissingPackageError,
    NoSolutionError,
    RegistrySolverError,
    ResolutionError,
    SolveError,
    SolverError,
    SolverLimitError,
    UnsatisfiableError,
    UnsolvableError,
)
from .model import PackageRequest, Resolution, Selection
from .ranges import (
    Comparator,
    ParsedRequirement,
    RequirementClause,
    parse_requirement,
    requirement_matches,
)
from .solver import (
    PubGrubSolver,
    RegistrySolver,
    Solver,
    resolve,
    resolve_dependencies,
    resolve_snapshot,
    solve,
    solve_snapshot,
)


__all__ = [
    "Comparator",
    "ConflictExplanation",
    "DependencyCycleError",
    "Incompatibility",
    "InvalidRequestError",
    "InvalidSnapshotError",
    "MissingPackageError",
    "NoSolutionError",
    "PackageRequest",
    "ParsedRequirement",
    "PubGrubSolver",
    "RegistrySolver",
    "RegistrySolverError",
    "RequirementClause",
    "Resolution",
    "ResolutionError",
    "Selection",
    "SolveError",
    "Solver",
    "SolverError",
    "SolverLimitError",
    "Term",
    "UnsatisfiableError",
    "UnsolvableError",
    "parse_requirement",
    "requirement_matches",
    "resolve",
    "resolve_dependencies",
    "resolve_snapshot",
    "solve",
    "solve_snapshot",
]
