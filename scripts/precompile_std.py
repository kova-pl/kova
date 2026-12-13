"""Precompile battery packages into a target-specific offline SDK overlay."""

import argparse
from contextlib import contextmanager
import errno
import gzip
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import tarfile
import tempfile
import time

from generate_std_capability_index import FILE_LIST, generate, scan_std, signatures_in_module


ROOT = Path(__file__).resolve().parents[1]
TRIPLE = re.compile(r"[A-Za-z0-9_]+(?:-[A-Za-z0-9_.]+){2,}")
SDK_ABI = 2
SCALAR_TYPES = {
    "void", "bool", "String", "i8", "i16", "i32", "i64", "isize",
    "u8", "u16", "u32", "u64", "usize", "f32", "f64",
}
LLVM_DEFINITION = re.compile(r'^define [^@\n]+@("([^"]+)"|([-\w.$]+))\(', re.MULTILINE)
LLVM_LINKAGE = re.compile(r"^(?:weak(?:_odr)?|linkonce(?:_odr)?|available_externally) ")


def archive_ir(ir, summary):
    # Only expose portable call boundaries. The object contains its own
    # implementation closure, including private and generic callees.
    candidates = {}
    owner = summary["package"]
    def eligible(fn):
        return (not fn.get("type_params") and not fn.get("comptime") and not fn.get("extern_abi")
                and not any(fn["param_mut"]) and not any(fn["param_move"])
                and not any(row["name"] in ("may_suspend", "export") for row in fn.get("annotations", [])))

    for fn in summary["fns"]:
        if not eligible(fn):
            continue
        name = fn["name"]
        symbol = f"$pkg.{len(owner)}_{owner}{len(name)}_{name}" if summary.get("qualified_imports") else name
        candidates["keel_fn_" + symbol] = symbol
    if not summary.get("qualified_imports"):
        for method in summary["methods"]:
            if eligible(method) and not method.get("trait"):
                symbol = "$method." + method["name"]
                candidates["keel_fn_" + symbol] = symbol
    exports = []

    def isolate(match):
        symbol = match[2] or match[3]
        header = match[0]
        if header.startswith(("define internal ", "define private ")):
            return header
        definition = LLVM_LINKAGE.sub("", header.removeprefix("define "))
        if symbol in candidates:
            exports.append(candidates[symbol])
            return "define weak " + definition
        return "define internal " + definition

    return LLVM_DEFINITION.sub(isolate, ir), sorted(exports)


def package_entries(root, requested):
    manifest = json.loads((root / "contracts/std_core_manifest.json").read_text(encoding="utf-8"))
    batteries = {
        name: row for name, row in manifest["packages"].items()
        if name.startswith("std.") and row["tier"] not in ("TIER1_FREEZE", "INTERNAL_ONLY")
    }
    sources, modules = scan_std(root, batteries, manifest.get("query_files"))
    modules = {name: source for name, source in modules.items() if signatures_in_module(source, sources, modules)}
    if requested:
        for name in sorted(set(requested)):
            if name not in modules:
                raise ValueError(f"no battery package entry for {name!r}")
            yield name, modules[name]
        return

    # Select the canonical import for each declared package. Split modules
    # without a matching entry use the source file that imports the other
    # members, then the shortest import path for that entry.
    entries = {}
    for name, source in modules.items():
        declared, _, imports = sources[source]
        rank = (declared != name, name.count("."), -len(imports), name)
        if declared not in entries or rank < entries[declared][0]:
            entries[declared] = (rank, name, source)
    for _, name, source in sorted(entries.values(), key=lambda entry: entry[1]):
        yield name, source


def invoke(command, root, env, log_path, output=None):
    with log_path.open("wb") as log:
        if output:
            with output.open("wb") as stream:
                status = subprocess.run(command, cwd=root, env=env, stdout=stream, stderr=log).returncode
        else:
            status = subprocess.run(command, cwd=root, env=env, stdout=log, stderr=log).returncode
    if status:
        tail = log_path.read_text(encoding="utf-8", errors="replace").splitlines()[-80:]
        raise RuntimeError(f"{' '.join(map(str, command))} failed ({status})\n" + "\n".join(tail))


def metadata_inputs(metadata, source, root):
    semantic, header = metadata.read_bytes().splitlines()
    metadata.write_bytes(header + b"\n")
    inputs = {}
    for record in json.loads(semantic)["files"]:
        path = (source.parent / record["path"]).resolve()
        if not path.is_relative_to(root) or not path.is_file():
            raise ValueError(f"source outside SDK distribution for {source}: {path}")
        inputs[path.relative_to(root).as_posix()] = hashlib.sha256(path.read_bytes()).hexdigest()
    return json.loads(header), inputs


def valid_hex(value, width):
    return isinstance(value, str) and len(value) == width and bool(re.fullmatch("[0-9a-f]+", value))


def valid_fact_row(row):
    # Wire v3 stores one value vector per result/parameter plus function effects.
    if not isinstance(row, list) or len(row) != 5:
        return False
    kind, symbol, signature, values, effects = row
    if (kind not in ("fn", "type") or not isinstance(symbol, str) or not symbol
            or not valid_hex(signature, 64) or not isinstance(values, list) or not values
            or (kind == "type" and len(values) != 1)):
        return False

    def vector(items, fields, required=()):
        return (isinstance(items, list) and len(items) == len(fields)
                and all((item is None and i not in required) or
                        (type(item) is field and (field is bool or 0 <= item < 2**63))
                        for i, (item, field) in enumerate(zip(items, fields))))

    value_types = (int, int, int, int, int, int, int, int, bool, int, bool, int)
    effect_types = (int, int, bool, int, bool, int, bool, bool, bool)
    return (all(vector(value, value_types, (0, 1, 2, 3, 4, 9)) for value in values)
            and vector(effects, effect_types))


def validate_metadata(document, name):
    if not isinstance(document, dict):
        raise ValueError(f"invalid metadata emitted for {name}")
    version = document.get("version")
    fingerprint = document.get("fingerprint")
    summary = document.get("summary")
    if (type(version) is not int or version not in (1, 2, 3)
            or not isinstance(fingerprint, str) or not fingerprint or not isinstance(summary, dict)):
        raise ValueError(f"invalid metadata emitted for {name}")
    facts = summary.get("semantic_facts")
    if version >= 2 and (not isinstance(facts, list) or len(facts) != 4
                         or type(facts[0]) is not int or facts[0] != version
                         or not isinstance(facts[1], str) or not facts[1].strip()):
        raise ValueError(f"invalid v{version} semantic facts or target emitted for {name}")
    if version == 3:
        layers = summary.get("bmeta_layers")
        if (not valid_hex(fingerprint, 16) or document.get("semantic_fingerprint") != fingerprint
                or not isinstance(layers, dict) or layers.get("abi") != "l3_abi_v3"
                or layers.get("l3_anchored_to_l1") is not True
                or not all(valid_hex(layers.get(key), 16) for key in
                           ("l1_public_contract", "l2_private_impl_summary", "l3_entry_abi"))
                or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_ .-]*", facts[1])
                or not valid_hex(facts[2], 64) or not isinstance(facts[3], list)
                or not all(valid_fact_row(row) for row in facts[3])):
            raise ValueError(f"invalid v3 metadata emitted for {name}")
    return summary


def precompile(args, root, staging):
    env = {
        **os.environ, "KEEL_SOURCE_ROOT": str(root), "KOVA_STD_DIR": str(root / "std"),
        "KEEL_STD_DIR": str(root / "std"), "KEEL_NO_CACHE": "1",
        "KEEL_STD_SDK_PRECOMPILE": "1",
    }
    env.pop("KEEL_INSTALLED_ROOT", None)
    cache = staging / "std" / "cache" / args.target
    cache.mkdir(parents=True)
    log = staging / "tool.log"
    obj = staging / "package.o"
    ir = staging / "package.ll"
    version = staging / "version"
    invoke([args.kova, "--version"], root, env, log, version)
    compiler = version.read_text(encoding="utf-8").strip()
    packages = {}
    for name, relative in package_entries(root, args.package):
        metadata = cache / "bmeta" / relative.with_suffix(".bmeta")
        suffix = ".lib" if "-windows-" in args.target else ".a"
        library = cache / "lib" / f"lib{name}{suffix}"
        metadata.parent.mkdir(parents=True, exist_ok=True)
        library.parent.mkdir(parents=True, exist_ok=True)
        source = root / relative
        options = [source, f"--target={args.target}", "--opt=0", "--backend=llvm"]
        invoke([args.kova, "check", *options, "--emit-sema-json", "--emit-bmeta"], root, env, log, metadata)
        document, inputs = metadata_inputs(metadata, source, root)
        summary = validate_metadata(document, name)
        invoke([args.kova, "check", *options, "--emit-llvm"], root, env, log, ir)
        isolated, exports = archive_ir(ir.read_text(encoding="utf-8"), summary)
        ir.write_text(isolated, encoding="utf-8", newline="\n")
        pic = [] if args.target.startswith(("wasm32-", "wasm64-")) or suffix == ".lib" else ["-fPIC"]
        invoke([
            args.clang, f"--target={args.target}", "-O0", *pic, "-ffunction-sections",
            "-fdata-sections", "-Wno-override-module", "-c", ir, "-o", obj,
        ], root, env, log)
        invoke([args.ar, "rcsD", library, obj], root, env, log)
        # The legacy metadata format omits some layouts and source bodies.
        # Signature-only modules can be loaded directly from metadata.
        has_declarations = any(summary.get(key) for key in (
            "aliases", "structs", "enums", "traits", "methods", "impls", "consts", "lazy_imports",
        ))
        standalone = (name == summary["package"] and not has_declarations
                      and len(exports) == len(summary["fns"])
                      and all(set([fn["ret"], *fn["params"]]) <= SCALAR_TYPES for fn in summary["fns"])
                      and len(inputs) == 1)
        row = {
            "bmeta": metadata.relative_to(cache).as_posix(),
            "archive": library.relative_to(cache).as_posix(),
            "source": relative.relative_to("std").as_posix(),
            "inputs": inputs,
            "metadata_sha256": hashlib.sha256(metadata.read_bytes()).hexdigest(),
            "archive_sha256": hashlib.sha256(library.read_bytes()).hexdigest(),
            "standalone": standalone,
            "exports": {name: True for name in exports},
        }
        companion = metadata.with_suffix(".comptime")
        if companion.is_file():
            row["comptime"] = companion.relative_to(cache).as_posix()
            row["comptime_sha256"] = hashlib.sha256(companion.read_bytes()).hexdigest()
        packages[name] = row
    (cache / "packages.json").write_text(
        json.dumps({"target": args.target, "abi": SDK_ABI, "compiler": compiler, "packages": packages},
                   indent=2) + "\n",
        encoding="utf-8", newline="\n",
    )
    return cache, len(packages)


def seal_generation(cache):
    manifest = cache / "packages.json"
    contents = manifest.read_bytes()
    payload = [path for path in cache.iterdir() if path != manifest]
    generation = cache / "generations" / hashlib.sha256(contents).hexdigest()
    generation.mkdir(parents=True)
    for path in payload:
        path.rename(generation / path.name)
    (generation / manifest.name).write_bytes(contents)
    return generation


def write_archive(output, cache, index, triple):
    files = [
        (f"std/cache/{triple}/{file.relative_to(cache).as_posix()}", file)
        for file in cache.rglob("*") if file.is_file()
    ]
    files.extend(
        (f"index/{name}", index / name)
        for name in (index / FILE_LIST).read_text(encoding="ascii").splitlines()
    )
    with output.open("wb") as stream, gzip.GzipFile(fileobj=stream, filename="", mode="wb", mtime=0) as compressed:
        with tarfile.open(fileobj=compressed, mode="w|", format=tarfile.PAX_FORMAT) as archive:
            for name, path in sorted(files):
                info = tarfile.TarInfo(name)
                info.size = path.stat().st_size
                info.mode = 0o644
                with path.open("rb") as contents:
                    archive.addfile(info, contents)


@contextmanager
def publication_lock(path):
    # Leave the lock file in place so waiters always lock the same inode.
    with path.open("a+b") as lock:
        if os.name == "nt":
            import msvcrt

            lock.seek(0)
            while True:
                try:
                    msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
                    break
                except OSError as error:
                    if error.errno not in (errno.EACCES, errno.EAGAIN, errno.EDEADLK):
                        raise
                    time.sleep(0.1)
        else:
            import fcntl

            fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def publish(cache, archive, final_cache, final_archive):
    manifest = final_cache / "packages.json"
    previous = archive.with_name("previous")
    generation, = (cache / "generations").iterdir()
    with publication_lock(final_cache.parent / f".{final_cache.name}.lock"):
        published = final_cache / "generations" / generation.name
        published.parent.mkdir(parents=True, exist_ok=True)
        # A reader may still link this generation after a later publication.
        if not published.exists():
            generation.rename(published)
        if manifest.exists():
            previous.write_bytes(manifest.read_bytes())
        (cache / manifest.name).replace(manifest)
        try:
            archive.replace(final_archive)
        except OSError:
            if previous.exists():
                previous.replace(manifest)
            else:
                manifest.unlink()
            raise


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=ROOT)
    parser.add_argument("--out", type=Path, required=True, help="SDK overlay output directory")
    parser.add_argument("--target", required=True)
    parser.add_argument("--kova", type=Path, required=True)
    parser.add_argument("--ar", default="llvm-ar")
    parser.add_argument("--clang", default="clang")
    parser.add_argument("--index", type=Path, help="use an already generated offline index")
    parser.add_argument("--package", action="append", default=[], help="precompile a specific battery package")
    args = parser.parse_args()
    if not TRIPLE.fullmatch(args.target):
        parser.error("expected a target triple")
    root = args.root.resolve()
    args.kova = args.kova.resolve()
    output = args.out.resolve()
    final_cache = output / "std" / "cache" / args.target
    final_cache.parent.mkdir(parents=True, exist_ok=True)
    archive_name = f"kova-std-{args.target}.tar.gz"
    try:
        with tempfile.TemporaryDirectory(prefix=".kova-std-", dir=output) as directory:
            staging = Path(directory)
            cache, count = precompile(args, root, staging)
            seal_generation(cache)
            index = args.index
            if index is None:
                index = staging / "index"
                generate(root, index)
            archive = staging / archive_name
            write_archive(archive, cache, index, args.target)
            publish(cache, archive, final_cache, output / archive_name)
    except (OSError, ValueError, RuntimeError) as error:
        parser.exit(1, f"{error}\n")
    print(f"Precompiled {count} std battery packages for {args.target}")


if __name__ == "__main__":
    main()
