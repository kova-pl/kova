#!/usr/bin/env python3
"""Self-contained end-to-end integration tests for `keelc mcp` (MCP JSON-RPC 2.0 + 34-primitive Stage-1 REPL)."""

from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest


REPO_ROOT = Path(__file__).resolve().parent.parent


def _resolve_keelc() -> str:
    if len(sys.argv) > 1 and Path(sys.argv[1]).is_file():
        return str(Path(sys.argv[1]).resolve())
    env_keelc = os.environ.get("KEELC")
    if env_keelc and Path(env_keelc).is_file():
        return str(Path(env_keelc).resolve())
    for candidate in (
        REPO_ROOT / "build" / "keelc",
        Path("/home/spark/keel-bootstrap-build/keelc"),
    ):
        if candidate.is_file():
            return str(candidate.resolve())
    raise RuntimeError("keelc binary not found; pass path as argv[1] or set KEELC")


KEELC_BIN = _resolve_keelc()


def _exec_tmpdir() -> Path:
    env_tmp = os.environ.get("TMPDIR")
    if env_tmp:
        p = Path(env_tmp)
        p.mkdir(parents=True, exist_ok=True)
        return p
    probe_dir = Path(tempfile.gettempdir())
    probe = probe_dir / f"keel_exec_probe_{os.getpid()}"
    try:
        probe.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        probe.chmod(0o755)
        rc = subprocess.run([str(probe)], capture_output=True).returncode
        probe.unlink(missing_ok=True)
        if rc == 0:
            return probe_dir
    except OSError:
        probe.unlink(missing_ok=True)
    fallback = Path.home() / ".cache" / "keel-test-tmp"
    fallback.mkdir(parents=True, exist_ok=True)
    return fallback


def _materialize_fixture_workspace(root: Path) -> None:
    """Create a self-contained multi-package Keel workspace for `keelc mcp` CTest verification."""
    src = root / "src"
    src.mkdir(parents=True, exist_ok=True)
    (root / "keel.mod").write_text(
        '{\n    name: "mcp_repl_fixture",\n    version: "0.1.0",\n    keel: "0.2.0",\n'
        '    paths: ["src", "keel.mod"],\n    capabilities: [],\n}\n',
        encoding="utf-8",
    )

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

    for mod_name, struct_name, bps in (
        ("pay_stripe", "StripeChannel", 100),
        ("pay_adyen", "AdyenChannel", 80),
        ("pay_wechat", "WechatChannel", 60),
        ("pay_alipay", "AlipayChannel", 50),
    ):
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

pub fn audit_formula_tag() -> String {
    return "formula:calc_vip_rebate:v1"
}

@pure
pub fn calc_vip_rebate(amount: Money, vip_level: i64) -> i64 {
    let cap = 5000
    let mut bps = 0
    if vip_level >= 5 {
        bps = 500
    } else if vip_level == 3 {
        bps = 200
    } else if vip_level == 2 {
        bps = 100
    }
    let raw = (amount.cents * bps) / 10000
    if raw > cap {
        return cap
    }
    return raw
}

@pure
pub fn compute_platform_fee(cents: i64, region: i64) -> i64 {
    if cents <= 0 {
        return 0
    }
    let adj = if region == 2 { 20 } else { 0 }
    return (cents * (160 + adj)) / 10000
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

pub fn exhaust_status_code(status: OrderStatus) -> i64 {
    return match status {
        OrderStatus.Pending => 1,
        OrderStatus.Paid => 2,
        OrderStatus.Settled => 3,
        OrderStatus.Failed => 4,
    }
}

test "settlement workflow baseline" {
    let ord = OrderRecord {
        id: 1,
        amount: Money { currency: 840, cents: 1000 },
        status: OrderStatus.Pending,
        vip_level: 3,
    }
    let next = transition_order_state(ord, 0)
    assert_eq(exhaust_status_code(next.status), 3)
}
""",
        encoding="utf-8",
    )

    (src / "analytics_leaf.keel").write_text(
        """package ent.analytics_leaf

import core_types

@pure
pub fn summarize_paid_code() -> i64 {
    let st = OrderStatus.Paid
    return match st {
        OrderStatus.Pending => 0,
        OrderStatus.Paid => 10,
        OrderStatus.Settled => 20,
        OrderStatus.Failed => 30,
    }
}

test "analytics leaf baseline" {
    assert_eq(summarize_paid_code(), 10)
}
""",
        encoding="utf-8",
    )

    (src / "main.keel").write_text(
        """package ent.main

import core_types
import pricing_rules
import ledger_repo
import billing_invoice
import risk_reserve
import settlement_svc
import analytics_leaf

pub fn main() -> i64 {
    let tag = audit_formula_tag()
    let _len = tag.len()
    let ord = OrderRecord {
        id: 7,
        amount: Money { currency: 840, cents: 5000 },
        status: OrderStatus.Paid,
        vip_level: 3,
    }
    let row = book_net_settlement(ord)
    return if row > 0 && summarize_paid_code() == 10 { 0 } else { 1 }
}
""",
        encoding="utf-8",
    )


class ContentLengthMcpClient:
    """Drives `keelc mcp` over standard MCP `Content-Length` or `--line-json` stdio."""

    def __init__(self, workspace: Path, env: dict[str, str], line_json: bool = False) -> None:
        cmd = [KEELC_BIN, "mcp", "--workspace", str(workspace), "--entry", "src/main.keel"]
        if line_json:
            cmd.append("--line-json")
        self.line_json = line_json
        self.proc = subprocess.Popen(
            cmd,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=env,
        )
        self._next_id = 1

    def close(self) -> str:
        assert self.proc.stdin is not None
        assert self.proc.stderr is not None
        try:
            self.request("shutdown", {})
        except Exception:
            pass
        try:
            self.proc.stdin.close()
        except Exception:
            pass
        self.proc.wait(timeout=10)
        err_text = self.proc.stderr.read().decode("utf-8", errors="replace")
        if self.proc.stdout is not None:
            self.proc.stdout.close()
        self.proc.stderr.close()
        return err_text

    def notify(self, method: str, params: dict | None = None) -> None:
        msg: dict = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            msg["params"] = params
        self._send(msg)

    def request(self, method: str, params: dict | None = None) -> dict:
        req_id = self._next_id
        self._next_id += 1
        msg: dict = {"jsonrpc": "2.0", "id": req_id, "method": method}
        if params is not None:
            msg["params"] = params
        self._send(msg)
        resp = self._recv()
        assert resp.get("id") == req_id, f"mismatched id: {resp}"
        return resp

    def repl(
        self, code: str, *, fuel: int | None = None, max_chars: int | None = None, expect_error: bool = False
    ):
        args: dict = {"code": code}
        if fuel is not None:
            args["fuel"] = fuel
        if max_chars is not None:
            args["max_chars"] = max_chars
        resp = self.request("tools/call", {"name": "keel_repl", "arguments": args})
        res = resp["result"]
        text = res["content"][0]["text"]
        if expect_error:
            assert res["isError"] is True, f"expected error, got success: {text}"
            return text
        assert res["isError"] is False, f"unexpected REPL error: {text}"
        return json.loads(text)

    def _send(self, obj: dict) -> None:
        assert self.proc.stdin is not None
        raw = json.dumps(obj, separators=(",", ":")).encode("utf-8")
        if self.line_json:
            self.proc.stdin.write(raw + b"\n")
        else:
            header = f"Content-Length: {len(raw)}\r\n\r\n".encode("ascii")
            self.proc.stdin.write(header + raw)
        self.proc.stdin.flush()

    def _recv(self) -> dict:
        assert self.proc.stdout is not None
        if self.line_json:
            line = self.proc.stdout.readline()
            if not line:
                raise EOFError("unexpected EOF on --line-json stdout")
            return json.loads(line.decode("utf-8"))
        content_len = None
        while True:
            header_line = self.proc.stdout.readline()
            if not header_line:
                raise EOFError("unexpected EOF reading Content-Length header")
            s = header_line.decode("ascii").strip()
            if not s:
                break
            if s.lower().startswith("content-length:"):
                content_len = int(s.split(":", 1)[1].strip())
        assert content_len is not None, "missing Content-Length header"
        body = self.proc.stdout.read(content_len)
        assert len(body) == content_len, f"short read {len(body)} < {content_len}"
        return json.loads(body.decode("utf-8"))


class KeelcMcpReplTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp_base = _exec_tmpdir()
        self.workdir = Path(tempfile.mkdtemp(prefix="keelc_mcp_test_", dir=str(self.tmp_base)))
        self.ws = self.workdir / "ws"
        _materialize_fixture_workspace(self.ws)
        self.env = os.environ.copy()
        self.env["TMPDIR"] = str(self.tmp_base)

    def tearDown(self) -> None:
        shutil.rmtree(self.workdir, ignore_errors=True)

    def test_content_length_mcp_protocol_and_sandbox_guardrails(self) -> None:
        client = ContentLengthMcpClient(self.ws, self.env, line_json=False)
        try:
            init = client.request("initialize", {"protocolVersion": "2025-03-26", "capabilities": {}})
            self.assertEqual(init["result"]["serverInfo"]["name"], "keelc-mcp")
            client.notify("notifications/initialized")

            ping = client.request("ping")
            self.assertEqual(ping["result"], {})

            tools = client.request("tools/list")["result"]["tools"]
            self.assertEqual(len(tools), 1)
            self.assertEqual(tools[0]["name"], "keel_repl")

            bad_tool = client.request("tools/call", {"name": "nonexistent", "arguments": {}})
            self.assertEqual(bad_tool["error"]["code"], -32602)

            bad_method = client.request("unknown/method")
            self.assertEqual(bad_method["error"]["code"], -32601)

            err_import = client.repl('import fs from "fs";', expect_error=True)
            self.assertIn("import", err_import)

            err_proto = client.repl("const x = ({}).__proto__;", expect_error=True)
            self.assertIn("forbidden", err_proto)

            err_fuel = client.repl("let s = 0; while (true) { s = s + 1; }", fuel=80, expect_error=True)
            self.assertIn("fuel", err_fuel)

            trunc = client.repl("k.sym.outline()", max_chars=240)
            self.assertTrue(trunc.get("truncated"))
            self.assertGreater(trunc["totalItems"], 5)

            v1 = client.repl('const savedImpls: any = k.hir.impls("PaymentChannel"); savedImpls.length')
            self.assertEqual(v1, 4)
            v2 = client.repl("({ vars: k.vars(), firstImpl: savedImpls[0].forType })")
            self.assertIn("savedImpls", v2["vars"])
            client.repl('k.clear("savedImpls"); k.vars()')
            self.assertEqual(client.repl("k.vars()"), [])
        finally:
            stderr_txt = client.close()
            self.assertEqual(stderr_txt.strip(), "")

    def test_all_7_facades_and_34_primitives_over_line_json(self) -> None:
        client = ContentLengthMcpClient(self.ws, self.env, line_json=True)
        try:
            client.request("initialize", {})

            f12 = client.repl("""
                const tier0 = k.info();
                const tier1 = k.info("hir", "OverlayTx");
                const recipe = k.help("enum_evolution");
                const outline = k.sym.outline("ent.pricing_rules", { pubOnly: true });
                const slice = k.sym.slice("ent.ledger_repo.book_net_settlement", 1);
                const found = k.sym.search("rebate", { kind: "fn", effect: "pure" });
                const dag = k.sym.pkgGraph("ent.ledger_repo");
                const doc = k.sym.doc("ent.pricing_rules.calc_vip_rebate");
                ({
                    tier0HasTx: tier0.includes("k.tx"),
                    tier1HasOverlay: tier1.includes("export interface OverlayTx"),
                    recipeHasWildcard: recipe.includes("wildcard"),
                    outlineCount: outline.length,
                    sliceCallees: slice.directCallees.length,
                    foundCount: found.length,
                    dagImports: dag[0].imports,
                    docSig: doc.signature
                })
            """)
            self.assertTrue(f12["tier0HasTx"])
            self.assertTrue(f12["tier1HasOverlay"])
            self.assertTrue(f12["recipeHasWildcard"])
            self.assertEqual(f12["outlineCount"], 3)
            self.assertEqual(f12["sliceCallees"], 2)
            self.assertEqual(f12["foundCount"], 1)
            self.assertIn("pricing_rules", f12["dagImports"])

            f3 = client.repl("""
                const wild = k.hir.refs("ent.core_types.OrderStatus", { access: ["wildcard_match"] });
                const mutField = k.hir.refs("ent.core_types.OrderRecord.status", { access: ["mutate"] });
                const paidVariant = k.hir.refs("ent.core_types.OrderStatus.Paid");
                const impls = k.hir.impls("ent.core_types.PaymentChannel");
                const cg = k.hir.callGraph("ent.ledger_repo.book_net_settlement", "both", 2);
                const ctx = k.hir.contextChain("ent.ledger_repo.book_net_settlement");
                const err = k.hir.errorFlow("ent.settlement_svc.dispatch_all_channel_refunds");
                const isl = k.hir.islandFlow("ent.pricing_rules.audit_formula_tag");
                const impact = k.hir.fieldImpact("ent.core_types.OrderRecord", "vip_level");
                const purity = k.hir.purityAudit("ent.pricing_rules.calc_vip_rebate");
                ({
                    wildFiles: wild.map(r => r.file),
                    mutCount: mutField.length,
                    paidCount: paidVariant.length,
                    implCount: impls.length,
                    cgEdges: cg.edges.length,
                    ctxSlots: ctx.transitiveChains.map(c => c.slot),
                    errTryCount: err.trySites.length,
                    islSym: isl.symbol,
                    impactDirect: impact.directSites.length,
                    canBePure: purity.canBePure
                })
            """)
            self.assertEqual(sorted(f3["wildFiles"]), ["src/billing_invoice.keel", "src/risk_reserve.keel"])
            self.assertEqual(f3["mutCount"], 3)
            self.assertGreaterEqual(f3["paidCount"], 4)
            self.assertEqual(f3["implCount"], 4)
            self.assertGreaterEqual(f3["cgEdges"], 2)
            self.assertEqual(f3["ctxSlots"], ["TENANT"])
            self.assertEqual(f3["errTryCount"], 4)
            self.assertTrue(f3["canBePure"])

            orig_pricing = (self.ws / "src" / "pricing_rules.keel").read_text(encoding="utf-8")
            f45 = client.repl("""
                const wsDiags = k.diag.workspace();
                const exp = k.diag.explain("E0308");
                const fixes = k.diag.suggestFix("");
                const tx = k.tx.begin("hole-and-gate");
                tx.patch("ent.pricing_rules.calc_vip_rebate", "return raw", "return ?hole");
                const hole = k.diag.hole(tx, "ent.pricing_rules.calc_vip_rebate");
                tx.rollback();

                const badTx = k.tx.begin("reject-broken");
                badTx.patch("ent.pricing_rules.calc_vip_rebate", "return raw", "return \\"wrong_type\\"");
                const rejected = badTx.commit();
                badTx.rollback();
                ({
                    wsDiagCount: wsDiags.length,
                    expCategory: exp.category,
                    fixesIsArray: Array.isArray(fixes),
                    holeType: hole.expectedType,
                    holeLocals: hole.localsInScope.map(l => l.name),
                    committed: rejected.committed,
                    checkMs: rejected.check.checkWallMs,
                    diagCode: rejected.check.newDiagnostics[0].code
                })
            """)
            self.assertEqual(f45["expCategory"], "type_mismatch")
            self.assertTrue(f45["fixesIsArray"])
            self.assertEqual(f45["holeType"], "i64")
            self.assertIn("raw", f45["holeLocals"])
            self.assertFalse(f45["committed"])
            self.assertEqual(f45["diagCode"], "E0202")
            self.assertEqual((self.ws / "src" / "pricing_rules.keel").read_text(encoding="utf-8"), orig_pricing)

            f6 = client.repl("""
                const txEx = k.tx.begin("extract-pure");
                const extracted = k.refactor.extractFn(txEx, "ent.pricing_rules.calc_vip_rebate", {
                    snippet: "(amount.cents * bps) / 10000",
                    newName: "raw_rebate_cents"
                });
                const exCheck = txEx.check();
                txEx.rollback();

                const txMv = k.tx.begin("move-sym");
                const moved = k.refactor.moveSymbol(txMv, "ent.pricing_rules.audit_formula_tag", "src/core_types.keel");
                const mvCheck = txMv.check();
                txMv.rollback();

                const txCombo = k.tx.begin("combo-refactor");
                const enumPlan = k.refactor.addEnumVariant(txCombo, "ent.core_types.OrderStatus", "Disputed");
                txCombo.rollback();

                const txSig = k.tx.begin("sig-and-rename");
                const sigRes = k.refactor.updateSignature(txSig, "ent.core_types.PaymentChannel.refund", {
                    addParam: { name: "reason_code", type: "i64", defaultArg: "0" }
                });
                const renCount = k.refactor.rename(txSig, "ent.pricing_rules.calc_vip_rebate", "compute_vip_rebate");
                const committed = txSig.commit({ runAffectedTests: true });
                ({
                    extractedSig: extracted.signature,
                    exCheckOk: exCheck.ok,
                    mvCheckOk: mvCheck.ok,
                    enumHazards: enumPlan.wildcardHazards.length,
                    enumExhaustive: enumPlan.exhaustiveSitesToFill.length,
                    sigDecls: sigRes.updatedDecls,
                    sigCalls: sigRes.updatedCalls,
                    renCount,
                    committedOk: committed.committed,
                    testsOk: committed.tests.ok
                })
            """)
            self.assertTrue(f6["exCheckOk"], f"extractFn check failed: {f6}")
            self.assertTrue(f6["mvCheckOk"])
            self.assertEqual(f6["enumHazards"], 2)
            self.assertGreaterEqual(f6["enumExhaustive"], 2)
            self.assertEqual(f6["sigDecls"], 5)
            self.assertEqual(f6["sigCalls"], 8)
            self.assertEqual(f6["renCount"], 3)
            self.assertTrue(f6["committedOk"])
            self.assertTrue(f6["testsOk"])

            f7 = client.repl(r"""
                const txCrud = k.tx.begin("crud");
                txCrud.insertAfter("ent.pricing_rules.audit_formula_tag", "@pure\npub fn temp_helper(x: i64) -> i64 {\n    return x + 1\n}");
                txCrud.insertAfter("ent.pricing_rules.compute_platform_fee", "test \"tag snapshot check\" {\n    assert_eq(audit_formula_tag(), \"outdated\") // @snapshot\n}");
                const c1 = txCrud.commit();
                const txDel = k.tx.begin("del");
                txDel.replace("ent.pricing_rules.temp_helper", "@pure\npub fn temp_helper(x: i64) -> i64 {\n    return x + 2\n}");
                txDel.deleteSymbol("ent.pricing_rules.temp_helper");
                txDel.manageImports("src/pricing_rules.keel", { add: ["core_types"], remove: [] });
                const diffLen = txDel.diff().length;
                const c2 = txDel.commit();

                const snap = k.verify.updateSnapshots(["src/pricing_rules.keel"]);
                const ta = k.verify.testAffected(["ent.pricing_rules.compute_vip_rebate"]);
                const alloc = k.verify.allocProfile("pricing tiers baseline");
                const sim = k.verify.simDeterminism("pricing tiers baseline", [1, 2]);
                ({
                    c1Ok: c1.committed,
                    c2Ok: c2.committed,
                    diffLen,
                    snapUpdated: snap.updatedCount,
                    snapTestsOk: snap.testsOk,
                    taOk: ta.ok,
                    taSkipped: ta.skippedFiles,
                    allocOk: alloc.ok,
                    simDet: sim.deterministic
                })
            """)
            self.assertTrue(f7["c1Ok"])
            self.assertTrue(f7["c2Ok"])
            self.assertEqual(f7["snapUpdated"], 1)
            self.assertTrue(f7["snapTestsOk"])
            self.assertTrue(f7["taOk"])
            self.assertGreater(f7["taSkipped"], 0)
            self.assertTrue(f7["allocOk"])
            self.assertTrue(f7["simDet"])
        finally:
            stderr_txt = client.close()
            self.assertEqual(stderr_txt.strip(), "")

    def test_one_shot_eval_cli(self) -> None:
        proc = subprocess.run(
            [
                KEELC_BIN,
                "mcp",
                "--workspace",
                str(self.ws),
                "--entry",
                "src/main.keel",
                "--eval",
                '({ count: k.sym.outline("ent.core_types").length })',
            ],
            capture_output=True,
            text=True,
            env=self.env,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(json.loads(proc.stdout)["count"], 7)


    def test_native_expr_hole_multi_hole_solver_and_formatter(self) -> None:
        client = ContentLengthMcpClient(self.ws, self.env, line_json=True)
        try:
            client.request("initialize", {"protocolVersion": "2025-03-26", "capabilities": {}})
            res = client.repl(r"""
                const tx = k.tx.begin("multi_hole");
                tx.insertAfter(
                    "ent.settlement_svc.transition_order_state",
                    "@pure\npub fn sketch_discounted_order(ord: OrderRecord, rebate: i64) -> Result[OrderRecord, i64] {\n" +
                    "    let drafted = OrderRecord {\n" +
                    "        id: ord.id,\n" +
                    "        amount: ?discounted_amount,\n" +
                    "        status: ?next_status,\n" +
                    "        vip_level: ord.vip_level,\n" +
                    "    }\n" +
                    "    return Ok(?final_order)\n" +
                    "}"
                );
                const diffTxt = tx.diff();
                const multi = k.diag.hole(tx, "sketch_discounted_order", "*");
                const third = k.diag.hole(tx, "sketch_discounted_order", "?final_order");
                const chk = tx.check();
                const commitAttempt = tx.commit();
                tx.rollback();
                ({
                    diffHasFormattedHoles:
                        diffTxt.includes("amount: ?discounted_amount") &&
                        diffTxt.includes("status: ?next_status") &&
                        diffTxt.includes("Ok(?final_order)"),
                    holeCount: multi.allHoles.length,
                    h0Name: multi.allHoles[0].holeName,
                    h0Type: multi.allHoles[0].expectedType,
                    h0Effects: multi.allHoles[0].requiredEffects,
                    h0HasAmountProj: multi.allHoles[0].localsInScope.some(
                        b => b.expr === "ord.amount" && b.compatible === true
                    ),
                    h1Name: multi.allHoles[1].holeName,
                    h1Type: multi.allHoles[1].expectedType,
                    h1HasStatusProj: multi.allHoles[1].localsInScope.some(
                        b => b.expr === "ord.status" && b.compatible === true
                    ),
                    h2Name: third.holeName,
                    h2Type: third.expectedType,
                    h2HasDrafted: third.localsInScope.some(
                        b => b.expr === "drafted" && b.compatible === true
                    ),
                    chkOk: chk.ok,
                    e0900Count: chk.newDiagnostics.filter(d => d.code === "E0900").length,
                    committed: commitAttempt.committed
                })
            """)
            self.assertTrue(res["diffHasFormattedHoles"], res)
            self.assertEqual(res["holeCount"], 3)
            self.assertEqual(res["h0Name"], "?discounted_amount")
            self.assertEqual(res["h0Type"], "Money")
            self.assertIn("pure", res["h0Effects"])
            self.assertTrue(res["h0HasAmountProj"])
            self.assertEqual(res["h1Name"], "?next_status")
            self.assertEqual(res["h1Type"], "OrderStatus")
            self.assertTrue(res["h1HasStatusProj"])
            self.assertEqual(res["h2Name"], "?final_order")
            self.assertEqual(res["h2Type"], "OrderRecord")
            self.assertTrue(res["h2HasDrafted"])
            self.assertFalse(res["chkOk"])
            self.assertEqual(res["e0900Count"], 3)
            self.assertFalse(res["committed"])
        finally:
            stderr_txt = client.close()
            self.assertEqual(stderr_txt.strip(), "")

    def test_structured_debug_adt_inspect_and_update_snapshots(self) -> None:
        client = ContentLengthMcpClient(self.ws, self.env, line_json=True)
        try:
            client.request("initialize", {"protocolVersion": "2025-03-26", "capabilities": {}})
            res = client.repl(r"""
                const tx = k.tx.begin("adt_snap");
                tx.insertAfter(
                    "ent.pricing_rules.audit_formula_tag",
                    "@derive(Debug)\npub struct CentsBox {\n    pub cents: i64,\n}\n\n" +
                    "@derive(Debug)\npub enum RebateOutcome {\n    Applied(CentsBox),\n    Rejected(String),\n}\n\n" +
                    "@pure\npub fn eval_rebate_box(v: i64) -> Result[RebateOutcome, i64] {\n" +
                    "    if v < 0 {\n        return Err(422)\n    }\n" +
                    "    if v == 0 {\n        return Ok(RebateOutcome.Rejected(\"zero\"))\n    }\n" +
                    "    return Ok(RebateOutcome.Applied(CentsBox { cents: v }))\n}\n\n" +
                    "test \"adt inspect snapshot suite\" {\n" +
                    "    inspect(eval_rebate_box(60), content: \"STALE_1\")\n" +
                    "    inspect(eval_rebate_box(0), \"STALE_2\")\n" +
                    "    inspect((7, Some(CentsBox { cents: 9 })), \"STALE_3\")\n" +
                    "}"
                );
                const c = tx.commit();
                const snap = k.verify.updateSnapshots(["src/pricing_rules.keel"]);
                ({
                    committed: c.committed,
                    updatedCount: snap.updatedCount,
                    testsOk: snap.testsOk,
                    diff: snap.diff
                })
            """)
            self.assertTrue(res["committed"], res)
            self.assertEqual(res["updatedCount"], 3, res)
            self.assertTrue(res["testsOk"], res)
            updated_src = (self.ws / "src/pricing_rules.keel").read_text(encoding="utf-8")
            self.assertIn(
                'inspect(eval_rebate_box(60), content: "Ok(RebateOutcome.Applied(CentsBox { cents: 60 }))")',
                updated_src,
            )
            self.assertIn(
                'inspect(eval_rebate_box(0), "Ok(RebateOutcome.Rejected(\\"zero\\"))")',
                updated_src,
            )
            self.assertIn(
                'inspect((7, Some(CentsBox { cents: 9 })), "(7, Some(CentsBox { cents: 9 }))")',
                updated_src,
            )
        finally:
            stderr_txt = client.close()
            self.assertEqual(stderr_txt.strip(), "")

    def test_lsp_and_mcp_share_workspace_incremental_cache(self) -> None:
        shared_dir = self.ws.parent / "shared_sema_cache"
        env = dict(self.env)
        env["KEEL_SHARED_SEMA_CACHE_DIR"] = str(shared_dir)

        # 1. Start `keelc lsp` and open `src/main.keel` so LSP populates the shared Stage-1 semantic graph.
        lsp_proc = subprocess.Popen(
            [KEELC_BIN, "lsp"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=env,
        )

        def lsp_send(msg: dict) -> None:
            raw = json.dumps(msg).encode("utf-8")
            header = f"Content-Length: {len(raw)}\r\n\r\n".encode("ascii")
            assert lsp_proc.stdin is not None
            lsp_proc.stdin.write(header + raw)
            lsp_proc.stdin.flush()

        def lsp_recv_until_id(want_id: int) -> dict:
            assert lsp_proc.stdout is not None
            while True:
                clen = None
                while True:
                    line = lsp_proc.stdout.readline()
                    if not line:
                        raise RuntimeError("LSP EOF")
                    s = line.decode("ascii", errors="replace").strip()
                    if not s:
                        break
                    if s.lower().startswith("content-length:"):
                        clen = int(s.split(":", 1)[1].strip())
                assert clen is not None
                body = json.loads(lsp_proc.stdout.read(clen).decode("utf-8"))
                if body.get("id") == want_id:
                    return body

        try:
            root_uri = self.ws.resolve().as_uri()
            main_path = (self.ws / "src/main.keel").resolve()
            main_uri = main_path.as_uri()
            lsp_send(
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "initialize",
                    "params": {"processId": None, "rootUri": root_uri, "capabilities": {}},
                }
            )
            _ = lsp_recv_until_id(1)
            lsp_send({"jsonrpc": "2.0", "method": "initialized", "params": {}})
            lsp_send(
                {
                    "jsonrpc": "2.0",
                    "method": "textDocument/didOpen",
                    "params": {
                        "textDocument": {
                            "uri": main_uri,
                            "languageId": "keel",
                            "version": 1,
                            "text": main_path.read_text(encoding="utf-8"),
                        }
                    },
                }
            )
            lsp_send(
                {
                    "jsonrpc": "2.0",
                    "id": 2,
                    "method": "textDocument/documentSymbol",
                    "params": {"textDocument": {"uri": main_uri}},
                }
            )
            sym_resp = lsp_recv_until_id(2)
            self.assertIn("result", sym_resp)

            # 2. Start `keelc mcp` pointing at the exact same workspace and verify it hits the LSP-populated shared semantic graph!
            mcp_client = ContentLengthMcpClient(self.ws, env, line_json=True)
            try:
                mcp_client.request("initialize", {"protocolVersion": "2025-03-26", "capabilities": {}})
                stats_initial = mcp_client.repl("return k.stats();")
                self.assertGreaterEqual(stats_initial["sharedCache"]["sharedDiskHits"], 1, stats_initial)
                self.assertEqual(stats_initial["sharedCache"]["misses"], 0, stats_initial)

                # 3. Mutate via MCP OverlayTx commit -> MCP publishes updated fingerprint to shared cache,
                #    and repeated in-process hole/overlay queries hit Layer-1 memory cache!
                after_commit = mcp_client.repl(r"""
                    const tx = k.tx.begin("shared_sync");
                    tx.insertAfter(
                        "ent.pricing_rules.audit_formula_tag",
                        "@pure\npub fn lsp_mcp_shared_fn() -> i64 {\n    return 2026\n}"
                    );
                    const c = tx.commit();
                    return { committed: c.committed, stats: k.stats() };
                """)
                self.assertTrue(after_commit["committed"])
            finally:
                mcp_client.close()

            # 4. Notify LSP of the saved change and start a second MCP client to confirm zero-miss shared hit on the new revision!
            pricing_path = (self.ws / "src/pricing_rules.keel").resolve()
            lsp_send(
                {
                    "jsonrpc": "2.0",
                    "method": "textDocument/didOpen",
                    "params": {
                        "textDocument": {
                            "uri": pricing_path.as_uri(),
                            "languageId": "keel",
                            "version": 2,
                            "text": pricing_path.read_text(encoding="utf-8"),
                        }
                    },
                }
            )
            lsp_send(
                {
                    "jsonrpc": "2.0",
                    "id": 3,
                    "method": "textDocument/documentSymbol",
                    "params": {"textDocument": {"uri": pricing_path.as_uri()}},
                }
            )
            pricing_syms = lsp_recv_until_id(3)
            self.assertTrue(any("lsp_mcp_shared_fn" in json.dumps(s) for s in pricing_syms["result"]))

            mcp_client2 = ContentLengthMcpClient(self.ws, env, line_json=True)
            try:
                mcp_client2.request("initialize", {"protocolVersion": "2025-03-26", "capabilities": {}})
                st2 = mcp_client2.repl("return { hasFn: k.sym.outline('ent.pricing_rules').some(s => s.name === 'lsp_mcp_shared_fn'), stats: k.stats() };")
                self.assertTrue(st2["hasFn"])
                self.assertGreaterEqual(st2["stats"]["sharedCache"]["sharedDiskHits"], 1, st2)
                self.assertEqual(st2["stats"]["sharedCache"]["misses"], 0, st2)
            finally:
                mcp_client2.close()
        finally:
            try:
                lsp_send({"jsonrpc": "2.0", "id": 99, "method": "shutdown", "params": None})
                _ = lsp_recv_until_id(99)
                lsp_send({"jsonrpc": "2.0", "method": "exit", "params": None})
            except Exception:
                pass
            if lsp_proc.stdin:
                lsp_proc.stdin.close()
            lsp_proc.wait(timeout=5)
            if lsp_proc.stdout:
                lsp_proc.stdout.close()
            if lsp_proc.stderr:
                lsp_proc.stderr.close()


if __name__ == "__main__":
    if len(sys.argv) > 1 and Path(sys.argv[1]).is_file():
        sys.argv.pop(1)
    unittest.main()
