"""Canonical C ABI lowering plans for resolved WIT worlds."""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import re

from .model import (
    Function,
    InterfaceId,
    TypeExpr,
    WorldId,
    pascal_case,
    snake_case,
)
from .registry import NamedType, Registry, ResolvedWorld, ResolvedWorldItem


PRIMITIVE_C_TYPES = {
    "bool": "uint8_t",
    "u8": "uint8_t",
    "u16": "uint16_t",
    "u32": "uint32_t",
    "u64": "uint64_t",
    "s8": "int8_t",
    "s16": "int16_t",
    "s32": "int32_t",
    "s64": "int64_t",
    "f32": "float",
    "f64": "double",
    "char": "uint32_t",
}

PRIMITIVE_KEEL_TYPES = {
    "bool": "bool",
    "u8": "u8",
    "u16": "u16",
    "u32": "u32",
    "u64": "u64",
    "s8": "i8",
    "s16": "i16",
    "s32": "i32",
    "s64": "i64",
    "f32": "f32",
    "f64": "f64",
    "char": "char",
}

SCALAR_KINDS = frozenset(
    {
        "primitive",
        "enum",
        "flags",
        "handle_own",
        "handle_borrow",
    }
)


@dataclass(frozen=True)
class CType:
    key: str
    name: str
    kind: str
    scalar: bool
    dependencies: tuple[str, ...] = ()

    @property
    def abi_class(self) -> str:
        return "scalar" if self.scalar else "pointer"


@dataclass(frozen=True)
class LoweredParam:
    name: str
    wit_type: TypeExpr
    ctype: CType
    keel_abi_type: str
    ownership: str | None
    c_type: str


@dataclass(frozen=True)
class LoweredOutput:
    role: str
    ctype: CType
    c_name: str


@dataclass(frozen=True)
class FunctionPlan:
    direction: str
    module: str
    interface: InterfaceId | None
    world: WorldId | None
    resource: NamedType | None
    function: Function
    wit_id: str
    c_symbol: str
    params: tuple[LoweredParam, ...]
    outputs: tuple[LoweredOutput, ...]
    return_ctype: CType | None
    result_lowering: dict[str, object] | None

    @property
    def is_constructor(self) -> bool:
        return self.function.kind == "constructor"


@dataclass(frozen=True)
class ResourcePlan:
    named: NamedType
    own_c: str
    borrow_c: str
    own_keel: str
    borrow_keel: str
    drop_symbol: str
    type_id: int


class CTypeRegistry:
    """Registers every reachable C type and canonicalizes its spelling."""

    def __init__(self, registry: Registry, interfaces: tuple[InterfaceId, ...]):
        self.registry = registry
        self.interfaces = interfaces
        self._types: dict[str, CType] = {}
        self._building: set[str] = set()
        self._primitive_types: dict[str, CType] = {}
        for name, c_name in PRIMITIVE_C_TYPES.items():
            ctype = CType(f"primitive:{name}", c_name, "primitive", True)
            self._primitive_types[name] = ctype
            self._types[ctype.key] = ctype
        self._types["string"] = CType("string", "keel_wit_string", "string", False)
        self._types["unit"] = CType("unit", "void", "unit", True)
        self._types["unit_byte"] = CType(
            "unit_byte",
            "uint8_t",
            "primitive",
            True,
        )
        self._types["status"] = CType(
            "status",
            "keel_wit_status",
            "primitive",
            True,
        )

    @staticmethod
    def interface_prefix(interface_id: InterfaceId) -> str:
        version = re.sub(r"[^0-9A-Za-z]+", "_", interface_id.package.version)
        return (
            f"keel_wit_{snake_case(interface_id.package.namespace)}_"
            f"{snake_case(interface_id.package.name)}_"
            f"{snake_case(interface_id.name)}_{version}"
        )

    @staticmethod
    def interface_keel_prefix(interface_id: InterfaceId) -> str:
        return (
            pascal_case(interface_id.package.namespace)
            + pascal_case(interface_id.package.name)
            + pascal_case(interface_id.name)
        )

    @classmethod
    def world_slug(cls, world_id: WorldId) -> str:
        return (
            f"{world_id.package.namespace}-{world_id.package.name}-"
            f"{world_id.name}-{world_id.package.version}"
        )

    @staticmethod
    def _short_hash(value: str) -> str:
        return hashlib.sha256(value.encode("utf-8")).hexdigest()[:10]

    def _synthetic_name(self, kind: str, key: str, hint: str) -> str:
        base = re.sub(r"[^0-9A-Za-z]+", "_", hint).strip("_").lower()
        base = base[:42] or "value"
        return f"keel_wit_{kind}_{base}_{self._short_hash(key)}"

    def _register(self, ctype: CType) -> CType:
        existing = self._types.get(ctype.key)
        if existing is not None:
            return existing
        self._types[ctype.key] = ctype
        return ctype

    def render(
        self,
        expr: TypeExpr,
        interface_id: InterfaceId | None,
        *,
        handle_default: str = "own",
    ) -> CType:
        if expr.kind == "primitive":
            if expr.name == "string":
                return self._types["string"]
            return self._primitive_types[expr.name or ""]
        if expr.kind == "unit":
            return self._types["unit"]
        if expr.kind == "named":
            if interface_id is None:
                raise ValueError(f"cannot resolve named type {expr.render()}")
            named = self.registry.lookup_type(interface_id, expr.name or "")
            if self.registry.resource_for(named) is not None:
                return self.handle(named, handle_default)
            return self.named(named)
        if expr.kind in {"own", "borrow"}:
            if interface_id is None:
                raise ValueError(f"cannot resolve handle type {expr.render()}")
            target = expr.args[0]
            if target.kind != "named" or not target.name:
                raise ValueError(f"{expr.kind} must name a resource")
            named = self.registry.lookup_type(interface_id, target.name)
            return self.handle(named, expr.kind)
        if expr.kind == "list":
            element = self.render(expr.args[0], interface_id)
            key = f"list:{element.key}"
            name = self._synthetic_name("list", key, element.name)
            return self._register(CType(key, name, "list", False, (element.key,)))
        if expr.kind == "option":
            element = self.render(expr.args[0], interface_id)
            key = f"option:{element.key}"
            name = self._synthetic_name("option", key, element.name)
            return self._register(CType(key, name, "option", False, (element.key,)))
        if expr.kind == "result":
            if not expr.args:
                ok = self._types["unit"]
                err = self._types["unit"]
            elif len(expr.args) == 1:
                ok = self.render(expr.args[0], interface_id)
                err = self._types["unit"]
            else:
                ok = self.render(expr.args[0], interface_id)
                err = self.render(expr.args[1], interface_id)
            key = f"result:{ok.key}:{err.key}"
            name = self._synthetic_name(
                "result",
                key,
                f"{ok.name}_{err.name}",
            )
            return self._register(
                CType(key, name, "result", False, (ok.key, err.key))
            )
        if expr.kind == "tuple":
            children = tuple(
                self.render(arg, interface_id) for arg in expr.args
            )
            key = "tuple:" + ":".join(child.key for child in children)
            name = self._synthetic_name(
                "tuple",
                key,
                "_".join(child.name for child in children),
            )
            deps = tuple(child.key for child in children)
            return self._register(CType(key, name, "tuple", False, deps))
        if expr.kind in {"future", "stream"}:
            key = f"{expr.kind}:opaque"
            return self._register(CType(key, "uint32_t", "primitive", True))
        raise ValueError(f"cannot lower WIT type {expr.render()}")

    def named(self, named: NamedType) -> CType:
        key = f"named:{named.id}"
        existing = self._types.get(key)
        if existing is not None:
            return existing
        if key in self._building:
            raise ValueError(f"cyclic C layout at {named.id}")
        self._building.add(key)
        try:
            definition = named.definition
            name = (
                f"{self.interface_prefix(named.interface)}_"
                f"{snake_case(named.name)}"
            )
            dependencies: list[str] = []
            if definition.kind == "record":
                for item in definition.fields:
                    dependencies.append(
                        self.render(item.type, named.interface).key
                    )
            elif definition.kind == "variant":
                for case in definition.cases:
                    if case.payload is not None:
                        dependencies.append(
                            self.render(case.payload, named.interface).key
                        )
            elif definition.kind == "alias":
                if definition.target is None:
                    raise ValueError(f"alias {named.id} has no target")
                dependencies.append(
                    self.render(definition.target, named.interface).key
                )
            scalar = definition.kind in {"enum", "flags"}
            if definition.kind == "alias":
                target = self.render(definition.target, named.interface)  # type: ignore[arg-type]
                scalar = target.scalar
            ctype = CType(
                key,
                name,
                definition.kind,
                scalar,
                tuple(dict.fromkeys(dependencies)),
            )
            self._types[key] = ctype
            return ctype
        finally:
            self._building.discard(key)

    def handle(self, named: NamedType, ownership: str) -> CType:
        if ownership not in {"own", "borrow"}:
            raise ValueError(f"invalid ownership {ownership}")
        resource = self.registry.resource_for(named)
        if resource is None:
            raise ValueError(f"{named.id} is not a resource")
        key = f"handle:{named.id}:{ownership}"
        existing = self._types.get(key)
        if existing is not None:
            return existing
        name = (
            f"{self.interface_prefix(named.interface)}_"
            f"{snake_case(named.name)}_{ownership}"
        )
        dependency = ""
        if named.id != resource.id:
            dependency = f"handle:{resource.id}:{ownership}"
        ctype = CType(
            key,
            name,
            f"handle_{ownership}",
            True,
            (dependency,) if dependency else (),
        )
        self._types[key] = ctype
        return ctype

    def named_ctype(self, named: NamedType) -> CType:
        resource = self.registry.resource_for(named)
        if resource is not None:
            return self.handle(named, "own")
        return self.named(named)

    def all_types(self) -> tuple[CType, ...]:
        return tuple(self._types.values())

    def ordered_types(self) -> tuple[CType, ...]:
        ordered: list[CType] = []
        visiting: set[str] = set()
        visited: set[str] = set()

        def visit(key: str) -> None:
            if key in visited:
                return
            ctype = self._types[key]
            if key in visiting:
                raise ValueError(f"cyclic C type dependency involving {key}")
            visiting.add(key)
            for dependency in ctype.dependencies:
                if dependency:
                    visit(dependency)
            visiting.remove(key)
            visited.add(key)
            ordered.append(ctype)

        for key in sorted(self._types):
            visit(key)
        return tuple(ordered)


def _owning_resource(
    registry: Registry,
    interface_id: InterfaceId,
    expr: TypeExpr,
    *,
    implicit_ownership: str,
) -> tuple[NamedType, str] | None:
    if expr.kind in {"own", "borrow"}:
        target = expr.args[0]
        if target.kind == "named" and target.name:
            named = registry.lookup_type(interface_id, target.name)
            resource = registry.resource_for(named)
            if resource is not None:
                return named, expr.kind
        return None
    if expr.kind == "named" and expr.name:
        named = registry.lookup_type(interface_id, expr.name)
        if registry.resource_for(named) is not None:
            return named, implicit_ownership
    return None


class WorldPlan:
    def __init__(self, registry: Registry, resolved: ResolvedWorld):
        self.registry = registry
        self.resolved = resolved
        import_roots = tuple(
            item.interface
            for item in resolved.imports
            if item.interface is not None
        )
        export_roots = tuple(
            item.interface
            for item in resolved.exports
            if item.interface is not None
        )
        self.import_interfaces = registry.type_closure(import_roots)
        self.export_interfaces = registry.type_closure(export_roots)
        self.all_interfaces = registry.type_closure(
            tuple(dict.fromkeys((*import_roots, *export_roots)))
        )
        self.ctypes = CTypeRegistry(registry, self.all_interfaces)
        self.resources = self._build_resources()
        self.function_plans = self._build_functions()
        self.function_plans = tuple(
            sorted(
                self.function_plans,
                key=lambda item: (
                    0 if item.direction == "import" else 1,
                    item.module,
                    item.wit_id,
                    item.c_symbol,
                ),
            )
        )
        self.import_functions = tuple(
            item for item in self.function_plans if item.direction == "import"
        )
        self.export_functions = tuple(
            item for item in self.function_plans if item.direction == "export"
        )

    @property
    def id(self) -> WorldId:
        return self.resolved.id

    @property
    def slug(self) -> str:
        return CTypeRegistry.world_slug(self.id)

    @property
    def keel_package(self) -> str:
        return "wit." + snake_case(self.slug)

    def _build_resources(self) -> tuple[ResourcePlan, ...]:
        resources: dict[str, ResourcePlan] = {}
        for interface_id in self.all_interfaces:
            for named in self.registry.type_map(interface_id).values():
                resource = self.registry.resource_for(named)
                if resource is None or resource.id != named.id:
                    continue
                if resource.id in resources:
                    continue
                own = self.ctypes.handle(resource, "own")
                borrow = self.ctypes.handle(resource, "borrow")
                prefix = CTypeRegistry.interface_prefix(resource.interface)
                resources[resource.id] = ResourcePlan(
                    named=resource,
                    own_c=own.name,
                    borrow_c=borrow.name,
                    own_keel=(
                        CTypeRegistry.interface_keel_prefix(resource.interface)
                        + pascal_case(resource.name)
                        + "Own"
                    ),
                    borrow_keel=(
                        CTypeRegistry.interface_keel_prefix(resource.interface)
                        + pascal_case(resource.name)
                        + "Borrow"
                    ),
                    drop_symbol=(
                        f"{prefix}_{snake_case(resource.name)}_drop"
                    ),
                    type_id=int(
                        hashlib.sha256(resource.id.encode("utf-8")).hexdigest()[:8],
                        16,
                    ),
                )
        return tuple(sorted(resources.values(), key=lambda item: item.named.id))

    def _build_world_function(
        self,
        item: ResolvedWorldItem,
        direction: str,
    ) -> FunctionPlan:
        assert item.function is not None
        world_component = snake_case(self.id.name)
        c_symbol = (
            f"keel_wit_{direction}_{world_component}_"
            f"{snake_case(item.name)}"
        )
        wit_id = f"{self.id}#{item.name}"
        return self._lower_function(
            direction=direction,
            module=self.id.component_id,
            interface=None,
            world=self.id,
            resource=None,
            function=item.function,
            wit_id=wit_id,
            c_symbol=c_symbol,
        )

    def _build_functions(self) -> list[FunctionPlan]:
        plans: list[FunctionPlan] = []
        for direction, items in (
            ("import", self.resolved.imports),
            ("export", self.resolved.exports),
        ):
            for item in items:
                if item.interface is None:
                    plans.append(self._build_world_function(item, direction))
                    continue
                interface = self.registry.interfaces[item.interface]
                prefix = CTypeRegistry.interface_prefix(item.interface).removeprefix(
                    "keel_wit_"
                )
                for function in interface.functions:
                    c_symbol = (
                        f"keel_wit_{direction}_{prefix}_"
                        f"{snake_case(function.name)}"
                    )
                    plans.append(
                        self._lower_function(
                            direction=direction,
                            module=item.interface.component_id,
                            interface=item.interface,
                            world=None,
                            resource=None,
                            function=function,
                            wit_id=f"{item.interface}#{function.name}",
                            c_symbol=c_symbol,
                        )
                    )
                for named in self.registry._own_type_map(item.interface).values():
                    definition = named.definition
                    if definition.kind != "resource":
                        continue
                    for function in definition.functions:
                        component = self._resource_function_component(named, function)
                        c_symbol = (
                            f"keel_wit_{direction}_{prefix}_"
                            f"{snake_case(component)}"
                        )
                        plans.append(
                            self._lower_function(
                                direction=direction,
                                module=item.interface.component_id,
                                interface=item.interface,
                                world=None,
                                resource=named,
                                function=function,
                                wit_id=f"{item.interface}#{component}",
                                c_symbol=c_symbol,
                            )
                        )
        return plans

    @staticmethod
    def _resource_function_component(
        resource: NamedType,
        function: Function,
    ) -> str:
        if function.kind == "constructor":
            return f"[constructor]{resource.name}"
        if function.kind == "static":
            return f"[static]{resource.name}.{function.name}"
        return f"[method]{resource.name}.{function.name}"

    def _lower_function(
        self,
        *,
        direction: str,
        module: str,
        interface: InterfaceId | None,
        world: WorldId | None,
        resource: NamedType | None,
        function: Function,
        wit_id: str,
        c_symbol: str,
    ) -> FunctionPlan:
        source_interface = interface or (
            resource.interface if resource is not None else None
        )
        params: list[LoweredParam] = []
        if resource is not None and function.kind == "method":
            handle = self.ctypes.handle(resource, "borrow")
            params.append(
                LoweredParam(
                    name="self",
                    wit_type=TypeExpr("borrow", args=(TypeExpr.named(resource.name),)),
                    ctype=handle,
                    keel_abi_type="u32",
                    ownership="borrow",
                    c_type=handle.name,
                )
            )
        for param in function.params:
            ctype = self.ctypes.render(param.type, source_interface)
            ownership = None
            if source_interface is not None:
                resolved = _owning_resource(
                    self.registry,
                    source_interface,
                    param.type,
                    implicit_ownership="own",
                )
                if resolved is not None:
                    ownership = resolved[1]
            params.append(
                LoweredParam(
                    name=param.name,
                    wit_type=param.type,
                    ctype=ctype,
                    keel_abi_type=(
                        self._keel_abi_scalar(param.type, source_interface)
                        if ctype.scalar
                        else "*mut u8"
                    ),
                    ownership=ownership,
                    c_type=ctype.name,
                )
            )

        outputs: list[LoweredOutput] = []
        return_ctype: CType | None = None
        result_lowering: dict[str, object] | None = None
        if function.kind == "constructor":
            assert resource is not None
            return_ctype = self.ctypes.handle(resource, "own")
            result_lowering = {
                "abi": "direct-handle",
                "ownership": "own",
                "resource": resource.id,
            }
        else:
            return_ctype = self.ctypes._types["status"]
            if function.result is None:
                result_lowering = {
                    "abi": "status",
                    "ok": None,
                    "err": None,
                }
            elif function.result.kind == "result":
                if not function.result.args:
                    ok_expr = TypeExpr.unit()
                    err_expr = TypeExpr.unit()
                elif len(function.result.args) == 1:
                    ok_expr = function.result.args[0]
                    err_expr = TypeExpr.unit()
                else:
                    ok_expr = function.result.args[0]
                    err_expr = function.result.args[1]
                ok_type = self._render_result_part(ok_expr, source_interface)
                err_type = self._render_result_part(err_expr, source_interface)
                if ok_type.kind != "unit":
                    outputs.append(
                        LoweredOutput("out_ok", ok_type, "out_ok")
                    )
                if err_type.kind != "unit":
                    outputs.append(
                        LoweredOutput("out_err", err_type, "out_err")
                    )
                result_lowering = {
                    "abi": "status",
                    "status": {
                        "c_type": "keel_wit_status",
                        "ok": "KEEL_WIT_STATUS_OK",
                        "err": "KEEL_WIT_STATUS_ERR",
                    },
                    "ok": {
                        **self._result_part_descriptor(
                            ok_expr,
                            ok_type,
                            source_interface,
                        ),
                    },
                    "err": {
                        **self._result_part_descriptor(
                            err_expr,
                            err_type,
                            source_interface,
                        ),
                    },
                }
            else:
                value_type = self._render_result_part(
                    function.result,
                    source_interface,
                )
                if value_type.kind != "unit":
                    outputs.append(
                        LoweredOutput("out_value", value_type, "out_value")
                    )
                result_lowering = {
                    "abi": "status",
                    "value": self._result_part_descriptor(
                        function.result,
                        value_type,
                        source_interface,
                    ),
                }
        return FunctionPlan(
            direction,
            module,
            interface,
            world,
            resource,
            function,
            wit_id,
            c_symbol,
            tuple(params),
            tuple(outputs),
            return_ctype,
            result_lowering,
        )

    def _render_result_part(
        self,
        expr: TypeExpr,
        interface: InterfaceId | None,
    ) -> CType:
        return self.ctypes.render(expr, interface)

    def _result_part_descriptor(
        self,
        expr: TypeExpr,
        ctype: CType,
        interface: InterfaceId | None,
    ) -> dict[str, object]:
        ownership = None
        resource_id = None
        if interface is not None:
            resolved = _owning_resource(
                self.registry,
                interface,
                expr,
                implicit_ownership="own",
            )
            if resolved is not None:
                named, ownership = resolved
                resource = self.registry.resource_for(named)
                if resource is not None:
                    resource_id = resource.id
        return {
            "wit": expr.render(),
            "c_type": ctype.name,
            "present": ctype.kind != "unit",
            "ownership": ownership,
            "resource": resource_id,
        }

    def _keel_abi_scalar(
        self,
        expr: TypeExpr,
        interface: InterfaceId | None,
    ) -> str:
        if expr.kind == "primitive":
            if expr.name == "string":
                return "*mut u8"
            return PRIMITIVE_KEEL_TYPES[expr.name or ""]
        if expr.kind in {"own", "borrow"}:
            return "u32"
        if expr.kind == "named":
            if interface is None:
                return "u32"
            named = self.registry.lookup_type(interface, expr.name or "")
            if self.registry.resource_for(named) is not None:
                return "u32"
            definition = named.definition
            if definition.kind == "alias":
                assert definition.target is not None
                return self._keel_abi_scalar(definition.target, named.interface)
            if definition.kind == "enum":
                return "u8"
        return "u32"

    def keel_type(self, expr: TypeExpr, interface: InterfaceId | None) -> str:
        if expr.kind == "primitive":
            if expr.name == "string":
                return "String"
            return PRIMITIVE_KEEL_TYPES[expr.name or ""]
        if expr.kind == "unit":
            return "void"
        if expr.kind == "named":
            if interface is None:
                return "u32"
            named = self.registry.lookup_type(interface, expr.name or "")
            if self.registry.resource_for(named) is not None:
                return self._keel_handle_name(named, "own")
            return self._keel_named_name(named)
        if expr.kind in {"own", "borrow"}:
            if interface is None:
                return "u32"
            target = expr.args[0]
            if target.kind != "named" or not target.name:
                return "u32"
            named = self.registry.lookup_type(interface, target.name)
            return self._keel_handle_name(named, expr.kind)
        if expr.kind == "list":
            return f"[]{self.keel_type(expr.args[0], interface)}"
        if expr.kind == "option":
            return f"Option[{self.keel_type(expr.args[0], interface)}]"
        if expr.kind == "result":
            if not expr.args:
                return "Result[void, void]"
            if len(expr.args) == 1:
                return f"Result[{self.keel_type(expr.args[0], interface)}, void]"
            return (
                f"Result[{self.keel_type(expr.args[0], interface)}, "
                f"{self.keel_type(expr.args[1], interface)}]"
            )
        if expr.kind == "tuple":
            values = ", ".join(self.keel_type(arg, interface) for arg in expr.args)
            return f"({values})"
        if expr.kind in {"future", "stream"}:
            return "u32"
        return "u32"

    def _keel_named_name(self, named: NamedType) -> str:
        return (
            CTypeRegistry.interface_keel_prefix(named.interface)
            + pascal_case(named.name)
        )

    def _keel_handle_name(self, named: NamedType, ownership: str) -> str:
        suffix = "Own" if ownership == "own" else "Borrow"
        return self._keel_named_name(named) + suffix

    def keel_high_level_signature(self, plan: FunctionPlan) -> str:
        if plan.interface is None:
            context = None
        else:
            context = plan.interface
        params: list[str] = []
        if plan.resource is not None and plan.function.kind == "method":
            params.append(
                f"self: {self._keel_handle_name(plan.resource, 'borrow')}"
            )
        params.extend(
            f"{snake_case(param.name)}: {self.keel_type(param.wit_type, context)}"
            for param in plan.params
            if not (
                plan.resource is not None
                and plan.function.kind == "method"
                and param.name == "self"
            )
        )
        if plan.function.kind == "constructor" and plan.resource is not None:
            result = self._keel_handle_name(plan.resource, "own")
        elif plan.function.result is None:
            result = "void"
        else:
            result = self.keel_type(plan.function.result, context)
        name = snake_case(plan.function.name)
        return f"fn {name}({', '.join(params)}) -> {result}"

    def resource_aliases(self) -> tuple[tuple[NamedType, NamedType], ...]:
        aliases: list[tuple[NamedType, NamedType]] = []
        for interface_id in self.all_interfaces:
            for named in self.registry.type_map(interface_id).values():
                resource = self.registry.resource_for(named)
                if resource is None or resource.id == named.id:
                    continue
                aliases.append((named, resource))
        return tuple(
            sorted(
                {(alias.id, resource.id): (alias, resource) for alias, resource in aliases}.values(),
                key=lambda item: item[0].id,
            )
        )
