# KOV-2101 published cursor checks

From the repository root, set `KOVA_BIN` to the absolute candidate executable.
Run `python3 -B tests/cli/test_kov2101_cursor_published.py "$KOVA_BIN"` for the
isolated matrix. The test deletes each producer source after publication.
Only the separate runtime test uses linkable source implementations.

```sh
export KOVA_SOURCE_ROOT="$PWD" KOVA_STD_DIR="$PWD/std" KOVA_NO_CACHE=1
F="$PWD/tests/fixtures/kov2101"
W=$(mktemp -d)
mkdir "$W/a" "$W/b" "$W/c"
cp "$F/provider/cursor_api.kova" "$W/a/"
cp "$F/wrapper/cursor_wrap.kova" "$W/b/"
(cd "$W/a" && "$KOVA_BIN" check cursor_api.kova --emit-bmeta) > "$W/b/cursor_api.bmeta"
(cd "$W/b" && "$KOVA_BIN" check cursor_wrap.kova --emit-bmeta) > "$W/c/cursor_wrap.bmeta"
cp "$W/b/cursor_api.bmeta" "$W/c/"
cp "$F/clients/current_row.kova" "$W/c/main.kova"
(cd "$W/c" && "$KOVA_BIN" check main.kova --json)
cp "$F/clients/stale_capture.kova" "$W/c/main.kova"
(cd "$W/c" && "$KOVA_BIN" check main.kova --json)
```

The first client succeeds. The second exits 1 with E0712. Substitute the
following clients in the last step for downstream review.

* KOV-2119 checks stored closure capture in `stale_capture` and the owned
  copy across advance, close and suspension in `owned_snapshot` (success).
* KOV-2125 checks `overwrite_err` and `pinned_reuse` (E0712). Run
  `"$KOVA_BIN" run --opt=0 "$F/lease_test.kova"` for generation and range proofs.
* KOV-2135 checks `stable_external` and `current_row` (success). The CLI
  matrix also checks malformed and insufficient proofs (KFCT0003).
