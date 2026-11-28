"""Strict SemVer 2.0.0 and dependency requirement handling.

The index stores only canonical text. Parsing rejects leading zeroes,
non-ASCII identifiers, empty prerequisite identifiers, and malformed partial
requirements before any record can enter a snapshot.
"""

from __future__ import annotations

from dataclasses import dataclass
import re

from .errors import ValidationError


_IDENTIFIER = r"[0-9A-Za-z-]+"
_SEMVER_RE = re.compile(
    rf"^(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)"
    rf"(?:-({_IDENTIFIER}(?:\.{_IDENTIFIER})*))?"
    rf"(?:\+({_IDENTIFIER}(?:\.{_IDENTIFIER})*))?$",
    re.ASCII,
)
_PARTIAL_RE = re.compile(
    rf"^(?:(?P<core>(?:0|[1-9][0-9]*)(?:\.(?:0|[1-9][0-9]*)){{0,2}})"
    rf"(?:\.(?P<wildcard>\*))?|(?P<star>\*))"
    rf"(?P<prerelease>-(?:{_IDENTIFIER}(?:\.{_IDENTIFIER})*))?"
    rf"(?P<build>\+(?:{_IDENTIFIER}(?:\.{_IDENTIFIER})*))?$",
    re.ASCII,
)
_TERM_RE = re.compile(
    r"^(?P<operator>\^|~|>=|<=|==|=|>|<)?[ \t]*(?P<body>[^\s,|]+)$",
    re.ASCII,
)
_MAX_VERSION_LENGTH = 256
_MAX_REQUIREMENT_LENGTH = 1024


def _error(message: str, path: str) -> ValidationError:
    return ValidationError(message, path=path, code="invalid_semver")


def _check_prerelease_identifiers(identifiers: tuple[str, ...], path: str) -> None:
    for identifier in identifiers:
        if identifier.isdigit() and len(identifier) > 1 and identifier.startswith("0"):
            raise _error(
                f"numeric prerelease identifier {identifier!r} has a leading zero",
                path,
            )


@dataclass(frozen=True, slots=True)
class SemVer:
    """A parsed SemVer value with canonical text and deterministic ordering."""

    major: int
    minor: int
    patch: int
    prerelease: tuple[str, ...] = ()
    build: tuple[str, ...] = ()

    @classmethod
    def parse(cls, text: str, *, path: str = "version") -> "SemVer":
        if not isinstance(text, str):
            raise _error("SemVer must be a string", path)
        if not text:
            raise _error("SemVer cannot be empty", path)
        if len(text) > _MAX_VERSION_LENGTH:
            raise _error(
                f"SemVer exceeds {_MAX_VERSION_LENGTH} ASCII characters",
                path,
            )
        match = _SEMVER_RE.fullmatch(text)
        if match is None:
            raise _error(
                f"{text!r} is not a strict SemVer MAJOR.MINOR.PATCH value",
                path,
            )
        prerelease = tuple(match.group(4).split(".")) if match.group(4) else ()
        build = tuple(match.group(5).split(".")) if match.group(5) else ()
        _check_prerelease_identifiers(prerelease, path)
        return cls(
            major=int(match.group(1)),
            minor=int(match.group(2)),
            patch=int(match.group(3)),
            prerelease=prerelease,
            build=build,
        )

    def __str__(self) -> str:
        text = f"{self.major}.{self.minor}.{self.patch}"
        if self.prerelease:
            text += "-" + ".".join(self.prerelease)
        if self.build:
            text += "+" + ".".join(self.build)
        return text

    @property
    def precedence_key(self) -> tuple[object, ...]:
        """SemVer precedence, excluding build metadata."""
        if not self.prerelease:
            prerelease_key: tuple[object, ...] = (1,)
        else:
            identifiers: list[tuple[int, object]] = []
            for identifier in self.prerelease:
                if identifier.isdigit():
                    identifiers.append((0, int(identifier)))
                else:
                    identifiers.append((1, identifier))
            prerelease_key = (0, tuple(identifiers))
        return (self.major, self.minor, self.patch, prerelease_key)

    @property
    def sort_key(self) -> tuple[object, ...]:
        """A total key used to order published versions deterministically."""
        return (*self.precedence_key, self.build, str(self))


@dataclass(frozen=True, slots=True)
class VersionRequirement:
    """A canonical dependency requirement.

    Supported syntax is a SemVer comparison or partial version, joined with
    commas (intersection) and ``||`` (union). Whitespace is canonicalized.
    """

    text: str

    @classmethod
    def parse(cls, text: str, *, path: str = "requirement") -> "VersionRequirement":
        if not isinstance(text, str):
            raise ValidationError(
                "dependency requirement must be a string",
                path=path,
                code="invalid_version_requirement",
            )
        if not text or len(text) > _MAX_REQUIREMENT_LENGTH:
            raise ValidationError(
                f"dependency requirement must contain 1-{_MAX_REQUIREMENT_LENGTH} characters",
                path=path,
                code="invalid_version_requirement",
            )
        if any(ord(character) < 0x20 or ord(character) == 0x7F for character in text):
            raise ValidationError(
                "dependency requirement contains a control character",
                path=path,
                code="invalid_version_requirement",
            )

        clauses: list[str] = []
        seen_clauses: set[str] = set()
        has_wildcard = False
        for raw_clause in text.split("||"):
            raw_terms = raw_clause.split(",")
            if not raw_clause.strip() or any(not term.strip() for term in raw_terms):
                raise ValidationError(
                    f"malformed dependency requirement {text!r}",
                    path=path,
                    code="invalid_version_requirement",
                )
            terms: list[str] = []
            seen_terms: set[str] = set()
            for raw_term in raw_terms:
                term = _parse_requirement_term(raw_term.strip(), path)
                if term == "*":
                    has_wildcard = True
                if term in seen_terms:
                    raise ValidationError(
                        f"duplicate comparator {term!r} in dependency requirement",
                        path=path,
                        code="invalid_version_requirement",
                    )
                seen_terms.add(term)
                terms.append(term)
            if "*" in terms and len(terms) != 1:
                raise ValidationError(
                    "a wildcard requirement cannot be combined with other comparators",
                    path=path,
                    code="invalid_version_requirement",
                )
            clause = ",".join(terms)
            if clause in seen_clauses:
                raise ValidationError(
                    f"duplicate dependency clause {clause!r}",
                    path=path,
                    code="invalid_version_requirement",
                )
            seen_clauses.add(clause)
            clauses.append(clause)
        if has_wildcard and len(clauses) != 1:
            raise ValidationError(
                "a wildcard requirement cannot be part of a union",
                path=path,
                code="invalid_version_requirement",
            )
        canonical = " || ".join(clauses)
        if len(canonical) > _MAX_REQUIREMENT_LENGTH:
            raise ValidationError(
                f"dependency requirement must contain 1-{_MAX_REQUIREMENT_LENGTH} "
                "characters after normalization",
                path=path,
                code="invalid_version_requirement",
            )
        return cls(canonical)

    def __str__(self) -> str:
        return self.text


def _parse_requirement_term(term: str, path: str) -> str:
    match = _TERM_RE.fullmatch(term)
    if match is None:
        raise ValidationError(
            f"malformed dependency comparator {term!r}",
            path=path,
            code="invalid_version_requirement",
        )
    operator = match.group("operator") or ""
    body = match.group("body")
    partial = _PARTIAL_RE.fullmatch(body)
    if partial is None:
        raise ValidationError(
            f"malformed dependency version {body!r}",
            path=path,
            code="invalid_version_requirement",
        )

    core = partial.group("core")
    wildcard = partial.group("wildcard")
    star = partial.group("star")
    prerelease = partial.group("prerelease")
    build = partial.group("build")
    if star:
        if operator:
            raise ValidationError(
                "the '*' requirement cannot have an operator",
                path=path,
                code="invalid_version_requirement",
            )
        if prerelease or build:
            raise ValidationError(
                "the '*' requirement cannot have prerelease or build metadata",
                path=path,
                code="invalid_version_requirement",
            )
        return "*"
    if wildcard and operator:
        raise ValidationError(
            "wildcard requirements cannot have a comparison operator",
            path=path,
            code="invalid_version_requirement",
        )
    if wildcard and len(core.split(".")) == 3:
        raise ValidationError(
            "a wildcard replaces the patch component, not a fourth component",
            path=path,
            code="invalid_version_requirement",
        )
    if (prerelease or build) and len(core.split(".")) != 3:
        raise ValidationError(
            "prerelease and build metadata require a full MAJOR.MINOR.PATCH core",
            path=path,
            code="invalid_version_requirement",
        )
    if prerelease:
        identifiers = tuple(prerelease[1:].split("."))
        try:
            _check_prerelease_identifiers(identifiers, path)
        except ValidationError as error:
            raise ValidationError(
                error.message,
                path=path,
                code="invalid_version_requirement",
            ) from None

    canonical_body = core
    if wildcard:
        canonical_body += ".*"
    if prerelease:
        canonical_body += prerelease
    if build:
        canonical_body += build
    canonical_operator = "=" if operator == "==" else operator
    return canonical_operator + canonical_body


def version_sort_key(version: str, *, path: str = "version") -> tuple[object, ...]:
    return SemVer.parse(version, path=path).sort_key
