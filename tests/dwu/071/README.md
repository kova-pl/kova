# DWU-071 Atomic File and TempDir Gate

Run from the repository root:

```sh
bash tests/dwu/071/run_tests.sh
```

The runner tries `KEELC` first, then `build/keelc`,
`/Users/jihuayu/code/keel/build/keelc`, `keelc` from `PATH`, and compatible
sibling worktree builds, using the first compiler that can check the current
tree. It compiles the new atomic-temp native bridge, the rooted OS filesystem
bridge, and the test fixture hooks with `CC` or `cc`. The bridge is built with
`KEEL_ATOMIC_TEMP_TEST_HOOKS`, which enables deterministic collision, staging,
write, and sync failure injection in the fixtures.

The suite runs the same Keel fixture in regular mode and with
`--sanitize=mem`, requires identical output with `skipped=0`, verifies that no
`.keel-atomic-*` staging file remains, checks that an external symlink target
is untouched, executes `git diff --check`, and reports `dirty_files=0`.
It also runs a native fixture that verifies process-exit cleanup with a live
worker that attempts to close both resources. The native fixture covers
commit and abort after a staging workspace is renamed, a real
temporary-directory publication collision, and rollback when descriptor
exhaustion prevents opening a workspace or the entry created inside it.

Coverage includes:

- staging and replacing a direct destination while the old bytes remain
  visible until commit;
- staging a nested sibling, rejecting a symlinked parent, and replacing a
  destination symlink without following it;
- a new destination remaining absent until commit;
- explicit abort, close-without-commit, scoped destruction, and a simulated
  early-return interruption, each preserving the prior destination;
- commit failure when the destination is a directory or the staged-file sync
  fails, preserving the prior destination and removing the staged sibling;
- injected staging permission failure and rejection of shared writable
  directories in the destination's chain;
- rejection of absolute, empty, and overlong destinations, parent components,
  embedded NULs, trailing separators, and terminal dots;
- an injected short write followed by an error, a shorter fallback write, and
  a failed commit that preserves the destination;
- `TempDir` creation, nested file/directory teardown, `keep`/`persist`,
  collision retries and uniqueness, a restrictive umask, and cleanup after a
  directory is removed or its name is replaced;
- zero-budget name allocation failure leaving neither a handle nor a temporary
  directory behind;
- symlinks inside a `TempDir` being unlinked rather than traversed into an
  external target.

On Linux, compile the native fixture with the bridge and fixture helpers to
exercise real same-device bind mounts of a directory and a regular file. These
cases need mount permission in the test's namespace and an outside directory
containing only `secret.txt` on the same filesystem as the test root.

```sh
cc -std=c11 -Wall -Wextra -Werror -pthread -DKEEL_ATOMIC_TEMP_TEST_HOOKS \
    std/fs/atomic_temp/native.c tests/dwu/071/test_hooks.c \
    tests/dwu/071/native_test.c -o "$scratch/native_test"
"$scratch/native_test" --bind-mount "$scratch/root" "$scratch/outside"
```
