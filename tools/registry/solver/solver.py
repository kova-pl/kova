"""Deterministic PubGrub-style dependency resolution over registry snapshots."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
import re
from ..index_format import (
    Dependency,
    PackageRecord,
    SemVer,
    Snapshot,
    VersionRequirement,
    validate_dependency,
    validate_feature_name,
    validate_package_name,
    validate_snapshot,
)
from ..index_format.errors import IndexFormatError
from .conflict import ConflictExplanation, Incompatibility, Term
from .errors import (
    DependencyCycleError,
    InvalidRequestError,
    InvalidSnapshotError,
    MissingPackageError,
    SolverLimitError,
    UnsatisfiableError,
)
from .model import PackageRequest, Resolution, Selection
from .ranges import parse_requirement


_ROOT = "<root>"
_GROUPS = ("normal", "dev", "build")
_NAMED_SPEC_RE = re.compile(
    r"^(?P<name>[A-Za-z_][A-Za-z0-9_]{0,127})(?P<rest>.*)$",
    re.ASCII,
)
_PACKAGE_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,127}$", re.ASCII)


@dataclass(frozen=True, slots=True)
class _YankedAllowance:
    all_packages: bool = False
    names: frozenset[str] = frozenset()
    versions: frozenset[tuple[str, str]] = frozenset()


@dataclass(frozen=True, slots=True)
class _Source:
    kind: str
    package: str | None
    version: str | None
    requirement: str | None
    features: tuple[str, ...] = ()
    group: str | None = None
    exact_version: str | None = None
    causes: tuple[str, ...] = ()

    def sort_key(self) -> tuple[object, ...]:
        order = {"root": 0, "dependency": 1, "pin": 2}
        return (
            order.get(self.kind, 9),
            self.package or "",
            self.version or "",
            self.exact_version or "",
            self.group or "",
            self.requirement or "",
            self.features,
            self.causes,
        )


@dataclass(frozen=True, slots=True)
class _Request:
    dependency: Dependency
    exact_version: str | None = None


@dataclass(frozen=True, slots=True)
class _Constraint:
    allowed: frozenset[str]
    sources: tuple[_Source, ...]


@dataclass(frozen=True, slots=True)
class _Decision:
    name: str
    version: str
    level: int
    causes: frozenset[str] = frozenset()


@dataclass(frozen=True, slots=True)
class _Edge:
    parent: str
    parent_version: str
    child: str
    requirement: str
    features: tuple[str, ...]
    group: str

    def sort_key(self) -> tuple[object, ...]:
        return (
            self.parent,
            self.parent_version,
            self.child,
            self.group,
            self.requirement,
            self.features,
        )


@dataclass(slots=True)
class _State:
    constraints: dict[str, _Constraint] = field(default_factory=dict)
    selected: dict[str, _Decision] = field(default_factory=dict)
    required: set[str] = field(default_factory=set)
    features: dict[str, set[str]] = field(default_factory=dict)
    edges: list[_Edge] = field(default_factory=list)

    def copy(self) -> "_State":
        return _State(
            constraints=dict(self.constraints),
            selected=dict(self.selected),
            required=set(self.required),
            features={
                name: set(values)
                for name, values in self.features.items()
            },
            edges=list(self.edges),
        )


@dataclass(slots=True)
class _SearchFrame:
    state: _State
    name: str
    candidates: tuple[str, ...]
    next_index: int = 0
    failures: list[tuple[str, _Failure]] = field(default_factory=list)


class _Failure(Exception):
    def __init__(
        self,
        node: Incompatibility,
        *,
        code: str | None = None,
        involved: Iterable[str] = (),
    ) -> None:
        self.node = node
        self.code = code or node.code
        self.involved = frozenset(involved)
        super().__init__(node.message)


def _wrap_index_error(
    error: IndexFormatError,
    *,
    error_class: type[InvalidRequestError] | type[InvalidSnapshotError],
    path: str | None = None,
) -> InvalidRequestError | InvalidSnapshotError:
    return error_class(
        error.message,
        path=path if path is not None else error.path,
        code=error.code,
    )


def _exact_requirement_version(requirement: object) -> str | None:
    if isinstance(requirement, SemVer):
        return str(requirement)
    if isinstance(requirement, VersionRequirement):
        requirement = str(requirement)
    parsed = parse_requirement(requirement)
    text = parsed.text
    if text.startswith("="):
        text = text[1:]
    try:
        return str(SemVer.parse(text))
    except IndexFormatError:
        return None


def _is_requirement_entry(value: object) -> bool:
    if isinstance(value, (PackageRequest, Dependency, Selection, PackageRecord)):
        return True
    if isinstance(value, Mapping):
        return "name" in value
    if not isinstance(value, str):
        return False
    text = value.strip()
    if not text:
        return False
    if "@" in text:
        name, requirement = text.split("@", 1)
        return (
            _PACKAGE_NAME_RE.fullmatch(name.strip()) is not None
            and name.strip() != "_"
            and bool(requirement.strip())
        )
    match = _NAMED_SPEC_RE.fullmatch(text)
    if match is None:
        return False
    name = match.group("name")
    if name == "_" or _PACKAGE_NAME_RE.fullmatch(name) is None:
        return False
    remainder = match.group("rest").strip()
    return not remainder or remainder.startswith(
        ("=", ">=", "<=", ">", "<", "^", "~")
    )


def _is_named_pair(value: object) -> bool:
    if (
        not isinstance(value, tuple)
        or len(value) != 2
        or not isinstance(value[0], str)
    ):
        return False
    name = value[0].strip()
    if name == "_" or _PACKAGE_NAME_RE.fullmatch(name) is None:
        return False
    return not _is_requirement_entry(value[1])


class Solver:
    """Resolve one registry snapshot into a deterministic package selection.

    The search is PubGrub-shaped: every root requirement and selected package
    version contributes an incompatibility, decisions are made highest-version
    first, and conflict provenance prunes decisions that cannot affect the
    current dead end. A failure is returned as an incompatibility derivation
    tree rather than as an unconstrained retry log.
    """

    def __init__(
        self,
        snapshot: Snapshot,
        *,
        locked: Mapping[str, object] | Iterable[object] | None = None,
        pinned: Mapping[str, object] | Iterable[object] | None = None,
        allow_yanked: object = False,
        requested_features: Mapping[str, Iterable[str]] | None = None,
        features: Mapping[str, Iterable[str]] | None = None,
        dependency_groups: Iterable[str] | str | None = ("normal",),
        include_dev: bool = False,
        include_build: bool = False,
        allow_cycles: bool = False,
        max_steps: int = 100_000,
    ) -> None:
        try:
            self.snapshot = validate_snapshot(snapshot)
        except IndexFormatError as error:
            raise _wrap_index_error(
                error,
                error_class=InvalidSnapshotError,
                path=error.path,
            ) from error

        if type(max_steps) is not int or max_steps <= 0:
            raise InvalidRequestError(
                "max_steps must be a positive integer",
                path="max_steps",
                code="invalid_option",
            )
        for option, value in (
            ("allow_cycles", allow_cycles),
            ("include_dev", include_dev),
            ("include_build", include_build),
        ):
            if type(value) is not bool:
                raise InvalidRequestError(
                    f"{option} must be a boolean",
                    path=option,
                    code="invalid_option",
                )
        for option, value in (
            ("requested_features", requested_features),
            ("features", features),
        ):
            if value is not None and not isinstance(value, Mapping):
                raise InvalidRequestError(
                    f"{option} must be a mapping",
                    path=option,
                    code="invalid_option",
                )
        self._max_steps = max_steps
        self._steps = 0
        self.allow_cycles = bool(allow_cycles)

        self._records_by_name: dict[str, tuple[PackageRecord, ...]] = {}
        by_name: dict[str, list[PackageRecord]] = {}
        for record in self.snapshot.packages:
            by_name.setdefault(record.name, []).append(record)
        for name in sorted(by_name):
            self._records_by_name[name] = tuple(by_name[name])

        self._record_by_key: dict[tuple[str, str], PackageRecord] = {
            (record.name, record.version): record
            for record in self.snapshot.packages
        }
        self._versions_by_name: dict[str, tuple[str, ...]] = {
            name: tuple(record.version for record in records)
            for name, records in self._records_by_name.items()
        }
        self._universe_sets: dict[str, frozenset[str]] = {
            name: frozenset(versions)
            for name, versions in self._versions_by_name.items()
        }
        self._version_keys: dict[str, tuple[object, ...]] = {
            record.version: SemVer.parse(record.version).sort_key
            for record in self.snapshot.packages
        }
        self._semvers: dict[str, SemVer] = {
            record.version: SemVer.parse(record.version)
            for record in self.snapshot.packages
        }
        self._matching_cache: dict[tuple[str, str], frozenset[str]] = {}

        self._pinned = self._normalize_version_map(pinned, "pinned")
        self._locked = self._normalize_version_map(locked, "locked")
        self._allow_yanked = self._normalize_allow_yanked(allow_yanked)
        if requested_features is not None and features is not None:
            raise InvalidRequestError(
                "pass either requested_features or features, not both",
                path="requested_features",
                code="invalid_option",
            )
        merged_features: dict[str, Iterable[str]] = (
            dict(requested_features)
            if requested_features is not None
            else dict(features or {})
        )
        self._requested_features = self._normalize_features(merged_features)
        self._dependency_groups = self._normalize_groups(
            dependency_groups,
            include_dev=include_dev,
            include_build=include_build,
        )

    @property
    def pinned(self) -> dict[str, str]:
        return dict(self._pinned)

    @property
    def locked(self) -> dict[str, str]:
        return dict(self._locked)

    def resolve(
        self,
        requirements: (
            Mapping[str, object]
            | Iterable[object]
            | PackageRequest
            | Dependency
            | str
            | None
        ) = None,
    ) -> Resolution:
        return self.solve(requirements)

    def solve(
        self,
        requirements: (
            Mapping[str, object]
            | Iterable[object]
            | PackageRequest
            | Dependency
            | str
            | None
        ) = None,
    ) -> Resolution:
        requests = self._normalize_requirements(requirements)
        self._steps = 0
        state = _State()

        for name in sorted(self._pinned):
            version = self._pinned[name]
            self._add_allowed(
                state,
                name,
                frozenset((version,)),
                _Source(
                    kind="pin",
                    package=None,
                    version=version,
                    requirement="=" + version,
                ),
            )

        for request in requests:
            self._add_root_request(state, request)

        for name in sorted(self._requested_features):
            state.features.setdefault(name, set()).update(
                self._requested_features[name]
            )

        try:
            final = self._search(state)
        except _Failure as failure:
            self._raise_failure(failure)

        selections = []
        for name in sorted(final.selected):
            decision = final.selected[name]
            record = self._record_by_key[(name, decision.version)]
            selections.append(
                Selection(
                    record=record,
                    features=tuple(sorted(final.features.get(name, ()))),
                )
            )
        return Resolution(selections=tuple(selections))

    def _normalize_requirements(
        self,
        requirements: (
            Mapping[str, object]
            | Iterable[object]
            | PackageRequest
            | Dependency
            | str
            | None
        ),
    ) -> tuple[_Request, ...]:
        if requirements is None:
            return ()

        values: list[_Request] = []
        if isinstance(requirements, Mapping):
            items = list(requirements.items())
            for name, _ in items:
                if not isinstance(name, str):
                    raise InvalidRequestError(
                        "root requirement names must be strings",
                        path="requirements",
                        code="invalid_request",
                    )
            for name, value in sorted(items, key=lambda item: item[0]):
                values.append(self._coerce_request(name, value))
        elif isinstance(
            requirements,
            (PackageRequest, Dependency, Selection, PackageRecord),
        ):
            values.append(self._coerce_request(requirements.name, requirements))
        elif isinstance(requirements, str):
            name, value = self._split_named_spec(requirements)
            values.append(self._coerce_request(name, value))
        elif _is_named_pair(requirements):
            values.append(
                self._coerce_request(requirements[0], requirements[1])
            )
        else:
            if isinstance(requirements, (bytes, bytearray)):
                raise InvalidRequestError(
                    "requirements must be a mapping or iterable of requests",
                    path="requirements",
                    code="invalid_request",
                )
            try:
                items = list(requirements)
            except TypeError as error:
                raise InvalidRequestError(
                    "requirements must be a mapping or iterable of requests",
                    path="requirements",
                    code="invalid_request",
                ) from error
            for item in items:
                if isinstance(
                    item,
                    (PackageRequest, Dependency, Selection, PackageRecord),
                ):
                    values.append(self._coerce_request(item.name, item))
                elif isinstance(item, str):
                    name, value = self._split_named_spec(item)
                    values.append(self._coerce_request(name, value))
                elif _is_named_pair(item):
                    values.append(self._coerce_request(item[0], item[1]))
                elif isinstance(item, Mapping) and "name" in item:
                    spec = dict(item)
                    name = spec.pop("name")
                    if not isinstance(name, str):
                        raise InvalidRequestError(
                            "root requirement names must be strings",
                            path="requirements",
                            code="invalid_request",
                        )
                    values.append(self._coerce_request(name, spec))
                else:
                    raise InvalidRequestError(
                        f"unsupported root requirement {item!r}",
                        path="requirements",
                        code="invalid_request",
                    )

        deduplicated = {
            (
                item.dependency.name,
                item.dependency.requirement,
                item.dependency.features,
                item.exact_version or "",
            ): item
            for item in values
        }
        return tuple(
            deduplicated[key]
            for key in sorted(deduplicated)
        )

    def _split_named_spec(self, value: str) -> tuple[str, str]:
        value = value.strip()
        if "@" in value:
            name, requirement = value.split("@", 1)
            name = name.strip()
            requirement = requirement.strip()
            if not name or not requirement:
                raise InvalidRequestError(
                    f"malformed package requirement {value!r}",
                    path="requirements",
                    code="invalid_request",
                )
            return name, requirement
        match = _NAMED_SPEC_RE.fullmatch(value)
        if match is not None:
            name = match.group("name")
            remainder = match.group("rest").strip()
            if not remainder:
                return name, "*"
            if remainder.startswith("="):
                requirement = remainder[1:]
                if requirement:
                    return name, requirement
            if remainder.startswith((">=", "<=", ">", "<", "^", "~")):
                return name, remainder
        return value, "*"

    def _coerce_request(self, name: str, value: object) -> _Request:
        if not isinstance(name, str):
            raise InvalidRequestError(
                "root requirement names must be strings",
                path="requirements",
                code="invalid_request",
            )

        requirement: object
        features: object
        exact_version: str | None = None
        if isinstance(value, PackageRequest):
            if value.name != name:
                raise InvalidRequestError(
                    f"request name {value.name!r} does not match {name!r}",
                    path=f"requirements.{name}",
                    code="invalid_request",
                )
            requirement = value.requirement
            features = value.features
        elif isinstance(value, Dependency):
            if value.name != name:
                raise InvalidRequestError(
                    f"dependency name {value.name!r} does not match {name!r}",
                    path=f"requirements.{name}",
                    code="invalid_request",
                )
            requirement = value.requirement
            features = value.features
        elif isinstance(value, Selection):
            if value.name != name:
                raise InvalidRequestError(
                    f"selection name {value.name!r} does not match {name!r}",
                    path=f"requirements.{name}",
                    code="invalid_request",
                )
            requirement = "=" + value.version
            features = value.features
            exact_version = value.version
        elif isinstance(value, PackageRecord):
            if value.name != name:
                raise InvalidRequestError(
                    f"package name {value.name!r} does not match {name!r}",
                    path=f"requirements.{name}",
                    code="invalid_request",
                )
            requirement = "=" + value.version
            features = ()
            exact_version = value.version
        elif isinstance(value, VersionRequirement):
            requirement = str(value)
            features = ()
        elif isinstance(value, SemVer):
            requirement = "=" + str(value)
            features = ()
        elif isinstance(value, str):
            requirement = value
            features = ()
        elif isinstance(value, Mapping):
            if any(not isinstance(key, str) for key in value):
                raise InvalidRequestError(
                    "requirement field names must be strings",
                    path=f"requirements.{name}",
                    code="invalid_request",
                )
            allowed = {"requirement", "version", "features"}
            unknown = sorted(set(value) - allowed)
            if unknown:
                raise InvalidRequestError(
                    f"unknown requirement field {unknown[0]!r}",
                    path=f"requirements.{name}",
                    code="invalid_request",
                )
            if "requirement" in value and "version" in value:
                if value["requirement"] != value["version"]:
                    raise InvalidRequestError(
                        "requirement and version disagree",
                        path=f"requirements.{name}",
                        code="invalid_request",
                    )
            if "requirement" in value:
                requirement = value["requirement"]
            elif "version" in value:
                requirement = value["version"]
            else:
                raise InvalidRequestError(
                    "a requirement mapping needs requirement or version",
                    path=f"requirements.{name}",
                    code="invalid_request",
                )
            features = value.get("features", ())
        else:
            raise InvalidRequestError(
                f"unsupported requirement value {value!r}",
                path=f"requirements.{name}",
                code="invalid_request",
            )

        if isinstance(requirement, VersionRequirement):
            requirement = str(requirement)
        elif isinstance(requirement, SemVer):
            requirement = "=" + str(requirement)
        try:
            dependency = validate_dependency(
                Dependency(
                    name=name,
                    requirement=requirement,  # type: ignore[arg-type]
                    features=features,  # type: ignore[arg-type]
                ),
                path=f"requirements.{name}",
            )
        except IndexFormatError as error:
            raise _wrap_index_error(
                error,
                error_class=InvalidRequestError,
                path=error.path,
            ) from error
        return _Request(dependency=dependency, exact_version=exact_version)

    def _normalize_version_map(
        self,
        value: Mapping[str, object] | Iterable[object] | None,
        option: str,
    ) -> dict[str, str]:
        if value is None:
            return {}
        result: dict[str, str] = {}

        def store(name: str, version: str) -> None:
            previous = result.get(name)
            if previous is not None and previous != version:
                raise InvalidRequestError(
                    f"conflicting {option} versions for {name!r}",
                    path=option,
                    code="invalid_option",
                )
            result[name] = version

        if isinstance(value, Mapping):
            for name, version in value.items():
                if not isinstance(name, str):
                    raise InvalidRequestError(
                        f"{option} package names must be strings",
                        path=option,
                        code="invalid_option",
                    )
                store(name, self._coerce_version(name, version, option))
        elif isinstance(
            value,
            (PackageRequest, Dependency, Selection, PackageRecord),
        ):
            store(
                value.name,
                self._coerce_version(
                    value.name,
                    value,
                    option,
                ),
            )
        elif isinstance(value, str):
            name, version = self._split_named_spec(value)
            store(name, self._coerce_version(name, version, option))
        elif isinstance(value, (bytes, bytearray)):
            raise InvalidRequestError(
                f"{option} must contain name/version pairs",
                path=option,
                code="invalid_option",
            )
        else:
            try:
                items = list(value)
            except TypeError as error:
                raise InvalidRequestError(
                    f"{option} must contain name/version pairs",
                    path=option,
                    code="invalid_option",
                ) from error
            for item in items:
                if isinstance(item, Selection):
                    store(item.name, item.version)
                elif isinstance(item, PackageRecord):
                    store(item.name, item.version)
                elif isinstance(item, (PackageRequest, Dependency)):
                    store(
                        item.name,
                        self._coerce_version(
                            item.name,
                            item,
                            option,
                        ),
                    )
                elif (
                    isinstance(item, tuple)
                    and len(item) == 2
                    and isinstance(item[0], str)
                ):
                    store(
                        item[0],
                        self._coerce_version(
                            item[0],
                            item[1],
                            option,
                        ),
                    )
                elif isinstance(item, str):
                    name, version = self._split_named_spec(item)
                    store(
                        name,
                        self._coerce_version(name, version, option),
                    )
                else:
                    raise InvalidRequestError(
                        f"unsupported {option} entry {item!r}",
                        path=option,
                        code="invalid_option",
                    )

        normalized: dict[str, str] = {}
        for name in sorted(result):
            try:
                normalized[validate_package_name(name, path=f"{option}.name")] = result[name]
            except IndexFormatError as error:
                raise _wrap_index_error(
                    error,
                    error_class=InvalidRequestError,
                    path=error.path,
                ) from error
        return normalized

    def _coerce_version(self, name: str, value: object, option: str) -> str:
        if isinstance(value, SemVer):
            return str(value)
        if isinstance(value, VersionRequirement):
            exact = _exact_requirement_version(value)
            if exact is None:
                raise InvalidRequestError(
                    f"{option} requirement for {name!r} is not an exact version",
                    path=option,
                    code="invalid_option",
                )
            return exact
        if isinstance(value, Selection):
            if value.name != name:
                raise InvalidRequestError(
                    f"{option} entry name {value.name!r} does not match {name!r}",
                    path=option,
                    code="invalid_option",
                )
            return value.version
        if isinstance(value, PackageRecord):
            if value.name != name:
                raise InvalidRequestError(
                    f"{option} entry name {value.name!r} does not match {name!r}",
                    path=option,
                    code="invalid_option",
                )
            return value.version
        if isinstance(value, PackageRequest):
            if value.name != name:
                raise InvalidRequestError(
                    f"{option} entry name {value.name!r} does not match {name!r}",
                    path=option,
                    code="invalid_option",
                )
            exact = _exact_requirement_version(value.requirement)
            if exact is None:
                raise InvalidRequestError(
                    f"{option} requirement for {name!r} is not an exact version",
                    path=option,
                    code="invalid_option",
                )
            return exact
        if isinstance(value, Dependency):
            if value.name != name:
                raise InvalidRequestError(
                    f"{option} entry name {value.name!r} does not match {name!r}",
                    path=option,
                    code="invalid_option",
                )
            exact = _exact_requirement_version(value.requirement)
            if exact is None:
                raise InvalidRequestError(
                    f"{option} requirement for {name!r} is not an exact version",
                    path=option,
                    code="invalid_option",
                )
            return exact
        if not isinstance(value, str):
            raise InvalidRequestError(
                f"{option} version for {name!r} must be a string",
                path=option,
                code="invalid_option",
            )
        text = value
        if text.startswith("=="):
            text = text[2:]
        elif text.startswith("="):
            text = text[1:]
        try:
            return str(SemVer.parse(text, path=f"{option}.{name}"))
        except IndexFormatError as error:
            raise _wrap_index_error(
                error,
                error_class=InvalidRequestError,
                path=error.path,
            ) from error

    def _normalize_allow_yanked(self, value: object) -> _YankedAllowance:
        all_packages = False
        names: set[str] = set()
        versions: set[tuple[str, str]] = set()

        def add_exact(name: object, version: object) -> None:
            if not isinstance(name, str):
                raise InvalidRequestError(
                    "allow_yanked package names must be strings",
                    path="allow_yanked",
                    code="invalid_option",
                )
            try:
                checked_name = validate_package_name(name, path="allow_yanked.name")
                if isinstance(version, SemVer):
                    version = str(version)
                if not isinstance(version, str):
                    raise InvalidRequestError(
                        "allow_yanked versions must be strings",
                        path="allow_yanked",
                        code="invalid_option",
                    )
                checked_version = str(
                    SemVer.parse(version, path="allow_yanked.version")
                )
            except IndexFormatError as error:
                raise _wrap_index_error(
                    error,
                    error_class=InvalidRequestError,
                    path=error.path,
                ) from error
            versions.add((checked_name, checked_version))

        def add_name(name: object) -> None:
            if not isinstance(name, str):
                raise InvalidRequestError(
                    "allow_yanked package names must be strings",
                    path="allow_yanked",
                    code="invalid_option",
                )
            try:
                names.add(validate_package_name(name, path="allow_yanked.name"))
            except IndexFormatError as error:
                raise _wrap_index_error(
                    error,
                    error_class=InvalidRequestError,
                    path=error.path,
                ) from error

        def visit(item: object) -> None:
            nonlocal all_packages
            if item is None or item is False:
                return
            if item is True:
                all_packages = True
                return
            if isinstance(item, str):
                item = item.strip()
                if item == "*":
                    all_packages = True
                elif "@" in item:
                    name, version = item.split("@", 1)
                    add_exact(name.strip(), version.strip())
                elif "=" in item:
                    name, version = item.split("=", 1)
                    add_exact(name.strip(), version.strip())
                else:
                    add_name(item)
                return
            if isinstance(item, Selection):
                add_exact(item.name, item.version)
                return
            if isinstance(item, PackageRecord):
                add_exact(item.name, item.version)
                return
            if isinstance(item, PackageRequest):
                exact = _exact_requirement_version(item.requirement)
                if exact is None:
                    add_name(item.name)
                else:
                    add_exact(item.name, exact)
                return
            if isinstance(item, Dependency):
                exact = _exact_requirement_version(item.requirement)
                if exact is None:
                    add_name(item.name)
                else:
                    add_exact(item.name, exact)
                return
            if isinstance(item, Mapping):
                for name in item:
                    if not isinstance(name, str):
                        raise InvalidRequestError(
                            "allow_yanked package names must be strings",
                            path="allow_yanked",
                            code="invalid_option",
                        )
                for name in sorted(item):
                    choice = item[name]
                    if choice is True:
                        add_name(name)
                    elif choice is None or choice is False:
                        continue
                    elif isinstance(choice, SemVer):
                        add_exact(name, choice)
                    elif isinstance(choice, str):
                        add_exact(name, choice)
                    else:
                        if isinstance(choice, (bytes, bytearray)):
                            raise InvalidRequestError(
                                "allow_yanked versions must be strings",
                                path="allow_yanked",
                                code="invalid_option",
                            )
                        try:
                            choices = list(choice)  # type: ignore[arg-type]
                        except TypeError as error:
                            raise InvalidRequestError(
                                f"unsupported allow_yanked entry {choice!r}",
                                path="allow_yanked",
                                code="invalid_option",
                            ) from error
                        for version in choices:
                            add_exact(name, version)
                return
            if _is_named_pair(item):
                add_exact(item[0], item[1])
                return
            if isinstance(item, (bytes, bytearray)):
                raise InvalidRequestError(
                    f"unsupported allow_yanked entry {item!r}",
                    path="allow_yanked",
                    code="invalid_option",
                )
            try:
                values = list(item)  # type: ignore[arg-type]
            except TypeError as error:
                raise InvalidRequestError(
                    f"unsupported allow_yanked entry {item!r}",
                    path="allow_yanked",
                    code="invalid_option",
                ) from error
            for nested in values:
                visit(nested)

        visit(value)
        return _YankedAllowance(
            all_packages=all_packages,
            names=frozenset(names),
            versions=frozenset(versions),
        )

    def _normalize_features(
        self,
        value: Mapping[str, Iterable[str]],
    ) -> dict[str, tuple[str, ...]]:
        result: dict[str, tuple[str, ...]] = {}
        for name in value:
            if not isinstance(name, str):
                raise InvalidRequestError(
                    "feature package names must be strings",
                    path="requested_features",
                    code="invalid_option",
                )
        for name in sorted(value):
            try:
                checked_name = validate_package_name(
                    name,
                    path="requested_features.name",
                )
                features = value[name]
                if isinstance(features, (str, bytes, bytearray)):
                    raise InvalidRequestError(
                        "feature sets must be collections, not strings",
                        path=f"requested_features.{name}",
                        code="invalid_option",
                    )
                try:
                    values = list(features)
                except TypeError as error:
                    raise InvalidRequestError(
                        "feature sets must be collections",
                        path=f"requested_features.{name}",
                        code="invalid_option",
                    ) from error
                checked = {
                    validate_feature_name(
                        feature,
                        path=f"requested_features.{name}",
                    )
                    for feature in values
                }
            except IndexFormatError as error:
                raise _wrap_index_error(
                    error,
                    error_class=InvalidRequestError,
                    path=error.path,
                ) from error
            result[checked_name] = tuple(sorted(checked))
        return result

    def _normalize_groups(
        self,
        dependency_groups: Iterable[str] | str | None,
        *,
        include_dev: bool,
        include_build: bool,
    ) -> tuple[str, ...]:
        groups: set[str] = set()
        if dependency_groups is not None:
            if isinstance(dependency_groups, str):
                groups.update(
                    group.strip()
                    for group in dependency_groups.split(",")
                    if group.strip()
                )
            else:
                try:
                    values = list(dependency_groups)
                except TypeError as error:
                    raise InvalidRequestError(
                        "dependency_groups must be an iterable of group names",
                        path="dependency_groups",
                        code="invalid_option",
                    ) from error
                for group in values:
                    if not isinstance(group, str):
                        raise InvalidRequestError(
                            "dependency group names must be strings",
                            path="dependency_groups",
                            code="invalid_option",
                        )
                    groups.add(group)
        if include_dev:
            groups.add("dev")
        if include_build:
            groups.add("build")
        unknown = sorted(groups - set(_GROUPS))
        if unknown:
            raise InvalidRequestError(
                f"unknown dependency group {unknown[0]!r}",
                path="dependency_groups",
                code="invalid_option",
            )
        return tuple(group for group in _GROUPS if group in groups)

    def _matching_versions(
        self,
        name: str,
        requirement: str,
    ) -> frozenset[str]:
        key = (name, requirement)
        cached = self._matching_cache.get(key)
        if cached is not None:
            return cached
        parsed = parse_requirement(requirement)
        values = frozenset(
            version
            for version in self._versions_by_name.get(name, ())
            if parsed.matches_semver(self._semvers[version])
        )
        self._matching_cache[key] = values
        return values

    def _add_allowed(
        self,
        state: _State,
        name: str,
        allowed: frozenset[str],
        source: _Source,
    ) -> None:
        current = state.constraints.get(name)
        if current is None:
            merged = allowed
            sources = (source,)
        else:
            merged = current.allowed & allowed
            unique = {
                item: item
                for item in (*current.sources, source)
            }
            sources = tuple(
                unique[key]
                for key in sorted(unique, key=lambda item: item.sort_key())
            )
        state.constraints[name] = _Constraint(
            allowed=frozenset(merged),
            sources=sources,
        )

    def _add_root_request(self, state: _State, request: _Request) -> None:
        dependency = request.dependency
        if request.exact_version is None:
            allowed = self._matching_versions(
                dependency.name,
                dependency.requirement,
            )
        else:
            allowed = frozenset((request.exact_version,))
        source = _Source(
            kind="root",
            package=None,
            version=None,
            requirement=dependency.requirement,
            features=dependency.features,
            exact_version=request.exact_version,
        )
        self._add_allowed(
            state,
            dependency.name,
            allowed,
            source,
        )
        state.required.add(dependency.name)
        if dependency.features:
            state.features.setdefault(dependency.name, set()).update(
                dependency.features
            )

    def _add_dependency(
        self,
        state: _State,
        parent: _Decision,
        dependency: Dependency,
        group: str,
    ) -> None:
        source = _Source(
            kind="dependency",
            package=parent.name,
            version=parent.version,
            requirement=dependency.requirement,
            features=dependency.features,
            group=group,
            causes=tuple(sorted(parent.causes)),
        )
        self._add_allowed(
            state,
            dependency.name,
            self._matching_versions(dependency.name, dependency.requirement),
            source,
        )
        state.required.add(dependency.name)
        if dependency.features:
            state.features.setdefault(dependency.name, set()).update(
                dependency.features
            )
        state.edges.append(
            _Edge(
                parent=parent.name,
                parent_version=parent.version,
                child=dependency.name,
                requirement=dependency.requirement,
                features=dependency.features,
                group=group,
            )
        )

    def _expand_decision(
        self,
        state: _State,
        decision: _Decision,
    ) -> None:
        record = self._record_by_key[(decision.name, decision.version)]
        for group in self._dependency_groups:
            for dependency in getattr(record.dependencies, group):
                self._add_dependency(state, decision, dependency, group)

    def _eligible(self, name: str, version: str) -> bool:
        record = self._record_by_key[(name, version)]
        if not record.yanked:
            return True
        if self._pinned.get(name) == version:
            return True
        if self._locked.get(name) == version:
            return True
        if self._allow_yanked.all_packages:
            return True
        if name in self._allow_yanked.names:
            return True
        return (name, version) in self._allow_yanked.versions

    def _domain(self, state: _State, name: str) -> frozenset[str]:
        constraint = state.constraints.get(name)
        if constraint is None:
            return frozenset()
        published = constraint.allowed & self._universe_sets.get(
            name,
            frozenset(),
        )
        return frozenset(
            version
            for version in published
            if self._eligible(name, version)
        )

    def _ordered(
        self,
        versions: Iterable[str],
        *,
        reverse: bool = False,
    ) -> tuple[str, ...]:
        return tuple(
            sorted(
                versions,
                key=lambda version: self._version_keys[version],
                reverse=reverse,
            )
        )

    def _candidates(
        self,
        name: str,
        domain: frozenset[str],
    ) -> tuple[str, ...]:
        pinned = self._pinned.get(name)
        if pinned is not None:
            return (pinned,) if pinned in domain else ()

        ordered = list(self._ordered(domain, reverse=True))
        locked = self._locked.get(name)
        prefix: tuple[str, ...] = ()
        if locked in domain:
            ordered.remove(locked)
            prefix = (locked,)
        non_yanked = tuple(
            version
            for version in ordered
            if not self._record_by_key[(name, version)].yanked
        )
        yanked = tuple(
            version
            for version in ordered
            if self._record_by_key[(name, version)].yanked
        )
        return prefix + non_yanked + yanked

    def _constraint_causes(
        self,
        state: _State,
        name: str,
    ) -> frozenset[str]:
        constraint = state.constraints.get(name)
        if constraint is None:
            return frozenset()
        causes: set[str] = set()
        for source in constraint.sources:
            if source.package is not None:
                causes.add(source.package)
            causes.update(source.causes)
        causes.discard(name)
        return frozenset(causes)

    def _try_candidate(
        self,
        frame: _SearchFrame,
    ) -> tuple[str, _State | None, _Failure | None]:
        if self._steps >= self._max_steps:
            raise SolverLimitError(
                f"resolution exceeded {self._max_steps} search steps",
                code="solver_limit",
            )
        self._steps += 1
        version = frame.candidates[frame.next_index]
        frame.next_index += 1
        branch = frame.state.copy()
        decision = _Decision(
            name=frame.name,
            version=version,
            level=len(branch.selected) + 1,
            causes=self._constraint_causes(frame.state, frame.name),
        )
        branch.selected[frame.name] = decision
        try:
            self._expand_decision(branch, decision)
            if not self.allow_cycles:
                cycle = self._find_cycle(branch)
                if cycle is not None:
                    raise self._cycle_failure(branch, cycle)
        except _Failure as failure:
            return version, None, failure
        return version, branch, None

    def _search(self, state: _State) -> _State:
        frames: list[_SearchFrame] = []
        current = state
        failure: _Failure | None = None

        while True:
            if failure is None:
                try:
                    self._validate_selected(current)
                except _Failure as selected_failure:
                    failure = selected_failure
                else:
                    pending = sorted(
                        name for name in current.required
                        if name not in current.selected
                    )
                    if not pending:
                        return current

                    domains: dict[str, frozenset[str]] = {}
                    for name in pending:
                        domain = self._domain(current, name)
                        if not domain:
                            failure = self._package_failure(name, current)
                            break
                        domains[name] = domain

                    if failure is None:
                        name = min(
                            pending,
                            key=lambda item: (len(domains[item]), item),
                        )
                        candidates = self._candidates(name, domains[name])
                        if not candidates:
                            failure = self._package_failure(name, current)
                        else:
                            frame = _SearchFrame(
                                state=current,
                                name=name,
                                candidates=candidates,
                            )
                            frames.append(frame)
                            _, branch, failure = self._try_candidate(frame)
                            if branch is not None:
                                current = branch
                                continue

            while frames:
                frame = frames[-1]
                if frame.name not in failure.involved:
                    frames.pop()
                    continue
                version = frame.candidates[frame.next_index - 1]
                frame.failures.append((version, failure))
                if frame.next_index < len(frame.candidates):
                    _, branch, next_failure = self._try_candidate(frame)
                    if branch is not None:
                        current = branch
                        failure = None
                        break
                    failure = next_failure
                    continue
                failure = self._exhausted_failure(
                    frame.name,
                    frame.candidates,
                    frame.failures,
                )
                frames.pop()

            if failure is not None:
                raise failure

    def _validate_selected(self, state: _State) -> None:
        for name in sorted(state.selected):
            decision = state.selected[name]
            constraint = state.constraints.get(name)
            if (
                constraint is None
                or decision.version not in constraint.allowed
            ):
                raise self._package_failure(
                    name,
                    state,
                    selected_version=decision.version,
                )

    def _source_message(self, source: _Source, target: str) -> str:
        if source.kind == "root":
            message = (
                f"root requires {target} {source.requirement or '*'}"
            )
        elif source.kind == "dependency":
            message = (
                f"{source.package} {source.version} requires "
                f"{target} {source.requirement or '*'}"
            )
            if source.group and source.group != "normal":
                message += f" ({source.group} dependency)"
        elif source.kind == "pin":
            message = f"pin requires {target} {source.requirement or '*'}"
        else:
            message = f"{source.kind} constrains {target}"
        if source.features:
            message += " with features " + ", ".join(source.features)
        return message

    def _source_versions(self, source: _Source, target: str) -> tuple[str, ...]:
        if source.exact_version is not None:
            return (source.exact_version,)
        if source.kind in {"root", "dependency"} and source.requirement:
            matching = self._matching_versions(target, source.requirement)
            return self._ordered(matching)
        if source.kind == "pin" and source.version:
            return (source.version,)
        return ()

    def _source_leaf(self, source: _Source, target: str) -> Incompatibility:
        versions = self._source_versions(source, target)
        target_term = Term(target, versions, positive=False)
        terms: tuple[Term, ...]
        if source.kind == "root":
            terms = (
                Term(_ROOT, (_ROOT,), positive=True),
                target_term,
            )
        elif source.kind == "dependency":
            terms = (
                Term(
                    source.package or _ROOT,
                    (source.version or _ROOT,),
                    positive=True,
                ),
                target_term,
            )
        else:
            terms = (target_term,)
        return Incompatibility(
            kind=source.kind + "_requirement",
            message=self._source_message(source, target),
            code="requirement",
            terms=terms,
        )

    def _package_details(
        self,
        name: str,
        state: _State,
        *,
        selected_version: str | None,
    ) -> tuple[str, ...]:
        details: list[str] = []
        published = self._versions_by_name.get(name, ())
        if published:
            details.append(
                "published versions: " + ", ".join(self._ordered(published))
            )
        else:
            details.append("published versions: none")

        constraint = state.constraints.get(name)
        if constraint is not None:
            matching = self._ordered(
                constraint.allowed & self._universe_sets.get(
                    name,
                    frozenset(),
                )
            )
            if matching:
                details.append(
                    "versions satisfying every requirement: "
                    + ", ".join(matching)
                )
            else:
                details.append("versions satisfying every requirement: none")

        yanked = [
            self._record_by_key[(name, version)]
            for version in self._ordered(published)
            if self._record_by_key[(name, version)].yanked
        ]
        if yanked:
            rendered = []
            for record in yanked:
                reason = record.yanked_reason or "no reason recorded"
                rendered.append(f"{record.version} ({reason})")
            details.append("yanked versions: " + ", ".join(rendered))
        if name in self._pinned:
            details.append("pinned version: " + self._pinned[name])
        if name in self._locked:
            details.append("locked preference: " + self._locked[name])
        if selected_version is not None:
            details.append("selected version: " + selected_version)
        return tuple(details)

    def _package_failure(
        self,
        name: str,
        state: _State,
        *,
        selected_version: str | None = None,
    ) -> _Failure:
        constraint = state.constraints.get(name)
        published = self._universe_sets.get(name, frozenset())
        matching = (
            constraint.allowed & published
            if constraint is not None
            else frozenset()
        )
        pinned = self._pinned.get(name)

        if not published:
            if pinned is not None:
                message = (
                    f"pinned package {name} {pinned} is not published"
                )
            else:
                message = f"package {name} has no published versions"
            code = "missing_package"
            kind = "missing_package"
        elif pinned is not None and pinned not in published:
            message = f"pinned version {pinned} of {name} is not published"
            code = "missing_package"
            kind = "missing_package"
        elif selected_version is not None:
            message = (
                f"selected {name} {selected_version} no longer satisfies "
                "all requirements"
            )
            code = "unsatisfiable"
            kind = "selected_conflict"
        elif not matching:
            message = (
                f"no published version of {name} satisfies all requirements"
            )
            code = "unsatisfiable"
            kind = "no_version"
        else:
            message = (
                f"all versions of {name} satisfying the requirements are "
                "yanked or not explicitly allowed"
            )
            code = "yanked_only"
            kind = "yanked_only"

        sources = () if constraint is None else constraint.sources
        causes = tuple(
            self._source_leaf(source, name)
            for source in sorted(
                sources,
                key=lambda item: item.sort_key(),
            )
        )
        node = Incompatibility(
            kind=kind,
            message=message,
            code=code,
            terms=(Term(name, self._ordered(matching), positive=True),),
            details=self._package_details(
                name,
                state,
                selected_version=selected_version,
            ),
            causes=causes,
        )
        involved: set[str] = set()
        for source in sources:
            if source.package is not None:
                involved.add(source.package)
            involved.update(source.causes)
        if selected_version is not None:
            involved.add(name)
        return _Failure(node, code=code, involved=involved)

    def _decision_failure(
        self,
        name: str,
        version: str,
        failure: _Failure,
    ) -> Incompatibility:
        suffix = " (yanked)" if self._record_by_key[(name, version)].yanked else ""
        return Incompatibility(
            kind="decision",
            message=(
                f"choosing {name} {version}{suffix} leads to a conflict"
            ),
            code=failure.code,
            terms=(Term(name, (version,), positive=True),),
            causes=(failure.node,),
        )

    def _exhausted_failure(
        self,
        name: str,
        candidates: tuple[str, ...],
        failures: list[tuple[str, _Failure]],
    ) -> _Failure:
        codes = {failure.code for _, failure in failures}
        code = next(iter(codes)) if len(codes) == 1 else "unsatisfiable"
        causes = tuple(
            self._decision_failure(name, version, failure)
            for version, failure in failures
        )
        node = Incompatibility(
            kind="candidate_exhaustion",
            message=f"no candidate for {name} leads to a solution",
            code=code,
            terms=(Term(name, self._ordered(candidates), positive=True),),
            details=(
                "candidates tried in preference order: "
                + ", ".join(candidates),
            ),
            causes=causes,
        )
        involved = {
            package
            for _, failure in failures
            for package in failure.involved
        }
        return _Failure(node, code=code, involved=involved)

    def _find_cycle(self, state: _State) -> tuple[_Edge, ...] | None:
        selected = set(state.selected)
        adjacency: dict[str, list[_Edge]] = {}
        for edge in state.edges:
            if edge.parent not in selected or edge.child not in selected:
                continue
            child_version = state.selected[edge.child].version
            if child_version not in self._matching_versions(
                edge.child,
                edge.requirement,
            ):
                continue
            adjacency.setdefault(edge.parent, []).append(edge)
        for edges in adjacency.values():
            edges.sort(key=lambda item: item.sort_key())

        done: set[str] = set()
        active_nodes: list[str] = []
        active_index: dict[str, int] = {}
        edge_stack: list[_Edge] = []

        for start in sorted(selected):
            if start in done:
                continue
            active_index[start] = len(active_nodes)
            active_nodes.append(start)
            frames: list[tuple[str, tuple[_Edge, ...], int]] = [
                (start, tuple(adjacency.get(start, ())), 0)
            ]
            while frames:
                node, edges, index = frames[-1]
                if index >= len(edges):
                    frames.pop()
                    if frames:
                        edge_stack.pop()
                    active_nodes.pop()
                    del active_index[node]
                    done.add(node)
                    continue
                edge = edges[index]
                frames[-1] = (node, edges, index + 1)
                child = edge.child
                if child not in selected or child in done:
                    continue
                if child in active_index:
                    start_index = active_index[child]
                    return tuple(edge_stack[start_index:]) + (edge,)
                edge_stack.append(edge)
                active_index[child] = len(active_nodes)
                active_nodes.append(child)
                frames.append(
                    (child, tuple(adjacency.get(child, ())), 0)
                )
        return None

    def _cycle_failure(
        self,
        state: _State,
        cycle: tuple[_Edge, ...],
    ) -> _Failure:
        names: list[str] = []
        for edge in cycle:
            if not names:
                names.append(edge.parent)
            names.append(edge.child)
        chain = " -> ".join(
            f"{name} {state.selected[name].version}"
            for name in names
        )
        details = []
        for edge in cycle:
            source = _Source(
                kind="dependency",
                package=edge.parent,
                version=edge.parent_version,
                requirement=edge.requirement,
                features=edge.features,
                group=edge.group,
            )
            details.append(self._source_message(source, edge.child))
        terms = tuple(
            Term(name, (state.selected[name].version,), positive=True)
            for name in sorted(set(names))
        )
        node = Incompatibility(
            kind="dependency_cycle",
            message=f"dependency cycle detected: {chain}",
            code="dependency_cycle",
            terms=terms,
            details=tuple(details),
        )
        involved = set(names)
        for name in set(names):
            involved.update(
                self._constraint_causes(state, name)
            )
        return _Failure(
            node,
            code="dependency_cycle",
            involved=involved,
        )

    def _raise_failure(self, failure: _Failure) -> None:
        top = Incompatibility(
            kind="solve_failure",
            message="version solving failed",
            code=failure.code,
            causes=(failure.node,),
        )
        explanation = ConflictExplanation(root=top, code=failure.code)
        if failure.code == "dependency_cycle":
            error_class = DependencyCycleError
        elif failure.code == "missing_package":
            error_class = MissingPackageError
        else:
            error_class = UnsatisfiableError
        raise error_class(explanation, code=failure.code) from None


PubGrubSolver = Solver
RegistrySolver = Solver


def solve(
    snapshot: Snapshot,
    requirements: (
        Mapping[str, object]
        | Iterable[object]
        | PackageRequest
        | Dependency
        | str
        | None
    ) = None,
    *,
    locked: Mapping[str, object] | Iterable[object] | None = None,
    pinned: Mapping[str, object] | Iterable[object] | None = None,
    allow_yanked: object = False,
    requested_features: Mapping[str, Iterable[str]] | None = None,
    features: Mapping[str, Iterable[str]] | None = None,
    dependency_groups: Iterable[str] | str | None = ("normal",),
    include_dev: bool = False,
    include_build: bool = False,
    allow_cycles: bool = False,
    max_steps: int = 100_000,
) -> Resolution:
    """Resolve root requirements against one validated registry snapshot."""

    return Solver(
        snapshot,
        locked=locked,
        pinned=pinned,
        allow_yanked=allow_yanked,
        requested_features=requested_features,
        features=features,
        dependency_groups=dependency_groups,
        include_dev=include_dev,
        include_build=include_build,
        allow_cycles=allow_cycles,
        max_steps=max_steps,
    ).solve(requirements)


resolve = solve
solve_snapshot = solve
resolve_snapshot = solve
resolve_dependencies = solve


__all__ = [
    "PubGrubSolver",
    "RegistrySolver",
    "Solver",
    "resolve",
    "resolve_dependencies",
    "resolve_snapshot",
    "solve",
    "solve_snapshot",
]
