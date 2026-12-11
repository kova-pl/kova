#!/usr/bin/env python3
"""Best-effort, atomic refresh of the local bootstrap executable."""
import argparse
import hashlib
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile


def digest(path):
    h = hashlib.sha256()
    with path.open('rb') as f:
        for block in iter(lambda: f.read(1024 * 1024), b''):
            h.update(block)
    return h.digest()


def main():
    p = argparse.ArgumentParser()
    p.add_argument('--source', type=Path, required=True)
    p.add_argument('--dest', type=Path, required=True)
    p.add_argument('--source-root', type=Path, required=True)
    args = p.parse_args()
    temporary = None
    try:
        env = os.environ.copy()
        env.update(KEEL_INSTALLED_ROOT=str(args.source_root), KEEL_SOURCE_ROOT=str(args.source_root),
                   KOVA_STD_DIR=str(args.source_root / 'std'), KEEL_STD_DIR=str(args.source_root / 'std'))
        subprocess.run([str(args.source), '--version'], env=env, check=True,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5)
        if args.dest.is_file() and digest(args.source) == digest(args.dest):
            return
        args.dest.parent.mkdir(parents=True, exist_ok=True)
        fd, name = tempfile.mkstemp(prefix=args.dest.name + '.tmp.', dir=args.dest.parent)
        temporary = Path(name)
        with os.fdopen(fd, 'wb') as out, args.source.open('rb') as source:
            shutil.copyfileobj(source, out)
        if os.name != 'nt':
            temporary.chmod(0o755)
        os.replace(temporary, args.dest)
    except (OSError, subprocess.SubprocessError) as exc:
        print(f'warning: could not refresh bootstrap cache: {exc}', file=sys.stderr)
    finally:
        if temporary is not None:
            try:
                temporary.unlink(missing_ok=True)
            except OSError:
                pass


if __name__ == '__main__':
    main()
