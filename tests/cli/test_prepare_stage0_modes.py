"""Run the Stage-0 preparation suite from the CLI gate."""

from pathlib import Path
import runpy


if __name__ == "__main__":
    suite = Path(__file__).resolve().parents[1] / "tooling" / Path(__file__).name
    runpy.run_path(str(suite), run_name="__main__")
