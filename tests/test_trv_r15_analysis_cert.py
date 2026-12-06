import unittest
from dataclasses import replace

from research.trv_formal_verif.r15_analysis_cert.cert_checker import (
    AnalysisCertificate,
    CfgEdge,
    DISARMED,
    LIVE,
    MOVED,
    OwnershipCfg,
    RULE_VERSION,
    UNINIT,
    check_ownership_certificate,
)


def _sample_branch_and_loop_cfg() -> tuple[OwnershipCfg, AnalysisCertificate]:
    # B0 (UNINIT) --init--> B1 (LIVE) --move--> B2 (MOVED) --nop--> B4 (LIVE|MOVED) --cleanup--> B5 (DISARMED)
    #                                  --nop---> B3 (LIVE)  --nop--> B4
    # Loop self-edge on B3: B3 --read--> B3 (fixed point preserved!)
    cfg = OwnershipCfg(
        cfg_id="fn_branch_loop",
        entry="B0",
        entry_state=UNINIT,
        blocks=("B0", "B1", "B2", "B3", "B4", "B5"),
        edges=(
            CfgEdge("B0", "B1", "init"),
            CfgEdge("B1", "B2", "move"),
            CfgEdge("B1", "B3", "nop"),
            CfgEdge("B3", "B3", "read"),
            CfgEdge("B2", "B4", "nop"),
            CfgEdge("B3", "B4", "nop"),
            CfgEdge("B4", "B5", "cleanup"),
        ),
    )
    cert = AnalysisCertificate(
        cfg_id=cfg.cfg_id,
        cfg_digest=cfg.digest(),
        rule_version=RULE_VERSION,
        block_states={
            "B0": UNINIT,
            "B1": LIVE,
            "B2": MOVED,
            "B3": LIVE,
            "B4": LIVE | MOVED,
            "B5": DISARMED,
        },
        checked_edges=tuple((e.src, e.dst) for e in cfg.edges),
        claimed_definitely_live_blocks=("B1", "B3"),
    )
    return cfg, cert


class TestTrvR15AnalysisCert(unittest.TestCase):
    def test_valid_certificate_accepted_with_cost_metrics(self) -> None:
        cfg, cert = _sample_branch_and_loop_cfg()
        res = check_ownership_certificate(cfg, cert)
        self.assertTrue(res["accepted"], f"unexpected errors: {res['errors']}")
        self.assertGreater(res["cert_bytes"], 0)
        self.assertEqual(res["adr_decision"], "Adopt")

    def test_all_five_negative_certificates_rejected(self) -> None:
        cfg, cert = _sample_branch_and_loop_cfg()

        # 1. LIVE|MOVED treated as definitely LIVE
        r1 = check_ownership_certificate(cfg, replace(cert, claimed_definitely_live_blocks=("B4",)))
        self.assertFalse(r1["accepted"])
        self.assertTrue(any("not_definitely_live:B4" in e for e in r1["errors"]))

        # 2. Join drops one side (B4 claims only LIVE instead of LIVE|MOVED)
        bad_states = dict(cert.block_states)
        bad_states["B4"] = LIVE
        r2 = check_ownership_certificate(cfg, replace(cert, block_states=bad_states))
        self.assertFalse(r2["accepted"])
        self.assertTrue(any("join_or_fixpoint_unsound:B2->B4" in e for e in r2["errors"]))

        # 3. Omitted CFG edge
        r3 = check_ownership_certificate(cfg, replace(cert, checked_edges=cert.checked_edges[:-1]))
        self.assertFalse(r3["accepted"])
        self.assertTrue(any("omitted_cfg_edges" in e for e in r3["errors"]))

        # 4. Wrong rule version
        r4 = check_ownership_certificate(cfg, replace(cert, rule_version="trv.own_rules.v0"))
        self.assertFalse(r4["accepted"])
        self.assertTrue(any("rule_version_mismatch" in e for e in r4["errors"]))

        # 5. Stale CFG digest
        r5 = check_ownership_certificate(cfg, replace(cert, cfg_digest="0" * 64))
        self.assertFalse(r5["accepted"])
        self.assertIn("stale_or_wrong_cfg_digest", r5["errors"])


if __name__ == "__main__":
    unittest.main()
