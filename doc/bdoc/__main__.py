"""Build a .bdoc bundle or query a previously built bundle."""

import argparse
from pathlib import Path
import sys
from tempfile import NamedTemporaryFile

from . import Bundle, build_bundle
from .bundle import decode_json, encode_json, read_bounded


def write_bundle(path, data):
    with NamedTemporaryFile(dir=path.parent, prefix=".bdoc-", delete=False) as stream:
        temporary = Path(stream.name)
        try:
            stream.write(data)
            stream.close()
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--input", type=Path, help="site definition JSON")
    mode.add_argument("--bundle", type=Path, help="bundle to query")
    parser.add_argument("-o", "--output", type=Path, help="path for the built bundle")
    parser.add_argument("--source-root", type=Path, help="checkout root (default: input directory)")
    parser.add_argument("--verify", action="store_true", help="verify trusted doctests with the native runner")
    parser.add_argument("--compiler", help="keelc executable for verification")
    parser.add_argument("--timeout", type=float, help="seconds allowed per doctest subprocess")
    parser.add_argument("--query", nargs="?", const="", help="canonical ID or partial symbol path")
    parser.add_argument("--kind", help="filter symbols by kind")
    output = parser.add_mutually_exclusive_group()
    output.add_argument("--examples", action="store_true", help="show extracted examples and results")
    output.add_argument("--references", action="store_true", help="show resolved references")
    args = parser.parse_args(argv)

    try:
        if args.input is not None:
            if args.output is None:
                parser.error("--input requires --output")
            if args.query is not None or args.kind is not None or args.examples or args.references:
                parser.error("query options require --bundle")
            if not args.verify and (args.compiler is not None or args.timeout is not None):
                parser.error("--compiler and --timeout require --verify")
            bundle = build_bundle(
                decode_json(read_bounded(args.input)),
                args.source_root or args.input.parent,
                verify=args.verify,
                compiler=args.compiler,
                timeout=30 if args.timeout is None else args.timeout,
            )
            write_bundle(args.output, bundle.to_bytes())
            if any(item["result"] and item["result"]["status"] == "failed" for item in bundle.examples()):
                print("bdoc: doctest verification failed", file=sys.stderr)
                return 1
        else:
            if any(value is not None for value in (args.output, args.source_root, args.compiler, args.timeout)) or args.verify:
                parser.error("build options require --input")
            bundle = Bundle.load(args.bundle)
            if args.examples or args.references:
                results = bundle.examples() if args.examples else bundle.references()
                if args.query or args.kind is not None:
                    if args.references and args.query and args.query.startswith("package:") and args.kind is None:
                        results = bundle.references(args.query)
                    else:
                        ids = {item["id"] for item in bundle.query(args.query or "", kind=args.kind)}
                        field = "symbol_id" if args.examples else "source_id"
                        results = [item for item in results if item[field] in ids]
            else:
                results = bundle.query(args.query or "", kind=args.kind)
            sys.stdout.buffer.write(encode_json(results))
    except (OSError, ValueError) as error:
        print(f"bdoc: {error}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
