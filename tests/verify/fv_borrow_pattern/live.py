"""Isolate each probe so errors in one function cannot mask another."""

import json
import os
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory

ROOT = Path(__file__).resolve().parents[3]


def check(source):
    binary = Path(os.environ.get("KOVA_BIN", ROOT / "build" / ("kova.exe" if os.name == "nt" else "kova")))
    env = dict(os.environ, NO_COLOR="1", KEEL_FRONTEND_CACHE="0")
    env.setdefault("KOVA_STD_DIR", str(ROOT / "std"))
    env.setdefault("KOVA_SOURCE_ROOT", str(ROOT))
    with TemporaryDirectory(prefix="fv-kova-") as tmp:
        path = Path(tmp) / "probe.kova"
        path.write_text(source, encoding="utf-8", newline="\n")
        proc = subprocess.run(
            [str(binary.resolve()), "check", "--format=json", str(path)],
            cwd=tmp, env=env, capture_output=True, encoding="utf-8", timeout=270,
        )
    try:
        target, = json.loads(proc.stdout)["targets"]
        diagnostics = target["diagnostics"]
    except (ValueError, TypeError, KeyError) as exc:
        raise AssertionError((proc.returncode, proc.stdout, proc.stderr, source)) from exc
    if proc.returncode != int(any(d["severity"] == "error" for d in diagnostics)):
        raise AssertionError((proc.returncode, diagnostics, proc.stderr, source))
    return diagnostics
