#!/usr/bin/env python3
import os
import shlex
import subprocess
import sys

build_dir = os.path.abspath(sys.argv[1] if len(sys.argv) > 1 else "build")
link_txt = os.path.join(build_dir, "CMakeFiles", "keelc-bootstrap.dir", "link.txt")
build_ninja = os.path.join(build_dir, "build.ninja")

raw_toks = []
if os.path.exists(link_txt):
    with open(link_txt, encoding="utf-8") as f:
        toks = shlex.split(f.read())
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
            if line.startswith(("build keelc-bootstrap:", "build keelc-bootstrap.exe:")):
                in_keelc = True
                continue
            if in_keelc:
                if not line.startswith(" "):
                    break
                stripped = line.strip()
                if stripped.startswith("LINK_LIBRARIES ="):
                    link_line = stripped.split("=", 1)[1].strip()
                    if sys.platform == "win32":
                        link_line = link_line.replace("\\", "/")
                    raw_toks = shlex.split(link_line)
                    break
else:
    raise SystemExit(f"Cannot find {link_txt} or {build_ninja}")

if not raw_toks:
    raise SystemExit("Cannot find native link libraries for keelc-bootstrap")

out = []
seen = set()
for t in raw_toks:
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
    cxx = sys.argv[2] if len(sys.argv) > 2 else os.environ.get("CXX", "c++")
    extras = []
    for library in ("libstdc++.so", "libgcc_s.so.1"):
        path = subprocess.check_output([cxx, f"-print-file-name={library}"], text=True).strip()
        if not os.path.isfile(path):
            raise SystemExit(f"{cxx} could not locate {library}")
        extras.append(os.path.abspath(path))
    extras.append("-lpthread")

for extra in extras:
    if extra not in seen:
        out.append(extra)

rsp_path = os.path.join(build_dir, "keel_backend_libs.rsp")
with open(rsp_path, "w") as f:
    f.write("\n".join(out) + "\n")
print(f"Wrote {len(out)} linker entries to {rsp_path}")
