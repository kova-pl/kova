# Stage-1 check and KIR verification

Check-only compilation runs semantic analysis and lowering together. The
lowerer records instruction lines for its consumers while skipping the
whole-module text buffer. Nested expression captures still use temporary
buffers because their enclosing forms depend on the captured statements.
KIR, LLVM IR, and backend output requests use the materializing path.

The semantic passes still collect declarations and signatures, evaluate
comptime constants, validate schemas and traits, lower function bodies,
check body effects, validate aggregate layouts, and run the manager
suspension check. Type, move, view, borrow, and effect diagnostics from
those passes retain their original source locations.

The post-lowering passes consume the same instruction forms and source
anchors in the same order.

- Reachability pruning removes lexical successors of explicit exits in
  both line blocks and inline blocks. The check report still has the
  frontend's unreachable-code lints.
- The default lowering verification runs the closure-conversion contract
  check followed by the cleanup-insertion contract check. The closure and
  cleanup passes use the same KIR verifier as the text-producing path and
  report the same `E9901` diagnostics.
- When lowering verification is disabled, the direct check path runs the
  final KIR contract verifier. The multi-target report path follows its
  existing policy and omits post-lowering verification in that mode.
- Suspension-borrow verification parses the reachable lines into an
  in-memory KIR module when suspension is possible. It uses the same
  call-graph and liveness analysis to diagnose `E0912`. The parser retains
  source locations and skips rebuilding function text for code generation.
- Bmeta generation reads the semantic state. Analysis JSON also indexes
  the reachable function bodies, using the same term encoding as the
  text-producing path.

LLVM coroutine frame verification runs during backend lowering for
commands that request backend output.
