# Independent Manager audit

Record the Manager revision, model version, rule version and source digest.
The reviewer should derive expected transitions from the published protocol
before inspecting the implementation.

- [ ] Enumerate legal and illegal operations in each state. Compare each
  implementation exit, including errors, to the expected next state.
- [ ] Run both destruction orders A then B and B then A. Check ownership,
  access after release, and exactly one final release in each trace.
- [ ] Inject cancellation before and after each suspension. Confirm the
  shield covers the final release and unwinds on failure.
- [ ] For each trusted premise, record its identifier, scope, a falsifying
  input, deterministic simulation test (DST) seed and replay result.
  Leave verification false when a replay is missing.
- [ ] Pass the four check results and the premise inventory to
  `audit_manager_protocol`. Preserve failing traces alongside the report.

The audit consumes reviewer observations. A passing report covers only the
listed checks and supplied premises. It cannot establish completeness of
the premise inventory or caller coverage.

## Reporting a framework check

Run `kova verify --framework-evidence observations.json --framework-gate
--emit-receipt receipt.json source.kova` for one source file.
Use `kova query --framework-receipt receipt.json --json` to inspect the
recorded scope. Re-run verification to establish current freshness.

The observation JSON contains string fields `model`, `version`, `premises`,
`definitions`, `rule`, `rule_version`, `target`, `source_digest` (SHA-256
of the source), and `outcome`. Supply integer counts `checked`, `units`,
`hits`, and `sites`. Use `contradictory` for conflicting premises and
`exemptions`, `uncovered`, and `counterexample` for diagnostic details.
Only `conforms` with complete coverage and explicit premises can clear
the scoped gate. The observations are supplied by the rule producer.
The receipt digest detects changes and does not authenticate that producer.
