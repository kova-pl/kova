"""Forward the Windows cleanup hook when CTest overrides PYTHONPATH."""
import os

if os.environ.get("KOVA_WIN_CI_RETRY_CLEANUP") == "1":
    import importlib.util
    from pathlib import Path

    hook = Path(__file__).resolve().parents[1] / "ci_win_site" / "sitecustomize.py"
    spec = importlib.util.spec_from_file_location("_kova_win_cleanup", hook)
    spec.loader.exec_module(importlib.util.module_from_spec(spec))
