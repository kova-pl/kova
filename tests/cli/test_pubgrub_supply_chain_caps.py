# verify_cmd: cmake --preset local-dev && cmake --build build/local-dev --target kova && KOVA_BIN="$PWD/build/local-dev/kova" python3 -m pytest -q tests/cli/test_pubgrub_supply_chain_caps.py && git diff --check
"""PubGrub dependency capability isolation at the manifest/fetch boundary."""

import os
from pathlib import Path
import subprocess

import pytest


KOVA = Path(os.environ["KOVA_BIN"]).resolve()


def write_package(root: Path, name: str, manifest: str) -> Path:
    package = root / name
    package.mkdir()
    (package / "mod.kova").write_text(manifest, encoding="utf-8")
    return package


def fetch(root: Path) -> str:
    result = subprocess.run(
        [KOVA, "fetch", str(root)],
        cwd=root,
        capture_output=True,
        text=True,
        timeout=90,
    )
    assert result.returncode != 0, result.stdout + result.stderr
    return result.stdout + result.stderr


def test_direct_dependency_requesting_undeclared_capability_is_rejected(tmp_path):
    (tmp_path / "mod.kova").write_text(
        'Mod { name: "root", capabilities: [], deps: { depA: { path: "depA" } } }\n',
        encoding="utf-8",
    )
    write_package(tmp_path, "depA", 'Mod { name: "depA", capabilities: [.net] }\n')

    output = fetch(tmp_path)

    assert "E0983" in output
    assert "capability_unauthorized" in output
    assert "depA" in output and "net" in output


def test_transitive_dependency_granted_by_root_via_chain_is_accepted(tmp_path):
    (tmp_path / "mod.kova").write_text(
        'Mod { name: "root", capabilities: [.net], '
        'deps: { depA: { path: "depA" } } }\n'
        'Grant { via = ["depA", "depB"] }\n',
        encoding="utf-8",
    )
    write_package(
        tmp_path,
        "depA",
        'Mod { name: "depA", deps: { depB: { path: "../depB" } } }\n',
    )
    write_package(tmp_path, "depB", 'Mod { name: "depB", capabilities: [.net] }\n')

    result = subprocess.run(
        [KOVA, "fetch", str(tmp_path)],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=90,
    )

    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.parametrize(
    ("grant", "expected_code", "requested"),
    [
        ('{ via: ["depB"] }', "E0985", "net"),
        ('{ via: ["depA", "depB"] }', "E0984", "ffi"),
    ],
)
def test_transitive_bypass_or_unauthorized_unsafe_request_is_rejected(
    tmp_path, grant, expected_code, requested
):
    root_policy = 'capabilities: [.net, .ffi], allow_unsafe: [], '
    dep_policy = 'capabilities: [.net]' if requested == "net" else 'allow_unsafe: ["ffi"]'
    (tmp_path / "mod.kova").write_text(
        f'Mod {{ name: "root", {root_policy} grant: {grant}, '
        'deps: { depA: { path: "depA" } } }\n',
        encoding="utf-8",
    )
    write_package(
        tmp_path,
        "depA",
        'Mod { name: "depA", deps: { depB: { path: "../depB" } } }\n',
    )
    write_package(tmp_path, "depB", f'Mod {{ name: "depB", {dep_policy} }}\n')

    output = fetch(tmp_path)

    assert expected_code in output
    assert "supply_chain" in output
    assert "depB" in output and requested in output
