"""The public .bmeta digest covers exact UTF-8 wire bytes, including escaping."""
import json
import os
from pathlib import Path
import subprocess

import pytest


ROOT = Path(__file__).resolve().parents[2]
KOVA = Path(os.environ.get("KOVA_BIN", ROOT / "build" / "kova")).resolve()


@pytest.mark.parametrize("value", ["", "a", "ab", "ß⚙️你好", 'quote " slash \\', "👋" * 2049],
                         ids=["empty", "single", "pair", "utf8", "escaped", "long"])
def test_public_fingerprint_bytes(tmp_path, value):
    source = tmp_path / "provider.kova"
    source.write_text("package provider\npub const TITLE = " +
                      json.dumps(value, ensure_ascii=False) + "\n")
    run = subprocess.run([KOVA, "check", source, "--emit-bmeta"], cwd=tmp_path,
                         stdout=subprocess.PIPE, check=True, timeout=45)
    raw = run.stdout.strip()
    document = json.loads(raw)
    # Re-serialization could silently change the bytes under test.
    body = raw.partition(b',"summary":')[2][:-1]
    assert json.loads(body) == document["summary"]
    assert json.loads(document["summary"]["consts"][0]["value"]) == value
    digest = 0xcbf29ce484222325
    for byte in body:
        digest = ((digest ^ byte) * 0x100000001b3) & ((1 << 64) - 1)
    expected = f"{digest:016x}"
    assert document["fingerprint"] == document["semantic_fingerprint"] == expected
