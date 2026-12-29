"""Keep the CLI gate compatible with the stage-0 suite in tests/tooling."""

from pathlib import Path
import runpy


if __name__ == "__main__":
    suite = Path(__file__).resolve().parents[1] / "tooling" / "test_prepare_stage0_modes.py"
    runpy.run_path(str(suite), run_name="__main__")
