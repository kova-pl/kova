"""Exercise exact CGU digest parity for roots on both sides of dependencies."""
import os
from pathlib import Path
import re
import subprocess


ROOT = Path(__file__).resolve().parents[2]
KOVA = Path(os.environ.get("KOVA_BIN", ROOT / "build" / "kova")).resolve()


def test_specialization_digest_parity(tmp_path):
    (tmp_path / "mod.kova").write_text('Mod { name: "digest", paths: ["src"] }\n')
    src = tmp_path / "src"
    src.mkdir()
    (src / "main.kova").write_text("""
fn first() -> i64 { return 1 }
fn last() -> i64 { return 2 }
fn alpha[T](v: T) -> i64 { return first() + last() }
fn half[T](v: T) -> i64 { return first() + last() }
fn zulu[T](v: T) -> i64 { return first() + last() }
fn independent[T](v: T) -> i64 { return 1 }
fn main() -> i64 {
    return alpha[i64](0) + half[i64](1) + zulu[i64](2) +
        alpha[bool](true) + half[bool](true) + zulu[bool](false) + independent[i64](3)
}
""")
    env = dict(os.environ, KEEL_GLOBAL_CACHE_DIR=str(tmp_path / "cache"),
               KEEL_CGU_COUNT="4", KEEL_FRONTEND_CACHE="0", KEEL_NOOP_FASTPATH="0",
               KOVA_BMETA_LEGACY_DIGEST="0", KOVA_BMETA_STATS="1", KOVA_BMETA_VERIFY_PARITY="1")
    app = tmp_path / ("app.exe" if os.name == "nt" else "app")
    run = subprocess.run([KOVA, "build", ".", "--release", "-o", app],
                         cwd=tmp_path, env=env, capture_output=True, text=True, timeout=120)
    assert run.returncode == 0, run.stdout + run.stderr
    assert "bmeta-parity-error" not in run.stderr
    stats = re.search(r"\[bmeta-stats\] roots=(\d+).*unique_deps=(\d+).*cache_hits=(\d+)", run.stderr)
    assert stats, run.stderr
    roots, dependencies, hits = map(int, stats.groups())
    assert roots >= 7 and dependencies >= 6 and hits >= 3, run.stderr
    assert subprocess.run([app], cwd=tmp_path, timeout=15).returncode == 19
