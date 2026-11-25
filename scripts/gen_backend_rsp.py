#!/usr/bin/env python3
import os
import shlex
import sys

build_dir = os.path.abspath(sys.argv[1] if len(sys.argv) > 1 else "build")
link_txt = os.path.join(build_dir, "CMakeFiles", "keelc.dir", "link.txt")
build_ninja = os.path.join(build_dir, "build.ninja")

raw_toks = []
if os.path.exists(link_txt):
    with open(link_txt, "r") as f:
        toks = f.read().strip().split()
    idx = 0
    for i, t in enumerate(toks):
        if t == "-o" and i + 1 < len(toks):
            idx = i + 2
            break
    raw_toks = toks[idx:]
elif os.path.exists(build_ninja):
    with open(build_ninja, "r") as f:
        in_keelc = False
        for line in f:
            if line.startswith("build keelc:") or line.startswith("build keelc.exe:"):
                in_keelc = True
                continue
            if in_keelc:
                if not line.startswith(" "):
                    break
                stripped = line.strip()
                if stripped.startswith("LINK_LIBRARIES ="):
                    raw_toks = shlex.split(stripped.split("=", 1)[1].strip())
                    break
else:
    raise SystemExit(f"Cannot find {link_txt} or {build_ninja}")

skip_libs = {
    "libkeel_driver.a",
    "libkeel_build.a",
    "libkeel_comptime.a",
    "keel_driver.lib",
    "keel_build.lib",
    "keel_comptime.lib",
}

out = []
seen = set()
for t in raw_toks:
    if os.path.basename(t) in skip_libs:
        continue
    if (t.endswith(".a") or t.endswith(".lib")) and not os.path.isabs(t):
        cand = os.path.join(build_dir, t)
        if os.path.exists(cand):
            t = cand
    if t not in seen:
        seen.add(t)
        out.append(t)

# When linking C++ static archives via lld directly, append the host C++ runtime
if sys.platform == "darwin":
    extras = ["-lc++"]
elif sys.platform == "win32":
    extras = ["msvcprt.lib"]
else:
    extras = [
        "/usr/lib/gcc/x86_64-linux-gnu/12/libstdc++.so",
        "/usr/lib/gcc/x86_64-linux-gnu/12/../../../x86_64-linux-gnu/libgcc_s.so.1",
        "-lpthread",
    ]

for extra in extras:
    if extra not in seen:
        out.append(extra)

rsp_path = os.path.join(build_dir, "keel_backend_libs.rsp")
with open(rsp_path, "w") as f:
    f.write("\n".join(out) + "\n")
print(f"Wrote {len(out)} linker entries to {rsp_path}")
