#!/usr/bin/env python3
"""Resolve and verify the pinned bootstrap seeds, downloading them if necessary."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import sys
import tempfile
from urllib.parse import quote
from urllib.request import Request, urlopen

ROOT = Path(__file__).resolve().parent.parent


def manifest_fields(path):
    fields = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        key, sep, value = line.partition("=")
        if not sep or not key or key in fields:
            raise ValueError(f"invalid or duplicate manifest entry: {line}")
        fields[key] = value
    return fields


def seed_specs(fields):
    tag = fields.get("seed_tag", "")
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", tag) or tag in (".", ".."):
        raise ValueError("invalid seed_tag")
    specs = []
    for prefix in ("seed", "bitcode", "rt_bitcode"):
        keys = [f"{prefix}_{suffix}" for suffix in ("file", "bytes", "sha256")]
        if prefix == "rt_bitcode" and not any(key in fields for key in keys):
            continue
        if not all(fields.get(key) for key in keys):
            raise ValueError(f"{prefix} requires file, bytes and sha256")
        name, size, digest = (fields[key] for key in keys)
        if (not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", name)
                or name in (".", "..") or not re.fullmatch(r"[0-9]+", size)
                or not re.fullmatch(r"[0-9a-f]{64}", digest)):
            raise ValueError(f"invalid {prefix} metadata")
        if any(spec[0] == name for spec in specs):
            raise ValueError(f"duplicate seed filename: {name}")
        specs.append((name, int(size), digest))
    return specs


def verify(path, size, digest):
    h = hashlib.sha256()
    count = 0
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            count += len(chunk)
            h.update(chunk)
    if count != size or h.hexdigest() != digest:
        raise ValueError(f"verification failed for {path}: expected {size} bytes and sha256 {digest}, got {count} bytes and sha256 {h.hexdigest()}")


def cache_root():
    if os.environ.get("KEEL_GLOBAL_CACHE_DIR"):
        return Path(os.environ["KEEL_GLOBAL_CACHE_DIR"])
    if sys.platform == "win32":
        return Path(os.environ.get("LOCALAPPDATA", Path.home() / "AppData" / "Local")) / "kova"
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Caches" / "kova"
    return Path(os.environ.get("XDG_CACHE_HOME", Path.home() / ".cache")) / "kova"


def resolve(manifest, explicit_dir=None, verify_only=False):
    fields = manifest_fields(manifest)
    specs = seed_specs(fields)
    offline = explicit_dir or os.environ.get("KOVA_SEED_DIR")
    local = manifest.parent
    if offline:
        directory = Path(offline).resolve()
    elif all((local / name).is_file() for name, _, _ in specs):
        directory = local.resolve()
    elif verify_only:
        raise ValueError("no local seeds found; specify --seed-dir")
    else:
        directory = (cache_root() / "seeds" / fields["seed_tag"]).resolve()
        directory.mkdir(parents=True, exist_ok=True)
    for name, size, digest in specs:
        target = directory / name
        if target.exists() or offline or verify_only or directory == local.resolve():
            verify(target, size, digest)
            continue
        base = os.environ.get("KOVA_SEED_BASE_URL")
        if base:
            url = base.rstrip("/") + "/" + quote(name)
        else:
            template = fields.get("seed_url_template", "")
            if "{tag}" not in template or "{filename}" not in template:
                raise ValueError("seed_url_template must contain {tag} and {filename}")
            url = template.format(tag=quote(fields["seed_tag"], safe=""), filename=quote(name))
        temp = None
        try:
            with tempfile.NamedTemporaryFile(dir=directory, prefix=".kova-seed-", suffix=".tmp", delete=False) as out:
                temp = Path(out.name)
                req = Request(url, headers={"User-Agent": "kova-bootstrap-seed-fetcher/1"})
                with urlopen(req, timeout=120) as source:
                    while True:
                        chunk = source.read(1024 * 1024)
                        if not chunk:
                            break
                        out.write(chunk)
            verify(temp, size, digest)
            os.replace(temp, target)
        finally:
            if temp is not None:
                temp.unlink(missing_ok=True)
    return directory


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--manifest", type=Path, default=ROOT / "bootstrap" / "SEED_MANIFEST.txt")
    parser.add_argument("--seed-dir", type=Path, help="verify and use this offline directory")
    parser.add_argument("--verify-only", action="store_true", help="do not download seeds")
    parser.add_argument("--format", choices=("directory", "json"), default="directory")
    parser.add_argument("--verify-file", type=Path, help="verify this seed file against the manifest")
    parser.add_argument("--kind", choices=("bitcode", "rt_bitcode", "seed"), default="bitcode",
                        help="manifest entry kind to verify when using --verify-file")
    parser.add_argument("--output", type=Path, help="copy verified seed to this path and verify the copy")
    args = parser.parse_args()
    try:
        if args.verify_file:
            fields = manifest_fields(args.manifest)
            seed_specs(fields)  # Validate all manifest metadata first.
            size_key = f"{args.kind}_bytes"
            sha_key = f"{args.kind}_sha256"
            if size_key not in fields or sha_key not in fields:
                raise ValueError(f"manifest lacks {args.kind} metadata")
            source = args.verify_file
            if args.output:
                args.output.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(source, args.output)
                source = args.output
            try:
                verify(source, int(fields[size_key]), fields[sha_key])
            except (OSError, ValueError):
                if args.output:
                    args.output.unlink(missing_ok=True)
                raise
            print(source)
        else:
            if args.output:
                raise ValueError("--output requires --verify-file")
            directory = resolve(args.manifest, args.seed_dir, args.verify_only)
            if args.format == "json":
                fields = manifest_fields(args.manifest)
                payload = {
                    "bitcode": str(directory / fields["bitcode_file"]),
                    "kir": str(directory / fields["seed_file"]),
                }
                if fields.get("rt_bitcode_file"):
                    payload["rt_bitcode"] = str(directory / fields["rt_bitcode_file"])
                print(json.dumps(payload))
            else:
                print(directory)
    except (OSError, ValueError, KeyError) as error:
        print(f"bootstrap seed error: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
