"""Load and verify the pinned Unicode inputs used by Kovar's generator."""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
from pathlib import Path
from typing import Any


UNICODE_VERSION = "16.0.0"
INPUT_MANIFEST_SCHEMA = 1
REQUIRED_BUILD_INPUT_PATHS = frozenset(
    {
        "CompositionExclusions.txt",
        "DerivedCoreProperties.txt",
        "DerivedNormalizationProps.txt",
        "PropList.txt",
        "PropertyAliases.txt",
        "PropertyValueAliases.txt",
        "ScriptExtensions.txt",
        "Scripts.txt",
        "UnicodeData.txt",
        "auxiliary/GraphemeBreakProperty.txt",
        "emoji/emoji-data.txt",
        "emoji/emoji-sequences.txt",
        "emoji/emoji-zwj-sequences.txt",
    }
)


class ManifestError(RuntimeError):
    """Raised when a pinned input or its manifest is invalid."""


@dataclass(frozen=True)
class InputPin:
    path: str
    url: str
    sha256: str


@dataclass(frozen=True)
class InputManifest:
    path: Path
    unicode_version: str
    data_root: Path
    sources: tuple[InputPin, ...]
    archive_url: str | None
    archive_sha256: str | None
    input_set_sha256: str


def digest_lines(entries: list[tuple[str, str]]) -> str:
    """Hash sorted ``sha256  relative/path`` lines in a stable encoding."""
    payload = "".join(f"{digest}  {path}\n" for path, digest in sorted(entries))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _safe_relative_path(value: Any, field: str) -> str:
    if not isinstance(value, str) or not value:
        raise ManifestError(f"{field} must be a non-empty string")
    path = Path(value)
    if path.is_absolute() or ".." in path.parts:
        raise ManifestError(f"{field} must stay below the data root: {value!r}")
    return path.as_posix()


def _load_json(path: Path) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except OSError as error:
        raise ManifestError(f"cannot read input manifest {path}: {error}") from error
    except json.JSONDecodeError as error:
        raise ManifestError(f"invalid input manifest {path}: {error}") from error
    if not isinstance(value, dict):
        raise ManifestError(f"input manifest {path} must contain an object")
    return value


def load_input_manifest(
    manifest_path: Path,
    *,
    data_root_override: Path | None = None,
    verify_hashes: bool = True,
) -> InputManifest:
    """Load a Unicode input pin and, by default, verify every local digest."""
    manifest_path = manifest_path.resolve()
    document = _load_json(manifest_path)
    if document.get("schema_version") != INPUT_MANIFEST_SCHEMA:
        raise ManifestError(
            f"unsupported input manifest schema: {document.get('schema_version')!r}"
        )
    if document.get("unicode_version") != UNICODE_VERSION:
        raise ManifestError(
            f"expected Unicode {UNICODE_VERSION}, found {document.get('unicode_version')!r}"
        )
    data_root_value = document.get("data_root")
    if not isinstance(data_root_value, str) or not data_root_value:
        raise ManifestError("data_root must be a non-empty string")
    data_root = (
        data_root_override.resolve()
        if data_root_override is not None
        else (manifest_path.parent / data_root_value).resolve()
    )
    if not data_root.is_dir():
        raise ManifestError(f"Unicode data root does not exist: {data_root}")

    raw_sources = document.get("sources")
    if not isinstance(raw_sources, list) or not raw_sources:
        raise ManifestError("sources must be a non-empty array")
    pins: list[InputPin] = []
    seen: set[str] = set()
    for index, raw in enumerate(raw_sources):
        if not isinstance(raw, dict):
            raise ManifestError(f"sources[{index}] must be an object")
        path = _safe_relative_path(raw.get("path"), f"sources[{index}].path")
        url = raw.get("url")
        digest = raw.get("sha256")
        if not isinstance(url, str) or not url:
            raise ManifestError(f"sources[{index}].url must be a non-empty string")
        if (
            not isinstance(digest, str)
            or len(digest) != 64
            or any(char not in "0123456789abcdef" for char in digest)
        ):
            raise ManifestError(f"sources[{index}].sha256 must be lowercase SHA-256 hex")
        if path in seen:
            raise ManifestError(f"duplicate pinned input path: {path}")
        seen.add(path)
        pins.append(InputPin(path=path, url=url, sha256=digest))

    missing = sorted(REQUIRED_BUILD_INPUT_PATHS - seen)
    if missing:
        raise ManifestError(
            "input manifest is missing required UCD source pins: " + ", ".join(missing)
        )

    pins.sort(key=lambda pin: pin.path)
    if verify_hashes:
        for pin in pins:
            source = data_root / pin.path
            try:
                actual = hashlib.sha256(source.read_bytes()).hexdigest()
            except OSError as error:
                raise ManifestError(f"cannot read pinned input {source}: {error}") from error
            if actual != pin.sha256:
                raise ManifestError(
                    f"SHA-256 mismatch for {pin.path}: expected {pin.sha256}, got {actual}"
                )

    archive = document.get("archive")
    if archive is not None and not isinstance(archive, dict):
        raise ManifestError("archive must be an object when present")
    archive_url = archive.get("url") if archive else None
    archive_sha256 = archive.get("sha256") if archive else None
    if archive is not None:
        if not isinstance(archive_url, str) or not archive_url:
            raise ManifestError("archive.url must be a non-empty string")
        if (
            not isinstance(archive_sha256, str)
            or len(archive_sha256) != 64
            or any(char not in "0123456789abcdef" for char in archive_sha256)
        ):
            raise ManifestError("archive.sha256 must be lowercase SHA-256 hex")

    input_set_sha256 = digest_lines([(pin.path, pin.sha256) for pin in pins])
    return InputManifest(
        path=manifest_path,
        unicode_version=UNICODE_VERSION,
        data_root=data_root,
        sources=tuple(pins),
        archive_url=archive_url,
        archive_sha256=archive_sha256,
        input_set_sha256=input_set_sha256,
    )
