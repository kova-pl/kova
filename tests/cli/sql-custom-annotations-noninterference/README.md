# KOV-2029: SQL samples and custom metadata non-interference

Scope is test/example only. No `compiler/`, `std/`, `runtime/`, or C++ edits,
no new keywords, and no relaxed safety checks.

## Regression contract

- `@auth`, `@rate_limit`, and `@post` are passive metadata on handler
  declarations. `@auth` is **not** a general annotation-vs-business-consistency
  gate: mutating, reordering, or removing it never changes execution result,
  failure order, permission decisions, or emitted LLVM dependencies.
- Explicit routing, admission order, transaction decisions, and retry values
  remain authoritative. Positive controls mutate that explicit code and show
  the behavior changes.
- `@sql` and custom `@annotation` declarations only mark declarations. Three
  R22 cases confirm ordinary execution, failure order, and permission outcomes
  are unchanged:
  1. same annotation name declared in two different packages (`同名异包`);
  2. field annotations present while their rulepack (`@derive(SqlRow/Json)`) is
     not selected (`未选择规则包`);
  3. a declared custom annotation with no compile-time handler (`无处理器`).

## Fixtures

- `examples/sql_demo/v1_spring_aop_replacement_noninterference.kova` is the
  executable twin of `examples/sql_demo/v1_spring_aop_replacement.kova`. The
  original sample's pure-Kova SQL engine still calls retired std APIs
  (`Bytes.create`, `owned_with_capacity`, `try_owned_with_capacity`) on this
  baseline, so it cannot compile here. The twin keeps the sample's annotation
  block verbatim and mirrors its admission, transaction, and retry contract.
- `fixtures/r22_common.kova` is the shared explicit gate for the R22 cases.
- Every control mutates only text between `// BEGIN-*` / `// END-*` markers in
  the twin; the suite asserts code outside those markers is never changed.
