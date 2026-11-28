"""File readers for authority JSON and the kovar.mod Keel literal subset."""

from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
import json
from pathlib import Path
import re

from .graph import Manifest, PackageGraph
from .scopes import AuthorityError, fail

_SURROGATE = re.compile(r"[\ud800-\udfff]")


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise AuthorityError("JSON object contains a duplicate field")
        result[key] = value
    return result


def _nonfinite(_):
    raise AuthorityError("JSON numbers must be finite")


def _validate_json_strings(value):
    if isinstance(value, dict):
        for key, item in value.items():
            _validate_json_strings(key)
            _validate_json_strings(item)
    elif isinstance(value, list):
        for item in value:
            _validate_json_strings(item)
    elif isinstance(value, str) and _SURROGATE.search(value):
        raise AuthorityError("string contains an unpaired Unicode surrogate")


def _json(text, source):
    try:
        value = json.loads(
            text, object_pairs_hook=_unique_object, parse_float=Decimal, parse_constant=_nonfinite,
        )
        _validate_json_strings(value)
    except json.JSONDecodeError as error:
        fail(f"{source}:{error.lineno}:{error.colno}", error.msg)
    except InvalidOperation:
        fail(source, "JSON number is out of range")
    except (ValueError, RecursionError) as error:
        fail(source, str(error))
    return value


def load_json(path: str | Path):
    path = Path(path)
    return _json(path.read_text(encoding="utf-8"), str(path))


def canonical_json(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)


# Quoted keys support dependency aliases which are not Keel identifiers.
_TOKEN = re.compile(
    r'(?P<ignored>\s+|//[^\n]*)'
    r'|(?P<string>"(?:[^"\\\x00-\x1f]|\\[^\n])*")'
    r'|(?P<ident>[A-Za-z_][A-Za-z0-9_]*)'
    r'|(?P<number>[0-9]+)'
    r'|(?P<punct>[.{}\[\]:,])'
)
_BLOCK_COMMENT_DELIMITER = re.compile(r"/\*|\*/")


@dataclass(frozen=True)
class _Tag:
    name: str


class _Literal:
    def __init__(self, text, source):
        self.text = text
        self.source = source
        self.end = 0
        self.start = 0
        self.kind, self.token = self._next()

    def _error(self, message):
        line = self.text.count("\n", 0, self.start) + 1
        column = self.start - self.text.rfind("\n", 0, self.start)
        fail(f"{self.source}:{line}:{column}", message)

    def _skip_block_comment(self):
        depth = 1
        for delimiter in _BLOCK_COMMENT_DELIMITER.finditer(self.text, self.end + 2):
            depth += 1 if delimiter[0] == "/*" else -1
            if depth == 0:
                self.end = delimiter.end()
                return
        self._error("unterminated block comment")

    def _next(self):
        while self.end < len(self.text):
            self.start = self.end
            if self.text.startswith("/*", self.end):
                self._skip_block_comment()
                continue
            match = _TOKEN.match(self.text, self.end)
            if not match:
                self._error("invalid token in kovar.mod literal")
            self.end = match.end()
            if match.lastgroup != "ignored":
                return match.lastgroup, match[0]
        self.start = self.end
        return "end", ""

    def _take(self):
        value = self.token
        self.kind, self.token = self._next()
        return value

    def _expect(self, punctuation):
        if self.token != punctuation:
            self._error(f"expected {punctuation!r}")
        self._take()

    def _string(self):
        try:
            result = json.loads(self.token)
        except json.JSONDecodeError:
            self._error("invalid string escape")
        if _SURROGATE.search(result):
            self._error("string contains an unpaired Unicode surrogate")
        self._take()
        return result

    def _object(self):
        self._expect("{")
        result = {}
        while self.token != "}":
            if self.kind not in ("ident", "string"):
                self._error("expected a field name")
            key = self._string() if self.kind == "string" else self._take()
            if key in result:
                self._error("duplicate field in kovar.mod literal")
            self._expect(":")
            result[key] = self._value()
            if self.token == "}":
                break
            self._expect(",")
        self._expect("}")
        return result

    def _value(self):
        if self.token == ".":
            self._take()
            if self.token == "{":
                return self._object()
            if self.kind == "ident":
                return _Tag(self._take())
            self._error("expected an object or domain/action tag")
        if self.token == "[":
            self._take()
            result = []
            while self.token != "]":
                result.append(self._value())
                if self.token == "]":
                    break
                self._expect(",")
            self._expect("]")
            return result
        if self.kind == "string":
            return self._string()
        if self.kind == "number":
            try:
                number = int(self.token)
            except ValueError:
                self._error("integer literal is out of range")
            self._take()
            return number
        self._error("expected a literal value")

    def parse(self):
        self._expect(".")
        value = self._object()
        if self.kind != "end":
            self._error("unexpected content after kovar.mod literal")
        return value


def _normalize_tags(data, field, prefix):
    if isinstance(data.get(field), list):
        data[field] = [
            prefix + item.name if isinstance(item, _Tag) else item
            for item in data[field]
        ]


def parse_manifest(text: str, source: str = "manifest") -> Manifest:
    """Load a JSON manifest or a Keel record literal without evaluating code."""
    if text.lstrip().startswith("{"):
        return Manifest.from_dict(_json(text, source), source, strict=True)
    try:
        data = _Literal(text, source).parse()
    except RecursionError:
        fail(source, "kovar.mod literal is nested too deeply")
    # Keel domain and action tags have distinct spellings in authority JSON.
    _normalize_tags(data, "capabilities", ".")
    requires = data.get("requires")
    if isinstance(requires, dict):
        for scopes in requires.values():
            if not isinstance(scopes, list):
                continue
            for scope in scopes:
                if isinstance(scope, dict):
                    _normalize_tags(scope, "actions", "")
    return Manifest.from_dict(data, source, strict=True)


def manifest_from_file(path: str | Path) -> Manifest:
    path = Path(path)
    return parse_manifest(path.read_text(encoding="utf-8"), str(path))


def graph_from_file(path: str | Path) -> PackageGraph:
    return PackageGraph.from_dict(load_json(path), str(path), strict=True)


def graph_from_manifests(root: Manifest, dependencies: list[Manifest]) -> PackageGraph:
    packages = {root.name: root}
    for manifest in dependencies:
        if manifest.name in packages:
            raise AuthorityError(f"duplicate resolved package {manifest.name!r}", "duplicate_package")
        packages[manifest.name] = manifest
    return PackageGraph(root.name, packages)
