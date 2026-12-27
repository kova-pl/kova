# KOV-1995 · Function-local source facts

`source_graph.py` is an executable reference model, not a compiler pass. Its inputs are explicit events for one function revision and one execution path. Use the KOV-1991 local identity as the root of a place, followed by projections from outermost to innermost. Supply all tracked field paths on write; the optional variant selects the active payload. No inactive payload is live.

For KOV-1996, resolve `current[place]` into `facts` and inspect both `state` and `generation`. Declaration starts unwritten. A write introduces a new generation; loans, captures and ownership transfer preserve it. A moved source and a live destination can therefore refer to the same generation. Check the subtree before whole-place access: a live parent may contain moved fields. Cleanup drops remaining live storage, not transferred fields. `sources` references earlier events within this graph only. Neither event offsets nor generation counters are cross-run cache keys.

Staging keeps a pending transfer outside the fact stream until publication. It never grants a read of an unwritten value. The model does not infer events from HIR, merge control-flow paths, or verify generated cleanup code. The Kova fixture separately checks observable move and reinitialization behavior.

From the repository root, with the LLVM SDK on PATH:

```powershell
python -B tests/cli/resource-facts-identity/test_source_graph.py ..\kova\build\win-rel\kova.exe
```
