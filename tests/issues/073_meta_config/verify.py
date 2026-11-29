"""Verify issue 73 with a built Stage 1 compiler and llvm-size."""

import argparse
import json
import os
from pathlib import Path
import subprocess
import tempfile


FIXTURES = Path(__file__).resolve().parent
ROOT = FIXTURES.parents[2]


def run(command, env, cwd=ROOT, check=True):
    return subprocess.run(
        list(map(str, command)), cwd=cwd, env=env, check=check, text=True,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE,
    )


def verify_inspect(keelc, env, temporary):
    source = FIXTURES / "shape.keel"
    command = [keelc, "inspect", "wire-shape", source, "--json"]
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
    assert types["Mode"]["serialize"]["tag_index"] == 0
    assert member("Mode", "deserialize", "Active")["aliases"] == ["on"]
    assert types["Settings"]["serialize"]["has_unreflected_members"]
    assert "private_state" not in first and "compiled-token" not in first

    metadata = run([keelc, "check", source, "--emit-bmeta"], env).stdout
    assert "private_state" not in metadata
    changed = temporary / source.name
    changed.write_text(source.read_text().replace("private_state", "private_other"))
    # The fixture checks the old JSON field spelling at runtime. The derived
    # contract and private field label are absent from the published header.
    assert metadata == run([keelc, "check", changed, "--emit-bmeta"], env).stdout

    project = temporary / "package"
    (project / "src").mkdir(parents=True)
    (project / "keel.mod").write_text(
        '{ name: "wire_audit_fixture", version: "0.1.0", keel: "0.2.0" }\n'
    )
    (project / "src" / "lib.keel").write_text(
        "package wire_audit_fixture\nimport peer\nimport dependency\n"
        "pub struct PublicRoot { pub value: i64 }\n"
    )
    (project / "src" / "peer.keel").write_text(
        "package wire_audit_fixture\npub struct PublicPeer { pub value: bool }\n"
    )
    (project / "src" / "dependency.keel").write_text(
        "package dependency\npub struct External { pub text: String }\n"
    )
    inspect = [keelc, "inspect", "wire-shape"]
    directory = run([*inspect, project, "--json"], env).stdout
    named = run([*inspect, "wire_audit_fixture", "--json"], env, cwd=project).stdout
    assert directory == named
    assert [item["name"] for item in json.loads(directory)["types"]] == [
        "PublicPeer", "PublicRoot",
    ]
    dependency = run([*inspect, "dependency", "--json"], env, cwd=project).stdout
    assert [item["name"] for item in json.loads(dependency)["types"]] == ["External"]

    invalid = temporary / "invalid.keel"
    invalid.write_text("pub struct Broken { pub item: MissingType }\n")
    failed = run([*inspect, invalid, "--json"], env, check=False)
    assert failed.returncode and failed.stderr and not failed.stdout


def verify_metadata_import(keelc, env, temporary):
    producer = temporary / "producer.keel"
    producer.write_text("""
package published

pub enum Choice {
    @json(rename: "first", aliases: ["old"]) First,
    Second,
}

pub struct Published {
    @json(rename: "setting", aliases: ["old_setting"]) pub count: i64 = 20 + 2,
    @sensitive pub token: String = "private-token",
    pub choice: Choice = Choice.Second,
}
""")
    header = run([keelc, "check", producer, "--emit-bmeta"], env).stdout
    (temporary / "published.bmeta").write_text(header)
    consumer = temporary / "consumer.keel"
    consumer.write_text("""
package client

import published
import std.config
import std.text.{contains}

fn main() {
    let empty = ConfigLayer.create()
    let file = empty.set("old_setting", .Int(91)).set("choice", .Text("old"))
    let result = load[Published](resolve(empty, file, empty, empty)) catch |err| {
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
    run([keelc, "run", consumer, "--sanitize=mem"], env)
    meta = json.loads(run([keelc, "inspect", "wire-shape", temporary / "published.bmeta", "--json"], env).stdout)
    types = {item["name"]: item for item in meta["types"]}
    fields = types["Published"]["deserialize"]["members"]
    assert fields[0]["aliases"] == ["old_setting"] and fields[0]["default"] == "22"
    assert fields[1]["default"] == "[REDACTED]"
    assert types["Choice"]["deserialize"]["members"][0]["aliases"] == ["old"]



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


def verify_footprint(keelc, size, env, temporary):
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
        source = directory / "main.keel"
        text = "package issue73_footprint\n"
        if with_reflection:
            text += "import std.meta\n"
        source.write_text(text + body + (probe if with_reflection else ""))
        binary = directory / "main"
        obj = directory / "main.o"
        run([keelc, "build", source, "--release", "-o", binary, f"--keep-obj={obj}"], env)
        sizes.append((section_sizes(size, binary, env), section_sizes(size, obj, env)))
    assert sizes[0] == sizes[1], sizes
    print(f"Zero text and read-only data growth (binary and object sections {sizes[0]})")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("keelc", type=Path)
    parser.add_argument("--llvm-size", default="llvm-size")
    args = parser.parse_args()
    keelc = args.keelc.resolve()
    env = dict(os.environ, KEEL_STD_DIR=str(ROOT / "std"))
    for name in ("shape.keel", "config.keel"):
        fixture = FIXTURES / name
        run([keelc, "check", fixture], env)
        print(run([keelc, "test", fixture, "--sanitize=mem"], env).stdout, end="")
    effective = run([keelc, "run", FIXTURES / "config.keel", "--sanitize=mem"], env).stdout
    assert json.loads(effective)["token"]["value"] == "[REDACTED]"
    with tempfile.TemporaryDirectory(prefix="keel-issue73-") as directory:
        temporary = Path(directory)
        verify_inspect(keelc, env, temporary)
        verify_metadata_import(keelc, env, temporary)
        verify_footprint(keelc, args.llvm_size, env, temporary)


if __name__ == "__main__":
    try:
        main()
    except subprocess.CalledProcessError as error:
        raise SystemExit(error.stderr or str(error)) from error
