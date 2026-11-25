#!/usr/bin/env python3
import os, sys

build_dir = os.path.abspath(sys.argv[1] if len(sys.argv) > 1 else "build")
link_txt = os.path.join(build_dir, "CMakeFiles", "keelc.dir", "link.txt")
with open(link_txt, "r") as f:
    toks = f.read().strip().split()

out = []
seen = set()
# Extract everything after "-o keelc"
idx = 0
for i, t in enumerate(toks):
    if t == "-o" and i + 1 < len(toks):
        idx = i + 2
        break

for t in toks[idx:]:
    if t in ("libkeel_driver.a", "libkeel_build.a", "libkeel_comptime.a"):
        continue
    if t.endswith(".a") and not os.path.isabs(t):
        t = os.path.join(build_dir, t)
    if t not in seen:
        seen.add(t)
        out.append(t)

# When linking C++ static archives via lld directly, we also need libstdc++ and libgcc_s
for extra in ["/usr/lib/gcc/x86_64-linux-gnu/12/libstdc++.so", "/usr/lib/gcc/x86_64-linux-gnu/12/../../../x86_64-linux-gnu/libgcc_s.so.1", "-lpthread"]:
    if extra not in seen:
        out.append(extra)

rsp_path = os.path.join(build_dir, "keel_backend_libs.rsp")
with open(rsp_path, "w") as f:
    f.write("\n".join(out) + "\n")
print(f"Wrote {len(out)} linker entries to {rsp_path}")
