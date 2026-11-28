"""Package loading, name resolution, and semantic validation."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from .model import (
    Function,
    InterfaceDecl,
    InterfaceId,
    Location,
    PackageId,
    ParsedFile,
    TypeDef,
    TypeExpr,
    WitError,
    WorldDecl,
    WorldFunctionItem,
    WorldId,
    WorldInterfaceItem,
    walk_type,
)
from .parser import parse_file


@dataclass(frozen=True)
class NamedType:
    interface: InterfaceId
    name: str
    definition: TypeDef

    @property
    def id(self) -> str:
        return f"{self.interface}#{self.name}"


@dataclass(frozen=True)
class ResolvedWorldItem:
    kind: str
    name: str
    interface: InterfaceId | None = None
    function: Function | None = None


@dataclass(frozen=True)
class ResolvedWorld:
    world: WorldDecl
    imports: tuple[ResolvedWorldItem, ...]
    exports: tuple[ResolvedWorldItem, ...]

    @property
    def id(self) -> WorldId:
        return self.world.id

    @property
    def interface_ids(self) -> tuple[InterfaceId, ...]:
        values = {
            item.interface
            for item in (*self.imports, *self.exports)
            if item.interface is not None
        }
        return tuple(sorted(values, key=str))

    @property
    def import_interfaces(self) -> tuple[InterfaceId, ...]:
        return tuple(
            sorted(
                (
                    item.interface
                    for item in self.imports
                    if item.interface is not None
                ),
                key=str,
            )
        )

    @property
    def export_interfaces(self) -> tuple[InterfaceId, ...]:
        return tuple(
            sorted(
                (
                    item.interface
                    for item in self.exports
                    if item.interface is not None
                ),
                key=str,
            )
        )


class Registry:
    """A validated, queryable set of WIT packages."""

    def __init__(
        self,
        files: list[ParsedFile],
        *,
        source_files: tuple[str, ...] = (),
    ):
        self.files = tuple(files)
        self.source_files = source_files
        self.interfaces: dict[InterfaceId, InterfaceDecl] = {}
        self.worlds: dict[WorldId, WorldDecl] = {}
        self._own_types: dict[InterfaceId, dict[str, NamedType]] = {}
        self._type_maps: dict[InterfaceId, dict[str, NamedType]] = {}
        self._resolving_types: set[tuple[InterfaceId, str]] = set()
        self._building_interfaces: set[InterfaceId] = set()
        self._world_cache: dict[WorldId, ResolvedWorld] = {}
        self._world_stack: list[WorldId] = []
        self._load()

    @classmethod
    def from_directory(cls, root: Path) -> "Registry":
        root = root.resolve()
        if not root.is_dir():
            raise WitError(f"WIT root is not a directory: {root}")
        paths = sorted(
            (path for path in root.rglob("*.wit") if path.is_file()),
            key=lambda path: path.relative_to(root).as_posix(),
        )
        if not paths:
            raise WitError(f"no .wit files found under {root}")
        files = [parse_file(path, root=root) for path in paths]
        return cls(
            files,
            source_files=tuple(path.relative_to(root).as_posix() for path in paths),
        )

    def _load(self) -> None:
        for parsed in self.files:
            for interface in parsed.interfaces:
                if interface.id in self.interfaces:
                    previous = self.interfaces[interface.id].location
                    raise WitError(
                        f"duplicate interface {interface.id} (first declared at {previous})",
                        interface.location,
                    )
                self.interfaces[interface.id] = interface
            for world in parsed.worlds:
                if world.id in self.worlds:
                    previous = self.worlds[world.id].location
                    raise WitError(
                        f"duplicate world {world.id} (first declared at {previous})",
                        world.location,
                    )
                self.worlds[world.id] = world

        self._validate_interfaces()
        for world_id in sorted(self.worlds, key=str):
            self.resolve_world(world_id)

    def package_files(self) -> dict[PackageId, list[str]]:
        result: dict[PackageId, list[str]] = {}
        for parsed in self.files:
            result.setdefault(parsed.package, []).append(parsed.path)
        for paths in result.values():
            paths.sort()
        return result

    def _interface_lookup(self, reference: str, source: PackageId, location: Location) -> InterfaceId:
        if "/" in reference:
            return InterfaceId.parse(reference, location)
        if ":" in reference:
            raise WitError(
                f"interface reference {reference!r} is missing an interface name",
                location,
            )
        return InterfaceId(source, reference)

    def _world_lookup(
        self,
        reference: str,
        location: Location,
        source: PackageId | None = None,
    ) -> WorldId:
        if "/" not in reference:
            if source is None:
                raise WitError(
                    f"local world include {reference!r} has no package context",
                    location,
                )
            return WorldId(source, reference)
        return WorldId.parse(reference, location)

    def _own_type_map(self, interface_id: InterfaceId) -> dict[str, NamedType]:
        existing = self._own_types.get(interface_id)
        if existing is not None:
            return existing
        interface = self.interfaces[interface_id]
        values: dict[str, NamedType] = {}
        for definition in interface.types:
            if definition.name in values:
                previous = values[definition.name].definition.location
                raise WitError(
                    f"duplicate type {definition.name!r} in {interface_id} "
                    f"(first declared at {previous})",
                    definition.location,
                )
            values[definition.name] = NamedType(interface_id, definition.name, definition)
        self._own_types[interface_id] = values
        return values

    def type_map(self, interface_id: InterfaceId) -> dict[str, NamedType]:
        existing = self._type_maps.get(interface_id)
        if existing is not None:
            return existing
        if interface_id in self._building_interfaces:
            chain = " -> ".join(
                str(item) for item in (*self._building_interfaces, interface_id)
            )
            raise WitError(f"cyclic interface use: {chain}")
        interface = self.interfaces.get(interface_id)
        if interface is None:
            raise WitError(f"unknown interface {interface_id}")
        self._building_interfaces.add(interface_id)
        try:
            values = dict(self._own_type_map(interface_id))
            for use in interface.uses:
                target = self._interface_lookup(use.target, interface.package, use.location)
                if target not in self.interfaces:
                    raise WitError(
                        f"use references unknown interface {target}",
                        use.location,
                    )
                for imported, local in use.names:
                    if local in values:
                        raise WitError(
                            f"use of {imported!r} as {local!r} conflicts with an existing "
                            f"type or import in {interface_id}",
                            use.location,
                        )
                    values[local] = self.lookup_type(target, imported, use.location)
            self._type_maps[interface_id] = values
            return values
        finally:
            self._building_interfaces.discard(interface_id)

    def lookup_type(
        self,
        interface_id: InterfaceId,
        name: str,
        location: Location | None = None,
    ) -> NamedType:
        key = (interface_id, name)
        if key in self._resolving_types:
            raise WitError(
                f"cyclic use chain resolving {name!r} in {interface_id}",
                location,
            )
        try:
            self._resolving_types.add(key)
            values = self.type_map(interface_id)
            try:
                return values[name]
            except KeyError as error:
                raise WitError(
                    f"unknown type {name!r} in {interface_id}",
                    location,
                ) from error
        finally:
            self._resolving_types.discard(key)

    def dependencies(self, interface_id: InterfaceId) -> tuple[InterfaceId, ...]:
        interface = self.interfaces[interface_id]
        result = {
            self._interface_lookup(use.target, interface.package, use.location)
            for use in interface.uses
        }
        return tuple(sorted(result, key=str))

    def type_closure(self, roots: tuple[InterfaceId, ...]) -> tuple[InterfaceId, ...]:
        visited: set[InterfaceId] = set()
        pending = list(roots)
        while pending:
            interface_id = pending.pop()
            if interface_id in visited:
                continue
            visited.add(interface_id)
            pending.extend(self.dependencies(interface_id))
        return tuple(sorted(visited, key=str))

    def _resolve_type_ref(
        self,
        interface_id: InterfaceId,
        expr: TypeExpr,
        location: Location,
    ) -> NamedType:
        if expr.kind != "named" or not expr.name:
            raise WitError("expected a named type", location)
        return self.lookup_type(interface_id, expr.name, location)

    def _validate_type_expr(
        self,
        interface_id: InterfaceId,
        expr: TypeExpr,
        location: Location,
    ) -> None:
        if expr.kind in {"primitive", "unit"}:
            return
        if expr.kind == "named":
            self._resolve_type_ref(interface_id, expr, location)
            return
        if expr.kind in {"own", "borrow"}:
            if expr.args[0].kind != "named":
                raise WitError(
                    f"{expr.kind}<...> requires a resource type, "
                    f"got {expr.args[0].render()!r}",
                    location,
                )
            target = self._resolve_type_ref(interface_id, expr.args[0], location)
            resource = self.resource_for(target)
            if resource is None:
                raise WitError(
                    f"{expr.kind}<...> requires a resource type, got {target.name!r}",
                    location,
                )
            return
        for arg in expr.args:
            self._validate_type_expr(interface_id, arg, location)

    def _validate_function(
        self,
        interface_id: InterfaceId,
        function: Function,
        *,
        resource: NamedType | None = None,
    ) -> None:
        seen: set[str] = set()
        for param in function.params:
            if param.name in seen:
                raise WitError(
                    f"duplicate parameter {param.name!r} in {function.name}",
                    param.location,
                )
            seen.add(param.name)
            self._validate_type_expr(interface_id, param.type, param.location)
        if function.result is not None:
            self._validate_type_expr(interface_id, function.result, function.location)
        if function.kind == "constructor":
            if function.result is None or resource is None:
                raise WitError("constructor is missing its resource result", function.location)
            resolved = self._resolve_type_ref(interface_id, function.result, function.location)
            if resolved.name != resource.name:
                raise WitError(
                    f"constructor for {resource.name!r} returns {resolved.name!r}",
                    function.location,
                )

    def _validate_interfaces(self) -> None:
        for interface_id in sorted(self.interfaces, key=str):
            interface = self.interfaces[interface_id]
            type_map = self.type_map(interface_id)
            function_names: set[str] = set()
            for function in interface.functions:
                if function.name in function_names:
                    raise WitError(
                        f"duplicate function {function.name!r} in {interface_id}",
                        function.location,
                    )
                function_names.add(function.name)
                self._validate_function(interface_id, function)
            for name, named in self._own_type_map(interface_id).items():
                definition = named.definition
                if definition.kind == "alias":
                    self._validate_alias_chain(named)
                self._validate_type_definition(interface_id, definition)
                if definition.kind == "resource":
                    resource_functions: set[str] = set()
                    constructors = 0
                    for function in definition.functions:
                        if function.name in resource_functions:
                            raise WitError(
                                f"duplicate resource function {function.name!r} "
                                f"in {interface_id}/{name}",
                                function.location,
                            )
                        resource_functions.add(function.name)
                        if function.kind == "constructor":
                            constructors += 1
                            if constructors > 1:
                                raise WitError(
                                    f"resource {name!r} has multiple constructors",
                                    function.location,
                                )
                        self._validate_function(
                            interface_id,
                            function,
                            resource=named if named.name == name else None,
                        )

    def _validate_type_definition(
        self,
        interface_id: InterfaceId,
        definition: TypeDef,
    ) -> None:
        if definition.kind == "record":
            seen: set[str] = set()
            for field in definition.fields:
                if field.name in seen:
                    raise WitError(
                        f"duplicate record field {field.name!r} in {definition.name!r}",
                        field.location,
                    )
                seen.add(field.name)
                self._validate_type_expr(interface_id, field.type, field.location)
        elif definition.kind == "variant":
            seen: set[str] = set()
            for case in definition.cases:
                if case.name in seen:
                    raise WitError(
                        f"duplicate variant case {case.name!r} in {definition.name!r}",
                        case.location,
                    )
                seen.add(case.name)
                if case.payload is not None:
                    self._validate_type_expr(interface_id, case.payload, case.location)
        elif definition.kind == "enum":
            seen: set[str] = set()
            for case in definition.cases:
                if case.name in seen:
                    raise WitError(
                        f"duplicate enum case {case.name!r} in {definition.name!r}",
                        case.location,
                    )
                seen.add(case.name)
        elif definition.kind == "flags":
            seen: set[str] = set()
            for flag in definition.flags:
                if flag in seen:
                    raise WitError(
                        f"duplicate flag {flag!r} in {definition.name!r}",
                        definition.location,
                    )
                seen.add(flag)
        elif definition.kind == "alias":
            if definition.target is None:
                raise WitError("alias is missing its target", definition.location)
            self._validate_type_expr(interface_id, definition.target, definition.location)
        elif definition.kind == "resource":
            if not definition.name:
                raise WitError("resource is missing its name", definition.location)
        else:
            raise WitError(
                f"unsupported type declaration {definition.kind!r}",
                definition.location,
            )

    def _validate_alias_chain(self, named: NamedType) -> None:
        seen: set[str] = set()
        current = named
        while current.definition.kind == "alias":
            if current.id in seen:
                raise WitError(
                    f"cyclic alias chain at {current.id}",
                    current.definition.location,
                )
            seen.add(current.id)
            target = current.definition.target
            if target is None or target.kind != "named" or not target.name:
                return
            current = self.lookup_type(
                current.interface,
                target.name,
                current.definition.location,
            )

    def resource_for(self, named: NamedType) -> NamedType | None:
        seen: set[str] = set()
        current = named
        while current.definition.kind == "alias":
            if current.id in seen:
                raise WitError(
                    f"cyclic alias chain at {current.id}",
                    current.definition.location,
                )
            seen.add(current.id)
            target = current.definition.target
            if target is None or target.kind != "named" or not target.name:
                return None
            current = self.lookup_type(
                current.interface,
                target.name,
                current.definition.location,
            )
        return current if current.definition.kind == "resource" else None

    def resolve_world(self, world_or_name: WorldId | str) -> ResolvedWorld:
        if isinstance(world_or_name, WorldId):
            world_id = world_or_name
        else:
            matches = [
                candidate
                for candidate in self.worlds
                if (
                    str(candidate) == world_or_name
                    or candidate.component_id == world_or_name
                    or candidate.name == world_or_name
                )
            ]
            if len(matches) != 1:
                raise WitError(
                    f"world selector {world_or_name!r} matched {len(matches)} worlds"
                )
            world_id = matches[0]
        cached = self._world_cache.get(world_id)
        if cached is not None:
            return cached
        world = self.worlds.get(world_id)
        if world is None:
            raise WitError(f"unknown world {world_id}")
        if world_id in self._world_stack:
            chain = " -> ".join(str(item) for item in (*self._world_stack, world_id))
            raise WitError(f"cyclic world include: {chain}", world.location)
        self._world_stack.append(world_id)
        try:
            imports = self._resolve_world_items(world, world.imports, "import")
            exports = self._resolve_world_items(world, world.exports, "export")
            for include in world.includes:
                target = self._world_lookup(
                    include.target,
                    include.location,
                    world.package,
                )
                included = self.resolve_world(target)
                imports = _merge_world_items(
                    imports,
                    included.imports,
                    include.location,
                    direction="import",
                )
                exports = _merge_world_items(
                    exports,
                    included.exports,
                    include.location,
                    direction="export",
                )
            resolved = ResolvedWorld(
                world,
                tuple(sorted(imports, key=_world_item_key)),
                tuple(sorted(exports, key=_world_item_key)),
            )
            self._world_cache[world_id] = resolved
            return resolved
        finally:
            self._world_stack.pop()

    def _resolve_world_items(
        self,
        world: WorldDecl,
        items: list[WorldInterfaceItem | WorldFunctionItem],
        direction: str,
    ) -> list[ResolvedWorldItem]:
        resolved: list[ResolvedWorldItem] = []
        seen: set[str] = set()
        for item in items:
            if isinstance(item, WorldFunctionItem):
                key = f"function:{item.name}"
                if key in seen:
                    raise WitError(
                        f"duplicate {direction} function {item.name!r}",
                        item.location,
                    )
                seen.add(key)
                for param in item.function.params:
                    if any(
                        expr.kind == "named"
                        for expr in walk_type(param.type)
                    ):
                        raise WitError(
                            "world-level function types must be built-in; "
                            "declare the function in an interface",
                            param.location,
                        )
                if item.function.result is not None and any(
                    expr.kind == "named"
                    for expr in walk_type(item.function.result)
                ):
                    raise WitError(
                        "world-level function types must be built-in; "
                        "declare the function in an interface",
                        item.location,
                    )
                resolved.append(
                    ResolvedWorldItem(
                        "function",
                        item.name,
                        function=item.function,
                    )
                )
                continue
            interface_id = self._interface_lookup(
                item.target,
                world.package,
                item.location,
            )
            if interface_id not in self.interfaces:
                raise WitError(
                    f"{direction} references unknown interface {interface_id}",
                    item.location,
                )
            key = f"interface:{interface_id}"
            if key in seen:
                raise WitError(
                    f"duplicate {direction} interface {interface_id}",
                    item.location,
                )
            seen.add(key)
            resolved.append(
                ResolvedWorldItem(
                    "interface",
                    interface_id.name,
                    interface=interface_id,
                )
            )
        return resolved


def _world_item_key(item: ResolvedWorldItem) -> tuple[str, str]:
    return (
        str(item.interface) if item.interface is not None else "",
        item.name,
    )


def _merge_world_items(
    current: list[ResolvedWorldItem],
    included: tuple[ResolvedWorldItem, ...],
    location: Location,
    *,
    direction: str,
) -> list[ResolvedWorldItem]:
    seen = {
        str(item.interface) if item.interface is not None else f"function:{item.name}"
        for item in current
    }
    result = list(current)
    for item in included:
        key = str(item.interface) if item.interface is not None else f"function:{item.name}"
        if key in seen:
            raise WitError(
                f"world include duplicates {direction} {key}",
                location,
            )
        seen.add(key)
        result.append(item)
    return result


def load_registry(root: Path) -> Registry:
    return Registry.from_directory(root)
