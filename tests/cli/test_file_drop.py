"""Exercise synchronous file cleanup with a real descriptor and buffered data."""


def test_drop_flushes_inline_and_explicit_close_reports_errors(kova):
    source = kova.source("cleanup.kova", """import std.bytes.bytesize.{ByteSize}
import std.fs.{BufFileWriter, File, FsErr, OsFs}
import std.fs.capability.{OpenOptions}

@no_suspend
fn dispose(move writer: BufFileWriter) {}

fn leave_buffered(move file: File, prefix: String) {
    let mut writer = BufFileWriter.create(move file, 8)
    assert_eq(writer.write_str(prefix) catch { -1 }, 2)
    assert(writer.write_byte(122).is_ok())
    assert_eq(writer.buffered(), 3)
    dispose(move writer)
}

fn exercise() -> Result[void, FsErr] {
    let fs = try OsFs.open(".")
    defer fs.destroy()
    let directory = try fs.temp_dir()
    let path = directory + "/data"
    defer {
        fs.remove(path) catch {}
        fs.remove(directory) catch {}
    }
    let output = try File.open(fs, path, OpenOptions.create_new())
    leave_buffered(move output, "xy")
    let actual = try fs.read_bytes(path, ByteSize.b(8))
    assert_eq(actual.to_str() catch { "" }, "xyz")
    actual.drop()

    let readonly = try File.open(fs, path, OpenOptions.read_only())
    leave_buffered(move readonly, "no")
    let denied = try File.open(fs, path, OpenOptions.read_only())
    let mut writer = BufFileWriter.create(move denied, 8)
    assert_eq(writer.write_str("oops") catch { -1 }, 4)
    let (move file, failure) = writer.into_inner()
    assert(failure.is_err())
    try file.close()

    let unchanged = try fs.read_bytes(path, ByteSize.b(8))
    assert_eq(unchanged.to_str() catch { "" }, "xyz")
    unchanged.drop()

    let explicit = try File.open(fs, path, OpenOptions.read_write())
    let mut completed = BufFileWriter.create(move explicit, 8)
    assert_eq(completed.write_str("abc") catch { -1 }, 3)
    let (move returned, success) = completed.into_inner()
    assert(success.is_ok())
    try returned.close()
    let written = try fs.read_bytes(path, ByteSize.b(8))
    assert_eq(written.to_str() catch { "" }, "abc")
    written.drop()
    return Ok(void)
}

fn main() { assert(exercise().is_ok()) }
""")
    kova.run("run", source, "--verify-llvm")


def test_close_consumes_the_only_file_owner(kova):
    source = kova.source("closed.kova", """
import std.fs.{File}
fn close_twice(move file: File) {
    file.close() catch {}
    file.drop()
}
fn main() {}
""")
    [error] = kova.diagnostics(source)
    assert error["code"] == "E0208" and error["line"] == 5, error
