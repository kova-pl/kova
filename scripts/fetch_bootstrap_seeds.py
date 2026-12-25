#!/usr/bin/env python3
"""Resolve and verify the pinned bootstrap seeds, downloading them if necessary."""
import argparse
import hashlib
import http.client
import json
import os
from pathlib import Path
import re
import shutil
import ssl
import sys
import tempfile
import time
import urllib.error
from urllib.parse import quote, urlsplit
from urllib.request import Request, urlopen

ROOT = Path(__file__).resolve().parent.parent
DOWNLOAD_MAX_ATTEMPTS = 4
DOWNLOAD_TIMEOUT_SECONDS = 60
DOWNLOAD_CHUNK_SIZE = 1024 * 1024
GITHUB_AUTH_HOSTS = frozenset({"github.com", "api.github.com"})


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
    for prefix in ("cbpir", "seed", "bitcode", "rt_bitcode"):
        keys = [f"{prefix}_{suffix}" for suffix in ("file", "bytes", "sha256")]
        if prefix in ("cbpir", "seed", "rt_bitcode") and not any(key in fields for key in keys):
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
        for chunk in iter(lambda: stream.read(DOWNLOAD_CHUNK_SIZE), b""):
            count += len(chunk)
            h.update(chunk)
    if count != size or h.hexdigest() != digest:
        raise ValueError(
            f"verification failed for {path}: expected {size} bytes and sha256 {digest}, "
            f"got {count} bytes and sha256 {h.hexdigest()}"
        )


def cache_root():
    if os.environ.get("KEEL_GLOBAL_CACHE_DIR"):
        return Path(os.environ["KEEL_GLOBAL_CACHE_DIR"])
    if sys.platform == "win32":
        return Path(os.environ.get("LOCALAPPDATA", Path.home() / "AppData" / "Local")) / "kova"
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Caches" / "kova"
    return Path(os.environ.get("XDG_CACHE_HOME", Path.home() / ".cache")) / "kova"


def sha256_cache_dir(fields):
    digest = fields.get("bitcode_sha256", "")
    if not re.fullmatch(r"[0-9a-f]{64}", digest):
        return None
    try:
        home = Path.home()
    except RuntimeError:
        return None
    return (home / ".cache" / "kova" / "bootstrap-seeds" / digest).resolve()


def _retry_delay(attempt):
    raw = os.environ.get("KOVA_SEED_RETRY_DELAY")
    base = 1.0
    if raw is not None:
        try:
            base = max(0.0, float(raw))
        except ValueError:
            base = 1.0
    return base * (2 ** attempt)


def _download_with_retry(url, directory, size, digest):
    parsed = urlsplit(url)
    token = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN")
    for attempt in range(DOWNLOAD_MAX_ATTEMPTS):
        temp = None
        try:
            with tempfile.NamedTemporaryFile(
                dir=directory, prefix=".kova-seed-", suffix=".tmp", delete=False
            ) as out:
                temp = Path(out.name)
                request = Request(url, headers={"User-Agent": "kova-bootstrap-seed-fetcher"})
                host = (parsed.hostname or "").lower()
                if token and parsed.scheme == "https" and host in GITHUB_AUTH_HOSTS:
                    request.add_unredirected_header("Authorization", f"Bearer {token}")
                with urlopen(request, timeout=DOWNLOAD_TIMEOUT_SECONDS) as source:
                    written = 0
                    while True:
                        chunk = source.read(DOWNLOAD_CHUNK_SIZE)
                        if not chunk:
                            break
                        out.write(chunk)
                        written += len(chunk)
                    content_length = source.headers.get("Content-Length") if source.headers else None
                    if content_length is not None and content_length.isdigit() and written < int(content_length):
                        raise ConnectionError(
                            f"incomplete download for {url}: got {written} of {content_length} bytes"
                        )
            verify(temp, size, digest)
            return temp
        except urllib.error.HTTPError as error:
            if temp is not None:
                temp.unlink(missing_ok=True)
            retry = error.code in (408, 429) or 500 <= error.code < 600
            if not retry or attempt + 1 >= DOWNLOAD_MAX_ATTEMPTS:
                raise OSError(f"failed to download {url}: {error}") from error
        except (
            urllib.error.URLError,
            http.client.HTTPException,
            ConnectionError,
            TimeoutError,
            ssl.SSLError,
        ) as error:
            if temp is not None:
                temp.unlink(missing_ok=True)
            retry = parsed.scheme in ("http", "https")
            if not retry or attempt + 1 >= DOWNLOAD_MAX_ATTEMPTS:
                raise OSError(f"failed to download {url}: {error}") from error
        except BaseException:
            if temp is not None:
                temp.unlink(missing_ok=True)
            raise
        delay = _retry_delay(attempt)
        if delay > 0:
            time.sleep(delay)
    raise OSError(f"failed to download {url} after {DOWNLOAD_MAX_ATTEMPTS} attempts")


def _atomic_place(temp, target, size, digest):
    try:
        os.replace(temp, target)
    except PermissionError:
        # On Windows, concurrent processes fetching the same immutable seed can race
        # on os.replace while another reader holds target open; succeed if valid.
        if target.is_file():
            verify(target, size, digest)
            return
        raise
    finally:
        temp.unlink(missing_ok=True)


def resolve(manifest, explicit_dir=None, verify_only=False):
    fields = manifest_fields(manifest)
    specs = seed_specs(fields)
    offline = (
        explicit_dir
        or os.environ.get("KOVA_BOOTSTRAP_SEED_DIR")
        or os.environ.get("KOVA_SEED_DIR")
    )
    local = manifest.parent
    sha_cache = None
    if offline:
        directory = Path(offline).resolve()
    elif all((local / name).is_file() for name, _, _ in specs):
        directory = local.resolve()
    else:
        sha_cache = sha256_cache_dir(fields)
        if sha_cache is not None and all((sha_cache / name).is_file() for name, _, _ in specs):
            directory = sha_cache
        elif verify_only:
            raise ValueError("no local seeds found; specify --seed-dir")
        else:
            directory = (cache_root() / "seeds" / fields["seed_tag"]).resolve()
            directory.mkdir(parents=True, exist_ok=True)
    for name, size, digest in specs:
        target = directory / name
        if target.exists() or offline or verify_only or directory in (local.resolve(), sha_cache):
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
        temp = _download_with_retry(url, directory, size, digest)
        _atomic_place(temp, target, size, digest)
    return directory


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--manifest", type=Path, default=ROOT / "bootstrap" / "SEED_MANIFEST.txt")
    parser.add_argument("--seed-dir", type=Path, help="verify and use this offline directory")
    parser.add_argument("--verify-only", action="store_true", help="do not download seeds")
    parser.add_argument("--format", choices=("directory", "json"), default="directory")
    parser.add_argument("--verify-file", type=Path, help="verify this bitcode file against the manifest")
    parser.add_argument("--output", type=Path, help="copy bitcode to this path and verify the copy")
    args = parser.parse_args()
    try:
        if args.verify_file:
            fields = manifest_fields(args.manifest)
            seed_specs(fields)  # Validate all manifest metadata first.
            expected_size = int(fields["bitcode_bytes"])
            expected_digest = fields["bitcode_sha256"]
            source = args.verify_file
            if args.output:
                args.output.parent.mkdir(parents=True, exist_ok=True)
                temp = None
                try:
                    with tempfile.NamedTemporaryFile(
                        dir=args.output.parent, prefix=".kova-seed-", suffix=".tmp", delete=False
                    ) as out:
                        temp = Path(out.name)
                    shutil.copyfile(source, temp)
                    verify(temp, expected_size, expected_digest)
                    _atomic_place(temp, args.output, expected_size, expected_digest)
                    temp = None
                except (OSError, ValueError):
                    args.output.unlink(missing_ok=True)
                    raise
                finally:
                    if temp is not None:
                        temp.unlink(missing_ok=True)
                print(args.output)
            else:
                verify(source, expected_size, expected_digest)
                print(source)
        else:
            if args.output:
                raise ValueError("--output requires --verify-file")
            directory = resolve(args.manifest, args.seed_dir, args.verify_only)
            if args.format == "json":
                fields = manifest_fields(args.manifest)
                print(json.dumps({
                    "bitcode": str(directory / fields["bitcode_file"]),
                    "cbpir": str(directory / fields.get("cbpir_file", fields.get("seed_file", ""))),
                }))
            else:
                print(directory)
    except (OSError, ValueError, KeyError) as error:
        print(f"bootstrap seed error: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
