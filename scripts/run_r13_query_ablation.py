#!/usr/bin/env python3
"""Compare baseline and candidate query binaries and run their compile checks."""

from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import platform
import re
import statistics
import subprocess
import tempfile
import time

import generate_std_query_index as index

ROOT = Path(__file__).resolve().parents[1]

INTENT_CASES = (
    ("io.read_exact", "fill a slice", "精确读取字节", "no_alloc read buffer", "有界读满文件缓冲区"),
    ("io.write_all", "send all bytes", "完整写入切片", "writeall to a file", "全部写入消息字节"),
    ("io.memory_writer", "take bytes from memorywriter", "转移缓冲区所有权", "zero_copy writer", "零拷贝内存写入器"),
    ("collections.ordered_dedup", "remove duplicates in order", "保序去重", "linkedhashset for bytes", "文件集合去重"),
    ("collections.bounded_recover", "recover rejected value", "容量溢出取回元素", "bounded vector push", "有界集合拒绝恢复"),
    ("bytes.try_with_capacity", "fallible bytes reserve", "字节预分配", "try_reserve buffer", "内存容量申请失败"),
    ("json.cursor_roundtrip", "json encode and decode", "游标解析往返", "serialize json file", "配置序列化构建游标"),
    ("task.scope_timeout", "taskgroup deadline", "任务作用域超时", "cancel task on timeout", "通道任务超时取消"),
    ("sync.channel_select", "select receive channel", "多路复用通道", "bounded queue select", "有界通道接收字节"),
    ("sync.mutex_with_lock", "protect shared state", "互斥加锁", "lock a shared buffer", "保护文件临界区"),
    ("fs.write_atomic", "replace file safely", "临时文件落盘", "atomic save json", "原子写入配置文件"),
    ("err.anyerror_context", "wrap error cause", "错误上下文", "anyhow chain parse error", "任务异常包装根因"),
    ("std.bytes.bitpack", "extract packed fields", "二进制提取位域", "zero_copy decode bits", "无分配读取位流"),
    ("x.config_toml", "load toml settings", "加载分层配置", "parse toml file", "读取配置文件"),
    ("x.resilience", "retry with backoff", "失败重试策略", "bounded exponential delay", "有界任务重试退避"),
)

CONSTRAINT_TAGS = {
    "zero_copy": "零拷贝",
    "no_alloc": "无分配",
    "bounded": "有界",
    "atomic": "原子",
}

DIAG_EXACT_CASES = (
    ("E0925", ("--error", "E0925")),
    ("E0712", ("--error", "e0712")),
    ("E0712", ("--error", "borrow_escape")),
    ("E0121", ("--error", "E0121")),
    ("E0202", ("--error", "E0202")),
    ("E0725", ("--error", "E0725")),
    ("KOV-PERF-001", ("--error", "KOV-PERF-001")),
    ("W0101", ("--error", "W0101")),
)

DIAG_SYMPTOM_CASES = (
    ("E0925", "私有内部导入 std.internal"),
    ("E0925", "internal private import boundary"),
    ("E0712", "借用逃逸 视图生命周期"),
    ("E0712", "borrow escape view lifetime"),
    ("E0121", "legacy error union syntax"),
    ("E0121", "旧语法 错误联合"),
    ("E0202", "type mismatch generic arity"),
    ("E0202", "类型不匹配 泛型参数"),
    ("E0725", "废弃 挂起 注解 may_suspend"),
    ("E0943", "可变 回调 逃逸"),
    ("KOV-PERF-001", "大参数拷贝 热路径性能"),
    ("KOV-PERF-002", "large return copy hot path"),
)

PURE_CONSTANT = {"alloc": "no_alloc", "suspend": "no_suspend", "effects": ["pure"], "complexity": "O(1)"}
ALLOC_CONSTANT = {"alloc": "no_alloc", "complexity": "O(1)"}
NON_SUSPENDING_CONSTANT = dict(ALLOC_CONSTANT, suspend="no_suspend")
COST_SELECTION_CASES = (
    ("std.alloc.Layout", ("std.alloc.Layout",), PURE_CONSTANT),
    ("std.math.abs_i64", ("std.math.abs_i64",), PURE_CONSTANT),
    ("std.collections.small_vec_cap_after_clear", ("std.collections.small_vec_cap_after_clear",), NON_SUSPENDING_CONSTANT),
    ("std.collections.bitset_word_count", ("std.collections.bitset_word_count",), NON_SUSPENDING_CONSTANT),
    ("std.collections.btree.btree_merge_step_action", ("std.collections.btree.btree_merge_step_action",), ALLOC_CONSTANT),
    ("x.resilience.RetryPolicy", ("x.resilience.RetryPolicy",), ALLOC_CONSTANT),
    ("x.resilience.backoff_delay_ms", ("x.resilience.backoff_delay_ms",),
     {"alloc": "no_alloc", "complexity": "O(min(attempt, 63))"}),
    ("io.read_exact", ("--recipe", "io.read_exact"), {"alloc": "no_alloc", "suspend": "no_suspend"}),
    ("std.bytes.bitpack", ("--recipe", "std.bytes.bitpack"), {"alloc": "no_alloc", "suspend": "no_suspend"}),
    ("io.memory_writer", ("--recipe", "io.memory_writer"), {"alloc": "zero_copy", "suspend": "no_suspend"}),
    ("collections.bounded_recover", ("--recipe", "collections.bounded_recover"), {"alloc": "bounded"}),
    ("fs.write_atomic", ("--recipe", "fs.write_atomic"), {"suspend": "may_suspend", "effects": ["io"]}),
)


def percentile(values: list[float], pct: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    idx = min(len(ordered) - 1, max(0, int(pct * (len(ordered) - 1))))
    return ordered[idx]


def run_query(binary, args, env, *, allow_unsupported=False):
    started = time.perf_counter_ns()
    proc = subprocess.run([str(binary), "query", *args, "--json", "--timings"],
                          capture_output=True, env=env, timeout=15)
    wall = (time.perf_counter_ns() - started) / 1_000_000
    answer = json.loads(proc.stdout)
    if (allow_unsupported and proc.returncode == 2
            and answer.get("ok") is False and answer.get("error", "").startswith("Usage: kova query")):
        return {"unsupported": True, "exit_code": proc.returncode}, None
    if proc.returncode:
        raise RuntimeError(f"{binary} query {args} failed ({proc.returncode}): "
                           f"{proc.stderr.decode(errors='replace') or answer}")
    timing = re.search(rb"(?m)^lookup-ns=([1-9]\d*)\r?$", proc.stderr)
    if not timing:
        raise RuntimeError(f"missing lookup-ns timing for {binary} {args}: {proc.stderr!r}")
    return answer, (int(timing[1]) / 1_000_000, wall)


def retrieval_stats(cases):
    supported = [case for case in cases if not case["unsupported"]]
    ranks = [case["rank"] for case in supported]
    return {
        "queries": len(cases), "unsupported": len(cases) - len(supported),
        "top1": ranks.count(1), "top2": sum(rank is not None for rank in ranks),
        "mrr_at_2": statistics.mean(1 / rank if rank else 0 for rank in ranks) if ranks else None,
        "actionable": sum(case["actionable"] for case in supported),
        "constraint_violations": sum(case["constraint_violations"] for case in supported),
        "cases": cases,
    }


def retrieve(expected, args, binary, env, *, diagnostic=False, allow_unsupported=False):
    answer, timing = run_query(binary, args, env, allow_unsupported=allow_unsupported)
    results = answer.get("results", [])[:2]
    if diagnostic:
        ids = [row.get("code") if row.get("kind") == "diagnostic"
               and row.get("code") == row.get("symbol") == row.get("id") else None for row in results]
    else:
        ids = [row.get("symbol") for row in results]
    rank = ids.index(expected) + 1 if expected in ids else None
    required = {tag for tag, zh in CONSTRAINT_TAGS.items() if tag in args[-1] or zh in args[-1]}
    card = results[rank - 1] if rank else {}
    return {
        "expected": expected, "args": args, "rank": rank, "ids": ids,
        "recipe_candidates": [row["id"] if row.get("kind") == "recipe" and row.get("id") == row.get("symbol")
                              else None for row in results],
        "unsupported": answer.get("unsupported", False), "fingerprint": answer.get("fingerprint"),
        "exit_code": answer.get("exit_code", 0),
        "actionable": diagnostic and all(card.get(key) for key in ("invariant", "wrong", "right")),
        "constraint_violations": sum(not required.issubset(row.get("constraints", [])) for row in results)
        if not diagnostic else 0,
    }, timing


def cost_from_source(root, row):
    """Resolve the returned result to source and read it for the cost-hidden arm."""
    if row.get("kind") == "recipe":
        path = root / "std/recipes" / (row["id"].replace(".", "_") + ".kova")
        header, code = path.read_text(encoding="utf-8").split("package main", 1)
        snippet, contract, _ = header.splitlines()
        if snippet != f"// @snippet {row['id']}":
            raise ValueError(f"Recipe identity mismatch in {path}")
        encoded = index.recipe_cost_code(contract.split()[5:], "package main" + code)
    else:
        path = (root / row["file"]).resolve()
        if not path.is_relative_to(root):
            raise ValueError(f"Query result pointed outside the SDK: {path}")
        source = path.read_text(encoding="utf-8")
        exports, _ = index.scan_exports(source, index.mask_keel_source(source), row["file"])
        name = row["symbol"].rsplit(".", 1)[1]
        declaration, = (item for item in exports if not item.owner and item.name == name
                        and item.line == row["line"])
        members = [item for item in exports if item.owner == name]
        encoded = index.result(row["module"], declaration, members).get("_cost", "")
    if not encoded:
        return {}, str(path.relative_to(root))
    alloc, suspend, effects, complexity = encoded.split("|", 3)
    cost = {}
    if alloc:
        cost["alloc"] = {"0": "no_alloc", "b": "bounded", "z": "zero_copy", "m": "may_alloc"}[alloc]
    if suspend:
        cost["suspend"] = {"0": "no_suspend", "m": "may_suspend"}[suspend]
    if effects:
        cost["effects"] = [{"p": "pure", "i": "io", "u": "unsafe"}[effect] for effect in effects]
    if complexity:
        cost["complexity"] = complexity
    return cost, str(path.relative_to(root))


def cost_case(answer, root, expected_id, args, expected_cost):
    rows = answer.get("results", [])
    row = dict(rows[0]) if rows else {}
    observed = row.pop("cost", None)
    recipe = args[0] == "--recipe"
    identity = row.get("symbol") == expected_id
    if recipe:
        identity = identity and row.get("kind") == "recipe" and row.get("id") == expected_id
    else:
        identity = identity and row.get("kind") in {"fn", "struct"}
    schema_ok = answer.get("schema_version") == 2
    source_cost, source_path = None, None
    if identity and schema_ok:
        source_cost, source_path = cost_from_source(root, row)
    return {
        "expected_symbol": expected_id, "observed_symbol": row.get("symbol"), "observed_id": row.get("id"),
        "schema_v2": schema_ok, "identity_ok": identity, "expected_cost": expected_cost,
        "cost_visible": {"observed": observed, "verified": identity and schema_ok and observed == expected_cost,
                         "source_reads": 0, "rounds": 1},
        "cost_hidden": {"observed": source_cost, "verified": identity and schema_ok and source_cost == expected_cost,
                        "source_file": source_path, "source_reads": int(source_path is not None),
                        "rounds": 1 + int(source_path is not None)},
    }


def compile_recipe(binary, recipe, env):
    with tempfile.TemporaryDirectory(prefix="r13-query-recipe-") as directory:
        exported = subprocess.run([str(binary), "query", "--recipe", recipe, "--format=code"],
                                  cwd=directory, env=env, capture_output=True, timeout=15)
        attempt = {"recipe": recipe, "export_exit_code": exported.returncode, "check_exit_code": None}
        if exported.returncode or f'@test("{recipe}")'.encode() not in exported.stdout:
            attempt["diagnostics"] = exported.stderr.decode(errors="replace")[-4000:]
            return attempt
        (Path(directory) / "recipe.kova").write_bytes(exported.stdout)
        check = subprocess.run([str(binary), "check", "recipe.kova"], cwd=directory, env=env,
                               stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=60)
        attempt["check_exit_code"] = check.returncode
        if check.returncode:
            attempt["diagnostics"] = check.stdout.decode(errors="replace")[-4000:]
        return attempt


def compile_intent(case, binary, env):
    attempts = []
    for rank, recipe in enumerate(case["recipe_candidates"], 1):
        if recipe is None:
            continue
        attempt = compile_recipe(binary, recipe, env)
        attempts.append(dict(attempt, rank=rank))
        if attempt["check_exit_code"] == 0:
            break
    return {
        "prompt": case["args"][-1], "expected": case["expected"], "attempts": attempts,
        "rounds": 1 + len(attempts),
        "first_round_compiled": any(a["rank"] == 1 and a["check_exit_code"] == 0 for a in attempts),
        "expected_recipe_compiled": any(a["recipe"] == case["expected"] and a["check_exit_code"] == 0
                                        for a in attempts),
    }


def compile_docs(binary, env):
    roots = (binary.parent, binary.parent.parent)
    path = next((root / "index/std_query_examples.kova" for root in roots
                 if (root / "index/std_query_examples.kova").is_file()), None)
    if path is None:
        raise FileNotFoundError(f"missing std_query_examples.kova for {binary}")
    data = path.read_bytes()
    fences = data.count(b"/// ```kova,no_run\n")
    examples = len(re.findall(rb"(?m)^/// fn query_example_\d+\(", data))
    with tempfile.TemporaryDirectory(prefix="r13-query-doc-") as directory:
        source = Path(directory) / path.name
        source.write_bytes(data)
        result = subprocess.run([str(binary), "test", "--doc", str(source), "--compiler", str(binary)],
                                cwd=directory, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                timeout=240)
    output = result.stdout.decode(errors="replace")
    summary = re.search(r"(?m)^doc-test result: (ok|FAILED)\. (\d+) passed; (\d+) failed; (\d+) ignored\r?$", output)
    passed, failed, ignored = map(int, summary.groups()[1:]) if summary else (0, 0, 0)
    verified = (result.returncode == 0 and summary is not None and summary[1] == "ok"
                and examples >= fences > 0 and passed == fences and failed == ignored == 0)
    evidence = {"path": str(path), "examples": examples, "fences": fences, "passed": passed,
                "failed": failed, "ignored": ignored, "exit_code": result.returncode, "verified": verified}
    if not verified:
        evidence["diagnostics"] = [line for line in output.splitlines()
                                   if not (line.startswith("test ") and line.endswith(" ... ok"))][-80:]
    return evidence


def latency_stats(samples):
    if not samples:
        return None
    in_process, wall = zip(*samples)
    return {
        "samples": len(samples),
        "in_process_ms": {f"p{p}": percentile(in_process, p / 100) for p in (50, 95, 99)},
        "wall_ms": {f"p{p}": percentile(wall, p / 100) for p in (50, 95, 99)},
    }


def eval_suite(binary, root, baseline_bin, baseline_root, cache):
    arms = {"baseline": baseline_bin, "candidate": binary}
    envs = {}
    for arm, sdk in (("baseline", baseline_root), ("candidate", root)):
        envs[arm] = dict(os.environ, KOVA_STD_DIR=str(sdk / "std"), KEEL_STD_DIR=str(sdk / "std"),
                         KEEL_INSTALLED_ROOT=str(sdk), KEEL_SOURCE_ROOT=str(sdk),
                         KOVA_CACHE_DIR=str(cache / arm), KEEL_GLOBAL_CACHE_DIR=str(cache / arm))
        for _ in range(3):
            run_query(arms[arm], ("Vec",), envs[arm])

    groups = {
        "intent": [(expected, ("--intent", prompt)) for expected, *prompts in INTENT_CASES for prompt in prompts],
        "diagnostic_exact": DIAG_EXACT_CASES,
        "diagnostic_symptom": [(code, ("--problem", prompt)) for code, prompt in DIAG_SYMPTOM_CASES],
    }
    retrieval = {}
    for group, cases in groups.items():
        records = {arm: [] for arm in arms}
        measured = {arm: [] for arm in arms}
        for number, (expected, args) in enumerate(cases):
            for arm in (tuple(arms) if number % 2 == 0 else tuple(reversed(arms))):
                case, timing = retrieve(expected, args, arms[arm], envs[arm], diagnostic=group != "intent",
                                        allow_unsupported=arm == "baseline" and group == "diagnostic_exact")
                records[arm].append(case)
                measured[arm].append(timing)
        retrieval[group] = {arm: retrieval_stats(records[arm]) for arm in arms}
        if group == "intent":
            paired_timings = {arm: list(measured[arm]) for arm in arms}
            candidate_timings = list(measured["candidate"])
        else:
            candidate_timings.extend(timing for timing in measured["candidate"] if timing is not None)
            for pair in zip(*(measured[arm] for arm in arms)):
                if all(timing is not None for timing in pair):
                    for arm, timing in zip(arms, pair):
                        paired_timings[arm].append(timing)

    costs = []
    for expected, args, expected_cost in COST_SELECTION_CASES:
        answer, timing = run_query(binary, args, envs["candidate"])
        candidate_timings.append(timing)
        costs.append(cost_case(answer, root, expected, args, expected_cost))

    compile_evidence = {}
    with ThreadPoolExecutor(max_workers=4) as pool:
        docs = {arm: pool.submit(compile_docs, exe, envs[arm]) for arm, exe in arms.items()}
        tasks = {arm: [pool.submit(compile_intent, case, exe, envs[arm])
                       for case in retrieval["intent"][arm]["cases"]] for arm, exe in arms.items()}
        for arm in arms:
            cases = [task.result() for task in tasks[arm]]
            checks = [attempt for case in cases for attempt in case["attempts"]
                      if attempt["check_exit_code"] is not None]
            compile_evidence[arm] = {
                "docs": docs[arm].result(), "intent_cases": len(cases),
                "first_round_compiled": sum(case["first_round_compiled"] for case in cases),
                "expected_recipe_compiled": sum(case["expected_recipe_compiled"] for case in cases),
                "compile_attempts": len(checks),
                "successful_checks": sum(check["check_exit_code"] == 0 for check in checks),
                "distinct_recipes_checked": sorted({check["recipe"] for check in checks}),
                "mean_rounds": statistics.mean(case["rounds"] for case in cases),
                "cases": cases,
            }

    return {
        "timestamp_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "platform": platform.platform(),
        "binaries": {arm: str(exe) for arm, exe in arms.items()},
        "retrieval": retrieval,
        "cost": {arm: {"verified": sum(case[arm]["verified"] for case in costs),
                       "source_reads": sum(case[arm]["source_reads"] for case in costs),
                       "mean_rounds": statistics.mean(case[arm]["rounds"] for case in costs)}
                 for arm in ("cost_hidden", "cost_visible")} | {"cases": costs},
        "compilation": compile_evidence,
        "latency_ms": {
            "paired": {arm: latency_stats(paired_timings[arm]) for arm in arms},
            "candidate_full": latency_stats(candidate_timings),
        },
    }


def render_markdown(report):
    lines = [
        "# R13-Query ablation (KOV-1591)", "",
        f"Measured {report['timestamp_utc']} on `{report['platform']}`. The harness calls local binaries and reads local SDK files.",
        "", "## Retrieval", "",
        "| Cases | Arm | R@1 | R@2 | MRR@2 | Unsupported |",
        "|---|---|---:|---:|---:|---:|",
    ]
    for group, label in (("intent", "Bilingual intent"), ("diagnostic_exact", "Diagnostic code or slug"),
                         ("diagnostic_symptom", "Diagnostic symptom")):
        for arm, stats in report["retrieval"][group].items():
            count = stats["queries"] - stats["unsupported"]
            scores = (f"{stats['top1']}/{count} | {stats['top2']}/{count} | {stats['mrr_at_2']:.4f}"
                      if count else "— | — | —")
            lines.append(f"| {label} | {arm} | {scores} | {stats['unsupported']} |")
    exact = report["retrieval"]["diagnostic_exact"]
    symptom = report["retrieval"]["diagnostic_symptom"]
    intent = report["retrieval"]["intent"]
    lines.extend(["", "Both binaries use `--intent` and `--problem` on the same prompts. "
                  f"The baseline returned a usage error on {exact['baseline']['unsupported']} "
                  f"of {exact['baseline']['queries']} `--error` calls.",
                  "", f"Candidate actionable fix cards at ranks 1–2 covered "
                  f"{exact['candidate']['actionable']}/{exact['candidate']['queries']} exact prompts and "
                  f"{symptom['candidate']['actionable']}/{symptom['candidate']['queries']} symptom prompts. "
                  f"Candidate constraint violations across the top two intent results numbered "
                  f"{intent['candidate']['constraint_violations']}.", "",
                  "## Cost metadata", "",
                  "| Candidate consumer | Verified | Source reads | Mean rounds per case |",
                  "|---|---:|---:|---:|"])
    cost = report["cost"]
    for arm, label in (("cost_hidden", "Cost hidden"), ("cost_visible", "Cost visible")):
        stats = cost[arm]
        lines.append(f"| {label} | {stats['verified']}/{len(cost['cases'])} | "
                     f"{stats['source_reads']} | {stats['mean_rounds']:.2f} |")
    lines.extend(["", "The cost comparison uses the same candidate results in both arms. "
                  "One round is the query. The cost-hidden arm makes one additional source read using the returned identity. "
                  "Verification checks schema 2, the exact symbol and recipe ID, and the complete cost object including effects.",
                  "", "## Compiler evidence", "",
                  "| Arm | First ranked recipe compiled | Expected recipe compiled | Checks passed | Doc fences passed | Mean intent rounds |",
                  "|---|---:|---:|---:|---:|---:|"])
    for arm, stats in report["compilation"].items():
        docs = stats["docs"]
        total = stats["intent_cases"]
        lines.append(f"| {arm} | {stats['first_round_compiled']}/{total} | "
                     f"{stats['expected_recipe_compiled']}/{total} | "
                     f"{stats['successful_checks']}/{stats['compile_attempts']} | "
                     f"{docs['passed']}/{docs['fences']} ({docs['examples']} examples) | {stats['mean_rounds']:.2f} |")
    lines.extend(["", "Each intent runs one query, followed by a round for each attempted recipe export and compiler check. "
                  "The harness tries up to two ranked results and stops after the first successful check. "
                  "First-round compile rate uses rank 1 and includes every intent in its denominator. "
                  "The doc counts come from the native doc runner on each published corpus.", "",
                  "## Latency", "",
                  "| Measurement | Samples | In-process P50 / P95 / P99 (ms) | Wall P50 / P95 / P99 (ms) |",
                  "|---|---:|---:|---:|"])
    for label, stats in (*report["latency_ms"]["paired"].items(),
                         ("candidate full", report["latency_ms"]["candidate_full"])):
        inside = " / ".join(f"{value:.3f}" for value in stats["in_process_ms"].values())
        wall = " / ".join(f"{value:.3f}" for value in stats["wall_ms"].values())
        lines.append(f"| {label} | {stats['samples']} | {inside} | {wall} |")
    lines.extend(["", "The paired rows include queries supported by both binaries. The candidate full row "
                  "includes exact diagnostics and cost lookups. The 30 ms gate applies to candidate in-process P95.", ""])
    return "\n".join(lines)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bin", type=Path, default=Path(os.environ.get("KOVA_BIN", ROOT / "build" / "kova")))
    parser.add_argument("--root", type=Path, default=ROOT)
    parser.add_argument("--baseline-bin", type=Path, required=True)
    parser.add_argument("--baseline-root", type=Path, required=True)
    parser.add_argument("--out-md", type=Path)
    parser.add_argument("--out-json", type=Path)
    args = parser.parse_args()
    if args.bin.resolve() == args.baseline_bin.resolve():
        parser.error("baseline and candidate must be different binaries")
    with tempfile.TemporaryDirectory(prefix="r13-query-cache-") as cache:
        report = eval_suite(args.bin.resolve(), args.root.resolve(), args.baseline_bin.resolve(),
                            args.baseline_root.resolve(), Path(cache))
    data = json.dumps(report, indent=2, ensure_ascii=False) + "\n"
    print(data, end="")
    for path, contents in ((args.out_json, data), (args.out_md, render_markdown(report))):
        if path:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(contents, encoding="utf-8")
    violations = []
    if report["latency_ms"]["candidate_full"]["in_process_ms"]["p95"] >= 30:
        violations.append("Candidate in-process P95 >= 30 ms")
    for group, arms in report["retrieval"].items():
        candidate = arms["candidate"]
        if candidate["top2"] / candidate["queries"] < 0.95:
            violations.append(f"{group} candidate Recall@2 < 0.95")
    for arm in ("cost_hidden", "cost_visible"):
        if report["cost"][arm]["verified"] != len(COST_SELECTION_CASES):
            violations.append(f"{arm} cost verification < 100%")
    for arm, evidence in report["compilation"].items():
        if (not evidence["docs"]["verified"] or not evidence["compile_attempts"]
                or evidence["expected_recipe_compiled"] != evidence["intent_cases"]):
            violations.append(f"{arm} failed the doc or intent recipe compiler checks")
    if violations:
        raise SystemExit("\n".join(violations))


if __name__ == "__main__":
    main()
