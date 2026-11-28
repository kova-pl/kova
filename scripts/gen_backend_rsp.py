#!/usr/bin/env python3
import os
import shlex
import subprocess
import sys

build_dir = os.path.abspath(sys.argv[1] if len(sys.argv) > 1 else "build")
candidate_targets = ("keelc-bootstrap", "keelc-seed-boot")
build_ninja = os.path.join(build_dir, "build.ninja")

raw_toks = []
for target in candidate_targets:
    link_txt = os.path.join(build_dir, "CMakeFiles", f"{target}.dir", "link.txt")
    if os.path.exists(link_txt):
        with open(link_txt, encoding="utf-8") as f:
            toks = shlex.split(f.read())
        idx = 0
        for i, t in enumerate(toks):
            if t == "-o" and i + 1 < len(toks):
                idx = i + 2
                break
        raw_toks = toks[idx:]
        if raw_toks:
            break

if not raw_toks and os.path.exists(build_ninja):
    prefixes = tuple(
        prefix
        for target in candidate_targets
        for prefix in (f"build {target}:", f"build {target}.exe:")
    )
    with open(build_ninja, "r", encoding="utf-8") as f:
        in_target = False
        for line in f:
            if line.startswith(prefixes):
                in_target = True
                continue
            if in_target:
                if not line.startswith(" "):
                    in_target = False
                    continue
                stripped = line.strip()
                if stripped.startswith("LINK_LIBRARIES ="):
                    link_line = stripped.split("=", 1)[1].strip()
                    if sys.platform == "win32":
                        link_line = link_line.replace("\\", "/")
                    raw_toks = shlex.split(link_line)
                    break

if not raw_toks:
    raise SystemExit(
        f"Cannot find native link libraries for {candidate_targets} in {build_dir}"
    )

# Unwrap compiler-driver -Wl,... flags into direct lld arguments (e.g. -rpath <dir>).
lld_toks = []
for t in raw_toks:
    if t.startswith("-Wl,"):
        lld_toks.extend(part for part in t[4:].split(",") if part)
    else:
        lld_toks.append(t)

out = []
seen = set()
for i, t in enumerate(lld_toks):
    if (t.endswith(".a") or t.endswith(".lib")) and not os.path.isabs(t):
        cand = os.path.join(build_dir, t)
        if os.path.exists(cand):
            t = cand
    # Preserve positional flag pairs like `-rpath <dir>` even if <dir> repeats,
    # while deduplicating standalone libraries.
    prev = lld_toks[i - 1] if i > 0 else ""
    if t in ("-rpath", "-L") or prev in ("-rpath", "-L"):
        out.append(t)
    elif t not in seen:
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
    extras.extend(["-lpthread", "-lm", "-ldl"])

for extra in extras:
    if extra not in seen:
        out.append(extra)

rsp_path = os.path.join(build_dir, "keel_backend_libs.rsp")
with open(rsp_path, "w", encoding="utf-8") as f:
    f.write("\n".join(out) + "\n")
print(f"Wrote {len(out)} linker entries to {rsp_path}")
