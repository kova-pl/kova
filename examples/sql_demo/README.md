# Experimental SQL demo

This example contains the experimental pure-Keel SQL engine, its file-backed
journal, and the demos that exercise them. The engine is outside the standard
library and has no `std.sql` export. Demo programs import the local `sql` module.

From the repository root, run `kova run examples/sql_demo/std_sql_real_demo.keel`
for a file-backed example or `kova run examples/sql_demo/std_sql_comprehensive.keel`
for the engine regression suite.
