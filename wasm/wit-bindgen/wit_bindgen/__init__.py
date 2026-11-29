"""Deterministic WIT-world bindings for the Keel WASI P2 fixtures."""

from .model import WitError
from .parser import lex, parse_file_text
from .registry import Registry, load_registry

__all__ = [
    "Registry",
    "WitError",
    "lex",
    "load_registry",
    "parse_file_text",
]

__version__ = "0.1.0"
