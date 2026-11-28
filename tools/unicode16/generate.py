#!/usr/bin/env python3
"""Generate Kovar's deterministic Unicode 16.0.0 lookup tables."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys


sys.dont_write_bytecode = True
TOOL_ROOT = Path(__file__).resolve().parent
if str(TOOL_ROOT) not in sys.path:
    sys.path.insert(0, str(TOOL_ROOT))

from unicode16gen import (  # noqa: E402
    ManifestError,
    Unicode16BuildError,
    build_tables,
    load_input_manifest,
)
from unicode16gen.emit import (  # noqa: E402
    OUTPUT_MANIFEST,
    render_outputs,
    write_outputs,
)


DEFAULT_INPUT_MANIFEST = TOOL_ROOT / "UNICODE16_INPUT_MANIFEST.json"
DEFAULT_OUTPUT_DIR = TOOL_ROOT / "generated"


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "-o",
        "--output-dir",
        "--out",
        dest="output_dir",
        type=Path,
        default=DEFAULT_OUTPUT_DIR,
        help=f"artifact directory (default: {DEFAULT_OUTPUT_DIR})",
    )
    parser.add_argument(
        "--input-manifest",
        type=Path,
        default=DEFAULT_INPUT_MANIFEST,
        help=f"pinned input manifest (default: {DEFAULT_INPUT_MANIFEST})",
    )
    parser.add_argument(
        "--data-root",
        type=Path,
        help="override the manifest's data_root (used for mirrored fixtures)",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    try:
        pinned = load_input_manifest(
            args.input_manifest,
            data_root_override=args.data_root,
            verify_hashes=True,
        )
        tables = build_tables(pinned)
        outputs = render_outputs(tables, pinned)
        write_outputs(args.output_dir, outputs)
        manifest = json.loads(outputs[OUTPUT_MANIFEST])
    except (ManifestError, Unicode16BuildError, OSError, ValueError) as error:
        print(f"unicode16-generate: {error}", file=sys.stderr)
        return 1

    print(f"Unicode {pinned.unicode_version} tables written to {args.output_dir}")
    print(f"input_set_sha256={pinned.input_set_sha256}")
    print(f"dataset_sha256={manifest['dataset_sha256']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
