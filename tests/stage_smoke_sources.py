"""Stage sanitizer smoke packages for the prebuilt or checkout compiler."""

from pathlib import Path
import subprocess

from cmake.prepare_stage0_std import lower_drop_calls


def stage_smoke_sources(compiler: Path, directory: Path, *sources: Path) -> None:
    version = subprocess.check_output([str(compiler), "--version"], text=True)
    for source in sources:
        text = source.read_text(encoding="utf-8")
        # The 0.4 SDK requires explicit destroy even on early returns.
        if version.startswith("kova 0.4."):
            text = lower_drop_calls(text)
        (directory / source.name).write_text(text, encoding="utf-8")
