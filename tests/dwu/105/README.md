# DWU w5-105: isolated HTTP recovery

Run from the repository root after building `build/keelc`:

```sh
tests/dwu/105/run_tests.sh
```

The runner checks formatting, compiles the acceptance program, runs it in
regular and `--sanitize=mem` modes, validates whitespace and `git diff --check`,
and requires a clean worktree.

`main.keel` covers:

- normal response pass-through and ordinary handler-error pass-through;
- panic and arithmetic-trap containment into a fixed safe 500 response;
- structured reporting of the request method, path and trap kind;
- reporter traps contained without replacing the safe recovery response;
- cancellation raised by the reporter while handling an isolated fault, which
  must return `Canceled(reason)` instead of a 500;
- reporter teardown of an idle scope with a caller token that aliases its
  child token;
- reporter cancellation and teardown of an idle scope and its parent token,
  preserving the parent's cancellation reason;
- pre-canceled requests and cancellation racing a handler trap, both preserving
  the cancellation reason instead of producing a 500;
- cancellation raised while a trapped handler unwinds, which must suppress both
  the recovery report and the 500 response;
- cancellation raised by handler cleanup overriding a successful response;
- sibling requests continuing after another request traps;
- balanced request-isolation lifecycle counters and cancel-token waiters.

Expected final runner line:

```text
dirty_files=0
```
