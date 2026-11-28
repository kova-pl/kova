"""Publish Unix compiler aliases without interrupting readers."""

import filecmp
import os
from pathlib import Path
import sys
from uuid import uuid4


def publish(source, aliases):
    source_stat = source.stat()
    for alias in aliases:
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
