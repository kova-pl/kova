"""CLI regression tests for `kova cache` option parsing and clean lock contention."""

import json
from pathlib import Path
import subprocess

import pytest

try:
    import fcntl
except ImportError:  # pragma: no cover - non-POSIX platforms
    fcntl = None


REPO_ROOT = Path(__file__).resolve().parents[2]
HOST_DRIVER_TOOLS = REPO_ROOT / "compiler" / "host_driver_tools.kova"


def _run_cache(kova, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [kova.executable, "cache", *args],
        cwd=kova.directory,
        capture_output=True,
        text=True,
        timeout=60,
    )


def _seed_cache(cache: Path) -> Path:
    blob = cache / "cas" / "ab" / ("ab" * 32)
    blob.parent.mkdir(parents=True, exist_ok=True)
    blob.write_bytes(b"cached-payload")
    return blob


@pytest.mark.skipif(fcntl is None, reason="requires POSIX fcntl flock")
@pytest.mark.parametrize(
    ("lock_name", "lock_mode"),
    [
        ("gc.lock", fcntl.LOCK_EX if fcntl is not None else 0),
        ("gc.active", fcntl.LOCK_SH if fcntl is not None else 0),
    ],
)
@pytest.mark.parametrize(
    ("format_args", "expect_json"),
    [
        ([], False),
        (["--format=text"], False),
        (["--json"], True),
        (["--format=json"], True),
    ],
)
def test_cache_clean_reports_busy_and_preserves_cache_when_locked(
    kova, tmp_path, lock_name, lock_mode, format_args, expect_json
):
    cache = tmp_path / "global-cache"
    blob = _seed_cache(cache)

    lock_path = cache / lock_name
    with lock_path.open("a+b") as handle:
        fcntl.flock(handle.fileno(), lock_mode | fcntl.LOCK_NB)
        try:
            result = _run_cache(
                kova, "clean", "--global-cache-dir", str(cache), *format_args
            )
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)

    assert result.returncode == 75, (result.returncode, result.stdout, result.stderr)
    assert blob.exists(), "cache clean must not remove entries when lock acquisition fails"
    assert blob.read_bytes() == b"cached-payload"

    if expect_json:
        payload = json.loads(result.stdout)
        assert payload == {"status": "busy", "lock": lock_name}
    else:
        assert "busy" in result.stderr.lower(), result.stderr
        assert lock_name in result.stderr, result.stderr
        assert "cleaned global cache" not in result.stdout


def test_cache_clean_succeeds_when_locks_free(kova, tmp_path):
    cache = tmp_path / "global-cache"
    blob = _seed_cache(cache)

    result = _run_cache(kova, "clean", "--global-cache-dir", str(cache))

    assert result.returncode == 0, (result.returncode, result.stdout, result.stderr)
    assert "cleaned global cache" in result.stdout
    assert not blob.exists(), "cache clean should remove cached blobs when unlocked"


def test_cache_format_text_and_json_contract(kova, tmp_path):
    cache = tmp_path / "global-cache"
    _seed_cache(cache)

    default_res = _run_cache(kova, "info", "--global-cache-dir", str(cache))
    text_eq = _run_cache(
        kova, "info", "--global-cache-dir", str(cache), "--format=text"
    )
    text_sep = _run_cache(
        kova, "info", "--global-cache-dir", str(cache), "--format", "text"
    )

    assert default_res.returncode == 0, default_res.stderr
    assert text_eq.returncode == 0, text_eq.stderr
    assert text_sep.returncode == 0, text_sep.stderr
    assert text_eq.stdout == default_res.stdout
    assert text_sep.stdout == default_res.stdout

    json_flag = _run_cache(kova, "info", "--global-cache-dir", str(cache), "--json")
    json_eq = _run_cache(
        kova, "info", "--global-cache-dir", str(cache), "--format=json"
    )
    json_sep = _run_cache(
        kova, "info", "--global-cache-dir", str(cache), "--format", "json"
    )

    assert json_flag.returncode == 0, json_flag.stderr
    assert json_eq.returncode == 0, json_eq.stderr
    assert json_sep.returncode == 0, json_sep.stderr
    assert json_eq.stdout == json_flag.stdout
    assert json_sep.stdout == json_flag.stdout

    parsed = json.loads(json_eq.stdout)
    assert Path(parsed["global_cache"]).resolve() == cache.resolve()
    assert parsed["cas_count"] == 1


@pytest.mark.parametrize(
    "bad_format_args",
    [
        ["--format=xml"],
        ["--format", "xml"],
        ["--format=yaml"],
    ],
)
def test_cache_format_rejects_invalid_values_without_side_effects(
    kova, tmp_path, bad_format_args
):
    cache = tmp_path / "global-cache"
    blob = _seed_cache(cache)

    info_res = _run_cache(
        kova, "info", "--global-cache-dir", str(cache), *bad_format_args
    )
    assert info_res.returncode != 0
    assert "invalid cache format" in info_res.stderr

    clean_res = _run_cache(
        kova, "clean", "--global-cache-dir", str(cache), *bad_format_args
    )
    assert clean_res.returncode != 0
    assert "invalid cache format" in clean_res.stderr
    assert blob.exists(), "invalid --format must not trigger cache cleanup"


@pytest.mark.parametrize(
    "argv",
    [
        ["--bogus", "info"],
        ["info", "--bogus"],
        ["--bogus=1", "info"],
        ["info", "--json=true"],
    ],
)
def test_cache_unknown_options_reported_without_consuming_following_args(kova, argv):
    result = _run_cache(kova, *argv)

    assert result.returncode != 0
    assert "unknown cache option" in result.stderr, result.stderr
    assert "missing value" not in result.stderr, result.stderr


@pytest.mark.parametrize(
    "before_clean",
    [True, False],
)
def test_cache_unknown_option_with_clean_has_no_side_effects(
    kova, tmp_path, before_clean
):
    cache = tmp_path / "global-cache"
    blob = _seed_cache(cache)

    if before_clean:
        argv = ["--bogus", "clean", "--global-cache-dir", str(cache)]
    else:
        argv = ["clean", "--global-cache-dir", str(cache), "--bogus"]

    result = _run_cache(kova, *argv)

    assert result.returncode != 0
    assert "unknown cache option" in result.stderr, result.stderr
    assert blob.exists(), "unknown option must not trigger cache cleanup"


@pytest.mark.parametrize(
    "argv",
    [
        ["info", "--global-cache-dir"],
        ["info", "--format"],
        ["info", "--format="],
        ["info", "--global-cache-dir", "--json"],
        ["info", "--global-cache-dir="],
    ],
)
def test_cache_missing_option_values_rejected(kova, argv):
    result = _run_cache(kova, *argv)

    assert result.returncode != 0
    assert "missing value" in result.stderr, result.stderr


def test_cache_missing_value_with_clean_has_no_side_effects(kova, tmp_path):
    cache = tmp_path / "global-cache"
    blob = _seed_cache(cache)

    result = _run_cache(kova, "clean", "--global-cache-dir", str(cache), "--format=")

    assert result.returncode != 0
    assert "missing value" in result.stderr, result.stderr
    assert blob.exists(), "missing option value must not trigger cache cleanup"


@pytest.mark.parametrize(
    ("argv_prefix", "expected_error"),
    [
        (["info", "clean"], "conflicting cache subcommands"),
        (["clean", "info"], "conflicting cache subcommands"),
        (["clean", "clean"], "conflicting cache subcommands"),
        (["gc", "info"], "conflicting cache subcommands"),
        (["clean", "--max-bytes", "1024"], "cache gc limit options require the cache gc subcommand"),
        (["info", "--max-age", "1h"], "cache gc limit options require the cache gc subcommand"),
        (["clean", "--update-wire-ratchet"], "wire ratchet verification requires cache verify"),
    ],
)
def test_cache_subcommand_mixing_rejected_without_side_effects(
    kova, tmp_path, argv_prefix, expected_error
):
    cache = tmp_path / "global-cache"
    blob = _seed_cache(cache)

    result = _run_cache(kova, *argv_prefix, "--global-cache-dir", str(cache))

    assert result.returncode != 0
    assert expected_error in result.stderr, result.stderr
    assert blob.exists(), "subcommand mixing error must not trigger cache cleanup"


def test_host_driver_tools_cache_cli_invariants():
    """Verify source-level cache CLI contracts in compiler/host_driver_tools.kova."""
    source = HOST_DRIVER_TOOLS.read_text(encoding="utf-8")

    assert "fn host_cache_takes_value(" in source
    assert "fn host_cache_clean_busy(" in source
    assert "host_cache_clean_busy(CACHE_GC_LOCK, json)" in source
    assert "host_cache_clean_busy(BUILD_CACHE_PIN, json)" in source
    assert 'if value == "json" { json = true }' in source
    assert 'else if value == "text" { json = false }' in source
    assert "invalid cache format " in source
    assert "unknown cache option " in source
    assert "missing value for " in source
    assert "conflicting cache subcommands" in source
