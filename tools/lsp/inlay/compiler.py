"""Read Stage-1 semantic snapshots for the current editor overlays."""

import json
import os
import shutil
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory

from source import Tokens


class AnalysisError(Exception):
    pass


def project_root(entry, workspace):
    for directory in entry.parents:
        if (directory / "mod.kova").is_file():
            return directory
    if workspace and workspace in entry.parents and workspace != workspace.parent:
        return workspace
    return entry.parent


def disk_stamp(path):
    try:
        stat = path.stat()
    except OSError:
        return None
    return stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns


def mirror(root, scratch, relative, overlays, stamps):
    """Materialize compiler inputs so imports resolve from the scratch tree."""
    source, target = root / relative, scratch / relative
    target.mkdir()
    children = {path.name: path for path in source.iterdir()} if source.is_dir() else {}
    branches = {}
    for path, text in overlays.items():
        name, *rest = path.parts
        branches.setdefault(name, {})[Path(*rest)] = text
    for name, path in children.items():
        if name in branches or name == ".git" or path == scratch.parent:
            continue
        destination = target / name
        if path.is_symlink():
            linked = Path(os.path.abspath(path.parent / path.readlink()))
            destination.symlink_to(
                scratch / linked.relative_to(root) if linked.is_relative_to(root) else linked,
                target_is_directory=path.is_dir(),
            )
        elif path.is_dir():
            mirror(root, scratch, relative / name, {}, stamps)
        elif path.is_file() and (path.suffix in (".kova", ".bmeta") or name == "mod.kova"):
            stamps[path] = disk_stamp(path)
            shutil.copyfile(path, destination)
        else:
            destination.symlink_to(path)
    for name, edits in branches.items():
        destination = target / name
        if Path() in edits:
            destination.write_bytes(edits[Path()].encode("utf-8"))
        else:
            mirror(root, scratch, relative / name, edits, stamps)


def disk_dependencies(report, root, scratch, relative, overlays, stamps):
    paths = {root / "mod.kova"}
    for item in report["files"]:
        loaded = (scratch / relative.parent / item["path"]).resolve()
        if loaded.is_relative_to(scratch):
            loaded = root / loaded.relative_to(scratch)
        paths.add(loaded)
    return {
        path: stamps[path] if path in stamps else disk_stamp(path)
        for path in paths
        if root not in path.parents or path.relative_to(root) not in overlays
    }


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
            scratch = Path(temp).resolve() / "workspace"
            analysis_path = scratch.parent / "analysis.json"
            stamps = {}
            mirror(root, scratch, Path(), overlays, stamps)
            result = subprocess.run(
                [compiler, "check", str(scratch / relative), "--emit-sema-json",
                 f"--emit-analysis={analysis_path}"],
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
            # Stage-1 still emits the semantic snapshot when the buffer has
            # errors. The typed export is available after successful analysis.
            functions = json.loads(analysis_path.read_bytes())["functions"] if analysis_path.is_file() else []
            if not isinstance(functions, list):
                raise ValueError("invalid typed analysis")
            dependencies = disk_dependencies(report, root, scratch, relative, overlays, stamps)
            return report, functions, dependencies
    except (OSError, RuntimeError, subprocess.TimeoutExpired, ValueError, KeyError, TypeError) as error:
        raise AnalysisError("Unable to read the Keel semantic snapshot") from error
