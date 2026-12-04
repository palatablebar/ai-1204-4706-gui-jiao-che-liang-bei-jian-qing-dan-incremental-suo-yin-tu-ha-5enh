"""Regression tests for high-priority prefix alias promotion linkage (TRAP-58).

Covers the acceptance narrative from the generation-alias promotion incident:

1. Annulment is recorded under the old canonical FIRST; a later generation that
   introduces a high-priority prefix alias promoting the canonical must keep the
   originally annulled spare unrecallable through commit + search interfaces.
2. Cross-generation substitution edges that only close into a cycle after alias
   closure normalization are rejected at commit (HTTP 422) and leave the active
   generation untouched.
3. Rolling back to the old generation invalidates the newer generation's aliases:
   old-generation search scores/results are restored exactly and high-generation
   aliases cannot cross-talk into the old catalog.
4. Annulment issued against a pre-promotion code after promotion resolves through
   the active generation closure and still enforces the tombstone.

All scenarios drive the public HTTP-style dispatcher (``/api/commit`` and
``/api/search``), matching the repository's end-to-end acceptance style.
"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from spare_bom_index.server import DepotEngineRuntime, dispatch_request

PROJECT_ROOT = Path(__file__).resolve().parents[1]
POLICY_PATH = PROJECT_ROOT / "configs" / "depot_policy.json"

OLD_CODE = "TB-BR11-02"
NEW_HIGH_CODE = "CRH380A-BR11-02"
OLD_VENDOR_ALIAS = "OLDV-CAL-02"
NEW_VENDOR_ALIAS = "KNB-CAL-1102"
PROMO_PART_ID = "SP-PROMO-1"


def _promotion_g1_payload() -> dict:
    return {
        "changeset_id": "CS-TRAP58-G1-OLD",
        "operator": "eng.old",
        "description": "旧分代：低优前缀 TB 规范图号",
        "parts": [
            {
                "part_id": PROMO_PART_ID,
                "drawing_no": f"{OLD_CODE}（旧型盘形制动夹钳单元）",
                "part_name": "旧型盘形制动夹钳",
                "spec_text": "额定夹紧力42kN 旧图号体系 密封槽公差",
                "subsystem": "制动系统",
                "vendor_aliases": [OLD_VENDOR_ALIAS],
                "attributes": {"vehicle_series": "TB380A", "subsystem_code": "BRAKE"},
            }
        ],
        "alias_pairs": [[OLD_CODE, OLD_VENDOR_ALIAS]],
    }


def _promotion_g2_payload() -> dict:
    return {
        "changeset_id": "CS-TRAP58-G2-PROMO",
        "operator": "eng.new",
        "description": "新分代：高优前缀 CRH 别名使规范图号升格",
        "parts": [
            {
                "part_id": PROMO_PART_ID,
                "drawing_no": f"{NEW_HIGH_CODE}（盘形制动夹钳单元）",
                "part_name": "盘形基础制动夹钳",
                "spec_text": "额定夹紧力42kN 带停放制动缸 高优前缀新图号",
                "subsystem": "制动系统",
                "vendor_aliases": [NEW_VENDOR_ALIAS],
                "attributes": {"vehicle_series": "CRH380A", "subsystem_code": "BRAKE"},
            }
        ],
        "alias_pairs": [[NEW_HIGH_CODE, OLD_CODE]],
    }


class TestAliasPromotionLinkage(unittest.TestCase):
    """End-to-end acceptance for alias promotion, tombstone linkage, cycle closure, rollback isolation."""

    def setUp(self) -> None:
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp_dir.name) / "trap58.sqlite3"
        self.runtime = DepotEngineRuntime(self.db_path, POLICY_PATH)

    def tearDown(self) -> None:
        self.tmp_dir.cleanup()

    def _post(self, path: str, body: dict) -> tuple[int, dict]:
        return dispatch_request(self.runtime, "POST", path, body)

    def _commit(self, payload: dict) -> tuple[int, dict]:
        return self._post("/api/commit", payload)

    def _search(self, body: dict) -> tuple[int, dict]:
        return self._post("/api/search", body)

    def _annul(self, body: dict) -> tuple[int, dict]:
        return self._post("/api/annul", body)

    def _rollback(self, body: dict) -> tuple[int, dict]:
        return self._post("/api/rollback", body)

    def _health(self) -> dict:
        status, data = dispatch_request(self.runtime, "GET", "/healthz")
        self.assertEqual(status, 200)
        return data

    def test_annul_then_promote_keeps_annulled_part_unrecallable(self) -> None:
        """先废止再升格：旧墓碑经新分代别名闭包联动，废止件在新高优图号检索中仍不可召回。"""
        st, c1 = self._commit(_promotion_g1_payload())
        self.assertEqual(st, 200, c1)
        gen1 = c1["commit"]["generation_id"]

        st, annul = self._annul(
            {
                "order_id": "ANNUL-TRAP58-FIRST",
                "issuer": "safety_guard",
                "reason": "旧图号制动夹钳废止",
                "revoked_drawings": [OLD_CODE],
            }
        )
        self.assertEqual(st, 200, annul)
        self.assertEqual(annul["annulment"]["canonical_revoked_drawings"], [OLD_CODE])

        # Baseline guard: the old code is already non-recallable before promotion.
        st, before = self._search(
            {
                "query_text": f"{OLD_CODE} 制动夹钳",
                "attributes": {"vehicle_series": "TB380A", "subsystem_code": "BRAKE"},
                "top_k": 5,
                "use_cache": False,
            }
        )
        self.assertEqual(st, 200)
        self.assertEqual(before["status_code"], "EMPTY_HIT_ALL_ANNULLED")
        self.assertEqual(before["excluded_annulled_count"], 1)
        self.assertEqual(before["hits"], [])

        # New generation promotes the canonical to the high-priority CRH code.
        st, c2 = self._commit(_promotion_g2_payload())
        self.assertEqual(st, 200, c2)
        gen2 = c2["commit"]["generation_id"]
        self.assertNotEqual(gen1, gen2)

        # Per-generation closures are persisted and bound to their own canonical election.
        closure_g1 = self.runtime.store.get_generation_alias_map(gen1)
        closure_g2 = self.runtime.store.get_generation_alias_map(gen2)
        self.assertIsNotNone(closure_g1)
        self.assertIsNotNone(closure_g2)
        self.assertEqual(closure_g1[OLD_CODE], OLD_CODE)
        self.assertEqual(closure_g2[OLD_CODE], NEW_HIGH_CODE)
        self.assertEqual(closure_g2[NEW_HIGH_CODE], NEW_HIGH_CODE)

        # Acceptance query through the search interface using the NEW high-priority code.
        st, after_new = self._search(
            {
                "query_text": f"{NEW_HIGH_CODE} 盘形制动夹钳",
                "attributes": {"vehicle_series": "CRH380A", "subsystem_code": "BRAKE"},
                "top_k": 5,
                "use_cache": False,
            }
        )
        self.assertEqual(st, 200, after_new)
        self.assertEqual(after_new["generation_id"], gen2)
        self.assertEqual(after_new["excluded_annulled_count"], 1)
        self.assertEqual(after_new["hits"], [])
        self.assertEqual(after_new["status_code"], "EMPTY_HIT_ALL_ANNULLED")

        # Querying the old code on the promoted generation must not resurrect it either.
        st, after_old = self._search(
            {
                "query_text": f"{OLD_CODE} 制动夹钳",
                "attributes": {"subsystem_code": "BRAKE"},
                "top_k": 5,
                "use_cache": False,
            }
        )
        self.assertEqual(st, 200)
        self.assertFalse(any(h["part_id"] == PROMO_PART_ID for h in after_old["hits"]))
        self.assertGreaterEqual(after_old["excluded_annulled_count"], 1)

        # Warm cache path must serve the same zero-leak result and never reintroduce the part.
        cache_body = {
            "query_text": f"{NEW_HIGH_CODE} 盘形制动夹钳",
            "attributes": {"vehicle_series": "CRH380A", "subsystem_code": "BRAKE"},
            "top_k": 5,
        }
        st, warm1 = self._search(cache_body)
        self.assertEqual(st, 200)
        self.assertEqual(warm1["cache_status"], "MISS")
        self.assertEqual(warm1["hits"], [])
        st, warm2 = self._search(cache_body)
        self.assertEqual(st, 200)
        self.assertEqual(warm2["cache_status"], "HIT")
        self.assertEqual(warm2["hits"], [])

    def test_alias_normalized_cross_generation_cycle_is_rejected_422(self) -> None:
        """跨代替代边经别名归一闭合出环时，提交接口必须 422 拦截且不切换激活世代。"""
        g1_payload = {
            "changeset_id": "CS-TRAP58-CYC-G1",
            "parts": [
                {
                    "part_id": "SP-CYC-A",
                    "drawing_no": "TB-BR01-A",
                    "part_name": "跨代环A件",
                    "spec_text": "环检测场景 A",
                    "subsystem": "制动系统",
                    "attributes": {"subsystem_code": "BRAKE"},
                },
                {
                    "part_id": "SP-CYC-B",
                    "drawing_no": "TB-BR01-B",
                    "part_name": "跨代环B件",
                    "spec_text": "环检测场景 B",
                    "subsystem": "制动系统",
                    "attributes": {"subsystem_code": "BRAKE"},
                },
            ],
            "substitutions": [
                {"source_drawing": "TB-BR01-A", "replacement_drawing": "TB-BR01-B", "reason": "父代边 A->B"}
            ],
        }
        st, c1 = self._commit(g1_payload)
        self.assertEqual(st, 200, c1)
        gen1 = c1["commit"]["generation_id"]
        self.assertEqual(self._health()["lock_version"], 1)

        g2_payload = {
            "changeset_id": "CS-TRAP58-CYC-G2-ALIAS",
            "parts": [
                {
                    "part_id": "SP-CYC-A",
                    "drawing_no": "CRH380A-BR01-A",
                    "part_name": "跨代环A件新高优图号",
                    "spec_text": "环检测场景 A 升格",
                    "subsystem": "制动系统",
                    "attributes": {"subsystem_code": "BRAKE"},
                },
                {
                    "part_id": "SP-CYC-B",
                    "drawing_no": "CRH380A-BR01-B",
                    "part_name": "跨代环B件新高优图号",
                    "spec_text": "环检测场景 B 升格",
                    "subsystem": "制动系统",
                    "attributes": {"subsystem_code": "BRAKE"},
                },
            ],
            "alias_pairs": [
                ["CRH380A-BR01-A", "TB-BR01-A"],
                ["CRH380A-BR01-B", "TB-BR01-B"],
            ],
            # Raw graph looks acyclic (parent TB-A->TB-B, delta TB-B->TB-A uses old codes);
            # after alias closure both endpoints fold to CRH identities and close a cycle.
            "substitutions": [
                {"source_drawing": "TB-BR01-B", "replacement_drawing": "TB-BR01-A", "reason": "别名归一后闭合回边"}
            ],
        }
        st, rejected = self._commit(g2_payload)
        self.assertEqual(st, 422, rejected)
        self.assertEqual(rejected["error"], "SUBSTITUTION_CYCLE_DETECTED")
        self.assertGreaterEqual(len(rejected["cycle_paths"]), 1)
        normalized_path = rejected["cycle_paths"][0]
        self.assertIn("CRH380A-BR01-A", normalized_path)
        self.assertIn("CRH380A-BR01-B", normalized_path)
        self.assertEqual(
            tuple(normalized_path),
            ("CRH380A-BR01-A", "CRH380A-BR01-B", "CRH380A-BR01-A"),
        )

        # Rejection must be atomic: active pointer and lock version stay on G1.
        health = self._health()
        self.assertEqual(health["active_generation_id"], gen1)
        self.assertEqual(health["lock_version"], 1)
        st, gens = dispatch_request(self.runtime, "GET", "/api/generations")
        self.assertEqual(st, 200)
        self.assertEqual([g["generation_id"] for g in gens["generations"]], [gen1])

        # The public check_substitutions facade applies the same alias normalization.
        from spare_bom_index.generation_lock import SubstitutionEdge

        check = self.runtime.generation_lock.check_substitutions(
            [SubstitutionEdge("CRH380A-BR01-B", "CRH380A-BR01-A", "back")],
            include_active_edges=True,
            alias_map={
                "TB-BR01-A": "CRH380A-BR01-A",
                "TB-BR01-B": "CRH380A-BR01-B",
                "CRH380A-BR01-A": "CRH380A-BR01-A",
                "CRH380A-BR01-B": "CRH380A-BR01-B",
            },
        )
        self.assertFalse(check.acyclic)

    def test_rollback_to_old_generation_invalidates_high_generation_aliases(self) -> None:
        """回退旧分代后，高代别名失效且旧检索结果与回退前严格一致，不发生别名串扰。"""
        g1_payload = {
            "changeset_id": "CS-TRAP58-RB-G1",
            "parts": [
                {
                    "part_id": "SP-OK-OLD",
                    "drawing_no": "TB-QX77-01",
                    "part_name": "旧代独立备件",
                    "spec_text": "完全不同的规格文字 qx77 旧体系",
                    "subsystem": "转向架系统",
                    "vendor_aliases": ["OLDQX-77"],
                    "attributes": {"vehicle_series": "TB777", "subsystem_code": "BOGIE"},
                }
            ],
            "alias_pairs": [["TB-QX77-01", "OLDQX-77"]],
        }
        st, c1 = self._commit(g1_payload)
        self.assertEqual(st, 200, c1)
        gen1 = c1["commit"]["generation_id"]

        old_query = {
            "query_text": "TB-QX77-01",
            "attributes": {"vehicle_series": "TB777", "subsystem_code": "BOGIE"},
            "top_k": 5,
            "use_cache": False,
        }
        st, before = self._search(old_query)
        self.assertEqual(st, 200)
        self.assertEqual(before["hits"][0]["part_id"], "SP-OK-OLD")
        self.assertEqual(before["hits"][0]["canonical_drawing_code"], "TB-QX77-01")
        before_hit = before["hits"][0]

        # New generation introduces a high-priority alias bridged to the old code.
        g2_payload = {
            "changeset_id": "CS-TRAP58-RB-G2-HIGH-ALIAS",
            "parts": [
                {
                    "part_id": "SP-OK-OLD",
                    "drawing_no": "TB-QX77-01",
                    "part_name": "旧代独立备件",
                    "spec_text": "完全不同的规格文字 qx77 旧体系",
                    "subsystem": "转向架系统",
                    "attributes": {"vehicle_series": "TB777", "subsystem_code": "BOGIE"},
                }
            ],
            "alias_pairs": [["CRH380A-ZZ99-02", "TB-QX77-01"]],
        }
        st, c2 = self._commit(g2_payload)
        self.assertEqual(st, 200, c2)
        gen2 = c2["commit"]["generation_id"]

        # While G2 is active the high alias resolves to the promoted identity and finds the part.
        st, on_g2 = self._search(
            {"query_text": "CRH380A-ZZ99-02", "top_k": 5, "use_cache": False}
        )
        self.assertEqual(st, 200)
        self.assertIn("SP-OK-OLD", [h["part_id"] for h in on_g2["hits"]])
        self.assertEqual(on_g2["hits"][0]["canonical_drawing_code"], "CRH380A-ZZ99-02")

        # Roll the active pointer back to G1.
        st, rb = self._rollback({"target_generation_id": gen1})
        self.assertEqual(st, 200, rb)
        self.assertEqual(rb["rollback"]["target_generation_id"], gen1)
        self.assertEqual(self._health()["active_generation_id"], gen1)

        # The G1 closure never contained the G2 high-priority alias; the G2 closure did.
        closure_g1 = self.runtime.store.get_generation_alias_map(gen1)
        closure_g2 = self.runtime.store.get_generation_alias_map(gen2)
        self.assertNotIn("CRH380A-ZZ99-02", closure_g1)
        self.assertEqual(closure_g1["TB-QX77-01"], "TB-QX77-01")
        self.assertEqual(closure_g2["TB-QX77-01"], "CRH380A-ZZ99-02")
        # Strict closure-only resolution must not fall back to the contaminated global table.
        self.assertEqual(
            self.runtime.normalizer.resolve_through_closure("CRH380A-ZZ99-02", closure_g1),
            "CRH380A-ZZ99-02",
        )
        self.assertEqual(
            self.runtime.normalizer.resolve_through_closure("TB-QX77-01", closure_g1),
            "TB-QX77-01",
        )
        self.assertEqual(
            self.runtime.normalizer.resolve_through_closure("TB-QX77-01", closure_g2),
            "CRH380A-ZZ99-02",
        )

        # Old-generation search is restored exactly (alias-driven prefix feature included).
        st, after_rb = self._search(old_query)
        self.assertEqual(st, 200)
        self.assertEqual(after_rb["generation_id"], gen1)
        after_hit = after_rb["hits"][0]
        self.assertEqual(after_hit["part_id"], "SP-OK-OLD")
        self.assertEqual(after_hit["canonical_drawing_code"], "TB-QX77-01")
        for field in ("bm25f_score", "attribute_cosine", "fused_score", "posterior_prob"):
            self.assertAlmostEqual(before_hit[field], after_hit[field], places=9, msg=field)

        # The high-generation alias must not cross-talk into the rolled-back catalog.
        st, high_after_rb = self._search(
            {"query_text": "CRH380A-ZZ99-02", "top_k": 5, "use_cache": False}
        )
        self.assertEqual(st, 200)
        self.assertNotIn("SP-OK-OLD", [h["part_id"] for h in high_after_rb["hits"]])

        # Cached old-query search after rollback is freshly recomputed and stays on G1 codes.
        cache_query = dict(old_query, use_cache=True)
        st, cached1 = self._search(cache_query)
        self.assertEqual(st, 200)
        self.assertEqual(cached1["cache_status"], "MISS")
        st, cached2 = self._search(cache_query)
        self.assertEqual(st, 200)
        self.assertEqual(cached2["cache_status"], "HIT")
        self.assertEqual(cached2["hits"][0]["canonical_drawing_code"], "TB-QX77-01")

    def test_annulment_after_promotion_via_old_code_resolves_through_active_closure(self) -> None:
        """升格后再废止（用旧图号下单）：废止解析走激活世代闭包，新规范图号同样被过滤。"""
        st, c1 = self._commit(_promotion_g1_payload())
        self.assertEqual(st, 200, c1)
        gen1 = c1["commit"]["generation_id"]
        st, c2 = self._commit(_promotion_g2_payload())
        self.assertEqual(st, 200, c2)
        gen2 = c2["commit"]["generation_id"]
        self.assertNotEqual(gen1, gen2)

        st, annul = self._annul(
            {
                "order_id": "ANNUL-TRAP58-AFTER-PROMO",
                "issuer": "safety_guard",
                "reason": "升格后按旧图号下达废止",
                "revoked_drawings": [OLD_CODE],
            }
        )
        self.assertEqual(st, 200, annul)
        self.assertEqual(
            annul["annulment"]["canonical_revoked_drawings"], [NEW_HIGH_CODE]
        )

        st, resp = self._search(
            {
                "query_text": f"{NEW_HIGH_CODE} 盘形制动夹钳",
                "attributes": {"vehicle_series": "CRH380A", "subsystem_code": "BRAKE"},
                "top_k": 5,
                "use_cache": False,
            }
        )
        self.assertEqual(st, 200)
        self.assertEqual(resp["status_code"], "EMPTY_HIT_ALL_ANNULLED")
        self.assertEqual(resp["excluded_annulled_count"], 1)
        self.assertEqual(resp["hits"], [])


class TestAliasClosurePrimitives(unittest.TestCase):
    """Direct checks for the precomputed closure grouping used by search and cycle guard."""

    def setUp(self) -> None:
        self.tmp_dir = tempfile.TemporaryDirectory()

    def tearDown(self) -> None:
        self.tmp_dir.cleanup()

    def test_closure_expands_chain_and_promoted_group(self) -> None:
        runtime = DepotEngineRuntime(Path(self.tmp_dir.name) / "closure.sqlite3", POLICY_PATH)
        closure = runtime.normalizer.build_alias_closure(
            {
                "TB-BR11-02": "CRH380A-BR11-02",
                "OLDV-CAL-02": "CRH380A-BR11-02",
                "CRH380A-BR11-02": "CRH380A-BR11-02",
            }
        )
        self.assertEqual(closure.resolve("tb-br11-02"), "CRH380A-BR11-02")
        group = closure.expand_codes(["TB-BR11-02"])
        self.assertEqual(
            group,
            frozenset({"TB-BR11-02", "OLDV-CAL-02", "CRH380A-BR11-02"}),
        )
        # A tombstone seed absent from the closure still expands to itself.
        self.assertEqual(closure.expand_codes(["TB-UNKNOWN"]), frozenset({"TB-UNKNOWN"}))


if __name__ == "__main__":
    unittest.main()
