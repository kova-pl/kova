"""Normalize filesystem input to checkout-relative source spans."""

from pathlib import Path

from .schema import BundleError, positions, relative_path, require, validate_span


class SourceTree:
    def __init__(self, root):
        try:
            self.root = Path(root).resolve(strict=True)
        except (OSError, RuntimeError) as error:
            raise BundleError(f"cannot resolve source root {root!r}: {error}") from error
        require(self.root.is_dir(), "source root must be a directory")
        self._texts = {}
        self._lines = {}

    def _resolve(self, path, *, allow_root=False):
        require(isinstance(path, str), "source path must be a string")
        if not (allow_root and path in {".", "/"}):
            relative_path(path[1:] if path.startswith("/") else path)
        try:
            resolved = (self.root / path).resolve(strict=True)
        except (OSError, RuntimeError) as error:
            raise BundleError(f"cannot resolve source path {path!r}: {error}") from error
        require(resolved.is_relative_to(self.root), f"source path escapes checkout: {path!r}")
        return resolved

    def normalize(self, path):
        resolved = self._resolve(path)
        require(resolved.is_file(), f"source path is not a file: {path!r}")
        return relative_path(resolved.relative_to(self.root).as_posix())

    def package_root(self, path):
        resolved = self._resolve(path, allow_root=True)
        require(resolved.is_dir() and (resolved / "keel.mod").is_file(),
                f"doctest package root must contain keel.mod: {path!r}")
        self.normalize(str(resolved / "keel.mod"))
        return resolved

    def text(self, path):
        if path not in self._texts:
            self._texts[path] = (self.root / path).read_text(encoding="utf-8")
        return self._texts[path]

    def span(self, raw):
        require(isinstance(raw, dict) and "rel_path" in raw, "source span requires rel_path")
        span = dict(raw, rel_path=self.normalize(raw["rel_path"]))
        validate_span(span)
        path = span["rel_path"]
        if path not in self._lines:
            self._lines[path] = self.text(path).encode("utf-8").split(b"\n")
        lines = self._lines[path]
        start_line, start_col, end_line, end_col = positions(span)
        for line, col in ((start_line, start_col), (end_line, end_col)):
            require(line <= len(lines) and col <= len(lines[line - 1]) + 1,
                    f"source span is outside {path!r} at {line}:{col}")
            content = lines[line - 1]
            require(col > len(content) or content[col - 1] & 0xC0 != 0x80,
                    f"source span splits a UTF-8 character in {path!r} at {line}:{col}")
        return span


def point(path, line, column):
    return {"rel_path": path, "start_line": line, "start_col": column,
            "end_line": line, "end_col": column}
