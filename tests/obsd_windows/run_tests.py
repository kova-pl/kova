"""Run the actual Windows runtime mTLS suite, with no platform skip path."""

import argparse
import importlib.util
from pathlib import Path
import sys
import tempfile


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("probe", type=Path)
    parser.add_argument("openssl", type=Path)
    parser.add_argument("--require-windows", action="store_true")
    args = parser.parse_args()
    if args.require_windows and sys.platform != "win32":
        parser.error("Windows acceptance requires native Windows execution")

    source = Path(__file__).resolve().parents[1] / "dwu/054/run_tests.py"
    spec = importlib.util.spec_from_file_location("obsd_windows_tls_suite", source)
    suite = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(suite)
    suite.PROBE = str(args.probe.resolve(strict=True))
    suite.OPENSSL = str(args.openssl.resolve(strict=True))
    with tempfile.TemporaryDirectory(prefix="keel-obsd-windows-") as directory:
        suite.run(Path(directory))
    platform = "Windows" if sys.platform == "win32" else sys.platform
    print("obsd_mtls_tests: authenticated control and rejection checks passed "
          f"({platform})", flush=True)


if __name__ == "__main__":
    main()
