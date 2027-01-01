"""Private transport for the native verify driver's explicit z3-bmc backend."""
import argparse
import hashlib
import os
from pathlib import Path
import platform
import re
import shutil
import sys
import tempfile
import time

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from tools.fv_verify import bmc_model
from tools.fv_verify.bmc_evidence import decode
from tools.fv_verify.bmc_receipt import digest, encode, matches, receipt
from tools.fv_verify.bmc_schedule import Schedule
from tools.fv_verify.bmc_solver import Failure, MAX_MS, MAX_DEPTH, solve, supervised
from tools.fv_verify.bmc_transition import GroundingBudgetExceeded, lower, Trap, require


class Options(argparse.ArgumentParser):
    def error(self, message):
        raise Failure("invalid_arguments")


def number(value):
    if not re.fullmatch("[0-9]{1,9}", value):
        raise Failure("invalid_arguments")
    return int(value)


def parse(args):
    parser = Options(allow_abbrev=False, add_help=False)
    parser.add_argument("--backend", choices=["z3-bmc"], required=True)
    parser.add_argument("--depth", type=number, required=True)
    parser.add_argument("--timeout-ms", type=number, default=10000)
    parser.add_argument("--solver", default=os.getenv("Z3_BIN", "z3"))
    parser.add_argument("--deadlock", action="store_true")
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--format", choices=["json", "text"])
    parser.add_argument("--emit-receipt", type=Path)
    parser.add_argument("--check-receipt", type=Path)
    parser.add_argument("model", type=Path)
    names = [s.partition("=")[0] for s in args if s.startswith("--")]
    if len(set(names)) != len(names):
        raise Failure("invalid_arguments")
    opts = parser.parse_args(args)
    if opts.depth > MAX_DEPTH or not 0 < opts.timeout_ms <= MAX_MS:
        raise Failure("budget_exceeded")
    return opts


def check_contracts(compiler, solver, obligations, timeout):
    def verify(process):
        stdout, _ = process.communicate()
        report = bmc_model.loads(stdout)
        if report.get("status") == "timeout" or report.get("verdict") == "TIMEOUT":
            raise Failure("solver_timeout")
        if (process.returncode == 2 or report.get("exit_code") == 2
                or report.get("status") == "infra_error" or report.get("verdict") == "INFRA_ERROR"):
            raise Failure("solver_error")
        rows = report["results"]
        if (process.returncode or report["schema"] != "kova.verify.v1"
                or report["exit_code"] or report["status"] != "proved" or report["skipped_targets"]
                or any(row["status"] != "proved" for row in rows)):
            raise Failure("contract_mismatch")
        for i in range(len(obligations)):
            kinds = [r["kind"] for r in rows if r["function"] == f"transition_{i}"]
            if "premise_consistency" not in kinds or "ensures" not in kinds:
                raise Failure("contract_incomplete")

    with tempfile.TemporaryDirectory() as tmp:
        source = Path(tmp) / "transition.kova"
        source.write_text("package bmc_contracts\n" + "\n".join(obligations), encoding="utf-8", newline="\n")
        try:
            supervised([compiler, "verify", "--json", "--solver", solver, "--timeout-ms", str(timeout),
                        str(source)], verify, timeout)
        except Failure as exc:
            if str(exc) == "timeout":
                raise Failure("solver_timeout") from exc
            raise


def identity(path):
    # Hash the exact bytes of executables as well as UTF-8 source files.
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def write_receipt(dest, model_path, record):
    require(not (dest.exists() and dest.samefile(model_path)))
    stream = tempfile.NamedTemporaryFile(dir=dest.parent, delete=False, mode="w",
                                         encoding="utf-8", newline="\n")
    try:
        with stream:
            stream.write(encode(record) + "\n")
        os.replace(stream.name, dest)
    except BaseException:
        Path(stream.name).unlink(missing_ok=True)
        raise


def run(compiler, opts):
    deadline = time.monotonic() + opts.timeout_ms / 1000

    def remaining():
        millis = int((deadline - time.monotonic()) * 1000)
        if millis < 1:
            raise Failure("timeout")
        return millis

    document = bmc_model.loads(opts.model.read_text(encoding="utf-8"))
    obligations = []
    schedule = Schedule(*lower(document, obligations), deadlock=opts.deadlock)
    if opts.depth > schedule.model["check"]["max_steps"]:
        raise Failure("budget_exceeded")
    solver = shutil.which(opts.solver)
    if not solver:
        raise Failure("solver_unavailable")
    if obligations:
        check_contracts(compiler, solver, obligations, remaining())
    version, results = solve(schedule, opts.depth, solver, remaining())
    evidence = []
    for goal, result in sorted(results.items()):
        if result["status"] == "failed":
            evidence.append(decode(schedule, goal, result["completed_depth"], result.pop("path")))
    dependencies = {p.name: identity(p) for p in Path(__file__).parent.glob("bmc*.py")}
    dependencies.update(compiler=identity(compiler), schema=identity(bmc_model.SCHEMA))
    if "contracts" in document:
        dependencies["bindings"] = digest(document)
    record = receipt(schedule, opts.depth, results, solver=dict(version=version, binary=identity(solver)),
                     environment=dict(os=platform.system(), arch=platform.machine(),
                                      python=platform.python_version(), timeout_ms=opts.timeout_ms),
                     assumptions=["atomic_interleaving", "explicit_finite_domain"],
                     dependencies=dependencies)
    status = "failed" if evidence else record["status"]
    if opts.check_receipt and not evidence:
        try:
            previous = bmc_model.loads(opts.check_receipt.read_text(encoding="utf-8"))
        except (ValueError, OSError):
            previous = None
        if not matches(previous, record):
            status = "stale"
    if opts.emit_receipt and status != "stale":
        write_receipt(opts.emit_receipt, opts.model, record)
    return dict(status=status, requested_depth=opts.depth, results=results,
                counterexamples=evidence, receipt=record)


def wants_json(args):
    fmt = None
    use_json_flag = False
    i = 0
    while i < len(args):
        arg = args[i]
        if arg == "--":
            break
        if arg == "--json":
            use_json_flag = True
        elif arg.startswith("--format="):
            fmt = arg.partition("=")[2]
        elif arg == "--format":
            if i + 1 < len(args):
                fmt = args[i + 1]
                i += 1
        i += 1
    return use_json_flag or fmt == "json"


def main(compiler, args):
    try:
        report = run(compiler, parse(args))
    except GroundingBudgetExceeded:
        report = dict(status="budget_exceeded")
    except Trap as trap:
        report = dict(status="trap", reason=str(trap))
    except Failure as exc:
        report = dict(status=str(exc))
    except KeyboardInterrupt:
        report = dict(status="cancelled")
    except (ValueError, OSError, KeyError, TypeError, AttributeError, IndexError, RecursionError, OverflowError):
        report = dict(status="invalid_model")
    status = report["status"]
    code = {"bounded_safe": 0, "stale": 11, "invalid_arguments": 2, "invalid_model": 2,
            "solver_error": 2, "solver_timeout": 2, "solver_unavailable": 2}.get(status, 10)
    report.update(schema="kova.verify.bmc.v1", backend="z3-bmc", proof_scope="bounded_only",
                  disclaimer="Bounded results are not unbounded proofs.", proved=False,
                  ok=code == 0, exit_code=code, verdict=status.upper())
    if wants_json(args):
        print(encode(report))
    else:
        print("z3-bmc", report["verdict"], report["disclaimer"])
        for goal, result in report.get("results", {}).items():
            print(goal, result["status"], "depth", result["completed_depth"])
        for witness in report.get("counterexamples", []):
            print("counterexample:", encode(witness))
    print(f"KOVA_BMC_END_{code}")
    return code


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8", newline="\n")
    raise SystemExit(main(sys.argv[1], sys.argv[2:]))
