#!/usr/bin/env bash
# Native POSIX gate. Link only archives from the same build as the compiler.
set -euo pipefail
cd "$(dirname "$0")/../.."
build="$(cd "${1:-build}" && pwd -P)"
dest=$(mktemp -d "$build/v051-runtime.XXXXXXXX")
echo "Scheduler evidence in $dest"
for src in runtime/coro/tests/stackless_affinity.c runtime/sched/tests/permit_close.c runtime/sched/tests/permit_notify.c runtime/sched/tests/scope_permit.c runtime/sched/tests/cleanup_drain.c tests/rt_c99/test_stackless_coro.c; do
    "${CC:-cc}" -std=c11 -pthread -Wall -Wextra -Werror -Iruntime/abi/include \
        "$src" "$build"/{libkeel_rt,libkova_rt_core,libkeel_rt,libkeel_crypto_rt}.a \
        -o "$dest/$(basename "$src" .c)"
done
python3 - "$dest" "$build" <<'PY'
from pathlib import Path
import subprocess
import sys

dest = Path(sys.argv[1])
for test, args, timeout in (
    ("permit_close", [], 90),
    ("permit_notify", [], 90),
    ("scope_permit", [], 90),
    ("cleanup_drain", [], 90),
    ("stackless_affinity", [], 90),
    ("test_stackless_coro", [], 90),
    ("test_stackless_coro", [Path(sys.argv[2]) / "kova",
                             Path("tests/fixtures/coro_stackless_demo.kova").resolve()], 660),
):
    subprocess.run([dest / test, *args], cwd=dest, timeout=timeout, check=True)
    print("PASS", test, "compiler" if args else "runtime", flush=True)
PY
