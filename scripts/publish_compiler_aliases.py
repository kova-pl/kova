"""Publish kova/kova-stage1 and legacy Unix compiler aliases atomically."""

import filecmp
import os
from pathlib import Path
import sys
from uuid import uuid4


def compiler_aliases(aliases):
    """Expand either public spelling while preserving explicit custom aliases."""
    names = {"keelc": ("kova", "keelc"), "kova": ("kova", "keelc"),
             "keelc-stage1": ("kova-stage1", "keelc-stage1"),
             "kova-stage1": ("kova-stage1", "keelc-stage1")}
    targets = []
    for alias in aliases:
        suffix = ".exe" if alias.suffix == ".exe" else ""
        name = alias.name[:-len(suffix)] if suffix else alias.name
        targets.extend(alias.with_name(name + suffix) for name in names.get(name, (name,)))
    return dict.fromkeys(targets)


def publish(source, aliases):
    source_stat = source.stat()
    for alias in compiler_aliases(aliases):
        try:
            alias_stat = alias.stat()
        except FileNotFoundError:
            pass
        else:
            if os.path.samestat(source_stat, alias_stat) or (
                source_stat.st_mode == alias_stat.st_mode and filecmp.cmp(source, alias, shallow=False)
            ):
                continue

        temporary = alias.with_name(f".{alias.name}.{uuid4().hex}")
        os.link(source, temporary)
        try:
            os.replace(temporary, alias)
        finally:
            temporary.unlink(missing_ok=True)


if __name__ == "__main__":
    source, *aliases = map(Path, sys.argv[1:])
    publish(source, aliases)
