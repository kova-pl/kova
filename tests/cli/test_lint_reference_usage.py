"""Check local and import usage against independent snapshot scans."""
from pathlib import Path


def test_lint_reference_usage(kova):
    case = Path(__file__).resolve().parents[1] / "stage1_conformance" / "v051_lint_reference_usage.kova"
    kova.run("run", case)
