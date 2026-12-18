"""Verify issue 73 with a built Stage 1 compiler and llvm-size."""

import argparse
import json
import os
import re
from pathlib import Path
import shutil
import subprocess
import tempfile


FIXTURES = Path(__file__).resolve().parent
ROOT = FIXTURES.parents[2]


def run(command, env, cwd=ROOT, check=True):
    return subprocess.run(
        list(map(str, command)), cwd=cwd, env=env, check=check, text=True,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE,
    )


def check_declaration_annotation_layout(source, *expected):
    """Assert annotations are standalone lines, adjacent to their targets."""
    lines = source.splitlines()
    seen = []
    for index, line in enumerate(lines):
        match = re.match(r"(\s*)@([A-Za-z_][A-Za-z0-9_.]*)", line)
        if not match:
            continue
        indent, name = match.groups()
        rest = line[match.end():].lstrip()
        if rest.startswith("("):
            depth = 0
            quote = None
            escaped = False
            for offset, char in enumerate(rest):
                if quote:
                    if escaped:
                        escaped = False
                    elif char == "\\":
                        escaped = True
                    elif char == quote:
                        quote = None
                elif char in ('"', "'"):
                    quote = char
                elif char == "(":
                    depth += 1
                elif char == ")":
                    depth -= 1
                    if not depth:
                        assert not rest[offset + 1:].strip(), (index + 1, line)
                        break
            else:
                continue
        else:
            assert not rest, (index + 1, line)
        seen.append(name)
        cursor = index + 1
        while cursor < len(lines):
            target = lines[cursor]
            assert target.strip(), (index + 1, line, "blank line before target")
            nested = re.match(r"(\s*)@[A-Za-z_][A-Za-z0-9_.]*", target)
            if nested and nested.group(1) == indent:
                cursor += 1
                continue
            assert re.match(
                r"\s*(?:(?:pub\s+)?(?:comptime\s+)?(?:extern\s+\"[^\"]+\"\s+)?"
                r"(?:fn|struct|enum|impl|trait)\s+[A-Za-z_][A-Za-z0-9_]*"
                r"|(?:pub\s+)?[A-Za-z_][A-Za-z0-9_]*\s*(?::|,|\())", target
            ), (index + 1, line, target)
            assert len(target) - len(target.lstrip()) == len(indent), (index + 1, line, target)
            break
        else:
            raise AssertionError((index + 1, line, "annotation has no declaration"))
    for name in expected:
        assert name in seen, (name, seen)


def verify_inspect(kova, env, temporary, source):
    command = [kova, "inspect", "wire-shape", source, "--json"]
    first = run(command, env).stdout
    assert first == run(command, env).stdout
    shape = json.loads(first)
    assert shape["kind"] == "wire-shape"
    assert shape["package"] == "issue73_shape"
    types = {item["name"]: item for item in shape["types"]}
    assert list(types) == ["Mode", "Network", "Port", "Settings"]

    def member(name, direction, field):
        return next(
            item for item in types[name][direction]["members"] if item.get("name") == field
        )

    assert member("Network", "serialize", "read_timeout")["wire_name"] == "timeout"
    assert "aliases" not in member("Network", "serialize", "read_timeout")
    assert member("Network", "deserialize", "read_timeout")["aliases"] == ["old_timeout"]
    assert member("Network", "deserialize", "read_timeout")["default"] == "20"
    assert member("Settings", "serialize", "token")["redacted_value"] == "[REDACTED]"
    assert member("Settings", "deserialize", "token")["default"] == "[REDACTED]"
    assert member("Settings", "serialize", "input_only")["skipped"]
    assert not member("Settings", "deserialize", "input_only")["skipped"]
    assert member("Settings", "deserialize", "network")["flatten"]
    assert member("Settings", "deserialize", "port")["custom_decoder"]
    assert types["Port"]["serialize"]["kind"] == "transparent"
    port_read = types["Port"]["deserialize"]
    assert port_read["kind"] == "transparent"
    port_member = port_read["members"][0]
    assert "aliases" not in port_member
    assert "required" not in port_member
    assert "default" not in port_member
    assert types["Mode"]["serialize"]["tag_index"] == 0
    assert member("Mode", "deserialize", "Active")["aliases"] == ["on"]
    assert types["Settings"]["serialize"]["has_unreflected_members"]
    assert "private_state" not in first and "compiled-token" not in first

    metadata = run([kova, "check", source, "--emit-bmeta"], env).stdout
    assert "private_state" not in metadata
    changed = temporary / source.name
    changed.write_text(source.read_text().replace("private_state", "private_other"))
    # The fixture checks the old JSON field spelling at runtime. The derived
    # contract and private field label are absent from the published header.
    updated = run([kova, "check", changed, "--emit-bmeta"], env).stdout
    assert "private_other" not in updated
    # Version 3 hashes the entry ABI (including the changed main program).
    # Compare the published declarations and all remaining metadata layers.
    before, after = (json.loads(text)["summary"] for text in (metadata, updated))
    for summary in (before, after):
        summary["bmeta_layers"].pop("l3_entry_abi")
    assert before == after

    project = temporary / "package"
    (project / "src").mkdir(parents=True)
    (project / "mod.kova").write_text(
        'Mod { name: "wire_audit_fixture", version: "0.1.0", keel: "0.2.0" }\n'
    )
    (project / "src" / "lib.kova").write_text(
        "package wire_audit_fixture\nimport peer\nimport dependency\n"
        "pub struct PublicRoot { pub value: i64 }\n"
    )
    (project / "src" / "peer.kova").write_text(
        "package wire_audit_fixture\npub struct PublicPeer { pub value: bool }\n"
    )
    (project / "src" / "dependency.kova").write_text(
        "package dependency\npub struct External { pub text: String }\n"
    )
    inspect = [kova, "inspect", "wire-shape"]
    directory = run([*inspect, project, "--json"], env).stdout
    named = run([*inspect, "wire_audit_fixture", "--json"], env, cwd=project).stdout
    assert directory == named
    assert [item["name"] for item in json.loads(directory)["types"]] == [
        "PublicPeer", "PublicRoot",
    ]
    dependency = run([*inspect, "dependency", "--json"], env, cwd=project).stdout
    assert [item["name"] for item in json.loads(dependency)["types"]] == ["External"]

    invalid = temporary / "invalid.kova"
    invalid.write_text("pub struct Broken { pub item: MissingType }\n")
    failed = run([*inspect, invalid, "--json"], env, check=False)
    assert failed.returncode and failed.stderr and not failed.stdout


def verify_metadata_import(kova, env, temporary):
    producer = temporary / "producer.kova"
    producer_source = """
package published

pub enum Choice {
    @json(rename: "first", aliases: ["old"])
    First,
    Second,
}

pub struct Published {
    @json(rename: "setting", aliases: ["old_setting"])
    pub count: i64 = 20 + 2,
    @sensitive
    pub token: String = "private-token",
    pub choice: Choice = Choice.Second,
}
"""
    check_declaration_annotation_layout(producer_source, "json", "json", "sensitive")
    producer.write_text(producer_source)
    header = run([kova, "check", producer, "--emit-bmeta"], env).stdout
    (temporary / "published.bmeta").write_text(header)
    consumer = temporary / "consumer.kova"
    consumer.write_text("""
package client

import published
import x.config
import std.text.{contains}

fn main() {
    let empty = ConfigLayer.create()
    let file = empty.set("old_setting", .Int(91)).set("choice", .Text("old"))
    let result = load[Published](resolve(empty, file, empty, empty)) catch err {
        assert_msg(false, err.path)
        return
    }
    assert_eq(result.value.count, 91)
    assert(result.value.choice == Choice.First)
    assert(result.source("setting") == Some(ConfigSource.File))
    assert(!contains(result.effective_json(), "private-token"))
    assert(!contains(describe[Published]().json, "private-token"))
}
""")
    run([kova, "run", consumer, "--sanitize=mem"], env)
    # Inspect the metadata through a consumer project, since the CLI accepts
    # package names and source entry points.
    project = temporary / "metadata_client"
    (project / "src").mkdir(parents=True)
    (project / "mod.kova").write_text(
        'Mod { name: "client", version: "0.1.0", keel: "0.2.0" }\n'
    )
    shutil.copyfile(consumer, project / "src" / "main.kova")
    shutil.copyfile(temporary / "published.bmeta", project / "src" / "published.bmeta")
    meta = json.loads(run([kova, "inspect", "wire-shape", "published", "--json"], env, cwd=project).stdout)
    types = {item["name"]: item for item in meta["types"]}
    fields = types["Published"]["deserialize"]["members"]
    assert fields[0]["aliases"] == ["old_setting"] and fields[0]["default"] == "22"
    assert fields[1]["default"] == "[REDACTED]"
    assert types["Choice"]["deserialize"]["members"][0]["aliases"] == ["old"]

    derived_producer = temporary / "derived_producer.kova"
    derived_source = """
package published_json

@derive(Json)
pub struct PublishedJson {
    @json(rename: "count", aliases: ["old_count"])
    pub value: i64 = 7,
    pub label: String = "ok",
}
"""
    check_declaration_annotation_layout(derived_source, "derive", "json")
    derived_producer.write_text(derived_source)
    derived_header = run([kova, "check", derived_producer, "--emit-bmeta"], env).stdout
    (temporary / "published_json.bmeta").write_text(derived_header)
    flatten = temporary / "flatten_consumer.kova"
    flatten_source = """
package flatten_client

import published_json

@derive(Json)
pub struct Envelope {
    @json(flatten: true)
    pub published: PublishedJson,
    pub extra: String = "ok",
}

fn main() {}
"""
    check_declaration_annotation_layout(flatten_source, "derive", "json")
    flatten.write_text(flatten_source)
    run([kova, "check", flatten], env)

    private_producer = temporary / "private_producer.kova"
    private_source = """
package published_private

@derive(Json)
pub struct Hidden {
    pub visible: i64 = 1,
    hidden: i64 = 2,
}
"""
    check_declaration_annotation_layout(private_source, "derive")
    private_producer.write_text(private_source)
    private_header = run([kova, "check", private_producer, "--emit-bmeta"], env).stdout
    (temporary / "published_private.bmeta").write_text(private_header)
    private_consumer = temporary / "private_flatten.kova"
    private_consumer_source = """
package private_client

import published_private

@derive(Json)
pub struct Envelope {
    @json(flatten: true)
    pub hidden: Hidden,
}

fn main() {}
"""
    check_declaration_annotation_layout(private_consumer_source, "derive", "json")
    private_consumer.write_text(private_consumer_source)
    rejected = run([kova, "check", private_consumer], env, check=False)
    assert rejected.returncode and "E0827" in rejected.stderr


def verify_config_diagnostics(kova, env, temporary):
    ambiguous_sources = {
        "ambiguous_env.kova": """
package ambiguous_env

import x.config

pub struct Nested { pub port: i64 }
pub struct Options { pub server_port: i64, pub server: Nested }

fn main() {
    let empty = ConfigLayer.create()
    let loaded = load[Options](resolve(empty, empty, empty, empty))
    match loaded {
        Ok(value) => println(value.effective_json()),
        Err(error) => println(error.reason),
    }
}
""",
        "ambiguous_alias.kova": """
package ambiguous_alias

import x.config

pub struct Options {
    @json(aliases: ["server_port"])
    pub port: i64,
    pub server_port: i64,
}

fn main() {
    let empty = ConfigLayer.create()
    let loaded = load[Options](resolve(empty, empty, empty, empty))
    match loaded {
        Ok(value) => println(value.effective_json()),
        Err(error) => println(error.reason),
    }
}
""",
        "ambiguous_flatten.kova": """
package ambiguous_flatten

import x.config

pub struct Inner {
    @json(rename: "server-port")
    pub port: i64,
}

pub struct Options {
    @json(flatten: true)
    pub inner: Inner,
    pub server_port: i64,
}

fn main() {
    let empty = ConfigLayer.create()
    let loaded = load[Options](resolve(empty, empty, empty, empty))
    match loaded {
        Ok(value) => println(value.effective_json()),
        Err(error) => println(error.reason),
    }
}
""",
    }
    for name, source in ambiguous_sources.items():
        check_declaration_annotation_layout(source)
        ambiguous = temporary / name
        ambiguous.write_text(source)
        failed = run([kova, "check", ambiguous], env, check=False)
        assert failed.returncode, failed
        assert "E0828" in failed.stderr and "APP_SERVER_PORT" in failed.stderr, failed.stderr

    root_decoder = temporary / "root_decoder.kova"
    root_decoder_source = """
package root_decoder

import x.config

@derive(Json)
@json(decoder: "decode")
pub struct Root { pub value: i64 }

impl Root {
    pub fn decode(raw: String) -> Result[Root, String] {
        return Ok(Root { value: 1 })
    }
}

fn main() {
    let empty = ConfigLayer.create()
    let loaded = load[Root](resolve(empty, empty, empty, empty))
    match loaded {
        Ok(value) => println(value.effective_json()),
        Err(error) => println(error.reason),
    }
}
"""
    check_declaration_annotation_layout(root_decoder_source, "derive", "json")
    root_decoder.write_text(root_decoder_source)
    failed = run([kova, "check", root_decoder], env, check=False)
    assert failed.returncode, failed
    assert "E0828" in failed.stderr and "type-level @json decoder" in failed.stderr, failed.stderr



def section_sizes(size, artifact, env):
    sections = {}
    for line in run([size, "-A", artifact], env).stdout.splitlines():
        columns = line.split()
        if len(columns) < 2 or not columns[1].isdigit():
            continue
        name, count = columns[:2]
        if name.startswith((".text", ".rodata", ".rdata", "__text", "__const", "__cstring", "__literal")):
            sections[name] = sections.get(name, 0) + int(count)
    assert ".text" in sections or "__text" in sections, f"no text section found in {artifact}"
    return sections


def verify_footprint(kova, size, env, temporary):
    body = """
@derive(Json)
pub struct Sample {
    @json(rename: "current", aliases: ["old"])
    pub number: i64 = 42,
}

fn main() {
    println("wire footprint fixture")
}
"""
    check_declaration_annotation_layout(body, "derive", "json")
    probe = """
comptime fn shapes_match[T]() -> bool {
    let write: WireShape = meta.serialize_shape[T]()
    let read: WireShape = meta.deserialize_shape[T]()
    return write.direction == "serialize" && read.direction == "deserialize" &&
        write.member_count == 1 && read.member_count == 1
}

const CHECKED: i64 = if shapes_match[Sample]() { 1 } else { 1 / 0 }
"""
    sizes = []
    for with_reflection in (False, True):
        directory = temporary / ("reflected" if with_reflection else "baseline")
        directory.mkdir()
        source = directory / "main.kova"
        text = "package issue73_footprint\n"
        if with_reflection:
            text += "import std.meta\n"
        source.write_text(text + body + (probe if with_reflection else ""))
        binary = directory / "main"
        obj = directory / "main.o"
        run([kova, "build", source, "--release", "-o", binary, f"--keep-obj={obj}"], env)
        sizes.append((section_sizes(size, binary, env), section_sizes(size, obj, env)))
    assert sizes[0] == sizes[1], sizes
    print(f"Zero text and read-only data growth (binary and object sections {sizes[0]})")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("kova", type=Path)
    parser.add_argument("--llvm-size", default="llvm-size")
    args = parser.parse_args()
    kova = args.kova.resolve()
    env = dict(os.environ, KEEL_STD_DIR=str(ROOT / "std"))
    # These fixtures exercise bundled-only @sensitive metadata. Keep application
    # diagnostics and footprint checks outside the distribution.
    with tempfile.TemporaryDirectory(prefix=".issue73-", dir=ROOT / "x") as directory:
        temporary = Path(directory)
        fixtures = temporary / "fixtures"
        fixtures.mkdir()
        for name in ("shape.kova", "config.kova"):
            fixture = fixtures / name
            shutil.copyfile(FIXTURES / name, fixture)
            run([kova, "check", fixture], env)
            print(run([kova, "test", fixture, "--sanitize=mem"], env).stdout, end="")
        effective = run([kova, "run", fixtures / "config.kova", "--sanitize=mem"], env).stdout
        assert json.loads(effective)["token"]["value"] == "[REDACTED]"
        verify_inspect(kova, env, temporary, fixtures / "shape.kova")
        verify_metadata_import(kova, env, temporary)
    with tempfile.TemporaryDirectory(prefix="keel-issue73-") as directory:
        temporary = Path(directory)
        verify_config_diagnostics(kova, env, temporary)
        verify_footprint(kova, args.llvm_size, env, temporary)


if __name__ == "__main__":
    try:
        main()
    except subprocess.CalledProcessError as error:
        raise SystemExit(error.stderr or str(error)) from error
