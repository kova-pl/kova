"""TRV Formal Verification Research (Isolated PoC on lane/trv-formal-verif).

Strict isolation boundary:
- Never modifies production compiler (`stage1/`), runtime (`src/`, `rt/`), or stdlib (`std/`).
- Every capability reports explicit verification level (`smt_verdict`, `checkable_certificate`,
  `kernel_checked`, `bounded_oracle`, `unsupported`) without conflating them.
"""
