"""KOV-1712 regressions: watch-cycle and LSP transport Arena isolation."""

import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
import time
import unittest

def lsp_frame(method: str, request_id=None, params=None) -> bytes:
    message = {"jsonrpc": "2.0", "method": method}
    if request_id is not None:
        message["id"] = request_id
    if params is not None:
        message["params"] = params
    body = json.dumps(message, separators=(",", ":")).encode("utf-8")
    return f"Content-Length: {len(body)}\r\n\r\n".encode("ascii") + body


def lsp_responses(stream: bytes) -> list[dict]:
    messages = []
    offset = 0
    while offset < len(stream):
        header_end = stream.index(b"\r\n\r\n", offset)
        headers = stream[offset:header_end].decode("ascii")
        length = None
        for line in headers.split("\r\n"):
            if line.lower().startswith("content-length:"):
                length = int(line.split(":", 1)[1].strip())
        assert length is not None, f"missing Content-Length in {headers!r}"
        body_start = header_end + 4
        body_end = body_start + length
        messages.append(json.loads(stream[body_start:body_end].decode("utf-8")))
        offset = body_end
    return messages


ROOT = Path(__file__).resolve().parents[2]
COMPILER = Path(os.environ.get("KOVA_BIN", ROOT / "build/kova")).resolve()
TRACE_LINE = re.compile(
    r"^kova stage memory: (\S+) rss_bytes=(\d+) peak_rss_bytes=(\d+) "
    r"arena_used_bytes=(\d+) arena_chunk_bytes=(\d+) arena_allocations=(\d+)$",
    re.MULTILINE,
)


def _atomic_write(path: Path, text: str, tmp_dir: Path, seq: int) -> None:
    staged = tmp_dir / f"stage_{seq}.kova"
    staged.write_text(text, encoding="utf-8")
    # Ensure distinct mtime/size even on coarse filesystem timestamp granularity.
    now = time.time() + seq * 2.0
    os.utime(staged, (now, now))
    staged.replace(path)


class WatchAndLspArenaIsolationTests(unittest.TestCase):
    def setUp(self):
        self.assertTrue(COMPILER.is_file(), f"Set KOVA_BIN to a Stage-1 compiler ({COMPILER})")
        directory = tempfile.TemporaryDirectory(prefix="kova-kov1712-arena-")
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name).resolve()
        self.staging = self.directory / ".staging"
        self.staging.mkdir()
        self.env = dict(
            os.environ,
            KEEL_INSTALLED_ROOT=str(ROOT),
            KEEL_SOURCE_ROOT=str(ROOT),
            KOVA_STD_DIR=str(ROOT / "std"),
            KEEL_FRONTEND_CACHE="0",
            KOVA_STAGE_MEM_TRACE="1",
        )

    def test_watch_cycles_64_arena_steady_state_zero_slope(self):
        """64 watch cycles must reclaim per-cycle Arena memory with 0 slope from cycle 8..64."""
        project = self.directory / "watch_proj"
        project.mkdir()
        (project / "mod.kova").write_text('Mod { name: "watch_arena" }\n', encoding="utf-8")
        (project / "helper.kova").write_text(
            "package watch_arena.helper\n"
            "pub fn bump(x: i64) -> i64 { return x + 1 }\n",
            encoding="utf-8",
        )
        main_file = project / "main.kova"
        main_file.write_text(
            "package watch_arena.main\n"
            "import watch_arena.helper.{bump}\n"
            "pub fn main() -> i64 { return bump(0) }\n",
            encoding="utf-8",
        )

        cycles = 64
        stderr_log = self.directory / "watch.stderr.log"
        with stderr_log.open("w", encoding="utf-8") as err_fp:
            proc = subprocess.Popen(
                [str(COMPILER), "check", str(main_file), "--watch", f"--watch-cycles={cycles}", "--format=json"],
                cwd=project,
                env=self.env,
                stdout=subprocess.PIPE,
                stderr=err_fp,
                text=True,
                bufsize=1,
            )
            reports = []
            try:
                assert proc.stdout is not None
                for cycle in range(cycles):
                    line = proc.stdout.readline()
                    self.assertTrue(line, f"watch exited early at cycle {cycle}")
                    report = json.loads(line)
                    self.assertEqual(report["checked"], 1, report)
                    self.assertEqual(report["passed"], 1, report)
                    self.assertEqual(report["failed"], 0, report)
                    reports.append(report)
                    if cycle + 1 < cycles:
                        pad = " " * ((cycle + 1) % 7)
                        _atomic_write(
                            main_file,
                            f"package watch_arena.main\n"
                            f"import watch_arena.helper.{{bump}}\n"
                            f"// cycle {cycle + 1}{pad}\n"
                            f"pub fn main() -> i64 {{ return bump({cycle + 1}) }}\n",
                            self.staging,
                            cycle + 1,
                        )
                proc.wait(timeout=180)
            finally:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait()
        stderr = stderr_log.read_text(encoding="utf-8", errors="replace")

        self.assertEqual(proc.returncode, 0, stderr[-4000:])
        self.assertEqual(len(reports), cycles)

        watch_samples = [
            int(match[3])
            for match in TRACE_LINE.findall(stderr)
            if match[0] == "watch_cycle_done"
        ]
        self.assertEqual(len(watch_samples), cycles, stderr[-4000:])
        steady = watch_samples[7:]  # cycle 8..64 (1-indexed)
        slope = (steady[-1] - steady[0]) / float(len(steady) - 1)
        print(
            f"[KOV-1712 watch_cycles=64] cycle1={watch_samples[0]} cycle8={steady[0]} "
            f"cycle64={steady[-1]} min8..64={min(steady)} max8..64={max(steady)} slope={slope:.4f}"
        )
        self.assertEqual(
            steady[-1] - steady[0],
            0,
            f"watch steady-state Arena slope must be 0 from cycle 8..64; "
            f"cycle8={steady[0]}, cycle64={steady[-1]}, slope={slope:.2f}, samples={steady}",
        )
        self.assertEqual(
            max(steady),
            min(steady),
            f"watch steady-state Arena usage drifted across cycles 8..64: {steady}",
        )

    def test_lsp_64_round_edits_arena_bounded_and_semantic_queries_intact(self):
        """64 rounds of LSP didChange + semanticTokens + rename must stay bounded by 8 MB rotation."""
        project = self.directory / "lsp_proj"
        project.mkdir()
        main_file = project / "main.kova"
        padding = "/* " + ("a" * 320_000) + " */\n"

        def make_source(round_idx: int) -> str:
            return (
                padding
                + f"fn target_val(x: i64) -> i64 {{ return x + {round_idx} }}\n"
                + "fn main() -> i64 {\n"
                + "    let a = target_val(1)\n"
                + "    let b = target_val(a)\n"
                + "    return b\n"
                + "}\n"
            )

        initial = make_source(0)
        main_file.write_text(initial, encoding="utf-8")
        doc = {"uri": main_file.as_uri()}

        chunks = [
            lsp_frame("initialize", request_id=1, params={}),
            lsp_frame("initialized", params={}),
            lsp_frame(
                "textDocument/didOpen",
                params={"textDocument": {**doc, "version": 1, "languageId": "kova", "text": initial}},
            ),
        ]
        rounds = 64
        for r in range(1, rounds + 1):
            chunks.append(
                lsp_frame(
                    "textDocument/didChange",
                    params={
                        "textDocument": {**doc, "version": r + 1},
                        "contentChanges": [{"text": make_source(r)}],
                    },
                )
            )
        # Exercise semanticTokens/full (compact integer composite keys) and rename (zero-alloc library check)
        chunks.append(
            lsp_frame(
                "textDocument/semanticTokens/full",
                request_id=100,
                params={"textDocument": doc},
            )
        )
        chunks.append(
            lsp_frame(
                "textDocument/rename",
                request_id=101,
                params={
                    "textDocument": doc,
                    "position": {"line": 1, "character": 4},
                    "newName": "renamed_val",
                },
            )
        )
        chunks.append(lsp_frame("shutdown", request_id=102))
        chunks.append(lsp_frame("exit"))

        proc = subprocess.Popen(
            [str(COMPILER), "lsp"],
            cwd=project,
            env=self.env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        try:
            stdout, stderr = proc.communicate(input=b"".join(chunks), timeout=240)
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait()

        stderr_text = stderr.decode("utf-8", errors="replace")
        self.assertEqual(proc.returncode, 0, stderr_text[-4000:])

        messages = lsp_responses(stdout)
        tokens_reply = next(m for m in messages if m.get("id") == 100)
        self.assertGreater(len(tokens_reply["result"]["data"]), 0)
        self.assertEqual(len(tokens_reply["result"]["data"]) % 5, 0)

        rename_reply = next(m for m in messages if m.get("id") == 101)
        edits = rename_reply["result"]["changes"][main_file.as_uri()]
        self.assertEqual(len(edits), 3, edits)
        self.assertTrue(all(e["newText"] == "renamed_val" for e in edits), edits)

        frame_samples = [
            int(match[3])
            for match in TRACE_LINE.findall(stderr_text)
            if match[0] == "lsp_frame_done"
        ]
        self.assertGreaterEqual(len(frame_samples), rounds, stderr_text[-4000:])
        # With 8 MB watermark rotation, peak arena usage must stay bounded well below 64 * 320 KB (~20 MB).
        self.assertLessEqual(
            max(frame_samples),
            12 * 1024 * 1024,
            f"LSP frame arena exceeded rotation ceiling: max={max(frame_samples)}, samples={frame_samples}",
        )
        # Verify at least one rotation drop occurred (arena reclaimed instead of monotonic growth).
        drops = [
            (i, frame_samples[i - 1], frame_samples[i])
            for i in range(1, len(frame_samples))
            if frame_samples[i] < frame_samples[i - 1]
        ]
        self.assertGreaterEqual(
            len(drops),
            2,
            f"Expected multiple 8 MB Arena rotations across {rounds} rounds; drops={drops}",
        )
        # Post-rotation troughs retain only the live overlay (~320 KB) plus at most one
        # in-flight partial frame (<= 320 KB); they must stay bounded with no monotonic bloat.
        troughs = [after for _, _, after in drops]
        mid = len(troughs) // 2
        first_half_max = max(troughs[:mid])
        second_half_max = max(troughs[mid:])
        print(
            f"[KOV-1712 lsp_64_rounds] frames={len(frame_samples)} rotations={len(drops)} "
            f"peak={max(frame_samples)} min_trough={min(troughs)} max_trough={max(troughs)} "
            f"first_half_max={first_half_max} second_half_max={second_half_max}"
        )
        self.assertLessEqual(
            max(troughs),
            2 * len(initial) + 64 * 1024,
            f"Post-rotation Arena trough exceeded live overlay + 1 frame bound: troughs={troughs}",
        )
        self.assertLessEqual(
            second_half_max - first_half_max,
            16 * 1024,
            f"Post-rotation Arena troughs drifted upward across halves: "
            f"first_half_max={first_half_max}, second_half_max={second_half_max}, troughs={troughs}",
        )


if __name__ == "__main__":
    unittest.main()
