"""Canonical .bdoc encoding and indexed queries over a loaded bundle."""

from collections import defaultdict
from copy import deepcopy
from hashlib import sha256
import json
from pathlib import Path

from tools.doc.site_model import canonical_json, symbol_canonical_name

from .schema import BundleError, MAX_BYTES, SCHEMA, kind_name, record, require, validate_payload


def encode_json(value):
    return canonical_json(value, compact=True).encode("utf-8")


def decode_json(data):
    def object_from_pairs(pairs):
        value = {}
        for key, item in pairs:
            require(key not in value, f"duplicate JSON field {key!r}")
            value[key] = item
        return value

    def reject_constant(constant):
        raise BundleError(f"invalid JSON constant {constant!r}")

    try:
        return json.loads(data.decode("utf-8"), object_pairs_hook=object_from_pairs,
                          parse_constant=reject_constant)
    except BundleError:
        raise
    except (ValueError, RecursionError) as error:
        raise BundleError(f"invalid UTF-8 JSON: {error}") from error


def read_bounded(path):
    with Path(path).open("rb") as stream:
        data = stream.read(MAX_BYTES + 1)
    require(len(data) <= MAX_BYTES, f"input exceeds {MAX_BYTES} bytes")
    return data


class Bundle:
    """A validated documentation snapshot with reusable symbol and example indexes."""

    def __init__(self, payload):
        try:
            validate_payload(payload)
            data = encode_json({
                "schema": SCHEMA,
                "sha256": sha256(encode_json(payload)).hexdigest(),
                "payload": payload,
            })
        except UnicodeError as error:
            raise BundleError("bundle contains invalid Unicode") from error
        require(len(data) <= MAX_BYTES, f"bundle exceeds {MAX_BYTES} bytes")
        self._data = data
        self._payload = deepcopy(payload)
        self._symbols = {item["id"]: item for item in self._payload["symbols"]}
        self._by_kind = defaultdict(list)
        self._search_paths = {}
        for item in self._symbols.values():
            self._by_kind[item["kind"]].append(item)
            package, module, name = (item[field] for field in ("package", "module", "name"))
            self._search_paths[item["id"]] = (
                f"{package}/{module}/{name}", symbol_canonical_name(package, module, name),
            )
        self._examples = defaultdict(list)
        for item in self._payload["examples"]:
            self._examples[item["symbol_id"]].append(item)
        self._references = defaultdict(list)
        for item in self._payload["references"]:
            self._references[item["source_id"]].append(item)

    @classmethod
    def from_bytes(cls, data: bytes):
        """Read one complete, canonical bundle and verify its payload digest."""
        require(isinstance(data, bytes) and 0 < len(data) <= MAX_BYTES,
                "invalid bundle byte length")
        envelope = decode_json(data)
        record(envelope, "schema sha256 payload", "bundle envelope")
        require(envelope["schema"] == SCHEMA, "unsupported bundle schema")
        bundle = cls(envelope["payload"])
        require(bundle.to_bytes() == data, "bundle checksum or canonical encoding mismatch")
        return bundle

    @classmethod
    def load(cls, path):
        return cls.from_bytes(read_bounded(path))

    def to_bytes(self):
        return self._data

    def pages(self):
        """Return package and module documentation with their site URLs."""
        return deepcopy(self._payload["pages"])

    def query(self, text="", *, kind=None):
        """Find a canonical symbol ID or a case-sensitive substring of a symbol path."""
        require(isinstance(text, str), "query text must be a string")
        kind = kind_name(kind) if kind is not None else None
        if text.startswith("symbol:"):
            item = self._symbols.get(text)
            return [deepcopy(item)] if item and (kind is None or item["kind"] == kind) else []
        items = self._symbols.values() if kind is None else self._by_kind.get(kind, ())
        return [deepcopy(item) for item in items
                if any(text in path for path in self._search_paths[item["id"]])]

    def examples(self, symbol_id=None):
        """Return example code, locations and verification results, optionally by symbol."""
        items = self._payload["examples"] if symbol_id is None else self._examples.get(symbol_id, ())
        return deepcopy(list(items))

    def references(self, source_id=None):
        """Return resolved internal links, optionally by originating symbol or page."""
        items = (self._payload["references"] if source_id is None
                 else self._references.get(source_id, ()))
        return deepcopy(list(items))
