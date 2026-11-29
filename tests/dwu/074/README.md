# DWU w4-074: request isolation

Run from the repository root:

```sh
tests/dwu/074/run_tests.sh
```

The runner selects a compiler that can link this worktree's runtime, then runs
both acceptance programs in regular and `--sanitize=mem` modes. It also checks
formatting, `git diff --check`, and whitespace.

`main.keel` covers:

- normal completion, bounded handler failure, and defer/errdefer/arena cleanup;
- panic, arithmetic-trap and real quota-exhaustion containment;
- sibling isolation where one trapped request leaves another request and its
  token untouched;
- pre-canceled requests, child-scope cancellation, inherited parent
  cancellation, idempotence, and reason-zero discrimination;
- cancellation while a handler is parked, and cancellation during handler
  cleanup/rollback;
- cancellation precedence over `Ok`, `Err`, and traps, including nested
  isolation frames with both shared and parent/child scopes;
- `AnyError` destruction when cancellation overrides a handler failure;
- deterministic cancel-first, handler-first, and concurrent race matrices for
  both ordinary completion and trap completion;
- repeated lifecycle rounds requiring zero active isolates, waiters, hooks,
  token waiters, and balanced outcome counters.

`entry_test.keel` exercises the optional free-function spelling
`std.err.request_isolation.entry.isolate` in a program that does not load
`std.err`. Stage-1 keeps free function names in one global namespace and
reserves `isolate` for the trap primitive, so programs that import `std.err`
must use `request_isolate(scope, token, handler)` or
`scope.isolate(token, handler)`.

Expected final line:

```text
dirty_files=0
```
