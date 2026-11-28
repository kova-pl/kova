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
`KEEL_ATOMIC_TEMP_TEST_HOOKS`, which enables deterministic collision and
staging-error injection only in this test binary.

The suite runs the same executable in regular mode and with
`--sanitize=mem`, requires identical output with `skipped=0`, verifies that no
`.keel-atomic-*` staging file remains, checks that an external symlink target
is untouched, executes `git diff --check`, and reports `dirty_files=0`.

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
- injected staging permission failure and invalid/overlong paths without
  leaks;
- `TempDir` creation, nested file/directory teardown, `keep`/`persist`,
  collision retries and uniqueness, and cleanup after an externally removed
  directory;
- zero-budget name allocation failure leaving neither a handle nor a temporary
  directory behind;
- symlinks inside a `TempDir` being unlinked rather than traversed into an
  external target.
