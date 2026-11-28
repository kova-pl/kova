#!/usr/bin/env python3
"""Audit Stage-2 linker inputs, Stage-0 symbols, and optional native objects."""

import argparse
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import unittest


STAGE0_LIBRARIES = {
    "keel_frontend", "keel_sema", "keel_comptime", "keel_ir", "keel_ir_lower", "keel_driver",
}
PRODUCTION_LIBRARIES = {
    "keel_common", "keel_kir_analysis", "keel_build", "keel_codegen", "keel_host_driver",
    "keel_host_shim", "keel_llvm_lld_shim",
    "keel_obs", "keel_rt", "keel_rt_compact", "keel_crypto_rt", "keel_rt_obs_stub",
}
NATIVE_LIBRARIES = {"keel_host_shim", "keel_llvm_lld_shim", "keel_rt"}
NATIVE_ARCHIVE = re.compile(r"(?:lib)?(" + "|".join(sorted(NATIVE_LIBRARIES)) + r")\.(?:a|lib)$")
NATIVE_FOREIGN = re.compile(r"^(?:__imp_)?_?keel_(?:host|backend)_")
STAGE0_OBJECT = re.compile(
    r"^(?:lexer|parser|formatter|checker|bmeta|eval|lower|loader|c_interop_stage0)\.cpp\.(?:o|obj)$",
    re.IGNORECASE,
)
LIBRARY_FILE = re.compile(r"(?:\.dll\.a|\.a|\.lib|\.dylib|\.dll|\.so(?:\.[^/]+)?)$", re.IGNORECASE)
STAGE0_SYMBOL = re.compile(
    r"(?<![\w:])keel::(?:frontend::|Lexer::|Parser::|Formatter::|"
    r"sema::|comptime::|ir::Lowerer|"
    r"driver::(?:ModuleLoader|SemanticQuerySession))"
)
DEFINED_SYMBOL = re.compile(r"^\s*[\da-fA-F]+\s+([A-Za-z])\s+(\S.*)$")
MACHO_ARCHITECTURE = re.compile(r"^.+ \(for architecture [^)]+\):$")
MACHO_HEADER_SYMBOLS = {"__mh_execute_header", "_mh_execute_header"}
LINKER_METADATA_ARGS = {"-rpath", "-rpath-link", "-F", "-framework", "-weak_framework"}
UNINSPECTED_INPUT = (
    "--script", "--default-script", "--plugin", "-filelist", "/linkrepro", "/def",
)


class AuditError(ValueError):
    pass


def unwrap_linker_flags(tokens):
    tokens = iter(tokens)
    for token in tokens:
        if token == "-Xlinker":
            arg = next(tokens, None)
            if not arg:
                raise AuditError("missing argument to -Xlinker")
            yield arg
        elif token.startswith("-Wl,"):
            args = token[4:].split(",")
            if not all(args):
                raise AuditError(f"empty argument in {token!r}")
            yield from args
        else:
            yield token


def input_paths(name, source, build_dir):
    path = Path(name.replace("\\", "/"))
    if path.is_absolute():
        return [path]
    return list(dict.fromkeys([source.parent / path, build_dir / path]))


def expand_response(path, build_dir, active=()):
    path = path.resolve(strict=True)
    if path in active:
        chain = " -> ".join(map(str, (*active, path)))
        raise AuditError(f"cyclic response file reference: {chain}")
    try:
        tokens = shlex.split(path.read_text(encoding="utf-8-sig"))
        if not tokens or any(not token or "\0" in token for token in tokens):
            raise AuditError("empty response file or malformed argument")
        previous = None
        for token in unwrap_linker_flags(tokens):
            if token.startswith("@") and not (
                previous in LINKER_METADATA_ARGS
                and token.split("/", 1)[0] in {"@loader_path", "@executable_path", "@rpath"}
            ):
                candidates = {p.resolve() for p in input_paths(token[1:], path, build_dir) if p.is_file()}
                if len(candidates) != 1:
                    raise AuditError(f"missing or ambiguous nested response file: {token!r}")
                yield from expand_response(candidates.pop(), build_dir, (*active, path))
            else:
                yield token, path
            previous = token
    except (OSError, ValueError) as error:
        raise AuditError(f"{path}: {error}") from error


def audit_library_name(name, source, build_owned=False, native=False):
    normalized = name.lower().removeprefix("lib")
    target = LIBRARY_FILE.sub("", normalized)
    # Dylib version suffixes precede the extension.
    target = re.sub(r"(?:\.\d+)+$", "", target)
    if target in STAGE0_LIBRARIES:
        raise AuditError(f"{source}: forbidden Stage-0 library {name!r}")
    owned_prefixes = ("keel_", "kovar_") if native else ("keel_",)
    allowlist = NATIVE_LIBRARIES if native else PRODUCTION_LIBRARIES
    if (build_owned or target.startswith(owned_prefixes)) and target not in allowlist:
        mode = "native closure" if native else "production"
        raise AuditError(f"{source}: library {name!r} is outside the {mode} allowlist")


def audit_link_input(name, source, build_dir, search_dirs=(), native=False):
    native_archives = set()
    paths = input_paths(name, source, build_dir)
    if "/" not in name and "\\" not in name and LIBRARY_FILE.search(name):
        paths.extend(directory / name for directory in search_dirs)
    for path in paths:
        resolved = path.resolve()
        build_owned = resolved.is_relative_to(build_dir) and resolved.is_file()
        for candidate in {Path(os.path.abspath(path)), resolved}:
            if STAGE0_OBJECT.fullmatch(candidate.name):
                raise AuditError(f"{source}: forbidden Stage-0 object {candidate}")
            if LIBRARY_FILE.search(candidate.name):
                audit_library_name(candidate.name, source,
                                   build_owned and candidate.suffix.lower() in {".a", ".lib"}, native)
            elif candidate.suffix.lower() in {".ld", ".lds", ".rsp"}:
                raise AuditError(f"{source}: unaudited linker input {candidate}")
        if native and NATIVE_ARCHIVE.fullmatch(resolved.name.lower()) and resolved.is_file():
            native_archives.add(resolved)
    return native_archives


def take_argument(arguments, flag, source):
    arg = next(arguments, None)
    if arg is None or arg[0].startswith("-"):
        raise AuditError(f"{source}: missing argument to {flag}")
    return arg[0]


def audit_response(rsp, build_dir, native=False):
    # Collect all search paths first because linkers may apply -L to earlier -l flags.
    search_dirs = []
    if sys.platform == "win32":
        for directory in os.environ.get("LIB", "").split(";"):
            if directory:
                search_dirs.extend(input_paths(directory, rsp, build_dir))
    libraries = []
    inputs = []
    native_archives = set()
    arguments = iter(expand_response(rsp, build_dir))
    for token, source in arguments:
        if token in {"-l", "--library"}:
            libraries.append((take_argument(arguments, token, source), source))
        elif token.startswith("--library="):
            libraries.append((token.split("=", 1)[1], source))
        elif token.startswith("-l") and len(token) > 2:
            libraries.append((token[2:], source))
        elif token in {"-L", "--library-path"}:
            search_dirs.extend(input_paths(take_argument(arguments, token, source), source, build_dir))
        elif token.startswith(("-L", "--library-path=")) or token.lower().startswith("/libpath:"):
            directory = token[2:] if token.startswith("-L") else re.split("[=:]", token, maxsplit=1)[1]
            search_dirs.extend(input_paths(directory, source, build_dir))
        elif token in LINKER_METADATA_ARGS:
            take_argument(arguments, token, source)
        elif token.startswith(("-T", "-dT")) or token.lower().split("=")[0].split(":")[0] in UNINSPECTED_INPUT:
            raise AuditError(f"{source}: unaudited linker option {token!r}")
        elif token.lower().startswith(("/defaultlib:", "/wholearchive:")) or token.startswith("--whole-archive="):
            inputs.append((re.split("[=:]", token, maxsplit=1)[1], source))
        else:
            inputs.append((token, source))

    for name, source in libraries:
        if not name.removeprefix(":"):
            raise AuditError(f"{source}: missing library name")
        audit_library_name(Path(name.removeprefix(":").replace("\\", "/")).name, source, native=native)
        if name.startswith(":"):
            native_archives.update(audit_link_input(name[1:], source, build_dir, search_dirs, native))
        else:
            for directory in search_dirs:
                for suffix in (".a", ".so", ".dylib", ".lib", ".dll.a"):
                    candidate = directory / f"lib{name}{suffix}"
                    if candidate.is_file():
                        native_archives.update(audit_link_input(str(candidate), source, build_dir, native=native))
    for name, source in inputs:
        native_archives.update(audit_link_input(name, source, build_dir, search_dirs, native))
    return native_archives


def audit_symbols(stdout, executable):
    defined = False
    architecture = None
    for line in stdout.splitlines():
        if MACHO_ARCHITECTURE.fullmatch(line):
            if architecture and not defined:
                raise AuditError(f"{architecture} no defined symbols (empty or stripped symbol table)")
            architecture = line
            defined = False
            continue
        match = DEFINED_SYMBOL.match(line)
        if not match:
            continue
        kind, name = match.groups()
        if kind == "U" or name in MACHO_HEADER_SYMBOLS:
            continue
        defined = True
        if STAGE0_SYMBOL.search(name):
            raise AuditError(f"{executable}: forbidden defined Stage-0 symbol {name}")
    if not defined:
        raise AuditError(f"{architecture or executable}: no defined symbols (empty or stripped symbol table)")


def read_nm(path, nm, *flags):
    try:
        result = subprocess.run(
            [nm, *flags, str(path.resolve(strict=True))],
            check=True, capture_output=True, text=True, errors="replace",
            env={**os.environ, "LC_ALL": "C"},
        )
    except subprocess.CalledProcessError as error:
        raise AuditError(f"{path}: {nm} failed: {error.stderr.strip() or error.returncode}") from error
    if result.stderr.strip():
        raise AuditError(f"{path}: {nm}: {result.stderr.strip()}")
    return result.stdout


def audit_executable(executable, nm):
    audit_symbols(read_nm(executable, nm, "-C"), executable)


def native_definitions(stdout):
    definitions = set()
    for line in stdout.splitlines():
        fields = line.split()
        if len(fields) >= 2 and NATIVE_FOREIGN.match(fields[0]) and fields[1] != "U":
            definitions.add(fields[0])
    return definitions


def audit_native_imports(stdout, object_path, definitions=()):
    imports = set()
    for line in stdout.splitlines():
        fields = line.split(maxsplit=1)
        if fields and NATIVE_FOREIGN.match(fields[0]) and fields[0] not in definitions:
            imports.add(fields[0])
    if imports:
        raise AuditError(f"{object_path}: {len(imports)} unresolved native imports\n" + "\n".join(sorted(imports)))


class SelfTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.build_dir = Path(temporary.name).resolve()
        self.rsp = self.build_dir / "keel_backend_libs.rsp"

    def audit(self, response):
        self.rsp.write_text(response, encoding="utf-8")
        audit_response(self.rsp, self.build_dir)

    def test_clean_production_inputs(self):
        directory = self.build_dir / "nested path"
        directory.mkdir()
        (directory / "more.rsp").write_text(
            '"libkeel_kir_analysis.a" -l keel_common /DEFAULTLIB:keel_rt.lib libkeel_crypto_rt.a', encoding="utf-8",
        )
        self.audit('"@nested path/more.rsp" -Wl,-rpath,@loader_path -lkeel_codegen -lc++')
        audit_symbols(
            "0000 T main\n0001 W keel::kir::TypePool::get()\n0002 t keel::common::Json::at()\n"
            "         U keel::sema::Checker::run()\n         w keel::comptime::evaluate()",
            "keelc-stage2",
        )

    def test_forbidden_archive_with_no_extracted_members(self):
        (self.build_dir / "libkeel_frontend.a").write_bytes(b"!<arch>\n")
        with self.assertRaisesRegex(AuditError, "forbidden Stage-0 library"):
            self.audit("libkeel_codegen.a -Wl,--start-group,libkeel_frontend.a,--end-group")

    def test_native_closure_libraries(self):
        self.rsp.write_text("libkeel_host_shim.a -lkeel_rt /DEFAULTLIB:keel_llvm_lld_shim.lib -lc++",
                            encoding="utf-8")
        audit_response(self.rsp, self.build_dir, native=True)
        for name in ("-lkeel_codegen", "/DEFAULTLIB:keel_host_driver.lib", "/tmp/libkovar_build.a"):
            self.rsp.write_text(name, encoding="utf-8")
            with self.subTest(name=name), self.assertRaisesRegex(AuditError, "native closure allowlist"):
                audit_response(self.rsp, self.build_dir, native=True)

    def test_native_closure_symbols(self):
        audit_native_imports("_keel_llvm_describe_target U 0 0\nkeel_rt_domain_boot U", "stage2.o")
        symbols = "_keel_host_run U 0 0\nkeel_backend_archive_kir U\n__imp_keel_host_close U"
        with self.assertRaisesRegex(AuditError, "(?s)3 unresolved native imports.*_keel_host_run.*keel_backend_archive"):
            audit_native_imports(symbols, "stage2.o")
        definitions = native_definitions("shim.o:\n_keel_host_run T 0 10\nkeel_backend_archive_kir U\n")
        audit_native_imports("_keel_host_run U", "stage2.o", definitions)
        with self.assertRaisesRegex(AuditError, "(?s)2 unresolved native imports.*keel_backend_archive"):
            audit_native_imports(symbols, "stage2.o", definitions)

    def test_native_archive_discovery(self):
        shim = self.build_dir / "libkeel_host_shim.a"
        runtime = self.build_dir / "libkeel_rt.a"
        for archive in (shim, runtime):
            archive.touch()
        self.rsp.write_text("libkeel_host_shim.a -L. -lkeel_rt -lc++", encoding="utf-8")
        self.assertEqual(audit_response(self.rsp, self.build_dir, native=True), {shim, runtime})

    def test_bare_coff_library_names(self):
        self.audit("msvcprt.lib /DEFAULTLIB:msvcprt.lib")
        with self.assertRaisesRegex(AuditError, "forbidden Stage-0 library"):
            self.audit("keel_frontend.lib")

        directory = self.build_dir / "local"
        directory.mkdir()
        (directory / "msvcprt.lib").write_bytes(b"!<arch>\n")
        with self.assertRaisesRegex(AuditError, "outside the production allowlist"):
            self.audit("msvcprt.lib /LIBPATH:local")

    def test_forbidden_library_flags(self):
        for arg in ("-lkeel_ir", "-l keel_comptime", "-Wl,-l:libkeel_sema.a",
                    "--library=keel_ir_lower"):
            with self.subTest(arg=arg), self.assertRaisesRegex(AuditError, "forbidden Stage-0 library"):
                self.audit(arg)

    def test_forbidden_object_in_nested_response(self):
        for name in ("loader.cpp.o", "c_interop_stage0.cpp.obj"):
            (self.build_dir / "nested.rsp").write_text(
                f'"CMakeFiles/legacy library.dir/src/{name}"', encoding="utf-8",
            )
            with self.subTest(name=name), self.assertRaisesRegex(AuditError, "forbidden Stage-0 object"):
                self.audit("-Xlinker @nested.rsp")

    def test_response_fails_closed(self):
        (self.build_dir / "cycle.rsp").write_text("@keel_backend_libs.rsp", encoding="utf-8")
        (self.build_dir / "libextra.a").write_bytes(b"!<arch>\n")
        for response, message in (
            ("@cycle.rsp", "cyclic response file"),
            ("@missing.rsp", "missing or ambiguous nested response file"),
            ('"unclosed', "No closing quotation"),
            ("libextra.a", "outside the production allowlist"),
        ):
            with self.subTest(response=response), self.assertRaisesRegex(AuditError, message):
                self.audit(response)

    def test_stripped_symbol_table(self):
        for symbols in ("", "keelc: no symbols", "         U external\n",
                        "0000000100000000 T __mh_execute_header\n"):
            with self.subTest(symbols=symbols), self.assertRaisesRegex(AuditError, "no defined symbols"):
                audit_symbols(symbols, "keelc-stage2")

    def test_forbidden_defined_symbols(self):
        names = (
            "keel::frontend::lex()", "keel::Lexer::tokenize()", "keel::Parser::parse_file()",
            "keel::Formatter::format()", "keel::sema::Checker::run()", "keel::sema::BmetaEmitter::emit()",
            "keel::sema::BmetaReader::read()", "keel::comptime::evaluate()", "keel::ir::Lowerer::lower()",
            "keel::sema::TypePool::get()", "keel::sema::Json::at()",
            "keel::driver::ModuleLoader::load()", "keel::driver::SemanticQuerySession::run()",
        )
        for kind in "TtWwDdRrSs":
            for name in names:
                with self.subTest(kind=kind, name=name), self.assertRaisesRegex(AuditError, "forbidden"):
                    audit_symbols(f"0001 {kind} non-virtual thunk to {name}", "keelc-stage2")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--rsp", type=Path, help="backend linker response file")
    parser.add_argument("--build-dir", type=Path, help="build root for resolving native inputs")
    parser.add_argument("--nm", help="path or name of nm or llvm-nm")
    parser.add_argument("--allowlist-check", action="store_true",
                        help="allow checking the RSP without executable arguments")
    parser.add_argument("--native-object", type=Path, action="append", default=[],
                        help="require native closure for this object and the link response file")
    parser.add_argument("--self-test", action="store_true", help="run the built-in audit tests")
    parser.add_argument("executables", type=Path, nargs="*")
    args = parser.parse_args()

    if args.self_test:
        suite = unittest.defaultTestLoader.loadTestsFromTestCase(SelfTests)
        return 0 if unittest.TextTestRunner(verbosity=2).run(suite).wasSuccessful() else 1
    if not args.rsp or not args.build_dir or not (args.executables or args.native_object or args.allowlist_check):
        parser.error("--rsp, --build-dir and at least one executable or --native-object are required "
                     "(or use --allowlist-check)")
    try:
        build_dir = args.build_dir.resolve(strict=True)
        if not build_dir.is_dir():
            raise AuditError(f"{build_dir}: expected a build directory")
        archives = audit_response(args.rsp, build_dir, native=bool(args.native_object))
        if args.executables or args.native_object:
            nm = args.nm
            if not nm:
                tools = ("llvm-nm", "nm") if sys.platform == "win32" else ("nm", "llvm-nm")
                nm = next((path for tool in tools if (path := shutil.which(tool))), None)
                if not nm:
                    raise AuditError("could not find nm or llvm-nm; specify --nm")
            for executable in args.executables:
                audit_executable(executable, nm)
            definitions = set()
            for archive in sorted(archives):
                definitions.update(native_definitions(read_nm(archive, nm, "-g", "-P", "--defined-only")))
            for object_path in args.native_object:
                audit_native_imports(read_nm(object_path, nm, "-P", "-u"), object_path, definitions)
    except (OSError, ValueError, RuntimeError) as error:
        parser.exit(1, f"verify_stage2_no_stage0: {error}\n")
    print(f"Stage-0 audit passed for {args.rsp} and {len(args.executables)} executable(s)")
    if args.native_object:
        print(f"Native closure verified for {len(args.native_object)} object(s)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
