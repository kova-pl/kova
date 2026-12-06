import unittest

from tools.fv_verify.cpa_cfg_checker import (
    CPA_CERT_RULE_V1,
    DISARMED,
    LIVE,
    MOVED,
    UNINIT,
    ActualCfg,
    CfgOwnershipCertificate,
    verify_cfg_certificate,
)


class TestCpaC4CfgCertChecker(unittest.TestCase):
    def setUp(self) -> None:
        self.loop_cfg = ActualCfg(
            fn_symbol="demo_loop_resource",
            entry_block="B0",
            entry_state=UNINIT,
            blocks=("B0", "B1", "B2", "B3"),
            edges=(
                ("B0", "B1", "init"),
                ("B1", "B2", "read"),
                ("B2", "B1", "read"),
                ("B2", "B3", "cleanup"),
            ),
            has_loop=True,
            use_sites=("B1",),
        )

    def test_rejects_mask_outside_ownership_lattice(self) -> None:
        cert = CfgOwnershipCertificate(
            self.loop_cfg.fn_symbol,
            self.loop_cfg.digest(),
            CPA_CERT_RULE_V1,
            {"B0": UNINIT, "B1": LIVE, "B2": LIVE, "B3": -1},
        )
        self.assertEqual(verify_cfg_certificate(self.loop_cfg, cert)["error_code"], "CPA_CERT_INVALID_MASK")

    def test_valid_loop_postfixpoint_and_six_attack_classes(self) -> None:
        valid = CfgOwnershipCertificate(
            fn_symbol="demo_loop_resource",
            cfg_digest=self.loop_cfg.digest(),
            rule_version=CPA_CERT_RULE_V1,
            block_in_masks={"B0": UNINIT, "B1": LIVE, "B2": LIVE, "B3": DISARMED},
        )
        res = verify_cfg_certificate(self.loop_cfg, valid)
        self.assertTrue(res["accepted"])
        self.assertTrue(res["authorizes_optimization"])

        r1 = verify_cfg_certificate(
            self.loop_cfg,
            CfgOwnershipCertificate("demo_loop_resource", self.loop_cfg.digest(), CPA_CERT_RULE_V1, {"B0": UNINIT, "B1": LIVE, "B2": LIVE}),
        )
        self.assertFalse(r1["accepted"])

        r2 = verify_cfg_certificate(
            self.loop_cfg,
            CfgOwnershipCertificate("demo_loop_resource", "00" * 32, CPA_CERT_RULE_V1, valid.block_in_masks),
        )
        self.assertEqual(r2["error_code"], "CPA_CERT_DIGEST_MISMATCH")

        r3 = verify_cfg_certificate(
            self.loop_cfg,
            CfgOwnershipCertificate("demo_loop_resource", self.loop_cfg.digest(), "v0", valid.block_in_masks),
        )
        self.assertEqual(r3["error_code"], "CPA_CERT_RULE_VERSION_MISMATCH")

        r4 = verify_cfg_certificate(
            self.loop_cfg,
            CfgOwnershipCertificate("demo_loop_resource", self.loop_cfg.digest(), CPA_CERT_RULE_V1, valid.block_in_masks, is_bounded_unroll_only=True),
        )
        self.assertEqual(r4["error_code"], "CPA_CERT_BOUNDED_UNROLL_ON_LOOP")

        bad_loop = ActualCfg(
            fn_symbol="bad_loop",
            entry_block="B0",
            entry_state=UNINIT,
            blocks=("B0", "B1", "B2"),
            edges=(("B0", "B1", "init"), ("B1", "B2", "move"), ("B2", "B1", "read")),
            has_loop=True,
            use_sites=("B1",),
        )
        r5 = verify_cfg_certificate(
            bad_loop,
            CfgOwnershipCertificate("bad_loop", bad_loop.digest(), CPA_CERT_RULE_V1, {"B0": UNINIT, "B1": LIVE, "B2": MOVED}),
        )
        self.assertEqual(r5["error_code"], "CPA_CERT_EDGE_POST_FIXPOINT_FAIL")

        r6 = verify_cfg_certificate(
            bad_loop,
            CfgOwnershipCertificate("bad_loop", bad_loop.digest(), CPA_CERT_RULE_V1, {"B0": UNINIT, "B1": LIVE | MOVED, "B2": MOVED}),
        )
        self.assertEqual(r6["error_code"], "CPA_CERT_UNSAFE_ALLOW_SITE")


if __name__ == "__main__":
    unittest.main()
