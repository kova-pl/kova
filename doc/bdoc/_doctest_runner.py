"""Run Keel doctests and report a digest of the code submitted for verification."""

import argparse
from collections import Counter
from hashlib import sha256
import json
import os
from pathlib import Path
import sys

# The standalone doctest runner uses sibling imports when run as a script.
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "tools/doc/doctest"))
from run import compiler_path, context_for, diagnostic, discover, execute, extract


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("paths", nargs="+", type=Path)
    parser.add_argument("--compiler", default=os.environ.get("KEELC"))
    parser.add_argument("--package-root", type=Path)
    parser.add_argument("--timeout", type=float, required=True)
    parser.set_defaults(sanitize=None)
    args = parser.parse_args()

    counts = Counter(checked=0, passed=0, failed=0, skipped=0)
    results = []
    try:
        args.compiler = compiler_path(args.compiler)
        for file in discover(args.paths):
            context = None
            for example in extract(file, file.read_text(encoding="utf-8")):
                code = "\n".join(line.text for line in example.lines)
                digest = sha256(code.encode("utf-8")).hexdigest()
                try:
                    if context is None and not example.error and example.options.mode != "ignore":
                        context = context_for(file, args.package_root)
                    status, diagnostics = execute(example, context, args)
                except OSError as error:
                    status, diagnostics = "failed", [diagnostic(example.location, str(error))]
                counts[status] += 1
                counts["checked"] += status != "skipped"
                results.append(dict(example.location.json(), code_sha256=digest, error=example.error,
                                    status=status, mode=example.options.mode,
                                    isolation=example.options.isolation, expected=example.options.expected,
                                    diagnostics=diagnostics))
    except (OSError, ValueError) as error:
        parser.exit(2, f"keel-doctest: {error}\n")

    print(json.dumps({"summary": counts, "examples": results}))
    return int(counts["failed"] > 0)


if __name__ == "__main__":
    sys.exit(main())
