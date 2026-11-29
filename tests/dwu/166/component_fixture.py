"""Generate typed component imports from the same WIT used by Keel bindings."""

import json

from p2_host.contract import contracts, result_type
from wit_bindgen.model import InterfaceId
from itertools import count


class WitImports:
    def __init__(self):
        self.registry, self.imports, _, _, _ = contracts()
        self.names = {}
        self.exports = {}
        self.sections = {}
        self.ids = count()
        self.locals = {}

    def _new(self):
        return f"$wat{next(self.ids)}"

    def ref(self, module, name):
        return self.names[module, name]

    def _interface(self, module):
        if module not in self.sections:
            self.sections[module] = []
            self.exports[module] = self._new()
        return self.sections[module]

    def _add_type(self, module, named):
        section = self._interface(module)
        key = (module, named.name)
        if key in self.names:
            return self.names[key]
        local = self._new()
        outer = self._new()
        declared_in = named.interface.component_id
        definition = named.definition

        def nested(expr):
            return self._expression(named.interface, expr)

        if declared_in != module:
            bound = f"(eq {self._add_type(declared_in, named)})"
        elif definition.kind == "resource":
            bound = "(sub resource)"
        else:
            if definition.kind == "alias":
                target = self._expression(named.interface, definition.target, resource=self.registry.resource_for(named) is not None)
            elif definition.kind in ("flags", "enum"):
                names = definition.flags if definition.kind == "flags" else [case.name for case in definition.cases]
                target = f"({definition.kind} {' '.join(map(json.dumps, names))})"
            elif definition.kind == "variant":
                cases = [
                    f"(case {json.dumps(case.name)}{'' if case.payload is None else ' ' + nested(case.payload)})"
                    for case in definition.cases
                ]
                target = f"(variant {' '.join(cases)})"
            elif definition.kind == "record":
                fields = [f'(field "{field.name}" {nested(field.type)})' for field in definition.fields]
                target = f"(record {' '.join(fields)})"
            else:
                raise AssertionError(definition.kind)
            if not target.startswith("$"):
                fresh = self._new()
                section.append(f"(type {fresh} {target})")
                target = fresh
            bound = f"(eq {target})"
        section.append(f'(export "{named.name}" (type {local} {bound}))')
        self.names[key] = outer
        self.locals[key] = local
        return outer

    def _expression(self, interface, expr, *, resource=False):
        if expr.kind == "primitive":
            return expr.name
        if expr.kind == "named":
            module = interface.component_id
            named = self.registry.lookup_type(interface, expr.name)
            self._add_type(module, named)
            local = self.locals[module, named.name]
            if self.registry.resource_for(named) is not None and not resource:
                return f"(own {local})"
            return local
        if expr.kind in ("own", "borrow"):
            return f"({expr.kind} {self._expression(interface, expr.args[0], resource=True)})"
        if expr.kind == "result":
            ok = "" if not expr.args or expr.args[0].kind == "unit" else f" {self._expression(interface, expr.args[0])}"
            error = "" if len(expr.args) < 2 or expr.args[1].kind == "unit" else f" (error {self._expression(interface, expr.args[1])})"
            return f"(result{ok}{error})"
        args = " ".join(self._expression(interface, child) for child in expr.args)
        return f"({expr.kind} {args})"

    def build(self, selections):
        dependencies = {}

        def record_dependencies(interface):
            module = interface.component_id
            if module not in dependencies:
                dependencies[module] = [record_dependencies(dep) for dep in self.registry.dependencies(interface)]
            return module

        for module, operations in selections.items():
            record_dependencies(InterfaceId.parse(module))
            if operations is None:
                operations = self.imports.get(module, {})
            for operation in operations:
                plan = self.imports[module][operation]
                interface = plan.interface
                section = self._interface(module)
                params = [f'(param "{p.name}" {self._expression(interface, p.wit_type)})' for p in plan.params]
                expr = result_type(plan)
                result = "" if expr is None else f"(result {self._expression(interface, expr)})"
                section.append(f'(export "{operation}" (func {" ".join(params)} {result}))')
                self.names[module, operation] = self._new()

        emitted = set()
        wat = []

        def emit(module):
            if module in emitted or module not in self.sections:
                return
            for dep in dependencies[module]:
                emit(dep)
            ident = self.exports[module]
            fields = "\n".join(self.sections[module])
            wat.append(f'(import "{module}" (instance {ident}\n{fields}\n))')
            for (owner, name), outer in self.names.items():
                if owner == module:
                    kind = "type" if (module, name) in self.locals else "func"
                    wat.append(f'(alias export {ident} "{name}" ({kind} {outer}))')
            emitted.add(module)

        for module in self.sections:
            emit(module)
        return "\n".join(wat)
