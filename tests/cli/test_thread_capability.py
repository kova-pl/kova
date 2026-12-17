"""M2. Exercise actual admission boundaries, including erased values."""
import json
import os
from pathlib import Path
import subprocess

import pytest

ROOT = Path(__file__).resolve().parents[2]
KOVA = Path(os.environ.get("KOVA_BIN", ROOT / "build/kova")).resolve()

TASK = """import std.task.{TaskMgr}
import std.time.{Deadline}
"""
BOUND = """@thread_bound
struct Ticket { n: i64 }
struct Envelope[T] { seq: i64, item: T }
"""
WRAPPED = """let item = Ticket { n: 42 }
    let msg = Envelope[Ticket] { seq: 1, item: item }
"""
MANAGER = """fn main() -> i64 {
    let manager = TaskMgr.isolated(2, 0)
    defer manager.destroy()
"""
DONE = """
    assert(manager.join(Deadline.none()))
    return 42
}
"""
DYN = """trait Read { fn read(self) -> i64 }
struct Token { n: i64 }
impl Read for Token { fn read(self) -> i64 { return self.n } }
"""
CHANNEL = """import std.sync.{Channel}
""" + BOUND + """fn main() -> i64 {
    let channel = Channel[Envelope[Ticket]].new(1)
    defer channel.destroy()
    """ + WRAPPED


def invoke(cwd, *args):
    env = dict(os.environ, KEEL_FRONTEND_CACHE="0", KEEL_CGU_CACHE="0",
               KEEL_GLOBAL_CACHE_DIR=str(cwd / "cache"))
    env.pop("KOVA_PIR_PIPELINE", None)
    return subprocess.run([KOVA, *args], cwd=cwd, text=True, stdout=subprocess.PIPE,
                          stderr=subprocess.PIPE, timeout=120, env=env)


@pytest.mark.parametrize("source,anchor", [
    (TASK + BOUND + MANAGER + WRAPPED +
     "    assert(manager.spawn(move || { assert_eq(msg.item.n, 42) }).is_ok())" + DONE, "manager.spawn"),
    (TASK + DYN + """
fn launch(manager: TaskMgr, token: dyn Read) {
    assert(manager.spawn(move || { assert_eq(token.read(), 42) }).is_ok())
}
""" + MANAGER + "    launch(manager, Token { n: 42 })" + DONE, "manager.spawn"),
    (TASK + BOUND + MANAGER + WRAPPED + """
    let callback = || { assert_eq(msg.item.n, 42) }
    assert(manager.spawn(callback).is_ok())""" + DONE, "manager.spawn"),
    (CHANNEL + "    assert(channel.send(msg).is_ok())\n    return 42\n}\n", "channel.send"),
    (CHANNEL + "    return select { send(channel, msg) => 42, tick_ns(0) => 1 }\n}\n", "send(channel"),
    (TASK + """import std.sync.{Channel}
""" + BOUND + MANAGER + """
    let channel = Channel[Ticket].new(1)
    defer channel.destroy()
    assert(manager.spawn(move || { channel.close() }).is_ok())""" + DONE, "manager.spawn"),
    (TASK + BOUND + """
fn launch(manager: TaskMgr, ticket: ref frozen Ticket) {
    assert(manager.spawn(move || { assert_eq(ticket.n, 42) }).is_ok())
}
fn main() -> i64 { return 42 }
""", "manager.spawn"),
], ids=["nested", "dyn", "erased-fn", "channel", "select", "channel-handle", "shared-ref"])
def test_reject_task_transfer(tmp_path, source, anchor):
    path = tmp_path / "main.kova"
    path.write_text(source)
    line = next(i for i, row in enumerate(source.splitlines(), 1) if anchor in row)
    for action in ("check", "build"):
        result = invoke(tmp_path, action, path)
        assert result.returncode == 1, result
        assert any(f":{line}:" in row and "E0905" in row and "Send" in row
                   for row in (result.stdout + result.stderr).splitlines()), result


@pytest.mark.parametrize("opt", [0, 2])
def test_send_struct_and_share_signal(tmp_path, opt):
    path = tmp_path / "main.kova"
    path.write_text(TASK + """import std.sync.{Channel, Completion}
""" + BOUND.replace("@thread_bound\n", "") + """
fn named() { assert_eq(42, 42) }
""" + MANAGER + WRAPPED + """
    let signal = Completion.new()
    defer signal.destroy()
    let channel = Channel[Envelope[Ticket]].new(1)
    defer channel.destroy()
    assert(manager.spawn(named).is_ok())
    assert(manager.spawn(|| { assert_eq(42, 42) }).is_ok())
    assert(manager.spawn(move || {
        assert(channel.send(msg).is_ok())
        signal.complete()
    }).is_ok())
    assert(signal.wait().is_ok())
    let received = channel.recv() catch { return 1 }
    assert_eq(received.item.n, 42)""" + DONE)
    exe = tmp_path / "out"
    result = invoke(tmp_path, "build", path, "--verify-llvm", f"--opt={opt}", "-o", exe)
    assert result.returncode == 0, result
    assert subprocess.run([exe], timeout=30).returncode == 42


@pytest.mark.parametrize("capability", ["Send", "Sync"])
def test_restrict_nominal_bound(tmp_path, capability):
    path = tmp_path / "main.kova"
    path.write_text(BOUND + f"fn pass[T: {capability}](move value: T) -> T {{ return move value }}\n"
                    + "fn main() -> i64 {\n    " + WRAPPED + "    return pass(move msg).item.n\n}\n")
    result = invoke(tmp_path, "check", path)
    assert result.returncode == 1 and capability in result.stderr, result


def test_bound_metadata(tmp_path):
    path = tmp_path / "provider.kova"
    path.write_text("package provider\n@thread_bound\npub struct Ticket { pub n: i64 }\n"
                    "@thread_bound\npub enum Owner { Local, Closed }\n")
    result = invoke(tmp_path, "check", path, "--emit-bmeta")
    assert result.returncode == 0, result
    doc = json.loads(result.stdout)["summary"]
    assert sum(1 for item in (doc["structs"] + doc["enums"]) if item.get("thread_bound")) == 2
    path.unlink()
    path.with_suffix(".bmeta").write_text(result.stdout)
    consumer = tmp_path / "consumer.kova"
    consumer.write_text("import provider.{Ticket}\n"
                        "fn pass[T: Send](move x: T) -> T { return move x }\n"
                        "fn main() -> i64 { return pass(Ticket { n: 42 }).n }\n")
    read_back = invoke(tmp_path, "check", consumer)
    assert read_back.returncode == 1 and "Send" in read_back.stderr, read_back


@pytest.mark.parametrize("name,bound,source", [
    ("par", "Send", """import std.task.{TaskMgr, par}
@thread_bound
struct Owner { n: i64 }
fn main() -> i64 {
    let manager = TaskMgr.isolated(2, 0)
    defer manager.destroy()
    let value = Owner { n: 42 }
    let both = par[i64, i64, i64](manager,
        || -> Result[i64, i64] { return Ok(value.n) },
        || -> Result[i64, i64] { return Ok(1) }) catch { return 1 }
    let pair = both catch { return 2 }
    return pair.0
}
"""),
    ("parallel_map", "Sync", """import std.iter.par.{ParOptions, parallel_map}
@thread_bound
struct Owner { n: i64 }
fn main() -> i64 {
    let input: []i64 = [0, 1]
    let owner = Owner { n: 42 }
    let options = ParOptions { workers: 2, chunk_size: 1, scratch_bytes: 65536 }
    let batch = parallel_map[i64, i64, i64](input, options, |item| {
        return Ok(item + owner.n)
    }) catch { return 1 }
    let values = batch catch { return 2 }
    return values.index_get(0)
}
"""),
    ("par_for_each_chunk", "Sync", """import std.iter.par.{ParOptions, par_for_each_chunk, par_map_into}
import std.collections.{Vec}
@thread_bound
struct Owner { n: i64 }
fn main() -> i64 {
    let mut values = Vec[i64].with_capacity(4)
    for index in 0..4 { values.push(index) }
    let owner = Owner { n: 42 }
    let options = ParOptions { workers: 2, chunk_size: 2, scratch_bytes: 65536 }
    par_for_each_chunk[i64](values.as_mut_slice(), options, |chunk| {
        for i in 0..chunk.len() { chunk[i] = owner.n }
    }) catch { return 1 }
    for index in 0..4 { assert_eq(values.index_get(index), 42) }
    let src: []i64 = [1, 2, 3, 4]
    par_map_into[i64, i64](src, values.as_mut_slice(), options, |item| {
        return item + owner.n
    }) catch { return 2 }
    for index in 0..4 { assert_eq(values.index_get(index), 43 + index) }
    return 42
}
"""),
])
def test_parallel_callback_environment(tmp_path, name, bound, source):
    path = tmp_path / "main.kova"
    path.write_text(source)
    result = invoke(tmp_path, "check", path)
    assert result.returncode == 1, result
    assert any(name in row and bound in row and "E0905" in row
               for row in result.stderr.splitlines()), result
    path.write_text(source.replace("@thread_bound\n", ""))
    exe = tmp_path / "out"
    ok = invoke(tmp_path, "build", path, "--verify-llvm", "--opt=0", "-o", exe)
    assert ok.returncode == 0, ok
    assert subprocess.run([exe], timeout=30).returncode == 42


@pytest.mark.parametrize("call", [
    "parallel_map[i64, i64, i64](input, options, |item| { return Ok(item + WAIT) })",
    "par_for_each_chunk[i64](output, options, |items| { items[0] = WAIT })",
    "par_map_into[i64, i64](input, output, options, |item| { return item + WAIT })",
])
def test_parallel_slice_callback_cannot_suspend(tmp_path, call):
    path = tmp_path / "main.kova"
    path.write_text("""import std.iter.par.{ParOptions, par_for_each_chunk, par_map_into, parallel_map}
fn main() -> i64 {
    let input: []i64 = [1, 2]
    let output: []mut i64 = [0, 0]
    let options = ParOptions { workers: 2, chunk_size: 1, scratch_bytes: 65536 }
    CALL catch { return 1 }
    return 42
}
""".replace("CALL", call).replace("WAIT", "select biased { tick_ns(1000000) => 1, canceled => 2, }"))
    result = invoke(tmp_path, "check", path)
    assert result.returncode == 1, result
    assert any("E0220" in row and "select" in row and "@no_suspend" in row
               for row in result.stderr.splitlines()), result


@pytest.mark.parametrize("attribute,output,error,value,evidence", [
    ("@thread_bound", "Ticket", "i64", "Ok(Ticket { n: item })", "Send"),
    ("@thread_bound", "i64", "Ticket", "Err(Ticket { n: item })", "Send"),
    ("@unique", "Ticket", "i64", "Ok(Ticket { n: item })", "Evacuable"),
    ("@unique", "i64", "Ticket", "Err(Ticket { n: item })", "Evacuable"),
    ("", "[]i64", "i64", "Ok(input)", "Evacuable"),
])
def test_parallel_map_cross_domain_result(tmp_path, attribute, output, error, value, evidence):
    path = tmp_path / "main.kova"
    path.write_text(f"""import std.iter.par.{{ParOptions, parallel_map}}
{attribute}
struct Ticket {{ n: i64 }}
fn main() -> i64 {{
    let input: []i64 = [1, 2]
    let options = ParOptions {{ workers: 2, chunk_size: 1, scratch_bytes: 65536 }}
    let batch = parallel_map[i64, {output}, {error}](input, options, |item| {{ return {value} }})
    return if batch.is_ok() {{ 42 }} else {{ 1 }}
}}
""")
    result = invoke(tmp_path, "check", path)
    assert result.returncode == 1, result
    assert any("error[" in row and evidence in row for row in result.stderr.splitlines()), result


@pytest.mark.parametrize("suite", ["parallel", "parallel_map"])
def test_parallel_implementation_in_ordinary_package(tmp_path, suite):
    # @experimental is reserved distribution metadata. Retain every
    # executable statement, effect annotation and callback contract.
    implementation = (ROOT / "std/iter/par.kova").read_text()
    ordinary = "".join(line for line in implementation.splitlines(keepends=True)
                       if not line.startswith("@experimental("))
    (tmp_path / "independent.kova").write_text(
        ordinary.replace("package std.iter.par", "package independent"))
    tests = (ROOT / f"tests/issues/082_sync_iter/{suite}.kova").read_text()
    source = tmp_path / "suite.kova"
    source.write_text(tests.replace("import std.iter.par.", "import independent."))
    result = invoke(tmp_path, "test", source)
    assert result.returncode == 0, result
    assert (result.stdout + result.stderr).count("[PASS]") == tests.count("@test("), result
