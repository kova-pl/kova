"""Read Stage-1 semantic snapshots for the current editor overlays."""

import json
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory

from source import Tokens


class AnalysisError(Exception):
    pass


def project_root(entry, workspace):
    for directory in entry.parents:
        if (directory / "keel.mod").is_file():
            return directory
    if workspace and workspace in entry.parents and workspace != workspace.parent:
        return workspace
    return entry.parent


def mirror(source, target, overlays):
    """Copy edited buffers and link entries on disk into a scratch workspace."""
    target.mkdir()
    children = {path.name: path for path in source.iterdir()} if source.is_dir() else {}
    branches = {}
    for path, text in overlays.items():
        name, *rest = path.parts
        branches.setdefault(name, {})[Path(*rest)] = text
    for name, path in children.items():
        if name not in branches and name != ".git":
            (target / name).symlink_to(path, target_is_directory=path.is_dir())
    for name, edits in branches.items():
        destination = target / name
        if Path() in edits:
            destination.write_bytes(edits[Path()].encode("utf-8"))
        else:
            mirror(source / name, destination, edits)


def snapshot(compiler, entry, workspace, documents, tokens):
    try:
        root = project_root(entry, workspace)
        overlays = {}
        for path, text in documents.items():
            if root not in path.parents:
                continue
            document_tokens = tokens if path == entry else Tokens(text)
            overlays[path.relative_to(root)] = document_tokens.declaration_source(text)
        relative = entry.relative_to(root)
        with TemporaryDirectory(prefix="keel-inlay-") as temp:
            scratch = Path(temp) / "workspace"
            mirror(root, scratch, overlays)
            result = subprocess.run(
                [compiler, "check", str(scratch / relative), "--emit-sema-json"],
                cwd=scratch, stdin=subprocess.DEVNULL, capture_output=True, timeout=20,
            )
            report = json.loads(result.stdout)
            if not all(isinstance(report[key], list) for key in ("files", "symbols", "references")):
                raise ValueError("invalid semantic snapshot")
            files = report["files"]
            # Stage-1 reports the entry first and uses paths relative to its
            # snapshot root for symbols and references.
            if files and Path(files[0]["path"]).name != relative.name:
                raise ValueError("semantic snapshot has a different entry")
            return report
    except (OSError, subprocess.TimeoutExpired, ValueError, KeyError, TypeError) as error:
        raise AnalysisError("Unable to read the Keel semantic snapshot") from error
