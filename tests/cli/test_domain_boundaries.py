"""Check text segmentation and command argument ownership in native output."""
from pathlib import Path

import pytest


def test_domain_split_matches_standard_fields(kova):
    source = kova.source("fields.kova", r'''
import stage1.storage.text.{domain_split}
import std.text.{split_vec}

fn main() {
    for text in ["", "aaa", "🧶.a..", "..文.", "a\nb\nc", "aabbab"] {
        for separator in [".", "\n", "", "ab"] {
            let domain = domain_split(text, separator)
            defer domain.drop()
            let standard = split_vec(text, separator)
            defer standard.drop()
            assert_eq(domain.len(), standard.len())
            for i in 0..domain.len() {
                assert(domain.index_get(i) == standard.index_get(i))
            }
        }
    }
}
''')
    kova.run("run", source)


@pytest.mark.skipif(not Path("/bin/echo").is_file(), reason="needs an absolute echo executable")
def test_domain_command_survives_argument_table_retirement(kova):
    source = kova.source("arguments.kova", r'''
import stage1.storage.command.{domain_command}
import stage1.storage.vec.{DomainVec}
import std.process.{Cmd}

fn main() -> i64 {
    let args = DomainVec[String].new()
    args.push("a b")
    args.push("*")
    let cmd = Cmd.new("/bin/echo") catch { return 1 }
    let ready = domain_command(cmd, args)
    args.clear()
    args.drop()
    let result = ready.output() catch { return 2 }
    defer result.drop()
    let text = result.stdout_str() catch { return 3 }
    assert(text == "a b *\n")
    return 0
}
''')
    kova.run("run", source)
