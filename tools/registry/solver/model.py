"""Public values returned by the registry dependency solver."""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from typing import Any

from ..index_format import PackageRecord, canonical_json


@dataclass(frozen=True, slots=True)
class PackageRequest:
    """An ergonomic root dependency request accepted by :func:`solve`."""

    name: str
    requirement: str = "*"
    features: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class Selection:
    """One selected registry package record and its activated features."""

    record: PackageRecord
    features: tuple[str, ...] = ()

    @property
    def name(self) -> str:
        return self.record.name

    @property
    def version(self) -> str:
        return self.record.version

    @property
    def source(self):
        return self.record.source

    @property
    def yanked(self) -> bool:
        return self.record.yanked

    def render(self) -> str:
        suffix = ""
        if self.features:
            suffix += " features=" + ",".join(self.features)
        if self.yanked:
            suffix += " yanked"
        return f"{self.name} {self.version}{suffix}"

    def to_mapping(self) -> dict[str, Any]:
        return {
            "features": list(self.features),
            "name": self.name,
            "version": self.version,
            "yanked": self.yanked,
        }


@dataclass(frozen=True, slots=True, eq=False)
class Resolution(Mapping[str, str]):
    """A deterministic package-to-version selection."""

    selections: tuple[Selection, ...]

    def __post_init__(self) -> None:
        ordered = tuple(sorted(self.selections, key=lambda item: item.name))
        object.__setattr__(self, "selections", ordered)

    @property
    def packages(self) -> tuple[Selection, ...]:
        return self.selections

    @property
    def versions(self) -> dict[str, str]:
        return {selection.name: selection.version for selection in self.selections}

    @property
    def features(self) -> dict[str, tuple[str, ...]]:
        return {
            selection.name: selection.features
            for selection in self.selections
        }

    def selection(self, name: str) -> Selection:
        for value in self.selections:
            if value.name == name:
                return value
        raise KeyError(name)

    def package(self, name: str) -> PackageRecord:
        return self.selection(name).record

    def __getitem__(self, name: str) -> str:
        for value in self.selections:
            if value.name == name:
                return value.version
        raise KeyError(name)

    def __iter__(self) -> Iterator[str]:
        return (selection.name for selection in self.selections)

    def __len__(self) -> int:
        return len(self.selections)

    def __contains__(self, name: object) -> bool:
        return any(selection.name == name for selection in self.selections)

    def __eq__(self, other: object) -> bool:
        if isinstance(other, Resolution):
            return self.selections == other.selections
        if isinstance(other, Mapping):
            return self.versions == dict(other)
        return NotImplemented

    def __hash__(self) -> int:
        return hash(tuple(self.versions.items()))

    def to_mapping(self) -> dict[str, str]:
        return self.versions

    def to_dict(self) -> dict[str, str]:
        return self.versions

    def to_detailed_mapping(self) -> dict[str, Any]:
        return {
            "selections": [
                selection.to_mapping()
                for selection in self.selections
            ],
        }

    def to_json(self) -> str:
        return canonical_json(self.to_detailed_mapping())

    def render(self) -> str:
        return "\n".join(selection.render() for selection in self.selections)

    def serialize(self) -> str:
        return self.render()

    def __str__(self) -> str:
        return self.render()


__all__ = ["PackageRequest", "Resolution", "Selection"]
