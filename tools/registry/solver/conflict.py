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
        lines: list[str] = []
        stack: list[tuple[Incompatibility, int]] = [(self, depth)]
        while stack:
            node, node_depth = stack.pop()
            prefix = "  " * node_depth
            lines.append(prefix + node.message)
            detail_prefix = "  " * (node_depth + 1)
            for detail in node.details:
                lines.append(f"{detail_prefix}- {detail}")
            for cause in reversed(node.causes):
                stack.append((cause, node_depth + 1))
        return lines

    def _mapping_shell(self) -> dict[str, Any]:
        return {
            "causes": [],
            "code": self.code,
            "details": list(self.details),
            "kind": self.kind,
            "message": self.message,
            "terms": [term.to_mapping() for term in self.terms],
        }

    def to_mapping(self) -> dict[str, Any]:
        root = self._mapping_shell()
        stack: list[tuple[Incompatibility, dict[str, Any]]] = [(self, root)]
        while stack:
            node, target = stack.pop()
            causes: list[dict[str, Any]] = []
            for cause in node.causes:
                child = cause._mapping_shell()
                causes.append(child)
                stack.append((cause, child))
            target["causes"] = causes
        return root


def _walk(node: Incompatibility) -> tuple[Incompatibility, ...]:
    values: list[Incompatibility] = []
    stack = [node]
    while stack:
        current = stack.pop()
        values.append(current)
        stack.extend(reversed(current.causes))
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
