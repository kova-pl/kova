# FV-4 PIR cleanup checks

Use Python 3.10 or newer with the Z3 Python bindings (`z3-solver`) and set
`KOVA_BIN` to a native Stage-1 compiler. From the repository root run

```sh
python3 -B tests/verify/fv_pir_cleanup/test_fv_pir_cleanup.py -v
```

Set `FV_TRACE=1` to print the shortest completed SAT witness found for each
mutant. Each step shows the action, the two-bit live field mask **before** the
action (low bit for `a`), and the ordered effects. A nonzero generation number
identifies the action that initialized the value.

## What the proof covers

`model.py` checks all feasible symbolic action sequences through eight source
effects. The universe contains three independent locals, two owned fields of a
pair, a temporary, a function scope and one repeatable loop scope. Each effect
includes its synchronous cleanup. A suspended execution can only resume or
cancel. An unstarted frame has no registered actions. Shorter completed paths
stutter. Open prefixes are checked for safety, with discharge required at
replacement and scope exit. There is no termination assumption.

- KOV-2002 guarded branches use a registration position and an armed bit.
  Reassignment preserves the position. Each generation has separate issued,
  dropped and transferred bits. A move ends the source obligation. The live
  harness also follows the receiving `consume` pod.
- KOV-2070 construction registers rollback for `p.a` before evaluating
  `p.b`. On success the aggregate guard controls the field guards. On
  `?` failure only already constructed fields participate in rollback.
- KOV-2142 settlement runs before the store. A projection tests its ancestor
  without consuming it. The reserved address denotes the same field for the
  old drop and the new store.
- Each registration pushes a new execution slot ahead of older entries.
  Z3 checks every enabled cleanup against its reverse source position,
  including holes for skipped entries. `break` and `continue` pop only the
  current iteration. A deferred marker observes ordering, and
  `errdefer` runs only on error. A separate lifetime token requires
  exactly one `storage.dead` immediately after the temporary's scope-exit
  destructor. SET reuses its storage and transfer ends the local obligation.

The solver must return UNSAT for the disjunction of all violations. Each
mutant must return SAT for its designated violation and the same action
sequence must be safe in the clean model. Unknown or timeout fails the test.

## Live comparison

The suite compiles `probe.kova` with `KOVA_CLEANUP_VERIFY=1` at optimization
levels 0 and 2. At each level it compares 14 structured paths and four frame
paths against constrained replays of the same Z3 model. Literal item IDs bind
generation tokens to concrete payloads. The reader executes block roots,
nested expressions, registrations, branches, and resolved calls. For each
probe, guard conditions identify the sites independently of AUX. The suite
checks their counts against the source obligations, compares their IDs with
the annotated branches and requires coverage across inputs. Removing AUX
must fail this comparison even when all destructor effects are unchanged.

The split-frame interpreter follows the emitted init, resume and destroy
functions with successful allocation, a null context and output pointer, and
a scheduler that suspends at both yields. It carries actual field stores,
dispatch state, flags and cleanup-mask bits across calls. The four cases
destroy the frame before starting, at each yield, and after normal completion.
Two additional checks remove destructor calls from copies of the emitted
binary and compare the resulting traces to the corresponding SAT mutants.

The separate `replacement.kova` regression exercises two sibling stores.
The bootstrap compiler predates the verifier fix and rejects this valid
input. Only this regression disables the bootstrap gate to emit the blob
and build the test harness. The harness imports the checkout's PIR verifier
and calls `cleanup_verify` on the original and three copies. Removing the
store, redirecting its reserved pointer after the old drop, or moving the
binding past the store must each report `double_drop`. The verifier credits
a reserved store only for a single immutable binding earlier in the same
block's execution order.

These checks establish bounded properties of the model and agreement for the
listed compiler paths. They do not prove arbitrary CBPIR programs, arbitrary
destructor bodies or concurrent scheduler behavior.
