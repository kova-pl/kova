"""Wasmtime Component Model linker for the pinned WASI Preview 2 worlds."""

from contextlib import ExitStack, contextmanager
from threading import Lock

import wasmtime
from wasmtime import _ffi
from wasmtime import component as wasm

from .cli import CliExit
from .contract import TypeExpr, contracts, result_type
from .core import Cancelled, Case, Handle, Trap
from .imports import bind_imports


def expected_type(registry, interface, expr):
    if expr is None or expr.kind == "unit":
        return None
    if expr.kind == "named":
        named = registry.lookup_type(interface, expr.name)
        definition = named.definition

        def nested(child):
            return expected_type(registry, named.interface, child)

        kind = definition.kind
        if kind == "alias":
            return nested(definition.target)
        if kind == "resource":
            return ("own", named.name)
        if kind == "record":
            return (kind, tuple((field.name, nested(field.type)) for field in definition.fields))
        if kind == "variant":
            return (kind, tuple((case.name, nested(case.payload)) for case in definition.cases))
        if kind == "enum":
            return (kind, tuple(case.name for case in definition.cases))
        if kind == "flags":
            return (kind, definition.flags)
    if expr.kind == "primitive":
        return (expr.name,)
    args = tuple(expected_type(registry, interface, child) for child in expr.args)
    if expr.kind in ("own", "borrow"):
        return (expr.kind, args[0][1])
    if expr.kind == "result":
        return ("result", *(args + (None,) * (2 - len(args))))
    return (expr.kind, *args)


def actual_type(ty, resource_types):
    if ty is None:
        return None
    if isinstance(ty, (wasm.OwnType, wasm.BorrowType)):
        for kind, resource in resource_types.items():
            if ty.ty == resource:
                return ("own" if isinstance(ty, wasm.OwnType) else "borrow", kind)
        raise Trap("unrecognized-resource-type")
    if isinstance(ty, wasm.ListType):
        return ("list", actual_type(ty.element, resource_types))
    if isinstance(ty, wasm.TupleType):
        return ("tuple", *(actual_type(item, resource_types) for item in ty.elements))
    if isinstance(ty, wasm.RecordType):
        return ("record", tuple((name, actual_type(item, resource_types)) for name, item in ty.fields))
    if isinstance(ty, wasm.VariantType):
        return ("variant", tuple((name, actual_type(item, resource_types)) for name, item in ty.cases))
    if isinstance(ty, wasm.OptionType):
        return ("option", actual_type(ty.payload, resource_types))
    if isinstance(ty, wasm.ResultType):
        return ("result", actual_type(ty.ok, resource_types), actual_type(ty.err, resource_types))
    if isinstance(ty, wasm.FlagsType):
        return ("flags", tuple(ty.names))
    if isinstance(ty, wasm.EnumType):
        return ("enum", tuple(ty.names))
    return (type(ty).__name__.lower(),)


def check_signature(registry, plan, signature, resource_types):
    def expected(expr):
        return expected_type(registry, plan.interface, expr)

    params = signature.params
    if tuple((name, actual_type(ty, resource_types)) for name, ty in params) != tuple(
        (param.name, expected(param.wit_type)) for param in plan.params
    ) or actual_type(signature.result, resource_types) != expected(result_type(plan)):
        raise Trap(f"invalid-wit-signature:{plan.wit_id}")


class Values:
    """Translate the host's explicit sum types and owned resources."""

    def __init__(self, host, resource_ids):
        self.table = host.resources
        self.ids = resource_ids
        self.kinds = {value: key for key, value in self.ids.items()}

    def lower(self, ty, value):
        if isinstance(value, Handle):
            self.table.get(value)
            return wasm.ResourceHost.own(value.rep, self.ids[value.kind])
        if isinstance(ty, wasm.RecordType):
            record = wasm.Record()
            for name, field in ty.fields:
                setattr(record, name, self.lower(field, value[name]))
            return record
        if isinstance(ty, wasm.TupleType):
            return tuple(self.lower(field, item) for field, item in zip(ty.elements, value))
        if isinstance(ty, wasm.ListType) and not isinstance(value, bytes):
            return [self.lower(ty.element, item) for item in value]
        if isinstance(ty, (wasm.ResultType, wasm.OptionType, wasm.VariantType)):
            if isinstance(ty, wasm.OptionType):
                value = Case("none") if value is None else Case("some", value)
            # These helpers describe the Python value representation used
            # by the pinned Wasmtime Python package.
            payload = self.lower(dict(ty._cases())[value.tag], value.value)
            return wasm.Variant(value.tag, payload) if ty._tagged() else payload
        return value

    def lift(self, store, ty, value):
        if isinstance(ty, (wasm.OwnType, wasm.BorrowType)):
            with value, value.to_host(store) as resource:
                kind = self.kinds.get(resource.type)
                return self.table.from_rep(resource.rep, kind)
        if isinstance(ty, wasm.RecordType):
            return {name: self.lift(store, field, getattr(value, name)) for name, field in ty.fields}
        if isinstance(ty, wasm.ListType) and not isinstance(value, bytes):
            return [self.lift(store, ty.element, item) for item in value]
        if isinstance(ty, wasm.TupleType):
            return tuple(self.lift(store, field, item) for field, item in zip(ty.elements, value))
        if isinstance(ty, (wasm.ResultType, wasm.OptionType, wasm.VariantType)):
            cases = dict(ty._cases())
            if ty._tagged():
                tag, payload = value.tag, value.payload
            else:
                payload = value
                # In an untagged union Wasmtime selects the arm by Python type.
                for tag, field in cases.items():
                    if field is None:
                        if value is None:
                            break
                    else:
                        classes = set()
                        field.add_classes(classes)
                        classes.discard(object)
                        if type(value) in classes:
                            break
                else:
                    raise Trap("invalid-wit-value")
            payload = self.lift(store, cases[tag], payload)
            return payload if isinstance(ty, wasm.OptionType) else Case(tag, payload)
        return value


class Component:
    """One store and host state. Invoke exports serially on its owning thread."""

    def __init__(self, host, store):
        self.host = host
        self.store = store
        self.registry, self.imports, self.exports, self.types, self.ids = contracts()
        self.values = Values(host, self.ids)
        self.callbacks = bind_imports(host)
        self.failure = None

    def _callback(self, action):
        def call(*args):
            try:
                return action(*args)
            except Exception as failure:
                # Keep application exceptions local to this store.
                self.failure = failure
                raise wasmtime.WasmtimeError(str(failure)) from None

        return call

    def _enter(self, action, *args):
        self.failure = None
        try:
            return action(*args)
        except (wasmtime.WasmtimeError, wasmtime.Trap):
            if self.failure is not None:
                raise self.failure from None
            if self.host.wakeup.cancelled:
                raise Cancelled() from None
            raise
        finally:
            self.failure = None

    def link(self, linker, compiled, engine):
        interfaces = {}
        declared_resources = {}
        for module, item in compiled.type.imports(engine).items():
            ty = item.ty
            if module not in self.types or not isinstance(ty, wasm.ComponentInstanceType):
                raise Trap(f"unknown-wit-import:{module}")
            interfaces[module] = {name: item.ty for name, item in ty.exports(engine).items()}
            for name, ty in interfaces[module].items():
                if isinstance(ty, wasm.ResourceType):
                    named = self.types[module].get(name)
                    resource = self.registry.resource_for(named) if named is not None else None
                    if resource is None:
                        raise Trap(f"unknown-wit-resource:{module}#{name}")
                    for kind, existing in declared_resources.items():
                        if (kind == resource.name) != (existing == ty):
                            raise Trap(f"invalid-wit-resource:{module}#{name}")
                    declared_resources[resource.name] = ty

        with linker.root() as root:
            for module, items in interfaces.items():
                with root.add_instance(module) as instance:
                    for name, ty in items.items():
                        if isinstance(ty, wasm.ResourceType):
                            resource = self.registry.resource_for(self.types[module][name])
                            self._link_resource(instance, name, resource.name)
                        elif isinstance(ty, wasm.FuncType):
                            plan = self.imports.get(module, {}).get(name)
                            if plan is None:
                                raise Trap(f"unknown-wit-function:{module}#{name}")
                            check_signature(self.registry, plan, ty, declared_resources)
                            self._link_function(instance, module, name, ty)
                        else:
                            named = self.types[module].get(name)
                            if named is None or not isinstance(ty, wasm.ValType):
                                raise Trap(f"unknown-wit-type:{module}#{name}")
                            expected = expected_type(self.registry, named.interface, TypeExpr.named(named.name))
                            if actual_type(ty, declared_resources) != expected:
                                raise Trap(f"invalid-wit-type:{module}#{name}")

    def _link_resource(self, instance, name, kind):
        def release(_, rep):
            self.host.resources.drop(self.host.resources.from_rep(rep, kind))

        instance.add_resource(name, wasm.ResourceType.host(self.ids[kind]), self._callback(release))

    def _link_function(self, instance, module, name, signature):
        handler = self.callbacks[module][name]
        params = tuple(ty for _, ty in signature.params)
        result = signature.result

        def call(store, *args):
            arguments = [self.values.lift(store, ty, arg) for ty, arg in zip(params, args)]
            return self.values.lower(result, handler(*arguments))

        instance.add_func(name, self._callback(call))

    def _export(self, module, name):
        instance = self.instance
        interface = instance.get_export_index(self.store, module)
        index = None if interface is None else instance.get_export_index(self.store, name, interface)
        function = None if index is None else instance.get_func(self.store, index)
        if function is None:
            raise Trap(f"missing-wit-export:{module}#{name}")
        plan = self.exports[module][name]
        with function.type(self.store) as ty:
            resources = {kind: wasm.ResourceType.host(self.ids[kind]) for kind in self.ids}
            check_signature(self.registry, plan, ty, resources)
            params = tuple(param for _, param in ty.params)
            result = ty.result

        def invoke(*arguments, owned=None):
            args = [self.values.lower(ty, arg) for ty, arg in zip(params, arguments)]
            if owned is None:
                value = self._enter(function, self.store, *args)
            else:
                value = self._invoke_owned(function, args, owned)
            try:
                return self.values.lift(self.store, result, value)
            finally:
                self._enter(function.post_return, self.store)

        return invoke

    def _invoke_owned(self, function, args, owned):
        with ExitStack() as stack:
            staged = []
            copies = []
            try:
                for handle, arg in zip(owned, args, strict=True):
                    resource = stack.enter_context(arg.to_any(self.store))
                    staged.append((handle, resource))
                    # Wasmtime's Python call consumes the wrapper. A second
                    # wrapper for the same store index lets us reclaim it on error.
                    ptr = _ffi.wasmtime_component_resource_any_clone(resource.ptr())
                    copies.append(stack.enter_context(wasm.ResourceAny._from_ptr(ptr)))
                result = self._enter(function, self.store, *copies)
            except BaseException:
                for handle, resource in reversed(staged):
                    try:
                        resource.drop(self.store)
                    except wasmtime.WasmtimeError:
                        # Canonical lowering removes transferred store indices.
                        owned.remove(handle)
                raise
            owned.clear()
            return result

    def run(self):
        """Run the command export and return a component-local exit status."""
        run = self._export("wasi:cli/run@0.2.0", "run")
        try:
            return 0 if run().tag == "ok" else 1
        except CliExit as exit_status:
            return 0 if exit_status.success else 1

    def handle(self, listener, port, request):
        def resolve():
            return self._export("wasi:http/incoming-handler@0.2.0", "handle")

        return self.host.http.incoming_handle(listener, port, request, resolve=resolve)


@contextmanager
def instantiate(host, binary):
    """Link a component binary or component WAT and release its store on exit."""
    with ExitStack() as stack:
        stack.enter_context(host)
        config = wasmtime.Config()
        config.epoch_interruption = True
        engine = stack.enter_context(wasmtime.Engine(config))
        compiled = stack.enter_context(wasm.Component(engine, binary))
        linker = stack.enter_context(wasm.Linker(engine))
        store = stack.enter_context(wasmtime.Store(engine))
        store.set_epoch_deadline(1)
        runtime = Component(host, store)
        runtime.link(linker, compiled, engine)
        lock = Lock()
        active = True

        def interrupt():
            with lock:
                if active:
                    engine.increment_epoch()

        def disarm():
            nonlocal active
            host.wakeup.remove_on_cancel(interrupt)
            with lock:
                active = False

        host.wakeup.on_cancel(interrupt)
        stack.callback(disarm)
        runtime.instance = runtime._enter(linker.instantiate, store, compiled)
        yield runtime
