"""Canonical IDs and deterministic URL/anchor allocation for Kovar docs."""

from __future__ import annotations

from dataclasses import dataclass
import posixpath
import re
import unicodedata
from urllib.parse import quote

from .model import InvalidSiteInput


_FORBIDDEN_NAME_CHARS = frozenset("/#?:\\")
_KIND_PATTERN = re.compile(r"^[A-Za-z][A-Za-z0-9_-]*$")


def validate_name(value: str, *, what: str) -> str:
    if not value or value != value.strip():
        raise InvalidSiteInput(f"{what} name must be non-empty and have no outer whitespace")
    if any(character.isspace() for character in value):
        raise InvalidSiteInput(f"{what} name {value!r} must not contain whitespace")
    if any(character in _FORBIDDEN_NAME_CHARS for character in value):
        raise InvalidSiteInput(f"{what} name {value!r} contains a reserved character")
    if value in {".", ".."}:
        raise InvalidSiteInput(f"{what} name {value!r} is not a stable path segment")
    return value


def validate_kind(value: str) -> str:
    if not _KIND_PATTERN.fullmatch(value):
        raise InvalidSiteInput(f"symbol kind {value!r} is not a stable identifier")
    return value.lower()


def package_page_id(package: str) -> str:
    return f"package:{package}"


def module_page_id(package: str, module: str) -> str:
    return f"package:{package}/module:{module}"


def symbol_page_id(package: str, module: str, kind: str, name: str) -> str:
    return f"symbol:{kind}:{package}.{module}.{name}"


def module_canonical_name(package: str, module: str) -> str:
    return f"{package}.{module}"


def symbol_canonical_name(package: str, module: str, name: str) -> str:
    return f"{package}.{module}.{name}"


def sanitize_slug(value: str, fallback: str) -> str:
    normalized = unicodedata.normalize("NFKD", value)
    ascii_text = normalized.encode("ascii", "ignore").decode("ascii").lower()
    result: list[str] = []
    separator = False
    for character in ascii_text:
        if character.isalnum() or character in {"_", "-"}:
            if separator and result:
                result.append("-")
            result.append(character)
            separator = False
        else:
            separator = True
    slug = "".join(result).strip("-")
    return slug or fallback


def sanitize_anchor(value: str, fallback: str = "symbol") -> str:
    normalized = unicodedata.normalize("NFKC", value)
    result: list[str] = []
    separator = False
    for character in normalized:
        if character.isascii() and (character.isalnum() or character in {".", "_", "-"}):
            if separator and result:
                result.append("-")
            result.append(character)
            separator = False
        else:
            separator = True
    anchor = "".join(result).strip("-")
    return anchor or fallback


def quote_anchor(anchor: str) -> str:
    return quote(anchor, safe="._-~")


def relative_href(source_url: str, target_url: str, anchor: str = "") -> str:
    source_directory = posixpath.dirname(source_url) or "."
    if source_url == target_url:
        path = ""
    else:
        path = posixpath.relpath(target_url, source_directory)
    if anchor:
        return f"{path}#{quote_anchor(anchor)}" if path else f"#{quote_anchor(anchor)}"
    return path or posixpath.basename(source_url)


def page_url(package_slug: str, module_slug: str = "") -> str:
    if module_slug:
        return f"p/{package_slug}/{module_slug}.html"
    return f"p/{package_slug}/index.html"


def symbol_url(page: str, anchor: str) -> str:
    return f"{page}#{quote_anchor(anchor)}"


@dataclass(frozen=True)
class Allocation:
    value: str
    requested: str
    conflicts_with: str = ""


class SlugAllocator:
    """Case-aware or case-insensitive stable suffix allocation."""

    def __init__(self, *, case_sensitive: bool = False):
        self.case_sensitive = case_sensitive
        self._used: dict[str, str] = {}

    def _key(self, value: str) -> str:
        return value if self.case_sensitive else value.casefold()

    def reserve(self, value: str, owner: str) -> None:
        self._used.setdefault(self._key(value), owner)

    def allocate(self, requested: str, owner: str) -> Allocation:
        base = requested
        candidate = requested
        suffix = 2
        conflict = ""
        while self._key(candidate) in self._used:
            conflict = conflict or self._used[self._key(candidate)]
            candidate = f"{base}-{suffix}"
            suffix += 1
        self._used[self._key(candidate)] = owner
        return Allocation(
            value=candidate,
            requested=requested,
            conflicts_with=conflict,
        )
