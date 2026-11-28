"""Public failures raised by the registry dependency solver."""

from __future__ import annotations

from typing import Any


class SolverError(ValueError):
    """Base class for solver input and resolution failures."""

    code = "solver_error"

    def __init__(
        self,
        message: str,
        *,
        path: str | None = None,
        code: str | None = None,
    ) -> None:
        self.message = message
        self.path = path
        self.code = code or self.code
        location = f"{path}: " if path else ""
        super().__init__(location + message)


class InvalidSnapshotError(SolverError):
    """The supplied registry snapshot failed index-format validation."""

    code = "invalid_snapshot"


class InvalidRequestError(SolverError):
    """A root requirement, pin, lock, or option has an invalid shape."""

    code = "invalid_request"


class SolveError(SolverError):
    """The request is well formed but cannot be resolved."""

    code = "solve_error"


class UnsatisfiableError(SolveError):
    """No package selection satisfies every requirement."""

    code = "unsatisfiable"

    def __init__(
        self,
        explanation: Any,
        *,
        code: str | None = None,
    ) -> None:
        self.explanation = explanation
        self.conflict = explanation
        resolved_code = code or getattr(explanation, "code", None) or self.code
        super().__init__(
            "unable to resolve the requested package set",
            code=resolved_code,
        )

    @property
    def incompatibilities(self) -> tuple[Any, ...]:
        return tuple(getattr(self.explanation, "incompatibilities", ()))

    def render(self) -> str:
        render = getattr(self.explanation, "render", None)
        if render is None:
            return str(self.explanation)
        return str(render())

    def __str__(self) -> str:
        return self.render()


class MissingPackageError(UnsatisfiableError):
    """A required package or pinned version is absent from the snapshot."""

    code = "missing_package"


class DependencyCycleError(UnsatisfiableError):
    """Every viable candidate creates a dependency cycle."""

    code = "dependency_cycle"


class SolverLimitError(SolveError):
    """Resolution exceeded the configured deterministic search limit."""

    code = "solver_limit"


# Familiar aliases for callers that classify failures by purpose rather than
# by the concrete Python class.
ResolutionError = SolveError
NoSolutionError = UnsatisfiableError
UnsolvableError = UnsatisfiableError
RegistrySolverError = SolverError
