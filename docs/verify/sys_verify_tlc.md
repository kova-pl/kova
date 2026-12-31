# Finite system verification with TLA+ and TLC

The standalone `kova-verify` command checks an explicit finite model of a Kova
protocol. The implementation and the model are separate bodies. A compiler
analysis export can supply source locations. The author remains responsible
for matching the model to the implementation, including bounds, atomicity
and fairness. A successful check applies only to the model and configuration
identified in the receipt.

## Build and run

Run from the repository root on a POSIX host with the native Kova compiler.

```sh
export KOVA_STD_DIR="$PWD/std"
export KOVA="${KOVA:-/private/tmp/wt-kova-next/preview-all-ready/build-mac-rel/kova}"
python3 tools/kova_verify/build.py -o /tmp/kova-verify
fixture=tests/verify/sys_verify_tlc
/tmp/kova-verify validate "$fixture"
/tmp/kova-verify check "$fixture" --emit-only --out /tmp/lock
```

The build script embeds the SHA-256 identities of the lock and adapter from
the same source snapshot it compiles. Direct unstamped builds reject replay.

For live checking, put Java on `PATH` and download `tla2tools.jar` from the
[TLA+ releases](https://github.com/tlaplus/tlaplus/releases). The integration
suite has been run with Java 17 and the 1.7.4 and 1.8.0 releases.

```sh
export KOVA_TLC_JAR=/path/to/tla2tools.jar
/tmp/kova-verify doctor
/tmp/kova-verify check "$fixture" --out /tmp/lock --workers 2 --timeout-ms 60000
/tmp/kova-verify check "$fixture/broken.verify.json" --out /tmp/broken
# The mutant exits 1. Replay its trace without Java.
/tmp/kova-verify diagnose /tmp/broken/tlc.log /tmp/broken/sourcemap.json
```

The good lock has three reachable states. The mutant drops Alice's ownership
check in `TakeBob`. TLC reaches a fourth state with both owners set and reports
`I_Exclusive` at `lock.kova:23:1`. The final transition maps to `lock.kova:14:1`.

`doctor` runs SANY and checks a two-state model with TLC under a 15-second
deadline. An explicit `KOVA_TLC_JAR` takes precedence over `TLC_JAR`. A bad
override fails discovery. With neither set, the verifier looks for
`tla2tools.jar` in `~/.local/share`, `~/.tla`, `/usr/share/java`,
`/usr/local/share/java`, `/opt/homebrew/share/java`, `/opt/tla` and the current
directory. Missing tools produce `UNAVAILABLE` with installation guidance.
`--emit-only` bypasses discovery and execution.

## Option C descriptor

The default input is `verify/`. A project path selects its `verify/` subdirectory
when present. A directory must contain exactly one `*.verify.json` recursively.
Select a file explicitly when there are multiple models. See the
[lock descriptor](../../tests/verify/sys_verify_tlc/verify/lock.verify.json)
and [mutant](../../tests/verify/sys_verify_tlc/broken.verify.json).

```json
{
  "schema": "kova.system.v1",
  "name": "Wake",
  "variables": {"phase": ["Sleeping", "Ready"], "pending": "bool", "slot": [0, 1]},
  "init": {"phase": "Sleeping", "pending": true, "slot": 0},
  "actions": [
    {"name": "Notify", "guard": {"pending": true}, "fair": true,
     "set": {"phase": "Ready", "pending": false},
     "source": {"file": "wake.kova", "line": 8, "col": 1}}
  ],
  "deadlock": false,
  "invariants": [
    {"name": "Consistent", "predicate": {"not": {"phase": "Ready", "pending": true}},
     "source": {"file": "wake.kova", "line": 15, "col": 1}}
  ],
  "liveness": [
    {"name": "Awake", "predicate": {"phase": "Ready"},
     "source": {"file": "wake.kova", "line": 9, "col": 5}}
  ],
  "cover": [
    {"name": "Woke", "predicate": {"phase": "Ready"},
     "source": {"file": "wake.kova", "line": 9, "col": 5}}
  ]
}
```

* Names and enum labels start with an ASCII letter and continue with letters,
  digits or underscores. Rule names are unique. Variables reserve `all`, `any`
  and `not`. Domains are `"bool"` or a nonempty list of distinct enum labels
  or integers from 0 through 2147483647. Each list has one element type.
* A predicate is a Boolean or a nonempty object. Entries are conjoined.
  Variable entries compare against a typed literal. Use `{"not": predicate}`,
  `{"all": [predicate, ...]}` and `{"any": [predicate, ...]}` for composition.
  Raw TLA+ expressions are unsupported. `init` ranges over the declared domains,
  including all values of unconstrained variables.
* At least one guarded action is required. A nonempty `set` assigns literal
  values simultaneously. Other variables stay unchanged. `fair: true` adds
  weak fairness for that action. Every step may stutter under the temporal
  specification. Deadlock checking defaults to enabled and tests whether
  any action is enabled.
* `invariants` must hold in every reachable state. Each `liveness` predicate
  must hold infinitely often under the specified fairness assumptions.
  Each `cover` predicate is an existential reachability query. After a successful
  main check, TLC runs a separate configuration with the negated predicate
  as an invariant. A violation witnesses reachability. An unreachable goal
  records `false` and does not fail the safety or liveness check.
* Each action or property needs a one-based `source` or a `symbol` such as
  `"bounded_lock.TakeAlice"`. For symbols, pass `--analysis file.json` with a
  `keel.analysis.v1` export produced by `kova check --emit-analysis=file.json
  source.kova`. The loader resolves a unique `functions[].qualified_name`
  and its `span`. Alternatively, attach the full descriptor under
  `system_model` in a `keel.analysis.v1` document and pass it directly.
  A bare analysis export supplies no transition relation.

## Execution and evidence

The standalone CLI writes to `verify-out/` or `--out DIR`. Use a dedicated
directory. A per-directory lock excludes concurrent writers. Each check
retires old receipt, log, diagnostic and manifest files before loading its
model. The manifest lists this run's artifacts. The CLI writes the receipt
last and prints it as JSON. No previous receipt is reused.

| Exit | Outcome |
| --- | --- |
| 0 | Successful validation, probe, replay or emission, or a completed finite check |
| 1 | TLC counterexample |
| 2 | Usage, descriptor, replay or artifact error with a JSON error report |
| 3 | Unavailable tool, timeout, cancellation or incomplete backend execution |

The live backend uses a private temporary directory and runs each tool in a
private child process group via `/bin/sh`. Default limits are one worker,
512 MiB Java heap and 60000 ms total wall time across SANY, TLC and cover
queries. Set `--workers` to 1–64 and `--timeout-ms` to 1–86400000. SIGINT,
SIGTERM or creation of the path given to `--cancel-file` cancels the run.
The child group is terminated and reaped. The deadline covers tool execution.
The native CLI uses a 256 MiB arena for input, generated artifacts and logs.

| Artifact | Meaning |
| --- | --- |
| `System.tla`, `System.cfg` | Executable module and main model configuration |
| `C_0.cfg`, `C_1.cfg`, … | Independent reachability checks in descriptor order. Receipt keys retain case-sensitive operator names. |
| `sourcemap.json` | `operators` maps `A_`, `I_`, `L_`, `C_` names to Kova file, line and column |
| `manifest.json` | SHA-256 of descriptor, optional analysis and emitted artifacts |
| `tlc.log` | Main TLC output when available, or SANY failure output |
| `diagnostics.json` | Counterexample kind, mapped operator and ordered states with values in TLC spelling |
| `receipt.json` | `kova.system.receipt.v1` evidence, digests, version, counts, budget, cover results and cache key |

Only `FINITE_MODEL_CHECKED` denotes a successful live check. It requires
completion output and a nonempty explored state space. `EMITTED_ONLY`,
`COUNTEREXAMPLE`, `UNAVAILABLE`, `TIMEOUT`, `CANCELLED` and `TOOL_ERROR`
remain distinct. Missing state counts are null. The cache key covers the
receipt schema, manifest digest, evidence level, TLC version, worker budget
and timeout. Verify file digests before consuming archived evidence.

Deadlocks point to the last action when available. Unmapped states have
a null source. Older TLC versions omit the violated liveness name. The
diagnostic resolves that location only if one liveness property exists.

## Regression checks

```sh
python3 -B tests/verify/sys_verify_tlc/test_sys_verify.py
python3 -B scripts/check_cpp_loc_guard.py --enforce --limit 15466
```

The suite builds the CLI and exports real compiler spans. Offline cases run
without Java, including trace replay and cache invalidation. The live case
emits a structured skip if tools are unavailable with no configured jar.
A broken explicit configuration fails the live test.
