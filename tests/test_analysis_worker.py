import json
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory


COMPILER = Path(sys.argv[1]).resolve()


def export(entry, output, filter_name):
    subprocess.run(
        [COMPILER, "check", entry, f"--emit-analysis={output}", f"--analysis-filter={filter_name}"],
        check=True,
        capture_output=True,
    )
    return output.read_bytes()


def check_annotation_identity(root):
    # The compiler currently requires unique struct names within an import graph.
    # Exercise the same bare schema name in two separate graphs.
    for package in ("demo.ann", "other.ann"):
        project = root / package
        schema = project / package.replace(".", "/")
        schema.parent.mkdir(parents=True)
        schema.with_suffix(".keel").write_text(
            f"package {package}\n@annotation(targets: [.fn, .struct]) pub struct Foo {{}}\n"
        )
        entry = project / "main.keel"
        entry.write_text(
            f"package app\nimport {package}.{{Foo}}\n"
            f"@{package}.Foo fn qualified() -> i64 {{ return 1 }}\n"
            "@Foo fn bare() -> i64 { return 2 }\n"
            "@Foo struct Tagged {}\n"
        )
        output = project / "analysis.json"
        qualified = export(entry, output, f"{package}.Foo")
        assert qualified == export(entry, output, "Foo")
        report = json.loads(qualified)
        functions = {function["name"]: function for function in report["functions"]}
        assert set(functions) == {"qualified", "bare"}, functions
        for item, spelling in [(functions["qualified"], f"{package}.Foo"),
                               (functions["bare"], "Foo"), (report["structs"][0], "Foo")]:
            annotation, = item["annotations"]
            assert annotation["name"] == spelling, annotation
            assert annotation["qualified_name"] == f"{package}.Foo", annotation
        unrelated = "other.ann" if package == "demo.ann" else "demo.ann"
        excluded = json.loads(export(entry, output, f"{unrelated}.Foo"))
        assert excluded["functions"] == excluded["structs"] == []


with TemporaryDirectory(prefix="keel-analysis-worker-") as temporary:
    check_annotation_identity(Path(temporary))
