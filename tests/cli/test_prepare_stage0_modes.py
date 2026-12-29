"""Run the stage0 tooling tests from the CLI gate's expected path."""

from pathlib import Path
import runpy


if __name__ == "__main__":
    test = Path(__file__).resolve().parents[1] / "tooling" / "test_prepare_stage0_modes.py"
    runpy.run_path(str(test), run_name="__main__")
