"""Matching of registry dependency requirements against published versions."""

from __future__ import annotations

from dataclasses import dataclass
from functools import lru_cache
import re

from ..index_format import SemVer, VersionRequirement
from ..index_format.errors import IndexFormatError
from .errors import InvalidRequestError


_TERM_RE = re.compile(
    r"^(?P<operator>\^|~|>=|<=|=|>|<)?(?P<body>.+)$",
    re.ASCII,
)
_PARTIAL_RE = re.compile(
    r"^(?P<major>0|[1-9][0-9]*)"
    r"(?:\.(?P<minor>0|[1-9][0-9]*))?"
    r"(?:\.(?P<patch>0|[1-9][0-9]*))?"
    r"(?:\.(?P<wildcard>\*))?"
    r"(?P<prerelease>-[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*)?"
    r"(?P<build>\+[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*)?$",
    re.ASCII,
)


def _compare(left: SemVer, right: SemVer) -> int:
    if left.precedence_key < right.precedence_key:
        return -1
    if left.precedence_key > right.precedence_key:
        return 1
    return 0


def _bump(version: SemVer, precision: int) -> SemVer:
    if precision <= 1:
        return SemVer(version.major + 1, 0, 0)
    if precision == 2:
        return SemVer(version.major, version.minor + 1, 0)
    return SemVer(version.major, version.minor, version.patch + 1)


def _caret_upper(version: SemVer, precision: int) -> SemVer:
    if version.major != 0 or precision == 1:
        return _bump(version, 1)
    if version.minor != 0:
        return _bump(version, 2)
    if precision == 2:
        return _bump(version, 2)
    return _bump(version, 3)


def _tilde_upper(version: SemVer, precision: int) -> SemVer:
    if precision >= 2:
        return _bump(version, 2)
    return _bump(version, 1)


@dataclass(frozen=True, slots=True)
class Comparator:
    """One parsed comparator from a dependency requirement clause."""

    operator: str
    body: str
    version: SemVer
    precision: int
    wildcard: bool = False
    star: bool = False
    explicit_prerelease: bool = False
    explicit_build: bool = False

    def matches(self, candidate: SemVer) -> bool:
        if self.star:
            return True
        if self.explicit_build and candidate.build != self.version.build:
            return False

        if self.wildcard:
            prefix = (self.version.major, self.version.minor, self.version.patch)
            candidate_core = (candidate.major, candidate.minor, candidate.patch)
            return candidate_core[:self.precision] == prefix[:self.precision]

        if self.operator in ("", "="):
            if self.precision == 3:
                return _compare(candidate, self.version) == 0
            return (
                _compare(candidate, self.version) >= 0
                and _compare(candidate, _bump(self.version, self.precision)) < 0
            )

        if self.operator == "^":
            return (
                _compare(candidate, self.version) >= 0
                and _compare(
                    candidate,
                    _caret_upper(self.version, self.precision),
                )
                < 0
            )

        if self.operator == "~":
            return (
                _compare(candidate, self.version) >= 0
                and _compare(
                    candidate,
                    _tilde_upper(self.version, self.precision),
                )
                < 0
            )

        if self.operator == ">=":
            return _compare(candidate, self.version) >= 0

        if self.operator == ">":
            if self.precision < 3:
                return _compare(
                    candidate,
                    _bump(self.version, self.precision),
                ) >= 0
            return _compare(candidate, self.version) > 0

        if self.operator == "<":
            return _compare(candidate, self.version) < 0

        if self.operator == "<=":
            if self.precision < 3:
                return _compare(
                    candidate,
                    _bump(self.version, self.precision),
                ) < 0
            return _compare(candidate, self.version) <= 0

        raise AssertionError(f"unhandled comparator {self.operator!r}")


@dataclass(frozen=True, slots=True)
class RequirementClause:
    comparators: tuple[Comparator, ...]

    def _allows_prerelease(self, candidate: SemVer) -> bool:
        candidate_core = (candidate.major, candidate.minor, candidate.patch)
        return any(
            comparator.explicit_prerelease
            and (
                comparator.version.major,
                comparator.version.minor,
                comparator.version.patch,
            )
            == candidate_core
            for comparator in self.comparators
        )

    def matches(self, candidate: SemVer) -> bool:
        if not all(comparator.matches(candidate) for comparator in self.comparators):
            return False
        if candidate.prerelease and not self._allows_prerelease(candidate):
            return False
        return True


@dataclass(frozen=True, slots=True)
class ParsedRequirement:
    """A validated, canonical requirement split into deterministic clauses."""

    text: str
    clauses: tuple[RequirementClause, ...]

    def matches_semver(self, candidate: SemVer) -> bool:
        return any(clause.matches(candidate) for clause in self.clauses)

    def matches(self, version: str | SemVer) -> bool:
        candidate = version if isinstance(version, SemVer) else SemVer.parse(version)
        return self.matches_semver(candidate)


def _parse_comparator(term: str) -> Comparator:
    match = _TERM_RE.fullmatch(term)
    if match is None:
        raise InvalidRequestError(
            f"malformed comparator {term!r}",
            code="invalid_version_requirement",
        )
    operator = match.group("operator") or ""
    body = match.group("body")
    if body == "*":
        return Comparator(
            operator=operator,
            body=body,
            version=SemVer(0, 0, 0),
            precision=0,
            star=True,
        )

    partial = _PARTIAL_RE.fullmatch(body)
    if partial is None:
        raise InvalidRequestError(
            f"malformed dependency version {body!r}",
            code="invalid_version_requirement",
        )
    major = int(partial.group("major"))
    minor_text = partial.group("minor")
    patch_text = partial.group("patch")
    minor = int(minor_text) if minor_text is not None else 0
    patch = int(patch_text) if patch_text is not None else 0
    precision = 1 + (minor_text is not None) + (patch_text is not None)
    wildcard = partial.group("wildcard") is not None
    prerelease_text = partial.group("prerelease")
    build_text = partial.group("build")
    version = SemVer(
        major,
        minor,
        patch,
        tuple(prerelease_text[1:].split(".")) if prerelease_text else (),
        tuple(build_text[1:].split(".")) if build_text else (),
    )
    return Comparator(
        operator=operator,
        body=body,
        version=version,
        precision=precision,
        wildcard=wildcard,
        explicit_prerelease=bool(prerelease_text),
        explicit_build=bool(build_text),
    )


@lru_cache(maxsize=4096)
def parse_requirement(text: str) -> ParsedRequirement:
    """Validate and parse one dependency requirement.

    The index format owns normalization and rejection of malformed syntax.
    This parser only turns that canonical text into deterministic comparators.
    """

    if not isinstance(text, str):
        raise InvalidRequestError(
            "dependency requirement must be a string",
            code="invalid_version_requirement",
        )
    try:
        canonical = VersionRequirement.parse(text).text
    except IndexFormatError as error:
        raise InvalidRequestError(
            str(error),
            path=error.path,
            code=error.code,
        ) from error

    clauses: list[RequirementClause] = []
    for raw_clause in canonical.split(" || "):
        comparators = tuple(
            _parse_comparator(term)
            for term in raw_clause.split(",")
        )
        clauses.append(RequirementClause(comparators))
    return ParsedRequirement(text=canonical, clauses=tuple(clauses))


def requirement_matches(requirement: str, version: str | SemVer) -> bool:
    """Return whether a published version satisfies a requirement."""

    return parse_requirement(requirement).matches(version)


__all__ = [
    "Comparator",
    "ParsedRequirement",
    "RequirementClause",
    "parse_requirement",
    "requirement_matches",
]
