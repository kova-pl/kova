# Error Boundary Report

## APPLIES_WHEN

Adding or reviewing a module boundary that returns a typed error report.

## RULES

- Use `Report[E]` for library and service boundaries. Preserve the boundary error type and context tree. Do not forward `AnyError` through a bare `?`.
- Use `.or_raise(...)` when the result already contains `Report[E]`. Use `.or_raise_from(...)` when the lower layer returns `E`. Choose the next boundary error explicitly.
- Use `Report.from_status(err)` for errors implementing both `ErrorDisplay` and `ErrorStatusProvider`. Keep `Report.new(err)` for errors whose status is assigned at the boundary.
- Classify failures with `ErrorStatus` and implement `ErrorStatusProvider` when an error carries its own status. Use `into_persistent()` after retry budget is exhausted.
- For a flat struct `@derive(Error)`, provide `message: String` and either `code: String` or `kind` with `ErrorDisplay` or `Display`. An optional `status: ErrorStatus` generates the status provider.
- At observation boundaries, pass the `Report[E]` to `std.obs.record_failure`. Keep the report JSON and packet site ID intact.
