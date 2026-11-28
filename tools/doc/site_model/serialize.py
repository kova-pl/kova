"""Canonical JSON serialization for Kovar documentation site models."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from .model import SearchIndex, SiteModel


def canonical_json(value: Any, *, compact: bool = False) -> str:
    """Serialize with sorted keys and a stable trailing newline."""

    if compact:
        text = json.dumps(
            value,
            ensure_ascii=False,
            separators=(",", ":"),
            sort_keys=True,
        )
    else:
        text = json.dumps(
            value,
            ensure_ascii=False,
            indent=2,
            sort_keys=True,
        )
    return f"{text}\n"


def serialize_model(model: SiteModel, *, compact: bool = False) -> str:
    return canonical_json(model.to_dict(), compact=compact)


def serialize_search_index(index: SearchIndex, *, compact: bool = False) -> str:
    return canonical_json(index.to_dict(), compact=compact)


def write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="\n")
