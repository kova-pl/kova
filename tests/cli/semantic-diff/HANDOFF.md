# KOV-1916 evidence handoff

Local collection used the pre-#959 compiler supplied by the requester. The
full run at code checkpoint `e8af5e2ff` produced 114 cases, 559 observations,
and 184 reported gaps. The numeric adapter returned 288 backend rows (197
upstream PASS and 91 SKIPPED); those upstream PASS results are not a claim of
cross-consumer equivalence. G1 returned 7 proved, 9 failed and 7 unknown
function results. TLC was unavailable. Direct fallback and unsupported
backends remain gaps. The report was validated offline.

For `i64.min_rem_neg_one`, the shared fixture returned zero in Debug and
Release, for both comptime and runtime entry points. Its verifier reported a
failed goal; the G1 corpus separately reported the `a=MIN, d=-1`
counterexample. The E1 oracle reported signed division overflow and Z3 WD
rejected the input. These observations and the draft expectation are separate
records; a proof counterexample is not a confirmed runtime replay.

The full and selected collection commands and validation procedure are in the
tooling README. Generated reports contain host paths and should be kept out of
the repository. Local `unittest` and boundary guard results must be repeated
on the final checkout; see the change handoff for the actual result.

## Remaining limitations

- The current classifier intentionally leaves all but the isolated draft
  discrepancy unresolved; it does not yet perform general cross-source
  pairing or emit implementation-error verdicts from collected observations.
- Shared-source execution and proof exist only for the remainder anchor.
  Other arithmetic, short-circuit and first-failure cases still need shared
  fixtures, actual path validation and counterexample replay. The trace
  adapter retains full upstream sequences rather than splitting all paths.
- `--validate-only` verifies the saved report's shape and digest. It does not
  rerun the programs or check stored source hashes against the current tree.
  The digest detects accidental corruption, not deliberate tampering.
- Run the full suite with a #959 compiler on the remote Linux x64 builder;
  this local compiler is known to predate that PR. Do not interpret `unknown`
  as a proof or as a permanent absence of support.

On 2026-12-28, PR #959 was OPEN at `d5ea23148`; remote main was
`653087cfa31903bb6083a3073e9cb3eb8b2ffd0d`. Linear listed KOV-1916 as Ready,
blocked by KOV-1894, KOV-1893 and KOV-1867, and blocking KOV-2042. Recheck
these relationships and main before final sign-off. The issue assigns fixes
and final reruns to work items 207, 209 and 212. No notification was sent.
