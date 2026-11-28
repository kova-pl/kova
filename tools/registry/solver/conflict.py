"""Deterministic PubGrub-style incompatibility explanations."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


def _version_text(versions: tuple[str, ...]) -> str:
    if not versions:
        return "{}"
    return "{" + ", ".join(versions) + "}"


@dataclass(frozen=True, slots=True)
class Term:
    """A package-version term used by an incompatibility."""

    package: str
    versions: tuple[str, ...]
    positive: bool = True

    def render(self) -> str:
        negation = "" if self.positive else "not "
        return f"{self.package} {negation}{_version_text(self.versions)}"

    def to_mapping(self) -> dict[str, Any]:
        return {
            "package": self.package,
            "positive": self.positive,
            "versions": list(self.versions),
        }


@dataclass(frozen=True, slots=True)
class Incompatibility:
    """One node in the derivation chain for an unsatisfiable request."""

    kind: str
    message: str
    code: str = "unsatisfiable"
    terms: tuple[Term, ...] = ()
    details: tuple[str, ...] = ()
    causes: tuple["Incompatibility", ...] = ()

    @property
    def is_terminal(self) -> bool:
        return not self.causes

    def _render_lines(self, depth: int) -> list[str]:
        prefix = "  " * depth
        lines = [prefix + self.message]
        detail_prefix = "  " * (depth + 1)
        for detail in self.details:
            lines.append(f"{detail_prefix}- {detail}")
        for cause in self.causes:
            lines.extend(cause._render_lines(depth + 1))
        return lines

    def to_mapping(self) -> dict[str, Any]:
        return {
            "causes": [cause.to_mapping() for cause in self.causes],
            "code": self.code,
            "details": list(self.details),
            "kind": self.kind,
            "message": self.message,
            "terms": [term.to_mapping() for term in self.terms],
        }


def _walk(node: Incompatibility) -> tuple[Incompatibility, ...]:
    values: list[Incompatibility] = [node]
    for cause in node.causes:
        values.extend(_walk(cause))
    return tuple(values)


@dataclass(frozen=True, slots=True)
class ConflictExplanation:
    """A stable, human-readable incompatibility derivation tree."""

    root: Incompatibility
    code: str = "unsatisfiable"

    def render(self) -> str:
        return "\n".join(self.root._render_lines(0)) + "\n"

    def to_mapping(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "root": self.root.to_mapping(),
        }

    @property
    def lines(self) -> tuple[str, ...]:
        return tuple(self.root._render_lines(0))

    @property
    def incompatibilities(self) -> tuple[Incompatibility, ...]:
        return _walk(self.root)

    @property
    def terminal_incompatibilities(self) -> tuple[Incompatibility, ...]:
        return tuple(node for node in self.incompatibilities if node.is_terminal)

    def __str__(self) -> str:
        return self.render().rstrip("\n")


__all__ = ["ConflictExplanation", "Incompatibility", "Term"]
