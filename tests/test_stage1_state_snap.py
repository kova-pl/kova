import json
import struct
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory


COMPILER = Path(sys.argv[1]).resolve()
MIGRATION = (Path(sys.argv[2]).resolve() if len(sys.argv) > 2 else
             COMPILER.with_name("keel_stage1_state_snap_migration" + COMPILER.suffix))
FIXTURES = Path(__file__).resolve().with_name("stage1_conformance")
LIB_SUFFIX = {"darwin": ".dylib", "win32": ".dll"}.get(sys.platform, ".so")


def keel(*args, expected=0):
    result = subprocess.run([COMPILER, *args], capture_output=True, text=True, encoding="utf-8")
    assert result.returncode == expected, (args, result.stdout, result.stderr)
    return result.stdout


def emit(source, path):
    keel("ui", "check", source, f"--emit-view-hir={path}")
    document, = map(json.loads, path.read_text(encoding="utf-8").splitlines())
    assert 0 < document["state_layout_fingerprint"] < 2**64
    return document


def field_layout(schema):
    return [(f["field_name"], f["codec_id"], f["offset"], f["width"], f["align"]) for f in schema["fields"]]


def check_migration(temp):
    old_source = FIXTURES / "ui_state_snap_gen1.keel"
    new_source = FIXTURES / "ui_state_snap_gen2.keel"
    old_view, new_view, same_view = (temp / f"{name}.jsonl" for name in ("old", "new", "same"))
    old_lib, new_lib = (temp / f"{name}{LIB_SUFFIX}" for name in ("old", "new"))
    for source, library in ((old_source, old_lib), (new_source, new_lib)):
        keel("ui", "build", source, "--shared", "-o", library)
    old = emit(old_source, old_view)
    new = emit(new_source, new_view)
    same = emit(old_source, same_view)
    assert old["schema"] == new["schema"] == "keel.view_hir.v1"
    assert old == same
    assert old["state_layout_fingerprint"] != new["state_layout_fingerprint"]

    for view, flag, default in ((old, "legacy_flag", 0), (new, "theme_dark", 1)):
        root, = view["ui_state_schemas"]
        assert root["declaring_type"] == "conformance.ui_state_snap.AppStore"
        assert (root["width"], root["align"]) == (40, 8)
        assert field_layout(root) == [
            ("count", 9, 0, 8, 4), ("title", 8, 8, 24, 8), (flag, 1, 32, 1, 1),
        ]
        assert [(f["is_signal"], f["has_default"], f["default_value"]) for f in root["fields"]] == [
            (True, False, None), (False, True, list(b"v1")), (False, True, [default]),
        ]
    subprocess.run([MIGRATION, old_view, new_view, same_view, old_lib, new_lib], check=True)


def check_nested(temp):
    source = FIXTURES / "ui_state_snap_nested.keel"
    view_path = temp / "state-only.jsonl"
    catalog = emit(source, view_path)
    assert catalog["schema"] == "keel.ui_state_schemas.v1"
    assert catalog["target_abi_id"] in (65540, 65544)
    catalog_path = temp / "state-catalog.jsonl"
    keel("ui", "check", source, f"--emit-state-schemas={catalog_path}")
    assert catalog_path.read_bytes() == view_path.read_bytes()
    root, child = catalog["ui_state_schemas"]
    left, right, mode = root["fields"]
    assert left["nested_type"] == right["nested_type"] == child["declaring_type"]
    assert field_layout(root) == [("left", None, 0, 72, 8), ("right", None, 72, 72, 8),
                                  ("mode", 10, 144, 36, 4)]
    defaults = [
        ("dark", 1, b"\0"), ("signed32", 2, struct.pack("<i", -13)),
        ("signed64", 3, struct.pack("<q", -15)), ("unsigned32", 4, struct.pack("<I", 16909060)),
        ("unsigned64", 5, struct.pack("<Q", 72623859790382856)), ("scale", 6, struct.pack("<f", -0.0)),
        ("gain", 7, struct.pack("<d", -1.25)), ("text", 8, "雪\n".encode()),
    ]
    assert [(f["field_name"], f["codec_id"], bytes(f["default_value"])) for f in child["fields"]] == defaults
    assert left["default_value"] == {**{name: list(data) for name, _, data in defaults}, "dark": [1]}
    assert right["default_value"] is None
    assert mode["default_value"] == [1, 0, 0, 0]

    text = source.read_text(encoding="utf-8")
    variant = temp / "edited.keel"
    edits = [
        text.replace("    right: Settings,\n", ""),
        text.replace("    mode: Mode = Mode.Dark,", "    mode: Mode = Mode.Dark,\n    extra: bool = true,"),
        text.replace("    left: Settings = Settings { dark: true },\n    right: Settings,",
                     "    right: Settings,\n    left: Settings = Settings { dark: true },"),
        text.replace("    dark: bool = false,", "    dark: bool = false,\n    spare: bool = true,"),
    ]
    for edited in edits:
        variant.write_text(edited, encoding="utf-8")
        document = emit(variant, view_path)
        assert document["state_layout_fingerprint"] != catalog["state_layout_fingerprint"]
        assert document["ui_state_schemas"][0]["state_layout_fingerprint"] != root["state_layout_fingerprint"]

    variant.write_text(text.replace("dark: bool = false", "dark: bool = true"), encoding="utf-8")
    document = emit(variant, view_path)
    assert document["state_layout_fingerprint"] == catalog["state_layout_fingerprint"]
    assert document["ui_state_schemas"] != catalog["ui_state_schemas"]


def check_string_default_bytes(temp):
    source = temp / "string-defaults.keel"
    source.write_text(r'''package defaults
import x.ui

@x.ui.state struct Inner {
    label: String = "雪\0\t\r\n\"\\",
}

@x.ui.state struct Outer {
    inner: Inner = Inner {},
}
''', encoding="utf-8")
    output = temp / "string-defaults.jsonl"
    keel("ui", "check", source, f"--emit-state-schemas={output}")
    inner, outer = json.loads(output.read_bytes())["ui_state_schemas"]
    expected = "雪\0\t\r\n\"\\".encode()
    assert bytes(inner["fields"][0]["default_value"]) == expected
    assert bytes(outer["fields"][0]["default_value"]["label"]) == expected


def check_annotation():
    document = json.loads(keel("ui", "check", FIXTURES / "ui_state_snap_target_neg.keel",
                               "--format=json", expected=1))
    assert {d["code"] for d in document["diagnostics"]} == {"E0801"}
    document = json.loads(keel("check", FIXTURES / "core_i5_pos_view_local.keel", "--emit-sema-json"))
    assert "ui_state_schemas" not in document and "state_layout_fingerprint" not in document


with TemporaryDirectory(prefix="keel-state-snap-") as work:
    temp = Path(work)
    check_migration(temp)
    check_nested(temp)
    check_string_default_bytes(temp)
    check_annotation()
