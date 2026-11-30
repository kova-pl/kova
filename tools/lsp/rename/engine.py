"""Workspace binding resolution and validation of proposed rename edits."""

from collections import defaultdict
from dataclasses import replace
from functools import lru_cache
import os
from pathlib import Path
import stat

from source import InvalidParams, Source, identifier, lex
from syntax import Binding, Scope, Syntax


EXTENSIONS = {".keel", ".kovar"}
REPO_ROOT = Path(__file__).resolve().parents[3]
TYPE_KINDS = {"struct", "enum", "trait"}
TYPE_REFERENCES = TYPE_KINDS | {"type", "generic", "module"}
CONST_REFERENCES = {"const", "const_generic", "module"}
INTEGER_TYPES = set("i8 i16 i32 i64 i128 isize u8 u16 u32 u64 u128 usize".split())
FLOAT_TYPES = {"f32", "f64"}
BUILTIN_TYPES = {"bool", "byte", "char", "String", "str", "void", "never"} | INTEGER_TYPES | FLOAT_TYPES
# Keep the receiver types and arities in sync with primitive dispatch in checker.cpp.
PRIMITIVE_METHODS = {
    "len": ({"String"}, 0, "i64"),
    "to_str": (INTEGER_TYPES | FLOAT_TYPES, 0, "String"),
    "total_cmp": (FLOAT_TYPES, 1, "i64"),
    **dict.fromkeys(("wrapping_add", "wrapping_sub", "wrapping_mul",
                     "saturating_add", "saturating_sub", "saturating_mul",
                     "overflowing_add", "overflowing_sub", "overflowing_mul"), (INTEGER_TYPES, 1, "Self")),
    # The index does not infer the Option result of checked arithmetic.
    **dict.fromkeys(("checked_add", "checked_sub", "checked_mul"), (INTEGER_TYPES, 1, None)),
}


class Workspace:
    def __init__(self, roots, overlays):
        self.roots = tuple(sorted(roots))
        self.sources = dict(overlays)
        self.aliases = {}
        self.project_root = lru_cache(maxsize=None)(self.project_root)
        self.has_x_dependency = lru_cache(maxsize=None)(self.has_x_dependency)
        for root in self.roots:
            for directory, folders, files in os.walk(root, onerror=self.walk_error):
                folders[:] = sorted(folder for folder in folders if folder != ".git")
                for filename in sorted(files):
                    path = Path(directory, filename)
                    if path.suffix in EXTENSIONS:
                        self.load(path)

    @staticmethod
    def walk_error(error):
        raise InvalidParams(f"cannot scan workspace: {error.filename}") from error

    def load(self, path):
        real = path.resolve()
        if path != real:
            self.aliases[path] = real
        if real not in self.sources and real.is_file():
            try:
                self.sources[real] = Source(real.read_bytes().decode("utf-8"))
            except (OSError, UnicodeError) as error:
                raise InvalidParams(f"cannot read source: {real}") from error
        return real if real in self.sources else None

    def require_writable(self, path):
        path = path.resolve()
        if not any(path.is_relative_to(root) for root in self.roots):
            raise InvalidParams(f"rename would edit a file outside the workspace: {path}")
        if path.is_relative_to(REPO_ROOT / "std") or path.is_relative_to(REPO_ROOT / "x"):
            raise InvalidParams(f"rename would edit a bundled library: {path}")
        existing = path
        while not existing.exists() and existing != existing.parent:
            existing = existing.parent
        try:
            writable = existing.stat().st_mode & (stat.S_IWUSR | stat.S_IWGRP | stat.S_IWOTH)
            if not writable or not os.access(existing, os.W_OK) or (path.exists() and not path.is_file()):
                raise InvalidParams(f"rename would edit a read-only path: {path}")
        except OSError as error:
            raise InvalidParams(f"cannot verify edit path: {path}") from error

    @staticmethod
    def project_root(directory):
        return next((parent for parent in (directory, *directory.parents)
                     if (parent / "keel.mod").is_file()), None)

    @staticmethod
    def has_x_dependency(project):
        manifest = project / "keel.mod"
        try:
            words = [token.word for token in lex(manifest.read_text(encoding="utf-8"))
                     if token.kind != "newline"]
        except (OSError, UnicodeError) as error:
            raise InvalidParams(f"cannot read project manifest: {manifest}") from error
        # Match direct keys of the dependency maps, ignoring nested data and literals.
        groups = []
        for i, word in enumerate(words):
            if len(groups) == 2 and word == "x" and words[i - 1] in ("{", ",") and words[i + 1:i + 2] == [":"]:
                group = groups[-1]
                field = group - (3 if words[group - 1] == "." else 2)
                if (field >= 0 and words[groups[0]] == words[group] == "{" and words[field + 1] == ":"
                        and words[field] in ("deps", "dev_deps", "build_deps")):
                    return True
            if word in ("{", "[", "("):
                groups.append(i)
            elif groups and word == {"{": "}", "[": "]", "(": ")"}[words[groups[-1]]]:
                groups.pop()
        return False

    def import_candidates(self, path, parts, entry_dir, project, stage1):
        # Mirror ModuleLoader::resolve_import_path and Stage-1's resolve_relative_import.
        # Workspace folders define edit boundaries, not compiler search roots.
        relative, leaf = Path(*parts), parts[-1]
        extension_package = parts[0] == "x" and len(parts) > 1
        nested = relative / leaf
        if parts[0] == "std" or extension_package:
            if extension_package and project and self.has_x_dependency(project):
                for extension in (".keel", ".bmeta"):
                    for layout in (relative, nested):
                        yield project / "src" / layout.with_suffix(extension)
            roots = [*path.parents]
            roots.extend((project, *project.parents) if extension_package and project else (Path.cwd(),))
            roots.append(REPO_ROOT)
            layouts = (nested, relative) if extension_package else (nested,)
            for extension in (".keel", ".bmeta"):
                for layout in layouts:
                    yield from (root / layout.with_suffix(extension) for root in roots)
            if not extension_package:
                for extension in (".keel", ".bmeta"):
                    yield from (root / relative.with_suffix(extension) for root in roots)
            return
        candidates = [path.parent / relative, entry_dir / relative, entry_dir / leaf]
        if stage1:
            candidates.extend((path.parent / nested, entry_dir / nested))
        if project:
            source = project / "src"
            candidates.extend((source / relative, source / (nested if stage1 else leaf)))
            if stage1:
                candidates.append(project / ".keel-cache" / relative)
        for extension in (".keel", ".bmeta"):
            yield from (candidate.with_suffix(extension) for candidate in candidates)


class Index:
    def __init__(self, workspace, entries, edits=None, field_edits=None, moves=None):
        self.workspace = workspace
        self.edits = edits or {}
        self.field_edits = field_edits or {}
        self.moves = moves or {}
        self.files = {}
        self.packages = {}
        self.modules = {}
        self.module_files = {}
        self.module_children = defaultdict(dict)
        self.physical_imports = defaultdict(set)
        self.import_targets = {}
        self.import_resolutions = defaultdict(set)
        self.dependencies = defaultdict(set)
        self.exports = defaultdict(lambda: defaultdict(list))
        self.imports = defaultdict(lambda: defaultdict(list))
        self.qualified = defaultdict(dict)
        self.roles = {}
        self.method_contracts = {}
        self.unknown_members = {}
        self.constructing_types = set()
        self.primitives = {name: Binding(None, -1, name, "primitive", Scope()) for name in BUILTIN_TYPES}
        self.reference_type = lru_cache(maxsize=None)(self.reference_type)
        self.declared_type = lru_cache(maxsize=None)(self.declared_type)
        self.value_at = lru_cache(maxsize=None)(self.value_at)
        self.name_at = lru_cache(maxsize=None)(self.name_at)
        self.imported_module = lru_cache(maxsize=None)(self.imported_module)
        self.loaded_dependencies = lru_cache(maxsize=None)(self.loaded_dependencies)
        self.find_file = lru_cache(maxsize=None)(self.find_file)
        self.physical = {self.moves.get(path, path): path for path in workspace.sources}
        self.physical.update(workspace.aliases)
        queue = []
        for path in entries:
            directory = self.moves.get(path, path).parent
            project = workspace.project_root(directory)
            queue.extend((path, directory, project, stage1) for stage1 in (False, True))
        queued = set(queue)
        for path, entry_dir, project, stage1 in queue:
            if path not in self.files:
                self.files[path] = Syntax(path, workspace.sources[path], self.edits.get(path, {}))
            syntax = self.files[path]
            for imp in syntax.imports:
                parts = tuple(syntax.word(i) for i in imp.path)
                actual = self.moves.get(path, path)
                imported = self.find_file(actual, parts, entry_dir, project, stage1)
                if imported is None:
                    continue
                key = path, imp.path[-1]
                self.import_targets.setdefault(key, imported)
                self.import_resolutions[key].add(imported)
                context = imported, entry_dir, project, stage1
                if imported in workspace.sources and context not in queued:
                    queue.append(context)
                    queued.add(context)
        # Load order and filesystem path spelling must not affect symbol identities.
        self.files = dict(sorted(self.files.items()))
        for (path, _), imported in self.import_targets.items():
            if imported in self.files:
                self.dependencies[path].add(imported)
        for syntax in self.files.values():
            self.add_package(syntax)
        for syntax in self.files.values():
            self.add_imports(syntax)
        for syntax in self.files.values():
            self.add_methods(syntax)
        for syntax in self.files.values():
            self.link_trait_methods(syntax)
        for syntax in self.files.values():
            self.resolve_file(syntax)

    def find_file(self, path, parts, entry_dir, project, stage1):
        for candidate in self.workspace.import_candidates(path, parts, entry_dir, project, stage1):
            if candidate in self.physical:
                return self.physical[candidate]
            if candidate.suffix == ".bmeta":
                if candidate.is_file():
                    return candidate.resolve()
                continue
            if not self.moves or candidate.resolve() not in self.moves:
                found = self.workspace.load(candidate)
                if found is not None:
                    # Cache physical aliases as well as canonical source paths.
                    self.physical[candidate] = found
                    self.physical.setdefault(found, found)
                    return found
        return None

    def add_package(self, syntax):
        prefix = ()
        for i in syntax.package:
            previous = self.packages.get(prefix)
            name = syntax.word(i)
            prefix += (name,)
            if prefix not in self.packages:
                self.packages[prefix] = Binding(syntax.path, i, name, "module", Scope())
            module = self.packages[prefix]
            if previous:
                self.module_children[previous.key][name] = module
            self.roles[syntax.path, i, "name"] = module
        if prefix:
            self.modules[syntax.path] = self.packages[prefix]
        else:
            name = self.moves.get(syntax.path, syntax.path).stem
            self.modules[syntax.path] = Binding(syntax.path, -1, name, "module", Scope())
        self.module_files.setdefault(self.modules[syntax.path].key, []).append(syntax.path)
        for declarations in syntax.root.bindings.values():
            for binding in declarations:
                self.exports[self.modules[syntax.path].key][binding.name].append(binding)

    def loaded_dependencies(self, path):
        loaded = {path}
        pending = [path]
        for file in pending:
            imported = self.dependencies[file] - loaded
            loaded.update(imported)
            pending.extend(imported)
        return loaded

    def imported_module(self, module, path):
        linked = self.imported_module(module.linked, path) if module.linked else None
        return replace(module, linked=linked, import_file=path)

    def import_symbols(self, module, name):
        loaded = self.loaded_dependencies(module.import_file) if module.import_file is not None else None
        return [item for item in self.exports[module.key].get(name, ())
                if item.public and (loaded is None or item.path in loaded)]

    def add_imports(self, syntax):
        for imp in syntax.imports:
            parts = tuple(syntax.word(i) for i in imp.path)
            leaf = imp.path[-1]
            path = self.import_targets.get((syntax.path, leaf))
            module = self.modules.get(path)
            if module is None:
                module = Binding(syntax.path, leaf, parts[-1], "external", Scope())
            package = tuple(self.files[path].word(i) for i in self.files[path].package) if path in self.files else ()
            # Imports can name a file through a path shorter than its package name.
            for n, i in enumerate(imp.path, 1):
                prefix = parts[:n]
                positional = len(package) - len(parts) + n
                segment = None
                if positional > 0 and prefix == package[positional - n:positional]:
                    segment = self.packages.get(package[:positional])
                if i == leaf and segment is None:
                    if module.name == parts[-1]:
                        segment = module
                    elif path in self.files:
                        segment = Binding(path, -1, parts[-1], "module", Scope(), linked=module)
                if segment:
                    self.roles[syntax.path, i, "name"] = segment
                    if path and self.moves.get(path, path).stem == parts[n - 1] and i == leaf:
                        self.physical_imports[segment.key].add(path)
            visible_module = self.roles.get((syntax.path, leaf, "name"), module)
            if path in self.files:
                module = self.imported_module(module, path)
                visible_module = self.imported_module(visible_module, path)
            alias = syntax.bind(imp.alias, "alias", syntax.root, linked=module) if imp.alias is not None else None
            if alias:
                self.roles[syntax.path, imp.alias, "name"] = alias
            else:
                self.qualified[syntax.path][parts] = visible_module
                if imp.items is None or any(syntax.word(i) == "self" for i, _ in imp.items):
                    self.imports[syntax.path][parts[-1]].append(visible_module)
            if imp.items is None:
                if alias is None:
                    for name in self.exports[module.key]:
                        self.imports[syntax.path][name].extend(self.import_symbols(module, name))
                continue
            for i, alias_token in imp.items:
                name = syntax.word(i)
                if name == "self":
                    continue
                candidates = self.import_symbols(module, name)
                target = candidates[0] if len(candidates) == 1 else None
                if target:
                    self.roles[syntax.path, i, "name"] = target
                if alias_token is not None:
                    syntax.bind(alias_token, "alias", syntax.root, linked=target)
                else:
                    self.imports[syntax.path][name].append(
                        target or Binding(syntax.path, i, name, "external", Scope()))

    def add_methods(self, syntax):
        for method in syntax.methods:
            owner = self.value_type(self.chain(syntax, method.receiver))
            if owner and owner.kind in TYPE_KINDS | {"primitive", "ref_type"}:
                method.owner = owner
                if owner.members is None:
                    owner.members = Scope()
                owner.members.bindings[method.name].append(method)

    def link_trait_methods(self, syntax):
        for method in syntax.methods:
            if method.trait is None:
                continue
            trait = self.type_of(self.chain(syntax, method.trait))
            if trait and trait.kind == "trait" and trait.members:
                contracts = trait.members.bindings.get(method.name, ())
                if len(contracts) == 1:
                    self.method_contracts[method.key] = contracts[0]

    def rename_key(self, binding):
        return self.method_contracts.get(binding.key, binding).key

    def visible(self, syntax, i, name, kinds=None):
        def matches(binding):
            return kinds is None or self.follow(binding).kind in kinds

        scope = syntax.context[i]
        while scope:
            candidates = [binding for binding in scope.bindings.get(name, ()) if binding.visible <= i and matches(binding)]
            if candidates:
                return max(candidates, key=lambda binding: (binding.visible, binding.token))
            scope = scope.parent
        package = self.modules[syntax.path]
        candidates = {binding for binding in self.exports[package.key].get(name, ()) if matches(binding)}
        if not candidates:
            candidates.update(binding for binding in self.imports[syntax.path].get(name, ()) if matches(binding))
        if not candidates:
            qualified = self.qualified[syntax.path]
            if (name,) in qualified:
                candidates.add(qualified[name,])
            elif syntax.package and name == syntax.word(syntax.package[0]):
                candidates.add(self.packages[name,])
            elif (name,) in self.packages and any(parts[0] == name for parts in qualified):
                candidates.add(self.packages[name,])
        return next(iter(candidates)) if len(candidates) == 1 else None

    @staticmethod
    def follow(binding):
        while binding and binding.linked:
            binding = binding.linked
        return binding

    def primitive_method(self, owner, name, syntax, opening):
        signature = PRIMITIVE_METHODS.get(name)
        if signature is None or opening not in syntax.groups:
            return None
        receiver_types, arity, result = signature
        if owner.name not in receiver_types:
            return None
        closing = syntax.groups[opening]
        if sum(start < end for start, end in syntax.split(opening + 1, closing)) != arity:
            return None
        result_type = owner if result == "Self" else self.primitives.get(result)
        return Binding(syntax.path, opening, name, "builtin_method", syntax.context[opening], result_type=result_type)

    def member(self, receiver, name, path, kinds=None, call_opening=None):
        receiver = self.follow(receiver)
        if receiver is None:
            return None
        if receiver.kind == "module":
            candidates = self.import_symbols(receiver, name)
            if kinds is not None:
                candidates = [binding for binding in candidates if binding.kind in kinds]
            if not candidates:
                return self.module_children[receiver.key].get(name)
            return candidates[0] if len(candidates) == 1 else None
        if kinds is not None:
            return None
        owner = self.value_type(receiver)
        # Built-ins only apply to the receiver as written, before auto-dereference.
        if call_opening is not None and owner and owner.kind == "primitive":
            builtin = self.primitive_method(owner, name, self.files[path], call_opening)
            if builtin:
                return builtin
        while owner:
            if call_opening is not None and owner.kind == "generic":
                syntax = self.files[owner.path]
                traits = [self.follow(self.chain(syntax, bound)) for bound in owner.bounds]
                candidates = {method for trait in traits if trait and trait.kind == "trait" and trait.members
                              for method in trait.members.bindings.get(name, ())}
                return next(iter(candidates)) if len(candidates) == 1 else None
            candidates = owner.members.bindings.get(name, ()) if owner.members else ()
            candidates = [binding for binding in candidates
                          if binding.public or binding.kind == "variant" or binding.path == path
                          or owner.kind == "trait"
                          or self.modules[binding.path] is self.modules[path]]
            if call_opening is None:
                candidates = [binding for binding in candidates if binding.kind != "method"]
            else:
                methods = [binding for binding in candidates if binding.kind == "method"]
                inherent = [binding for binding in methods if binding.trait is None]
                candidates = inherent or methods or candidates
            if candidates or owner.kind != "ref_type":
                return candidates[0] if len(candidates) == 1 else None
            owner = owner.result_type
        return None

    @staticmethod
    def reference_type(inner, name):
        # Declarations and annotations share a member scope for the same reference type.
        return Binding(None, -1, name, "ref_type", Scope(), result_type=inner)

    def chain(self, syntax, start):
        i = syntax.skip_lines(start)
        references = []
        while syntax.word(i) in ("ref", "mut", "own", "move", "dyn", "frozen", "*", "&"):
            if syntax.word(i) == "ref":
                qualifier = syntax.word(syntax.skip_lines(i + 1))
                references.append(f"ref {qualifier}" if qualifier in ("mut", "frozen") else "ref")
            i = syntax.skip_lines(i + 1)
        if syntax.word(i) == "[" and i in syntax.groups:
            return None
        if syntax.word(i) == "(" and i in syntax.groups:
            target = self.chain(syntax, i + 1)
        else:
            while syntax.word(i + 1) in (".", "::") and identifier(syntax.word(syntax.skip_lines(i + 2))):
                i = syntax.skip_lines(i + 2)
            target = self.name_at(syntax, i) or self.primitives.get(syntax.word(i))
        if not references:
            return target
        target = self.value_type(target)
        if target is None:
            return None
        for reference in reversed(references):
            target = self.reference_type(target, reference)
        return target

    def type_of(self, binding):
        value = self.value_type(binding)
        while value and value.kind == "ref_type":
            value = value.result_type
        return value

    def value_type(self, binding):
        binding = self.follow(binding)
        if binding is None or binding in self.constructing_types:
            return None
        if binding.kind in TYPE_KINDS | {"variant", "primitive", "generic", "ref_type"}:
            return binding
        if binding.kind == "builtin_method":
            return binding.result_type
        return self.declared_type(binding)

    def declared_type(self, binding):
        self.constructing_types.add(binding)
        try:
            syntax = self.files[binding.path]
            if binding.annotation:
                start, _ = binding.annotation
                return self.value_type(self.chain(syntax, start))
            if binding.kind == "param" and binding.name == "self" and binding.receiver is not None:
                return self.value_type(self.chain(syntax, binding.receiver))
            if binding.source_field is not None:
                return self.value_type(self.label_at(syntax, binding.source_field)[1])
            if binding.iteration is not None:
                return self.value_type(self.element_at(syntax, *binding.iteration))
            if binding.initializer is not None:
                return self.value_type(self.value_at(syntax, binding.initializer))
            return None
        finally:
            self.constructing_types.remove(binding)

    def element_at(self, syntax, i, component=0):
        value = self.follow(self.value_at(syntax, i))
        if value and value.annotation:
            source = self.files[value.path]
            start, end = value.annotation
            for j in source.top(start, end):
                if source.word(j) == "[" and j in source.groups:
                    if j == start:
                        return self.chain(source, source.next(j))
                    for k, (a, _) in enumerate(source.split(j + 1, source.groups[j])):
                        if k == component:
                            return self.chain(source, a)
        if syntax.word(i) == "]" and i in syntax.groups:
            opening = syntax.groups[i]
            first = syntax.skip_lines(opening + 1)
            if first < i:
                end = syntax.statement(first, i)
                return self.value_at(syntax, syntax.previous(end))
        return None

    def value_at(self, syntax, i):
        word = syntax.word(i)
        if i < 0:
            return None
        kind = syntax.tokens[i].kind
        if kind == "char":
            return self.primitives["char"]
        if kind in ("template", "literal"):
            return self.primitives["String"]
        if word in (")", "]", "}") and i in syntax.groups:
            opening = syntax.groups[i]
            previous = syntax.previous(opening)
            if word == "}":
                if opening in syntax.aggregates:
                    return self.value_at(syntax, syntax.aggregates[opening])
                return self.value_at(syntax, syntax.previous(i))
            base = self.value_at(syntax, previous) if previous == opening - 1 else None
            if word == "]":
                base = self.follow(base)
                if base and base.kind in TYPE_KINDS | {"fn", "method", "type", "variant"}:
                    return base
                return self.element_at(syntax, previous) if base else None
            if base:
                return self.value_type(base)
            value = self.value_at(syntax, syntax.previous(i))
            prefix = syntax.skip_lines(opening + 1)
            while syntax.word(prefix) == "*":
                operand_type = self.value_type(value)
                if not operand_type or operand_type.kind != "ref_type":
                    break
                value = operand_type.result_type
                prefix = syntax.skip_lines(prefix + 1)
            return value
        return self.name_at(syntax, i)

    def name_at(self, syntax, i):
        word = syntax.word(i)
        if i in syntax.ignored or (not identifier(word) and word != "self"):
            return None
        prev = syntax.previous(i)
        inferred = syntax.inferred_variants.get(i)
        if not inferred and syntax.word(prev) == ".":
            left = syntax.word(syntax.previous(prev))
            if left == "return" or left in ("{", ";") and syntax.word(syntax.skip_lines(i + 1)) == "}":
                scope = syntax.context[i]
                while scope and scope not in syntax.return_types:
                    scope = scope.parent
                result = syntax.return_types.get(scope)
                if result is not None:
                    inferred = ("type", result)
        if inferred:
            kind, token = inferred
            base = self.chain(syntax, token) if kind == "type" else self.value_at(syntax, token)
            owner = self.type_of(base)
            return self.member(owner, word, syntax.path) if owner and owner.kind == "enum" else None
        cast_kinds = None
        if i in syntax.cast_types:
            cast_kinds = TYPE_REFERENCES
            if i in syntax.cast_arguments:
                head, position = syntax.cast_arguments[i]
                generic = self.follow(self.name_at(syntax, head))
                if generic is None or generic.const_parameters is None:
                    cast_kinds = TYPE_REFERENCES | CONST_REFERENCES
                elif position in generic.const_parameters:
                    cast_kinds = CONST_REFERENCES
        if syntax.word(prev) in (".", "::"):
            base = syntax.previous(prev)
            receiver = self.value_at(syntax, base)
            if receiver:
                following = i + 1
                if syntax.word(following) == "[" and following in syntax.groups:
                    following = syntax.next(following)
                return self.member(receiver, word, syntax.path, kinds=cast_kinds,
                                   call_opening=following if syntax.word(following) == "(" else None)
            # A dotted import can start with a namespace that has no declaration of its own.
            parts = [word]
            j = i
            while syntax.word(syntax.previous(j)) in (".", "::"):
                j = syntax.previous(syntax.previous(j))
                if not identifier(syntax.word(j)):
                    break
                parts.insert(0, syntax.word(j))
            return self.qualified[syntax.path].get(tuple(parts))
        if cast_kinds is not None:
            return self.visible(syntax, i, word, kinds=cast_kinds)
        if i in syntax.type_tokens:
            binding = self.visible(syntax, i, word, kinds=TYPE_REFERENCES)
            if binding or word in self.primitives:
                return binding
        return self.visible(syntax, i, word)

    def label_at(self, syntax, i):
        opening = syntax.labels[i]
        receiver = self.value_at(syntax, syntax.aggregates[opening])
        name = self.field_edits.get(syntax.path, {}).get(i, syntax.word(i))
        return receiver, self.member(receiver, name, syntax.path)

    def resolve_file(self, syntax):
        for i, word in enumerate(syntax.words):
            key = (syntax.path, i, "name")
            field_key = (syntax.path, i, "field")
            declaration = syntax.declarations.get(i)
            if declaration:
                self.roles[key] = declaration
            if i in syntax.labels:
                receiver, field = self.label_at(syntax, i)
                name = self.field_edits.get(syntax.path, {}).get(i, word)
                if field and field.kind == "field":
                    self.roles[field_key] = field
                elif self.type_of(receiver) is None:
                    self.unknown_members[field_key] = name
                continue
            if declaration or i in syntax.ignored or not identifier(word):
                continue
            binding = self.name_at(syntax, i)
            self.roles[key] = binding
            dot = syntax.previous(i)
            if binding is None and syntax.word(dot) in (".", "::"):
                receiver = self.value_at(syntax, syntax.previous(dot))
                owner = self.type_of(receiver)
                if (owner is None or owner.kind == "generic") and not (receiver and receiver.kind == "module"):
                    self.unknown_members[key] = word

    def conflicts(self, target):
        conflicts = set()

        def collect(bindings):
            group = {item.key for item in bindings.get(target.name, ())}
            if target.key in group:
                conflicts.update(group - {target.key})

        if target.owner and target.owner.path is None:
            collect(target.owner.members.bindings)
        for syntax in self.files.values():
            for scope in syntax.scopes:
                collect(scope.bindings)
            for declaration in syntax.declarations.values():
                if declaration.members is not None:
                    collect(declaration.members.bindings)
            top = defaultdict(list)
            for table in (self.imports[syntax.path], self.exports[self.modules[syntax.path].key], syntax.root.bindings):
                for name, bindings in table.items():
                    top[name].extend(bindings)
            collect(top)
        if target.kind in ("local", "param", "generic", "const_generic"):
            scope = target.scope.parent
            while scope:
                conflicts.update(item.key for item in scope.bindings.get(target.name, ())
                                 if item.visible <= target.token)
                scope = scope.parent
            conflicts.update(item.key for table in (self.imports[target.path], self.exports[self.modules[target.path].key])
                             for item in table.get(target.name, ()))
        return conflicts


class Rename:
    def __init__(self, workspace, path, point):
        self.workspace = workspace
        self.path = path
        source = workspace.load(path)
        if source is None:
            raise InvalidParams("source document is unavailable")
        offset = workspace.sources[path].offset(point)
        self.entries = tuple(sorted(workspace.sources))
        self.before = Index(workspace, self.entries)
        self.syntax = self.before.files[path]
        self.token = self.syntax.token_at(offset)
        self.target = self.before.roles.get((path, self.token, "name"))
        if self.target is None:
            self.target = self.before.roles.get((path, self.token, "field"))
        if self.target and self.target.kind in ("external", "builtin_method"):
            self.target = None

    def prepare(self):
        if self.target is None:
            return None
        try:
            self.workspace.require_writable(self.path)
            self.workspace.require_writable(self.target.path)
            contract = self.before.method_contracts.get(self.target.key)
            if contract:
                self.workspace.require_writable(contract.path)
        except InvalidParams:
            return None
        token = self.syntax.tokens[self.token]
        return {"range": self.syntax.source.span(token), "placeholder": token.word}

    def rename(self, name, allow_file_rename=False):
        if not isinstance(name, str) or not identifier(name) or name in BUILTIN_TYPES:
            raise InvalidParams("newName must be a valid non-reserved identifier")
        if self.target is None:
            raise InvalidParams("position does not identify a renameable symbol")
        self.workspace.require_writable(self.path)
        self.workspace.require_writable(self.target.path)
        if name == self.target.name:
            return {"changes": {}}
        texts = defaultdict(dict)
        names = defaultdict(dict)
        fields = defaultdict(dict)
        target = self.before.rename_key(self.target)
        targets = {}
        for (path, i, role), binding in self.before.roles.items():
            if binding is None or self.before.rename_key(binding) != target:
                continue
            targets[binding.key] = binding
            self.workspace.require_writable(path)
            syntax = self.before.files[path]
            old_word = syntax.word(i)
            if i in syntax.shorthand:
                if role == "field":
                    fields[path][i] = name
                    texts[path][i] = f"{name}: {old_word}"
                else:
                    fields[path][i] = old_word
                    names[path][i] = name
                    texts[path][i] = f"{old_word}: {name}"
            else:
                names[path][i] = name
                texts[path][i] = name
        if self.target.kind in ("field", "variant", "method"):
            owners = set()
            for binding in targets.values():
                owner = binding.owner
                while owner and owner.owner:
                    owner = owner.owner
                if owner:
                    # Primitives and reference types use the implementation's visibility.
                    owners.add(binding if owner.path is None else owner)
            for (path, _, _), word in self.before.unknown_members.items():
                if word in (self.target.name, name) and any(
                        self.before.modules[owner.path] is self.before.modules[path]
                        or owner.public and self.can_see_owner(path, owner) for owner in owners):
                    raise InvalidParams(f"cannot verify member {word!r} in {path}")
        affected_modules = {self.before.modules[binding.path] for binding in targets.values()
                            if binding.public or binding.kind in ("module", "method")}
        for (path, i), resolutions in self.before.import_resolutions.items():
            if len(resolutions) > 1 and (i in names.get(path, {}) or any(
                    self.before.modules.get(candidate) in affected_modules for candidate in resolutions)):
                raise InvalidParams(f"cannot verify rename across an import with multiple targets in {path}")
        moves = self.module_moves(name, allow_file_rename)
        # Re-resolve both edited and unedited occurrences with stable token identities.
        # This catches capture in either direction as well as newly ambiguous imports.
        after = Index(self.workspace, self.entries, names, fields, moves)
        if (self.before.import_targets != after.import_targets
                or self.before.import_resolutions != after.import_resolutions):
            raise InvalidParams(f"newName {name!r} would change a resolved import path")
        renamed = {binding.key: binding for binding in after.roles.values() if binding and binding.key in targets}
        for key, binding in renamed.items():
            if after.rename_key(binding) != target:
                raise InvalidParams(f"newName {name!r} would change a trait method binding")
            if after.conflicts(binding) - self.before.conflicts(targets[key]):
                raise InvalidParams(f"newName {name!r} conflicts with an in-scope declaration or import")
        for role in sorted(self.before.roles.keys() | after.roles.keys()):
            old = self.before.roles.get(role)
            new = after.roles.get(role)
            if (old.key if old else None) != (new.key if new else None):
                raise InvalidParams(f"newName {name!r} would change binding resolution in {role[0]}")
        changes = {}
        for path in sorted(texts, key=Path.as_uri):
            syntax = self.before.files[path]
            changes[path.as_uri()] = [{"range": syntax.source.span(syntax.tokens[i]), "newText": value}
                                      for i, value in sorted(texts[path].items())]
        if not moves:
            return {"changes": changes}
        document_changes = [{"textDocument": {"uri": uri, "version": None}, "edits": edits}
                            for uri, edits in changes.items()]
        document_changes.extend({"kind": "rename", "oldUri": path.as_uri(), "newUri": moves[path].as_uri()}
                                for path in sorted(moves, key=Path.as_uri))
        return {"documentChanges": document_changes}

    def can_see_owner(self, path, owner):
        module = self.before.modules[owner.path]
        visited = set()
        pending = [path]
        while pending:
            file = pending.pop()
            if file in visited:
                continue
            if self.before.modules[file] is module:
                return True
            visited.add(file)
            pending.extend(self.before.dependencies[file])
        return False

    def module_moves(self, name, allowed):
        if self.target.kind != "module":
            return {}
        linked_paths = self.before.physical_imports.get(self.target.key, set())
        paths = linked_paths | {path for path in self.before.module_files.get(self.target.key, ())
                                if path.stem == self.target.name}
        if self.target.token == -1:
            paths.add(self.target.path)
        if paths and not allowed:
            raise InvalidParams("renaming this module requires client support for RenameFile")
        moves = {}
        for path in sorted(paths):
            destination = path.with_name(name + path.suffix)
            self.workspace.require_writable(path)
            self.workspace.require_writable(destination)
            if not path.is_file():
                raise InvalidParams(f"module file must exist before it can be moved: {path}")
            if destination.exists() or destination.is_symlink() or destination in self.workspace.sources:
                raise InvalidParams(f"module destination already exists: {destination}")
            moves[path] = destination
        return moves
