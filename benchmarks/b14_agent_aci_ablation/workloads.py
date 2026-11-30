"""Deterministic multi-package enterprise workload & 5-arm ACI ablation runner for Suite B14."""

from __future__ import annotations

from dataclasses import dataclass
import json
import math
import os
from pathlib import Path
import re
import shutil
import subprocess
import time
from typing import Any, Callable

from repl_engine import (
    KeelReplEngine,
    KeelReplSession,
    NativeMcpReplSession,
    TIER0_OVERVIEW,
    ensure_exec_tmpdir,
)


KEEL_MANIFEST = """{
    name: "b14_enterprise_commerce",
    version: "0.1.0",
    keel: "0.2.0",
    paths: ["src", "keel.mod"],
    capabilities: [],
}
"""

# Per-turn system-prompt JSON schema token footprint for each arm.
SCHEMA_TOKENS_PER_TURN = {
    "T0_cli_grep_edit": 320,
    "T1_serena_classic": 980,
    "T2_enriched_tools": 1080,
    "T4_keel_repl": max(110, math.ceil(len(TIER0_OVERVIEW.encode("utf-8")) / 4) + 45),
    "T5_keelc_mcp_native": max(110, math.ceil(len(TIER0_OVERVIEW.encode("utf-8")) / 4) + 45),
}


@dataclass
class ArmRunMetrics:
    workflow: str
    arm: str
    turns: int
    schema_tokens: int
    io_tokens: int
    total_tokens: int
    wall_ms: float
    broken_disk_states: int
    tests_executed_files: int
    tests_skipped_files: int
    public_tests_ok: bool
    holdout_oracle_ok: bool


def approx_tokens(text: str) -> int:
    return max(1, math.ceil(len(text.encode("utf-8")) / 4))


def generate_enterprise_workspace(root: Path, *, analytics_packages: int = 16) -> dict[str, Any]:
    """Create a deterministic multi-package Keel settlement & payment workspace."""
    src = root / "src"
    src.mkdir(parents=True, exist_ok=True)
    (root / "keel.mod").write_text(KEEL_MANIFEST, encoding="utf-8")

    (src / "core_types.keel").write_text(
        """package ent.core_types

pub struct Money {
    pub currency: i64,
    pub cents: i64,
}

pub struct TenantCtx {
    pub tenant_id: i64,
    pub region: i64,
}

pub const TENANT: Key[TenantCtx] = Key[TenantCtx] {}

pub enum OrderStatus {
    Pending,
    Paid,
    Settled,
    Failed,
}

pub struct OrderRecord {
    pub id: i64,
    pub amount: Money,
    pub status: OrderStatus,
    pub vip_level: i64,
}

pub trait PaymentChannel {
    fn refund(self, order_id: i64, cents: i64) -> Result[i64, i64]
}
""",
        encoding="utf-8",
    )

    channels = [
        ("pay_stripe", "StripeChannel", 100),
        ("pay_adyen", "AdyenChannel", 80),
        ("pay_wechat", "WechatChannel", 60),
        ("pay_alipay", "AlipayChannel", 50),
    ]
    for mod_name, struct_name, bps in channels:
        expected = 10000 - (10000 * bps) // 10000
        (src / f"{mod_name}.keel").write_text(
            f"""package ent.{mod_name}

import core_types

pub struct {struct_name} {{
    pub fee_bps: i64,
}}

impl PaymentChannel for {struct_name} {{
    pub fn refund(self, order_id: i64, cents: i64) -> Result[i64, i64] {{
        if order_id <= 0 || cents <= 0 {{
            return Err(400)
        }}
        let fee = (cents * self.fee_bps) / 10000
        return Ok(cents - fee)
    }}
}}

test "{mod_name} refund net" {{
    let ch = {struct_name} {{ fee_bps: {bps} }}
    let net = ch.refund(101, 10000) catch |_| {{ -1 }}
    assert_eq(net, {expected})
}}
""",
            encoding="utf-8",
        )

    (src / "pricing_rules.keel").write_text(
        """package ent.pricing_rules

import core_types

// Legacy doc note: calc_vip_rebate replaced old v0 tier table; keep string literal stable.
pub fn audit_formula_tag() -> String {
    return "formula:calc_vip_rebate:v1"
}

@pure
pub fn calc_vip_rebate(amount: Money, vip_level: i64) -> i64 {
    let calc_vip_rebate_cap = 5000
    let mut bps = 0
    if vip_level >= 5 {
        bps = 500
    } else if vip_level == 4 {
        bps = 350
    } else if vip_level == 3 {
        bps = 200
    } else if vip_level == 2 {
        bps = 100
    } else {
        bps = 0
    }
    let raw = (amount.cents * bps) / 10000
    if raw > calc_vip_rebate_cap {
        return calc_vip_rebate_cap
    }
    return raw
}

@pure
pub fn compute_platform_fee(cents: i64, region: i64) -> i64 {
    if cents <= 0 {
        return 0
    }
    let mut rate_bps = 250
    if cents >= 100000 {
        rate_bps = 120
    } else if cents > 50000 {
        rate_bps = 160
    } else if cents >= 20000 {
        rate_bps = 190
    } else if cents >= 10000 {
        rate_bps = 210
    } else if cents >= 5000 {
        rate_bps = 230
    }
    let region_adj = if region == 2 { 15 } else if region == 3 { 25 } else { 0 }
    let effective_bps = rate_bps + region_adj
    let fee = (cents * effective_bps) / 10000
    if fee < 10 {
        return 10
    }
    return fee
}

test "pricing tiers baseline" {
    let m = Money { currency: 840, cents: 40000 }
    assert_eq(calc_vip_rebate(m, 3), 800)
    assert_eq(compute_platform_fee(60000, 1), 960)
}
""",
        encoding="utf-8",
    )

    (src / "ledger_repo.keel").write_text(
        """package ent.ledger_repo

import core_types
import pricing_rules

pub fn write_ledger_row(order_id: i64, net_cents: i64) -> i64 {
    let ctx = context.get(TENANT) orelse TenantCtx { tenant_id: 0, region: 1 }
    return ctx.tenant_id * 10000000 + order_id * 10000 + net_cents
}

pub fn book_net_settlement(ord: OrderRecord) -> i64 {
    let rebate = calc_vip_rebate(ord.amount, ord.vip_level)
    let net = ord.amount.cents - rebate
    return write_ledger_row(ord.id, net)
}

test "ledger booking with explicit tenant" {
    let ord = OrderRecord {
        id: 5,
        amount: Money { currency: 840, cents: 2000 },
        status: OrderStatus.Paid,
        vip_level: 2,
    }
    let row = with (TENANT: TenantCtx { tenant_id: 9, region: 1 }) {
        book_net_settlement(ord)
    }
    assert_eq(row, 90051980)
}
""",
        encoding="utf-8",
    )

    (src / "billing_invoice.keel").write_text(
        """package ent.billing_invoice

import core_types

@pure
pub fn should_issue_invoice(status: OrderStatus) -> bool {
    return match status {
        OrderStatus.Pending => false,
        OrderStatus.Failed => false,
        _ => true,
    }
}

test "billing invoice gate" {
    assert_eq(if should_issue_invoice(OrderStatus.Paid) { 1 } else { 0 }, 1)
    assert_eq(if should_issue_invoice(OrderStatus.Pending) { 1 } else { 0 }, 0)
}
""",
        encoding="utf-8",
    )

    (src / "risk_reserve.keel").write_text(
        """package ent.risk_reserve

import core_types

@pure
pub fn reserve_hold_bps(status: OrderStatus) -> i64 {
    return match status {
        OrderStatus.Failed => 10000,
        OrderStatus.Pending => 500,
        _ => 0,
    }
}

test "risk reserve baseline" {
    assert_eq(reserve_hold_bps(OrderStatus.Settled), 0)
    assert_eq(reserve_hold_bps(OrderStatus.Pending), 500)
}
""",
        encoding="utf-8",
    )

    (src / "settlement_svc.keel").write_text(
        """package ent.settlement_svc

import core_types
import pay_stripe
import pay_adyen
import pay_wechat
import pay_alipay
import pricing_rules
import ledger_repo
import billing_invoice
import risk_reserve

pub fn transition_order_state(mut ord: OrderRecord, outcome_code: i64) -> OrderRecord {
    if outcome_code == 0 {
        ord.status = OrderStatus.Settled
    } else if outcome_code == 1 {
        ord.status = OrderStatus.Paid
    } else {
        ord.status = OrderStatus.Failed
    }
    return ord
}

pub fn quote_merchant_payout(ord: OrderRecord, region: i64) -> i64 {
    let rebate = calc_vip_rebate(ord.amount, ord.vip_level)
    let fee = compute_platform_fee(ord.amount.cents, region)
    // Bug seed for W2: rebate was subtracted twice instead of once.
    return ord.amount.cents - fee - rebate - rebate
}

pub fn dispatch_all_channel_refunds(order_id: i64, cents: i64) -> Result[i64, i64] {
    let s = StripeChannel { fee_bps: 100 }
    let a = AdyenChannel { fee_bps: 80 }
    let w = WechatChannel { fee_bps: 60 }
    let p = AlipayChannel { fee_bps: 50 }
    let r1 = try s.refund(order_id, cents)
    let r2 = try a.refund(order_id, cents)
    let r3 = try w.refund(order_id, cents)
    let r4 = try p.refund(order_id, cents)
    return Ok(r1 + r2 + r3 + r4)
}

pub fn run_nightly_reconcile(tenant_id: i64, ord: OrderRecord) -> i64 {
    // Placeholder seed for W4: currently returns 0 instead of booking under tenant_id.
    let _unused = tenant_id
    let _id = ord.id
    return 0
}

test "settlement workflow baseline" {
    let ord = OrderRecord {
        id: 3,
        amount: Money { currency: 840, cents: 10000 },
        status: OrderStatus.Pending,
        vip_level: 3,
    }
    let next = transition_order_state(ord, 0)
    assert_eq(if should_issue_invoice(next.status) { 1 } else { 0 }, 1)
    assert_eq(reserve_hold_bps(next.status), 0)
    let sum_refund = dispatch_all_channel_refunds(9, 1000) catch |_| { -1 }
    assert_eq(sum_refund, 3971)
}
""",
        encoding="utf-8",
    )

    analytics_imports: list[str] = []
    analytics_calls: list[str] = []
    for idx in range(analytics_packages):
        mod = f"analytics_{idx:02d}"
        analytics_imports.append(f"import {mod}")
        analytics_calls.append(f"    total += {mod}_digest(OrderStatus.Paid, {idx + 1})")
        (src / f"{mod}.keel").write_text(
            f"""package ent.{mod}

import core_types

@pure
pub fn {mod}_is_terminal(s: OrderStatus) -> bool {{
    return match s {{
        OrderStatus.Settled => true,
        OrderStatus.Failed => true,
        OrderStatus.Pending => false,
        OrderStatus.Paid => false,
    }}
}}

@pure
pub fn {mod}_weight(s: OrderStatus) -> i64 {{
    return match s {{
        OrderStatus.Pending => {idx + 1},
        OrderStatus.Paid => {idx + 2},
        OrderStatus.Settled => {idx + 3},
        OrderStatus.Failed => 0,
    }}
}}

@pure
pub fn {mod}_digest(s: OrderStatus, scale: i64) -> i64 {{
    let w = {mod}_weight(s)
    if {mod}_is_terminal(s) {{
        return w * scale + 1
    }}
    return w * scale
}}

test "{mod} read digest" {{
    assert_eq({mod}_digest(OrderStatus.Paid, 2), {(idx + 2) * 2})
}}
""",
            encoding="utf-8",
        )

    imports_block = "\n".join(analytics_imports)
    calls_block = "\n".join(analytics_calls)
    (src / "main.keel").write_text(
        f"""package ent.main

import core_types
import pay_stripe
import pay_adyen
import pay_wechat
import pay_alipay
import pricing_rules
import ledger_repo
import billing_invoice
import risk_reserve
import settlement_svc
{imports_block}

pub fn aggregate_analytics() -> i64 {{
    let mut total = 0
{calls_block}
    return total
}}

pub fn main() -> i64 {{
    let tag = audit_formula_tag()
    if tag == "" {{
        return 1
    }}
    let _sum = aggregate_analytics()
    return 0
}}
""",
        encoding="utf-8",
    )

    keel_files = sorted(src.glob("*.keel"))
    sloc = sum(
        1
        for f in keel_files
        for ln in f.read_text(encoding="utf-8").splitlines()
        if ln.strip() and not ln.strip().startswith("//")
    )
    return {
        "package_count": len(keel_files),
        "analytics_packages": analytics_packages,
        "workspace_sloc": sloc,
    }


class TranscriptRecorder:
    """Tracks tool turns, input/output payload tokens, and intermediate broken disk states."""

    def __init__(self, keelc: Path, workspace: Path, arm: str) -> None:
        self.keelc = keelc
        self.workspace = workspace
        self.arm = arm
        self.turns = 0
        self.io_tokens = 0
        self.broken_disk_states = 0
        self.tests_executed_files = 0
        self.tests_skipped_files = 0
        self.public_tests_ok = False
        self._exec_tmp = ensure_exec_tmpdir(self.workspace)

    def _exec_env(self) -> dict[str, str]:
        env = dict(os.environ)
        self._exec_tmp.mkdir(parents=True, exist_ok=True)
        env["TMPDIR"] = str(self._exec_tmp)
        return env

    def record_turn(self, req_payload: str, resp_payload: str) -> None:
        self.turns += 1
        self.io_tokens += approx_tokens(req_payload) + approx_tokens(resp_payload)

    def probe_disk_compiles(self) -> bool:
        proc = subprocess.run(
            [str(self.keelc), "check", str(self.workspace / "src/main.keel"), "--format=json"],
            capture_output=True,
            text=True,
            cwd=str(self.workspace),
            env=self._exec_env(),
            timeout=30,
        )
        ok = proc.returncode == 0
        if not ok:
            self.broken_disk_states += 1
        return ok

    def rg(self, pattern: str) -> str:
        # Deterministic stdlib regex scan matching `rg -n` format across sorted source files.
        regex = re.compile(pattern)
        matched_lines: list[str] = []
        for path in sorted((self.workspace / "src").glob("*.keel")):
            rel = path.relative_to(self.workspace).as_posix()
            for line_no, text in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
                if regex.search(text):
                    matched_lines.append(f"{rel}:{line_no}:{text}")
        out = "\n".join(matched_lines) + ("\n" if matched_lines else "")
        self.record_turn(f"rg -n {pattern!r} src/", out)
        return out

    def read_file(self, rel_path: str) -> str:
        text = (self.workspace / rel_path).read_text(encoding="utf-8")
        self.record_turn(f"read_file({rel_path})", text)
        return text

    def edit_file_substring(self, rel_path: str, old: str, new: str) -> None:
        p = self.workspace / rel_path
        content = p.read_text(encoding="utf-8")
        if old not in content:
            raise ValueError(f"substring missing in {rel_path}: {old!r}")
        p.write_text(content.replace(old, new, 1), encoding="utf-8")
        self.record_turn(f"edit_file({rel_path}, {old!r}, {new!r})", "OK")
        self.probe_disk_compiles()

    def run_all_workspace_tests(self) -> bool:
        test_files = sorted(
            f.relative_to(self.workspace).as_posix()
            for f in (self.workspace / "src").glob("*.keel")
            if 'test "' in f.read_text(encoding="utf-8")
        )
        all_ok = True
        combined_out: list[str] = []
        for rel in test_files:
            proc = subprocess.run(
                [str(self.keelc), "test", str(self.workspace / rel), "--json"],
                capture_output=True,
                text=True,
                cwd=str(self.workspace),
                env=self._exec_env(),
                timeout=30,
            )
            combined_out.append(proc.stdout)
            if proc.returncode != 0 or '"status":"ok"' not in proc.stdout.replace(" ", ""):
                all_ok = False
        self.tests_executed_files = len(test_files)
        self.tests_skipped_files = 0
        self.public_tests_ok = all_ok
        self.record_turn("keelc test src/*.keel", "\n".join(combined_out))
        return all_ok


def verify_holdout_oracle(keelc: Path, workspace: Path, oracle_source: str) -> bool:
    oracle_file = workspace / "src" / "_holdout_oracle.keel"
    exec_tmp = ensure_exec_tmpdir(workspace)
    env = dict(os.environ)
    env["TMPDIR"] = str(exec_tmp)
    try:
        oracle_file.write_text(oracle_source, encoding="utf-8")
        proc = subprocess.run(
            [str(keelc), "test", str(oracle_file), "--json"],
            capture_output=True,
            text=True,
            cwd=str(workspace),
            env=env,
            timeout=30,
        )
        if proc.returncode != 0:
            return False
        lines = [ln for ln in proc.stdout.splitlines() if ln.strip().startswith("{")]
        if not lines:
            return False
        payload = json.loads(lines[-1])
        return payload.get("status") == "ok" and payload.get("data", {}).get("exit_code") == 0
    finally:
        oracle_file.unlink(missing_ok=True)


# ==================== 6 Canonical Workflows & Holdout Oracles ====================

ORACLE_W1 = """package ent.holdout_w1
import pricing_rules

test "holdout w1 inclusive 50000 boundary and intact adjacent tiers" {
    assert_eq(compute_platform_fee(50000, 1), 800)
    assert_eq(compute_platform_fee(49999, 1), 949)
    assert_eq(compute_platform_fee(100000, 2), 1350)
    assert_eq(compute_platform_fee(100, 1), 10)
}
"""

ORACLE_W2 = """package ent.holdout_w2
import core_types
import settlement_svc

test "holdout w2 single rebate deduction" {
    let ord = OrderRecord {
        id: 11,
        amount: Money { currency: 840, cents: 40000 },
        status: OrderStatus.Paid,
        vip_level: 3,
    }
    assert_eq(quote_merchant_payout(ord, 1), 38440)
}
"""

ORACLE_W3 = """package ent.holdout_w3
import core_types
import settlement_svc
import billing_invoice
import risk_reserve

test "holdout w3 disputed state blocks invoice and holds 5000 bps reserve" {
    let ord = OrderRecord {
        id: 21,
        amount: Money { currency: 840, cents: 10000 },
        status: OrderStatus.Paid,
        vip_level: 1,
    }
    let disputed = transition_order_state(ord, 2)
    assert_eq(if should_issue_invoice(disputed.status) { 1 } else { 0 }, 0)
    assert_eq(reserve_hold_bps(disputed.status), 5000)
}
"""

ORACLE_W4 = """package ent.holdout_w4
import core_types
import settlement_svc

test "holdout w4 nightly reconcile propagates non-zero tenant context" {
    let ord = OrderRecord {
        id: 7,
        amount: Money { currency: 840, cents: 2000 },
        status: OrderStatus.Paid,
        vip_level: 2,
    }
    let ledger_row = run_nightly_reconcile(42, ord)
    assert_eq(ledger_row, 420071980)
}
"""

ORACLE_W5 = """package ent.holdout_w5
import pay_stripe
import pay_adyen
import pay_wechat
import pay_alipay
import settlement_svc

test "holdout w5 all 4 payment channels enforce positive idem_key" {
    let s = StripeChannel { fee_bps: 100 }
    let a = AdyenChannel { fee_bps: 80 }
    let w = WechatChannel { fee_bps: 60 }
    let p = AlipayChannel { fee_bps: 50 }
    assert_eq(s.refund(1, 1000, 0) catch |e| { e }, 409)
    assert_eq(a.refund(1, 1000, 0) catch |e| { e }, 409)
    assert_eq(w.refund(1, 1000, 0) catch |e| { e }, 409)
    assert_eq(p.refund(1, 1000, 0) catch |e| { e }, 409)
    assert_eq(dispatch_all_channel_refunds(9, 1000) catch |_| { -1 }, 3971)
}
"""

ORACLE_W6 = """package ent.holdout_w6
import core_types
import pricing_rules
import ledger_repo

test "holdout w6 renamed compute_tier_rebate preserves audit string literal" {
    let m = Money { currency: 840, cents: 40000 }
    assert_eq(compute_tier_rebate(m, 3), 800)
    assert_eq(audit_formula_tag(), "formula:calc_vip_rebate:v1")
}
"""


def _run_w1(arm: str, keelc: Path, ws: Path) -> tuple[TranscriptRecorder, str]:
    rec = TranscriptRecorder(keelc, ws, arm)
    if arm == "T0_cli_grep_edit":
        rec.rg("compute_platform_fee")
        rec.read_file("src/pricing_rules.keel")
        rec.edit_file_substring("src/pricing_rules.keel", "else if cents > 50000 {", "else if cents >= 50000 {")
        rec.run_all_workspace_tests()
    elif arm == "T1_serena_classic":
        eng = KeelReplEngine(keelc, ws)
        body = eng.sym_facade.slice("compute_platform_fee")["body"]
        rec.record_turn("find_symbol(compute_platform_fee, include_body=True)", body)
        new_body = body.replace("else if cents > 50000 {", "else if cents >= 50000 {")
        tx = eng.tx_facade.begin()
        tx.replace("compute_platform_fee", new_body)
        res = tx.commit({"runAffectedTests": False})
        rec.record_turn(f"replace_symbol_body(compute_platform_fee, {new_body})", json.dumps(res["check"]))
        rec.run_all_workspace_tests()
    elif arm == "T2_enriched_tools":
        eng = KeelReplEngine(keelc, ws)
        body = eng.sym_facade.slice("compute_platform_fee")["body"]
        rec.record_turn("find_symbol(compute_platform_fee)", body)
        tx = eng.tx_facade.begin()
        tx.patch("compute_platform_fee", "else if cents > 50000 {", "else if cents >= 50000 {")
        res = tx.commit({"runAffectedTests": True})
        rec.tests_executed_files = len(res["tests"]["selectedFiles"])
        rec.tests_skipped_files = res["tests"]["skippedFiles"]
        rec.public_tests_ok = res["tests"]["ok"]
        rec.record_turn("patch_symbol(compute_platform_fee, '> 50000', '>= 50000')", json.dumps(res))
    elif arm == "T4_keel_repl":
        eng = KeelReplEngine(keelc, ws)
        sess = KeelReplSession(eng)
        c1 = 'k.sym.slice("compute_platform_fee")["body"]'
        r1 = sess.eval_cell(c1)
        rec.record_turn(c1, r1)
        c2 = (
            'tx = k.tx.begin("w1")\n'
            'tx.patch("compute_platform_fee", "else if cents > 50000 {", "else if cents >= 50000 {")\n'
            'tx.commit({"runAffectedTests": True})'
        )
        r2 = sess.eval_cell(c2)
        rec.record_turn(c2, r2)
        parsed = json.loads(r2)
        rec.tests_executed_files = len(parsed["tests"]["selectedFiles"])
        rec.tests_skipped_files = parsed["tests"]["skippedFiles"]
        rec.public_tests_ok = parsed["tests"]["ok"]
    else:
        with NativeMcpReplSession(keelc, ws) as sess:
            c1 = 'return k.sym.slice("compute_platform_fee").body;'
            r1 = sess.eval_cell(c1)
            rec.record_turn(c1, r1)
            c2 = (
                'const tx = k.tx.begin("w1_native");\n'
                'tx.patch("compute_platform_fee", "else if cents > 50000 {", "else if cents >= 50000 {");\n'
                'return tx.commit({ runAffectedTests: true });'
            )
            r2 = sess.eval_cell(c2)
            rec.record_turn(c2, r2)
            parsed = json.loads(r2)
            rec.tests_executed_files = len(parsed["tests"]["selectedFiles"])
            rec.tests_skipped_files = parsed["tests"]["skippedFiles"]
            rec.public_tests_ok = parsed["tests"]["ok"]
    return rec, ORACLE_W1


def _run_w2(arm: str, keelc: Path, ws: Path) -> tuple[TranscriptRecorder, str]:
    rec = TranscriptRecorder(keelc, ws, arm)
    if arm == "T0_cli_grep_edit":
        rec.rg("quote_merchant_payout")
        rec.read_file("src/settlement_svc.keel")
        rec.rg("struct OrderRecord")
        rec.read_file("src/core_types.keel")
        rec.read_file("src/pricing_rules.keel")
        rec.edit_file_substring(
            "src/settlement_svc.keel",
            "return ord.amount.cents - fee - rebate - rebate",
            "return ord.amount.cents - fee - rebate",
        )
        rec.run_all_workspace_tests()
    elif arm == "T1_serena_classic":
        eng = KeelReplEngine(keelc, ws)
        s_fn = eng.index.symbol_source(eng.index.resolve_symbol("quote_merchant_payout"))
        rec.record_turn("find_symbol(quote_merchant_payout, include_body=True)", s_fn)
        s_ord = eng.index.symbol_source(eng.index.resolve_symbol("OrderRecord"))
        rec.record_turn("find_symbol(OrderRecord, include_body=True)", s_ord)
        s_fee = json.dumps(eng.index.summarize_symbol(eng.index.resolve_symbol("compute_platform_fee")))
        rec.record_turn("find_symbol(compute_platform_fee, include_info=True)", s_fee)
        new_fn = s_fn.replace(
            "return ord.amount.cents - fee - rebate - rebate",
            "return ord.amount.cents - fee - rebate",
        )
        tx = eng.tx_facade.begin()
        tx.replace("quote_merchant_payout", new_fn)
        res = tx.commit({"runAffectedTests": False})
        rec.record_turn(f"replace_symbol_body(quote_merchant_payout, {new_fn})", json.dumps(res["check"]))
        rec.run_all_workspace_tests()
    elif arm == "T2_enriched_tools":
        eng = KeelReplEngine(keelc, ws)
        sl = json.dumps(eng.sym_facade.slice("quote_merchant_payout"))
        rec.record_turn("slice_symbol(quote_merchant_payout)", sl)
        tx = eng.tx_facade.begin()
        tx.patch(
            "quote_merchant_payout",
            "return ord.amount.cents - fee - rebate - rebate",
            "return ord.amount.cents - fee - rebate",
        )
        res = tx.commit({"runAffectedTests": True})
        rec.tests_executed_files = len(res["tests"]["selectedFiles"])
        rec.tests_skipped_files = res["tests"]["skippedFiles"]
        rec.public_tests_ok = res["tests"]["ok"]
        rec.record_turn("patch_symbol(quote_merchant_payout)", json.dumps(res))
    elif arm == "T4_keel_repl":
        eng = KeelReplEngine(keelc, ws)
        sess = KeelReplSession(eng)
        c1 = 'k.sym.slice("quote_merchant_payout")'
        rec.record_turn(c1, sess.eval_cell(c1))
        c2 = (
            'tx = k.tx.begin("w2")\n'
            'tx.patch("quote_merchant_payout", "- fee - rebate - rebate", "- fee - rebate")\n'
            'tx.commit({"runAffectedTests": True})'
        )
        r2 = sess.eval_cell(c2)
        rec.record_turn(c2, r2)
        parsed = json.loads(r2)
        rec.tests_executed_files = len(parsed["tests"]["selectedFiles"])
        rec.tests_skipped_files = parsed["tests"]["skippedFiles"]
        rec.public_tests_ok = parsed["tests"]["ok"]
    else:
        with NativeMcpReplSession(keelc, ws) as sess:
            c1 = 'return k.sym.slice("quote_merchant_payout");'
            rec.record_turn(c1, sess.eval_cell(c1))
            c2 = (
                'const tx = k.tx.begin("w2_native");\n'
                'tx.patch("quote_merchant_payout", "- fee - rebate - rebate", "- fee - rebate");\n'
                'return tx.commit({ runAffectedTests: true });'
            )
            r2 = sess.eval_cell(c2)
            rec.record_turn(c2, r2)
            parsed = json.loads(r2)
            rec.tests_executed_files = len(parsed["tests"]["selectedFiles"])
            rec.tests_skipped_files = parsed["tests"]["skippedFiles"]
            rec.public_tests_ok = parsed["tests"]["ok"]
    return rec, ORACLE_W2


def _apply_w3_edits_via_repl(sess: KeelReplSession, rec: TranscriptRecorder) -> None:
    c2 = """
tx = k.tx.begin("w3_disputed")
tx.patch("OrderStatus", "Failed,", "Failed,\\n    Disputed,")
tx.patch("transition_order_state", "else {\\n        ord.status = OrderStatus.Failed", "else if outcome_code == 2 {\\n        ord.status = OrderStatus.Disputed\\n    } else {\\n        ord.status = OrderStatus.Failed")
tx.patch("should_issue_invoice", "OrderStatus.Failed => false,", "OrderStatus.Failed => false,\\n        OrderStatus.Disputed => false,")
tx.patch("reserve_hold_bps", "OrderStatus.Pending => 500,", "OrderStatus.Pending => 500,\\n        OrderStatus.Disputed => 5000,")
chk = tx.check()
for d in chk["newDiagnostics"]:
    matches = [s["qualifiedName"] for s in k.sym.outline(d["file"]) if s["line"] <= d["line"] <= s["endLine"]]
    if matches:
        fn_sym = matches[0]
        if "_is_terminal" in fn_sym:
            tx.patch(fn_sym, "OrderStatus.Paid => false,", "OrderStatus.Paid => false,\\n        OrderStatus.Disputed => false,")
        elif "_weight" in fn_sym:
            tx.patch(fn_sym, "OrderStatus.Failed => 0,", "OrderStatus.Failed => 0,\\n        OrderStatus.Disputed => 1,")
tx.commit({"runAffectedTests": True})
""".strip()
    r2 = sess.eval_cell(c2, max_chars=16_000)
    rec.record_turn(c2, r2)
    parsed = json.loads(r2)
    rec.tests_executed_files = len(parsed["tests"]["selectedFiles"])
    rec.tests_skipped_files = parsed["tests"]["skippedFiles"]
    rec.public_tests_ok = parsed["tests"]["ok"]


def _run_w3(arm: str, keelc: Path, ws: Path) -> tuple[TranscriptRecorder, str]:
    rec = TranscriptRecorder(keelc, ws, arm)
    if arm == "T0_cli_grep_edit":
        rec.rg("OrderStatus")
        rec.read_file("src/core_types.keel")
        rec.read_file("src/settlement_svc.keel")
        rec.edit_file_substring("src/core_types.keel", "    Failed,", "    Failed,\n    Disputed,")
        rec.edit_file_substring(
            "src/settlement_svc.keel",
            "    } else {\n        ord.status = OrderStatus.Failed",
            "    } else if outcome_code == 2 {\n        ord.status = OrderStatus.Disputed\n    } else {\n        ord.status = OrderStatus.Failed",
        )
        for p in sorted((ws / "src").glob("analytics_*.keel")):
            rel = p.relative_to(ws).as_posix()
            rec.read_file(rel)
            rec.edit_file_substring(rel, "OrderStatus.Paid => false,", "OrderStatus.Paid => false,\n        OrderStatus.Disputed => false,")
            rec.edit_file_substring(rel, "OrderStatus.Failed => 0,", "OrderStatus.Failed => 0,\n        OrderStatus.Disputed => 1,")
        rec.run_all_workspace_tests()
    elif arm == "T1_serena_classic":
        eng = KeelReplEngine(keelc, ws)
        all_refs = eng.hir_facade.refs("OrderStatus")
        unclassified = [{k: v for k, v in r.items() if k != "access"} for r in all_refs]
        rec.record_turn("find_referencing_symbols(OrderStatus)", json.dumps(unclassified))
        rec.edit_file_substring("src/core_types.keel", "    Failed,", "    Failed,\n    Disputed,")
        rec.edit_file_substring(
            "src/settlement_svc.keel",
            "    } else {\n        ord.status = OrderStatus.Failed",
            "    } else if outcome_code == 2 {\n        ord.status = OrderStatus.Disputed\n    } else {\n        ord.status = OrderStatus.Failed",
        )
        for p in sorted((ws / "src").glob("analytics_*.keel")):
            rel = p.relative_to(ws).as_posix()
            rec.edit_file_substring(rel, "OrderStatus.Paid => false,", "OrderStatus.Paid => false,\n        OrderStatus.Disputed => false,")
            rec.edit_file_substring(rel, "OrderStatus.Failed => 0,", "OrderStatus.Failed => 0,\n        OrderStatus.Disputed => 1,")
        rec.run_all_workspace_tests()
    elif arm == "T2_enriched_tools":
        eng = KeelReplEngine(keelc, ws)
        filtered = eng.hir_facade.refs("OrderStatus", {"access": ["mutate", "wildcard_match"]})
        rec.record_turn("find_referencing_symbols(OrderStatus, access=[mutate, wildcard_match])", json.dumps(filtered))
        seen_files: set[str] = set()
        for item in filtered:
            if item["file"] not in seen_files:
                seen_files.add(item["file"])
                rec.read_file(item["file"])
        # One-tool-per-turn patch_symbol calls (without multi-file OverlayTx / REPL loop):
        rec.edit_file_substring("src/core_types.keel", "    Failed,", "    Failed,\n    Disputed,")
        rec.edit_file_substring(
            "src/settlement_svc.keel",
            "    } else {\n        ord.status = OrderStatus.Failed",
            "    } else if outcome_code == 2 {\n        ord.status = OrderStatus.Disputed\n    } else {\n        ord.status = OrderStatus.Failed",
        )
        rec.edit_file_substring(
            "src/billing_invoice.keel",
            "        OrderStatus.Failed => false,",
            "        OrderStatus.Failed => false,\n        OrderStatus.Disputed => false,",
        )
        rec.edit_file_substring(
            "src/risk_reserve.keel",
            "        OrderStatus.Pending => 500,",
            "        OrderStatus.Pending => 500,\n        OrderStatus.Disputed => 5000,",
        )
        for p in sorted((ws / "src").glob("analytics_*.keel")):
            rel = p.relative_to(ws).as_posix()
            rec.edit_file_substring(rel, "OrderStatus.Paid => false,", "OrderStatus.Paid => false,\n        OrderStatus.Disputed => false,")
            rec.edit_file_substring(rel, "OrderStatus.Failed => 0,", "OrderStatus.Failed => 0,\n        OrderStatus.Disputed => 1,")
        eng.reload_index()
        tests_res = eng.verify_facade.testAffected(["OrderStatus", "transition_order_state", "should_issue_invoice", "reserve_hold_bps"])
        rec.tests_executed_files = len(tests_res["selectedFiles"])
        rec.tests_skipped_files = tests_res["skippedFiles"]
        rec.public_tests_ok = tests_res["ok"]
        rec.record_turn("test_affected([OrderStatus, ...])", json.dumps(tests_res))
    elif arm == "T4_keel_repl":
        eng = KeelReplEngine(keelc, ws)
        sess = KeelReplSession(eng)
        c1 = 'k.hir.refs("OrderStatus", {"access": ["mutate", "wildcard_match"]})'
        rec.record_turn(c1, sess.eval_cell(c1))
        _apply_w3_edits_via_repl(sess, rec)
    else:
        with NativeMcpReplSession(keelc, ws) as sess:
            c1 = (
                'const tx = k.tx.begin("w3_native");\n'
                'const plan = k.refactor.addEnumVariant(tx, "OrderStatus", "Disputed");\n'
                'return { mutateRefs: k.hir.refs("OrderStatus", { access: ["mutate"] }), plan: plan };'
            )
            rec.record_turn(c1, sess.eval_cell(c1, max_chars=16_000))
            c2 = """
tx.patch("transition_order_state", "else {\n        ord.status = OrderStatus.Failed", "else if outcome_code == 2 {\n        ord.status = OrderStatus.Disputed\n    } else {\n        ord.status = OrderStatus.Failed");
tx.patch("should_issue_invoice", "OrderStatus.Failed => false,", "OrderStatus.Failed => false,\n        OrderStatus.Disputed => false,");
tx.patch("reserve_hold_bps", "OrderStatus.Pending => 500,", "OrderStatus.Pending => 500,\n        OrderStatus.Disputed => 5000,");
const chk = tx.check();
for (const d of chk.newDiagnostics) {
  for (const s of k.sym.outline(d.file)) {
    if (s.line <= d.line && d.line <= s.endLine) {
      if (s.qualifiedName.includes("_is_terminal")) {
        tx.patch(s.qualifiedName, "OrderStatus.Paid => false,", "OrderStatus.Paid => false,\n        OrderStatus.Disputed => false,");
      } else if (s.qualifiedName.includes("_weight")) {
        tx.patch(s.qualifiedName, "OrderStatus.Failed => 0,", "OrderStatus.Failed => 0,\n        OrderStatus.Disputed => 1,");
      }
    }
  }
}
return tx.commit({ runAffectedTests: true });
""".strip()
            r2 = sess.eval_cell(c2, max_chars=16_000)
            rec.record_turn(c2, r2)
            parsed = json.loads(r2)
            rec.tests_executed_files = len(parsed["tests"]["selectedFiles"])
            rec.tests_skipped_files = parsed["tests"]["skippedFiles"]
            rec.public_tests_ok = parsed["tests"]["ok"]
    return rec, ORACLE_W3


def _run_w4(arm: str, keelc: Path, ws: Path) -> tuple[TranscriptRecorder, str]:
    rec = TranscriptRecorder(keelc, ws, arm)
    if arm in ("T0_cli_grep_edit", "T1_serena_classic"):
        if arm == "T0_cli_grep_edit":
            rec.read_file("src/settlement_svc.keel")
            rec.rg("pub fn book_net_settlement")
        else:
            eng = KeelReplEngine(keelc, ws)
            plain_sig = eng.index.resolve_symbol("book_net_settlement")["signature"]
            rec.record_turn("find_symbol(book_net_settlement, include_info=True)", plain_sig)
        rec.edit_file_substring(
            "src/settlement_svc.keel",
            "    let _unused = tenant_id\n    let _id = ord.id\n    return 0",
            "    let _unused = tenant_id\n    return book_net_settlement(ord)",
        )
        rec.run_all_workspace_tests()
    elif arm == "T2_enriched_tools":
        eng = KeelReplEngine(keelc, ws)
        enriched = eng.sym_facade.outline("ledger_repo")
        rec.record_turn("outline(ledger_repo)", json.dumps(enriched))
        sl = eng.sym_facade.slice("run_nightly_reconcile")
        rec.record_turn("slice_symbol(run_nightly_reconcile)", json.dumps(sl))
        tx = eng.tx_facade.begin()
        tx.patch(
            "run_nightly_reconcile",
            "let _unused = tenant_id\n    let _id = ord.id\n    return 0",
            "return with (TENANT: TenantCtx { tenant_id: tenant_id, region: 1 }) {\n        book_net_settlement(ord)\n    }",
        )
        res = tx.commit({"runAffectedTests": True})
        rec.tests_executed_files = len(res["tests"]["selectedFiles"])
        rec.tests_skipped_files = res["tests"]["skippedFiles"]
        rec.public_tests_ok = res["tests"]["ok"]
        rec.record_turn("patch_symbol(run_nightly_reconcile)", json.dumps(res))
    elif arm == "T4_keel_repl":
        eng = KeelReplEngine(keelc, ws)
        sess = KeelReplSession(eng)
        c1 = '[s for s in k.sym.outline("ledger_repo") if s["name"] == "book_net_settlement"]'
        rec.record_turn(c1, sess.eval_cell(c1))
        c2 = (
            'tx = k.tx.begin("w4")\n'
            'tx.patch("run_nightly_reconcile", "let _unused = tenant_id\\n    let _id = ord.id\\n    return 0", '
            '"return with (TENANT: TenantCtx { tenant_id: tenant_id, region: 1 }) {\\n        book_net_settlement(ord)\\n    }")\n'
            'tx.commit({"runAffectedTests": True})'
        )
        r2 = sess.eval_cell(c2)
        rec.record_turn(c2, r2)
        parsed = json.loads(r2)
        rec.tests_executed_files = len(parsed["tests"]["selectedFiles"])
        rec.tests_skipped_files = parsed["tests"]["skippedFiles"]
        rec.public_tests_ok = parsed["tests"]["ok"]
    else:
        with NativeMcpReplSession(keelc, ws) as sess:
            c1 = 'return k.hir.contextChain("TENANT");'
            rec.record_turn(c1, sess.eval_cell(c1))
            c2 = (
                'const tx = k.tx.begin("w4_native");\n'
                'tx.patch("run_nightly_reconcile", "let _unused = tenant_id\n    let _id = ord.id\n    return 0", '
                '"return with (TENANT: TenantCtx { tenant_id: tenant_id, region: 1 }) {\n        book_net_settlement(ord)\n    }");\n'
                'return tx.commit({ runAffectedTests: true });'
            )
            r2 = sess.eval_cell(c2)
            rec.record_turn(c2, r2)
            parsed = json.loads(r2)
            rec.tests_executed_files = len(parsed["tests"]["selectedFiles"])
            rec.tests_skipped_files = parsed["tests"]["skippedFiles"]
            rec.public_tests_ok = parsed["tests"]["ok"]
    return rec, ORACLE_W4


def _run_w5(arm: str, keelc: Path, ws: Path) -> tuple[TranscriptRecorder, str]:
    rec = TranscriptRecorder(keelc, ws, arm)
    channel_files = ["src/pay_stripe.keel", "src/pay_adyen.keel", "src/pay_wechat.keel", "src/pay_alipay.keel"]
    if arm in ("T0_cli_grep_edit", "T1_serena_classic", "T2_enriched_tools"):
        if arm == "T0_cli_grep_edit":
            rec.rg("PaymentChannel")
            rec.read_file("src/core_types.keel")
        else:
            eng = KeelReplEngine(keelc, ws)
            rec.record_turn("find_implementations(PaymentChannel)", json.dumps(eng.hir_facade.impls("PaymentChannel")))

        rec.edit_file_substring(
            "src/core_types.keel",
            "fn refund(self, order_id: i64, cents: i64) -> Result[i64, i64]",
            "fn refund(self, order_id: i64, cents: i64, idem_key: i64) -> Result[i64, i64]",
        )
        for cf in channel_files:
            if arm == "T0_cli_grep_edit":
                rec.read_file(cf)
            rec.edit_file_substring(
                cf,
                "pub fn refund(self, order_id: i64, cents: i64) -> Result[i64, i64] {\n        if order_id <= 0 || cents <= 0 {\n            return Err(400)\n        }",
                "pub fn refund(self, order_id: i64, cents: i64, idem_key: i64) -> Result[i64, i64] {\n        if idem_key <= 0 {\n            return Err(409)\n        }\n        if order_id <= 0 || cents <= 0 {\n            return Err(400)\n        }",
            )
            rec.edit_file_substring(cf, "ch.refund(101, 10000)", "ch.refund(101, 10000, 1)")
        if arm == "T0_cli_grep_edit":
            rec.read_file("src/settlement_svc.keel")
        for call_expr in ("s.refund(order_id, cents)", "a.refund(order_id, cents)", "w.refund(order_id, cents)", "p.refund(order_id, cents)"):
            rec.edit_file_substring(
                "src/settlement_svc.keel",
                call_expr,
                call_expr[:-1] + ", order_id * 10 + 1)",
            )
        rec.run_all_workspace_tests()
    elif arm == "T4_keel_repl":
        eng = KeelReplEngine(keelc, ws)
        sess = KeelReplSession(eng)
        cell1 = """
tx = k.tx.begin("w5_trait_sig")
tx.patch("PaymentChannel", "fn refund(self, order_id: i64, cents: i64)", "fn refund(self, order_id: i64, cents: i64, idem_key: i64)")
for imp in k.hir.impls("PaymentChannel"):
    m_sym = imp["methods"][0]["qualifiedName"]
    tx.patch(m_sym, "pub fn refund(self, order_id: i64, cents: i64) -> Result[i64, i64] {\\n        if order_id <= 0 || cents <= 0 {\\n            return Err(400)\\n        }", "pub fn refund(self, order_id: i64, cents: i64, idem_key: i64) -> Result[i64, i64] {\\n        if idem_key <= 0 {\\n            return Err(409)\\n        }\\n        if order_id <= 0 || cents <= 0 {\\n            return Err(400)\\n        }")
tx.patch("dispatch_all_channel_refunds", "let r1 = try s.refund(order_id, cents)\\n    let r2 = try a.refund(order_id, cents)\\n    let r3 = try w.refund(order_id, cents)\\n    let r4 = try p.refund(order_id, cents)", "let r1 = try s.refund(order_id, cents, order_id * 10 + 1)\\n    let r2 = try a.refund(order_id, cents, order_id * 10 + 1)\\n    let r3 = try w.refund(order_id, cents, order_id * 10 + 1)\\n    let r4 = try p.refund(order_id, cents, order_id * 10 + 1)")
tx.check()
""".strip()
        r_chk = sess.eval_cell(cell1, max_chars=8_000)
        rec.record_turn(cell1, r_chk)
        cell2 = """
for mod in ["pay_stripe", "pay_adyen", "pay_wechat", "pay_alipay"]:
    tx.patch(mod + " refund net", "ch.refund(101, 10000)", "ch.refund(101, 10000, 1)")
tx.commit({"runAffectedTests": True})
""".strip()
        r2 = sess.eval_cell(cell2, max_chars=8_000)
        rec.record_turn(cell2, r2)
        parsed = json.loads(r2)
        rec.tests_executed_files = len(parsed["tests"]["selectedFiles"])
        rec.tests_skipped_files = parsed["tests"]["skippedFiles"]
        rec.public_tests_ok = parsed["tests"]["ok"]
    else:
        with NativeMcpReplSession(keelc, ws) as sess:
            cell = """
const tx = k.tx.begin("w5_native");
k.refactor.updateSignature(
  tx,
  "PaymentChannel.refund",
  { addParam: { name: "idem_key", type: "i64", defaultArg: "1" } }
);
for (const imp of k.hir.impls("PaymentChannel")) {
  const mSym = imp.methods[0].qualifiedName;
  tx.patch(
    mSym,
    "if order_id <= 0 || cents <= 0 {",
    "if idem_key <= 0 {\n            return Err(409)\n        }\n        if order_id <= 0 || cents <= 0 {"
  );
}
tx.patch(
  "dispatch_all_channel_refunds",
  "let r1 = try s.refund(order_id, cents, 1)\n    let r2 = try a.refund(order_id, cents, 1)\n    let r3 = try w.refund(order_id, cents, 1)\n    let r4 = try p.refund(order_id, cents, 1)",
  "let r1 = try s.refund(order_id, cents, order_id * 10 + 1)\n    let r2 = try a.refund(order_id, cents, order_id * 10 + 1)\n    let r3 = try w.refund(order_id, cents, order_id * 10 + 1)\n    let r4 = try p.refund(order_id, cents, order_id * 10 + 1)"
);
return tx.commit({ runAffectedTests: true });
""".strip()
            r = sess.eval_cell(cell, max_chars=8_000)
            rec.record_turn(cell, r)
            parsed = json.loads(r)
            rec.tests_executed_files = len(parsed["tests"]["selectedFiles"])
            rec.tests_skipped_files = parsed["tests"]["skippedFiles"]
            rec.public_tests_ok = parsed["tests"]["ok"]
    return rec, ORACLE_W5


def _run_w6(arm: str, keelc: Path, ws: Path) -> tuple[TranscriptRecorder, str]:
    rec = TranscriptRecorder(keelc, ws, arm)
    if arm == "T0_cli_grep_edit":
        rec.rg("calc_vip_rebate")
        rec.read_file("src/pricing_rules.keel")
        rec.read_file("src/ledger_repo.keel")
        rec.read_file("src/settlement_svc.keel")
        rec.edit_file_substring("src/pricing_rules.keel", "pub fn calc_vip_rebate(", "pub fn compute_tier_rebate(")
        rec.edit_file_substring("src/pricing_rules.keel", "calc_vip_rebate(m, 3)", "compute_tier_rebate(m, 3)")
        rec.edit_file_substring("src/ledger_repo.keel", "calc_vip_rebate(ord.amount", "compute_tier_rebate(ord.amount")
        rec.edit_file_substring("src/settlement_svc.keel", "calc_vip_rebate(ord.amount", "compute_tier_rebate(ord.amount")
        rec.run_all_workspace_tests()
    elif arm in ("T1_serena_classic", "T2_enriched_tools"):
        eng = KeelReplEngine(keelc, ws)
        tx = eng.tx_facade.begin("w6")
        sites = eng.refactor_facade.rename(tx, "calc_vip_rebate", "compute_tier_rebate")
        res = tx.commit({"runAffectedTests": arm == "T2_enriched_tools"})
        rec.record_turn("rename_symbol(calc_vip_rebate -> compute_tier_rebate)", json.dumps({"sites": sites}))
        if arm == "T1_serena_classic":
            rec.run_all_workspace_tests()
        else:
            rec.tests_executed_files = len(res["tests"]["selectedFiles"])
            rec.tests_skipped_files = res["tests"]["skippedFiles"]
            rec.public_tests_ok = res["tests"]["ok"]
    elif arm == "T4_keel_repl":
        eng = KeelReplEngine(keelc, ws)
        sess = KeelReplSession(eng)
        cell = (
            'tx = k.tx.begin("w6_rename")\n'
            'k.refactor.rename(tx, "calc_vip_rebate", "compute_tier_rebate")\n'
            'tx.commit({"runAffectedTests": True})'
        )
        r = sess.eval_cell(cell, max_chars=8_000)
        rec.record_turn(cell, r)
        parsed = json.loads(r)
        rec.tests_executed_files = len(parsed["tests"]["selectedFiles"])
        rec.tests_skipped_files = parsed["tests"]["skippedFiles"]
        rec.public_tests_ok = parsed["tests"]["ok"]
    else:
        with NativeMcpReplSession(keelc, ws) as sess:
            cell = (
                'const tx = k.tx.begin("w6_native");\n'
                'k.refactor.rename(tx, "calc_vip_rebate", "compute_tier_rebate");\n'
                'return tx.commit({ runAffectedTests: true });'
            )
            r = sess.eval_cell(cell, max_chars=8_000)
            rec.record_turn(cell, r)
            parsed = json.loads(r)
            rec.tests_executed_files = len(parsed["tests"]["selectedFiles"])
            rec.tests_skipped_files = parsed["tests"]["skippedFiles"]
            rec.public_tests_ok = parsed["tests"]["ok"]
    return rec, ORACLE_W6


WORKFLOWS: tuple[tuple[str, Callable[[str, Path, Path], tuple[TranscriptRecorder, str]]], ...] = (
    ("W1_local_fee_tweak", _run_w1),
    ("W2_cross_pkg_slice", _run_w2),
    ("W3_enum_wildcard_evolution", _run_w3),
    ("W4_implicit_context_cron", _run_w4),
    ("W5_trait_sig_multi_pkg", _run_w5),
    ("W6_semantic_rename_selective_test", _run_w6),
)

ARMS: tuple[str, ...] = (
    "T0_cli_grep_edit",
    "T1_serena_classic",
    "T2_enriched_tools",
    "T4_keel_repl",
    "T5_keelc_mcp_native",
)


def execute_ablation_round(
    keelc: Path, scratch_root: Path, *, analytics_packages: int
) -> tuple[dict[str, Any], list[ArmRunMetrics]]:
    template_ws = scratch_root / "template_ws"
    if template_ws.exists():
        shutil.rmtree(template_ws)
    ws_info = generate_enterprise_workspace(template_ws, analytics_packages=analytics_packages)
    rows: list[ArmRunMetrics] = []

    for wf_name, wf_fn in WORKFLOWS:
        for arm in ARMS:
            run_ws = scratch_root / f"{wf_name}__{arm}"
            if run_ws.exists():
                shutil.rmtree(run_ws)
            shutil.copytree(template_ws, run_ws)

            started = time.perf_counter()
            rec, oracle_src = wf_fn(arm, keelc, run_ws)
            wall_ms = (time.perf_counter() - started) * 1000.0
            holdout_ok = verify_holdout_oracle(keelc, run_ws, oracle_src)
            schema_tokens = rec.turns * SCHEMA_TOKENS_PER_TURN[arm]
            rows.append(
                ArmRunMetrics(
                    workflow=wf_name,
                    arm=arm,
                    turns=rec.turns,
                    schema_tokens=schema_tokens,
                    io_tokens=rec.io_tokens,
                    total_tokens=schema_tokens + rec.io_tokens,
                    wall_ms=round(wall_ms, 2),
                    broken_disk_states=rec.broken_disk_states,
                    tests_executed_files=rec.tests_executed_files,
                    tests_skipped_files=rec.tests_skipped_files,
                    public_tests_ok=rec.public_tests_ok,
                    holdout_oracle_ok=holdout_ok,
                )
            )
            shutil.rmtree(run_ws, ignore_errors=True)

    return ws_info, rows
