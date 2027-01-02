# Bounded application replay

Run from the repository root with a configured compiler and Z3 on PATH.
The tests require solver evidence. TLC and P are optional and unused.

```sh
ctest --test-dir build/local-dev -R 'kov19(2[234789]|3[0-6])|bmc_model' --timeout 300 --output-on-failure
python3 -B -m tools.fv_verify.bmc_refund > /tmp/refunds.json
PYTHONPATH=tests python3 -B -c 'from test_kov1933_bmc_pool import compare; print(compare("buggy_capacity_breach"))'
python3 -B -c 'from tools.fv_verify.bmc_cancel import replay; print(replay("double"))'
```

| Case | Step bound | Expected evidence |
| --- | ---: | --- |
| KOV-1933 | 4 | Two requests and two acquisitions exceed capacity one. A release from initial Idle underflows at step 1. A forced claim and return cycle exposes a second release at step 4. The guarded pool stays within capacity and accounts for faulted owners. |
| KOV-1934 | 6 | Cancellation leaves balance 1 on a leak, −1 on double return and 0 on clean cleanup. |
| KOV-1935 | 6 | Two stale reads lead to 120 paid at step 4. Lost acknowledgement and blind retry reach 120 at step 3. Reservation and same-key deduplication hold payouts to 60. |
| KOV-1936 | Same as input | Missing decisions or observations block corroboration. Build or schema drift and reordered decisions require review. |

The pool uses the KOV-1889 transition model from commit `cf15e03b1`. Its independent
enumerator and the incremental SMT search compare shortest failure depths.
The cancellation fixture uses the KOV-1876 leaky Sim prefix for all three cases.
The real worker blocks on a cancellable channel receive. The fixture varies the
lease cleanup after cancellation and models the lease with an integer balance.
A model-only finish step remains in `unmapped`. No new await semantics are involved.

The KOV-1987 export uses the KOV-1915 input pack from `7e9e15bf5`. Read the
`events` pairs in each case in order. Pass the case name and pairs to
`tools.fv_verify.bmc_refund.replay` to reconstruct the rows. Actors a and b
identify separate transaction keys. Each 60-unit request is valid in isolation.
Only the cumulative external amount measures the payout invariant. After a lost
acknowledgement, deduplication leaves the outcome unknown until exact readback.

The OBS suite checks controlled Sim decisions, ledger transcript hashes and
runtime outcomes. It keeps the case, goal, depth, classification and digests
for review. A matching replay releases only the trace from evidence quarantine.
The native KOV-1906 fixture retains FAILED status and blocks inheritance across
spec changes. No proof facts are recovered from a bounded failure.

All results cover finite sequential interleavings. Liveness and fairness are
unchecked. The suites make no claims about production scheduling, external
payment providers or unbounded safety.
