# GooseShuffle and PlayerManager

From the repository root, build either program in debug mode to keep executable
contracts enabled. Set `KOVA_BIN` to the public compiler.

```sh
"$KOVA_BIN" build examples/joint_acceptance/goose_shuffle.kova -o goose
./goose
./goose --fail
"$KOVA_BIN" build examples/joint_acceptance/player_manager.kova -o player
./player
./player --fail
python3 -B tests/cli/test_joint_acceptance.py -v Samples
```

GooseShuffle draws four records from a fixed seed and emits the transfers as
JSON from a memory span collector. The extra debit violates the precondition in
`goose_shuffle_rules.kova`. PlayerManager emits a JSON span for activation, retirement,
reuse and final retirement of one inline slot. With `--fail` it leaves the
second generation live and closes the span after reuse. Passing the
retired handle fails the precondition of `read_score` before dereferencing it.

Run `kova verify --json` on each `*_rules.kova` module. The checked functions
are the ones imported by the executables. Their contracts cover bucket count
conservation, generation advancement and the live-handle permission predicate.
The permutation, storage, unsafe read and lifecycle sequence are exercised at
runtime. No whole-program or product proof is claimed. Without Z3 the harness
enumerates goals with `--emit-only` and requires NOT_CHECKED with zero proved.
It also inserts an unauthorized print in a temporary copy of each pure rule.

## Joint acceptance

Run `python3 -B tests/cli/test_joint_acceptance.py -v Joint` with the same compiler.
The tests compare text, JSON and Agent results for source drift, an unavailable
solver, missing proof targets, a skipped generic, incident loss and an impure
call. The incident uses a KOBS v2 wire fixture with a controlled loss counter.
The sample trace above comes from the running program.

The checker owns E0209. Lint reports its own clean result on both revisions.
CTest saves the source, diagnostics and removed codes in `p1_66_delta.json`
in the build directory. Direct unittest runs print the delta and optionally
write it to `KOVA_ACCEPTANCE_DELTA`.
