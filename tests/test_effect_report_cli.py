import json
import pathlib
import subprocess
import sys
import tempfile


def invoke(compiler, *args, cwd):
    result = subprocess.run(
        [compiler, *args], cwd=cwd, text=True, capture_output=True, timeout=60
    )
    assert result.returncode == 0, (args, result.returncode, result.stdout, result.stderr)
    return result.stdout


def main():
    compiler = pathlib.Path(sys.argv[1]).resolve()
    with tempfile.TemporaryDirectory() as directory:
        root = pathlib.Path(directory)
        metadata = root / "fixture.bmeta.json"
        metadata.write_text(json.dumps({"summary": {"explain": [{
            "symbol": "report.worker",
            "is_stackless": True,
            "stackless_frame_bytes": 128,
            "suspend_sites": [{"site_id": 41}, {"site_id": 42}],
            "cross_suspend_vars": [{
                "var_name": "buffer", "type_name": "i64", "size_bytes": 8,
                "crossed_suspend_count": 2,
            }],
        }]}}), encoding="utf-8")
        explanation = json.loads(invoke(
            compiler, "explain", "report.worker", metadata, cwd=root
        ))
        assert explanation["schema"] == "kova.explain.v1", explanation
        assert explanation["symbol"] == "report.worker", explanation
        assert explanation["stackless_frame_bytes"] == 128, explanation
        assert explanation["suspend_site_ids"] == [41, 42], explanation
        assert explanation["top5_cross_suspend_vars"] == [
            {"name": "buffer", "type": "i64", "bytes": 8}
        ], explanation

        for name, effect in (("before", "@no_suspend\n"), ("after", "")):
            case = root / name
            case.mkdir()
            source = case / "report.keel"
            source.write_text(
                "package report\n" + effect + "pub fn worker() -> i64 { return 7 }\n"
                "fn main() -> i64 { return worker() }\n", encoding="utf-8"
            )
            invoke(compiler, "check", source, f"--emit-analysis={root / (name + '.json')}", cwd=root)
        diff = json.loads(invoke(
            compiler, "diff", "effects", root / "before.json", root / "after.json", cwd=root
        ))
        assert diff["schema"] == "kova.effect-diff.v1", diff
        assert diff["public_promise_widened"] == 1, diff
        assert diff["l3_abi_drifted"] == 0, diff


if __name__ == "__main__":
    main()
