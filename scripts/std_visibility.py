"""Shared module visibility for the compiler and offline tools."""
import json
from pathlib import Path
import re

ROOT = Path(__file__).resolve().parents[1]
PACKAGES = json.loads((ROOT / "contracts/std_core_manifest.json").read_text(encoding="utf-8"))["packages"]
INTERNAL_ONLY = sorted(name for name, row in PACKAGES.items()
                       if row["tier"] == "INTERNAL_ONLY")
PRIVATE_STD = re.compile(r"\b(?:" + "|".join(map(re.escape, INTERNAL_ONLY)) + r")\b")


def compiler_policy():
    # Keep installed compilers independent of the source checkout.
    terms = [f'name == "{name}" || str_starts_with(name, "{name}.")'
             for name in [*INTERNAL_ONLY, "core"]]
    return "fn internal_module_name(name: String) -> bool {\n    return " + " ||\n        ".join(terms) + "\n}"


def check_compiler_policy():
    if compiler_policy() not in (ROOT / "compiler/state_core.kova").read_text(encoding="utf-8"):
        raise ValueError("Update compiler/state_core.kova from the manifest:\n" + compiler_policy())
