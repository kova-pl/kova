# RFC 0063 R1 — safety obligations

`decision_table.json` is a fixture contract, not compiler enforcement. Read rows in
`tests/cli/safety-obligations/cases.json` by their `columns` names. The lowercase
RFC 0012 `status` is input; uppercase `verdict` and policy `decision` are expected
outputs. `status_exit` is keyed by verdict. Exit zero alone does not prove safety.

Apply the first matching condition in precedence order. `rechecked` models a
trusted consumer checking evidence for the same build and scope, not a string
that a plugin may supply to authenticate itself. Counts and guard availability
are synthetic. A guard retained at runtime is not a successful proof.

Run `python -B -m unittest discover -s tests/cli/safety-obligations -v` from the
repository root. Set `KOVA_BIN` to a built executable for the zero-target CLI check.
