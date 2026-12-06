"""M8 多税号冲突命中与局部点名废止答复口径裁定测试。

覆盖：
- M5 收窄后的跨口岸同系时段规则、已废止再废拒绝、延展过期重算守卫；
- 点名参考扫描的条款角色识别；
- M8 六种答复口径的确定性分支（决定性差异披露 / 势均转复核 / 口岸并行 /
  局部废止延续照答 / 税号迁移转复核 / 重算拒绝 / 并发废止隔离）；
- M7 入口端到端交出签名答复单（含 ESCALATE / RECOMPUTE_REJECTED 新状态）与 JSON 往返；
- conflict-caliber CLI 子命令与 HTTP 诊断路由。
"""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from tariff_rag_engine.abolish_chain_resolver.contracts import (
    RecomputeRejectedError,
    RulingAlreadyAbolishedError,
    StaleRulingVersionError,
)
from tariff_rag_engine.api import TariffApiRouter, dispatch
from tariff_rag_engine.conflict_adjudication.contracts import ConflictCaliber
from tariff_rag_engine.conflict_adjudication.fixture_hits import make_synthetic_hit
from tariff_rag_engine.conflict_adjudication.named_reference_scanner import scan_named_references
from tariff_rag_engine.customs_rag_ledger.service import CustomsRagLedgerService
from tariff_rag_engine.ruling_hybrid_matcher.contracts import HybridSearchResponse

PROJECT_ROOT = Path(__file__).resolve().parents[1]
SAMPLE_DIR = PROJECT_ROOT / "sample_data"
SCENARIO_DOC = json.loads(
    (SAMPLE_DIR / "conflict_adjudication_scenarios.json").read_text(encoding="utf-8")
)


class TestCrossPortSeriesAndRecomputeGuards(unittest.TestCase):
    """INV-03 收窄：不同口岸同系不视作时段冲突；已废止再废/延展过期拒绝重算。"""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.service = CustomsRagLedgerService(db_path=Path(self._tmp.name) / "m8.sqlite3")
        self.service.seed_from_sample_dir(SAMPLE_DIR)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _record(self, **overrides):
        base = {
            "ruling_id": "T-XP-001",
            "ruling_family_key": "FAM-XP-SERIES",
            "hs_code": "8413.7090",
            "title": "跨口岸同系测试",
            "port_scope": "SH-2200",
            "allowed_broker_firms": [],
            "effective_from": "2026-01-01T00:00:00Z",
            "effective_until": "2029-01-01T00:00:00Z",
            "status": "ACTIVE",
            "version": 1,
            "raw_text": "【归类决定】税则号列 8413.7090。",
        }
        base.update(overrides)
        return base

    def test_different_port_same_series_overlapping_windows_allowed(self) -> None:
        self.service.chain.register_ruling(self._record())
        # 深圳口岸同系裁定，生效窗完全重叠 -> 不得判为时段冲突
        sz = self._record(
            ruling_id="T-XP-002",
            port_scope="SZ-5300",
            allowed_broker_firms=["BRK-SZ-YANTIAN"],
        )
        rec_sz = self.service.chain.register_ruling(sz)
        self.assertEqual(rec_sz.port_scope, "SZ-5300")
        self.assertIsNotNone(self.service.chain.get_ruling("T-XP-002"))

    def test_same_port_same_series_overlap_still_blocked(self) -> None:
        from tariff_rag_engine.abolish_chain_resolver.contracts import EffectiveWindowOverlapError

        self.service.chain.register_ruling(self._record())
        dup = self._record(
            ruling_id="T-XP-003",
            effective_from="2026-03-01T00:00:00Z",
            effective_until="2027-03-01T00:00:00Z",
        )
        with self.assertRaises(EffectiveWindowOverlapError) as ctx:
            self.service.chain.register_ruling(dup)
        self.assertEqual(ctx.exception.conflict_ruling_id, "T-XP-001")

    def test_global_same_family_overlap_still_blocked(self) -> None:
        from tariff_rag_engine.abolish_chain_resolver.contracts import EffectiveWindowOverlapError

        self.service.chain.register_ruling(self._record(port_scope="GLOBAL"))
        with self.assertRaises(EffectiveWindowOverlapError):
            self.service.chain.register_ruling(
                self._record(ruling_id="T-XP-004", port_scope="GLOBAL")
            )

    def test_reabolish_already_abolished_with_correct_version_rejected(self) -> None:
        # 样例 GACC-2023-0101 为 version=2 的已废止裁定
        rec = self.service.chain.get_ruling("GACC-2023-0101")
        self.assertEqual(rec.version, 2)
        with self.assertRaises(RulingAlreadyAbolishedError) as ctx:
            self.service.chain.abolish_ruling(
                "GACC-2023-0101",
                expected_version=2,
                abolished_at="2026-05-01T00:00:00Z",
            )
        self.assertEqual(ctx.exception.ruling_id, "GACC-2023-0101")
        # 拒绝后状态与版本保持不变
        persisted = self.service.chain.get_ruling("GACC-2023-0101")
        self.assertEqual(persisted.version, 2)
        self.assertEqual(persisted.status.value, "ABOLISHED")

    def test_stale_version_takes_precedence_over_reabolish_guard(self) -> None:
        with self.assertRaises(StaleRulingVersionError):
            self.service.chain.abolish_ruling(
                "GACC-2023-0101",
                expected_version=99,
                abolished_at="2026-05-01T00:00:00Z",
            )

    def test_recompute_guard_accepts_active_and_rejects_dead_windows(self) -> None:
        expext = next(
            r for r in SCENARIO_DOC["fixture_rulings"] if r["ruling_id"] == "GACC-2026-EXPEXT"
        )
        self.service.chain.register_ruling(expext)
        # 生效裁定允许重算
        active = self.service.chain.assert_recompute_allowed(
            "GACC-2025-0201", "2026-05-15T10:00:00Z"
        )
        self.assertEqual(active.ruling_id, "GACC-2025-0201")
        # 已废止裁定
        with self.assertRaises(RecomputeRejectedError) as ctx:
            self.service.chain.assert_recompute_allowed(
                "GACC-2023-0101", "2026-05-15T10:00:00Z"
            )
        self.assertEqual(ctx.exception.reason_code, "RULING_ALREADY_ABOLISHED")
        # 延展窗口过期（status 仍 ACTIVE、无 abolished_at）
        with self.assertRaises(RecomputeRejectedError) as ctx2:
            self.service.chain.assert_recompute_allowed(
                "GACC-2026-EXPEXT", "2026-05-15T10:00:00Z"
            )
        self.assertEqual(ctx2.exception.reason_code, "EXTENSION_WINDOW_EXPIRED")


class TestNamedReferenceScanner(unittest.TestCase):
    def test_extracts_ruling_ids_and_fullwidth_hs_with_roles(self) -> None:
        text = (
            "【归类决定】归入税则号列 ８５４１．５９００，同时废止 GACC-2023-0101。"
            "【依据条款】本裁定参照 GACC-2024-PAREF 的口径作出。"
        )
        refs = scan_named_references(text, "RULING_TEXT:X")
        by_id = {r.reference_id: r for r in refs}
        self.assertIn("8541.5900", by_id)
        self.assertIn("GACC-2023-0101", by_id)
        self.assertIn("GACC-2024-PAREF", by_id)
        self.assertEqual(by_id["GACC-2023-0101"].role, "REPEAL_CHAIN")
        self.assertEqual(by_id["GACC-2024-PAREF"].role, "OPERATIVE_BASIS")
        # 自身归类决定中的税号按中性链语境处理
        self.assertEqual(by_id["8541.5900"].role, "REPEAL_CHAIN")

    def test_explicit_ruling_ids_forced_operative(self) -> None:
        from tariff_rag_engine.conflict_adjudication.named_reference_scanner import scan_sources

        refs = scan_sources(
            query_text="历史口径参考 GACC-2024-OLD 还能用吗",
            ruling_texts={},
            explicit_ruling_ids=("GACC-2024-OLD",),
        )
        target = next(r for r in refs if r.reference_id == "GACC-2024-OLD")
        self.assertEqual(target.role, "OPERATIVE_BASIS")
        self.assertIn("EXPLICIT_REQUEST", target.source)


class TestConflictAdjudicationBranches(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.service = CustomsRagLedgerService(db_path=Path(self._tmp.name) / "m8b.sqlite3")
        self.service.seed_from_sample_dir(SAMPLE_DIR)
        for raw in SCENARIO_DOC["fixture_rulings"]:
            self.service.chain.register_ruling(raw)
        self.adj = self.service.conflict_adjudicator
        self.ts = "2026-05-15T10:00:00Z"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _hit(self, rid: str, **kw):
        rec = self.service.chain.get_ruling(rid)
        return make_synthetic_hit(rec, **kw)

    def test_decisive_multi_hs_conflict_discloses_primary(self) -> None:
        hits = (
            self._hit("GACC-2026-CFDEC1", hit_rank=1, lexical_rank=1, semantic_rank=1,
                      lexical_score=22.0, semantic_score=0.62, term_overlap_ratio=0.66),
            self._hit("GACC-2026-CFDEC2", hit_rank=2, lexical_rank=2, semantic_rank=2,
                      lexical_score=6.5, semantic_score=0.3, term_overlap_ratio=0.30),
        )
        verdict = self.adj.adjudicate(
            query_ts=self.ts, customs_district="GLOBAL", hits=hits,
            query_text=SCENARIO_DOC["scenarios"]["multi_hs_conflict_decisive"]["query_text"],
        )
        self.assertEqual(verdict.caliber, ConflictCaliber.ANSWER_WITH_DIFFERENCE_DISCLOSURE)
        self.assertEqual(verdict.decision_status, "GROUNDED_ANSWER")
        self.assertEqual(verdict.resolved_hs_code, "8543.7099")
        self.assertEqual(verdict.primary_ruling_id, "GACC-2026-CFDEC1")
        self.assertIn("MULTI_HS_CODE_CONFLICT", verdict.conflict_type_codes)
        self.assertTrue(any("8504.4099" in note for note in verdict.difference_notes))
        self.assertEqual(
            {c.applicability for c in verdict.candidates},
            {"PRIMARY", "COMPETITIVE_CONFLICT"},
        )

    def test_tie_multi_hs_conflict_escalates_to_review(self) -> None:
        hits = (
            self._hit("GACC-2026-CFTIE1", hit_rank=1, lexical_rank=1, semantic_rank=2,
                      lexical_score=12.0, semantic_score=0.42, term_overlap_ratio=0.5),
            self._hit("GACC-2026-CFTIE2", hit_rank=2, lexical_rank=2, semantic_rank=1,
                      lexical_score=11.8, semantic_score=0.44, term_overlap_ratio=0.5),
        )
        verdict = self.adj.adjudicate(
            query_ts=self.ts, customs_district="GLOBAL", hits=hits,
            query_text=SCENARIO_DOC["scenarios"]["multi_hs_conflict_tie"]["query_text"],
        )
        self.assertEqual(verdict.caliber, ConflictCaliber.ESCALATE_CUSTOMS_REVIEW)
        self.assertEqual(verdict.decision_status, "ESCALATE_CUSTOMS_REVIEW")
        self.assertIsNone(verdict.resolved_hs_code)
        self.assertIsNone(verdict.primary_ruling_id)
        self.assertIn("MULTI_HS_CONFLICT_NEAR_TIE", verdict.escalation_reason)
        self.assertEqual(verdict.review_handoff["handoff_type"], "CUSTOMS_CLASSIFICATION_REVIEW")
        self.assertGreaterEqual(len(verdict.review_handoff["review_checklist"]), 4)

    def test_cross_port_same_series_is_port_parallel_not_conflict(self) -> None:
        hits = (
            self._hit("SH2200-2026-CPS01", hit_rank=1, lexical_rank=1, semantic_rank=1,
                      lexical_score=16.0, term_overlap_ratio=0.6),
            self._hit("SZ5300-2026-CPS02", hit_rank=2, lexical_rank=2, semantic_rank=2,
                      lexical_score=15.0, term_overlap_ratio=0.58),
        )
        verdict = self.adj.adjudicate(
            query_ts=self.ts, customs_district="SH-2200", hits=hits,
            query_text="化工离心泵 不锈钢叶轮",
        )
        self.assertEqual(verdict.caliber, ConflictCaliber.ANSWER_WITH_PORT_PARALLEL_NOTE)
        self.assertIn("CROSS_PORT_SAME_SERIES", verdict.conflict_type_codes)
        self.assertEqual(
            {c.applicability for c in verdict.candidates}, {"PRIMARY", "PORT_PARALLEL"}
        )
        self.assertTrue(any("SH-2200" in note and "SZ-5300" in note for note in verdict.difference_notes))

    def test_partial_abolition_with_classification_shift_escalates(self) -> None:
        rec = self.service.chain.get_ruling("GACC-2026-PASHIFT")
        hit = make_synthetic_hit(rec, hit_rank=1, term_overlap_ratio=0.5)
        verdict = self.adj.adjudicate(
            query_ts=self.ts, customs_district="GLOBAL", hits=(hit,),
            query_text=rec.raw_text,
        )
        self.assertEqual(verdict.caliber, ConflictCaliber.ESCALATE_CUSTOMS_REVIEW)
        issue = next(i for i in verdict.named_reference_issues if i.reference_id == "GACC-2024-PSREF")
        self.assertEqual(issue.action, "ESCALATE_OPERATIVE_SHIFT")
        self.assertEqual(issue.successor_ruling_id, "GACC-2026-PSSUCC")
        self.assertTrue(issue.classification_shift)
        self.assertEqual(issue.successor_hs_code, "8421.3910")

    def test_partial_abolition_continued_answers_with_notice(self) -> None:
        rec = self.service.chain.get_ruling("GACC-2026-PAMAIN")
        hit = make_synthetic_hit(rec, hit_rank=1, term_overlap_ratio=0.6)
        verdict = self.adj.adjudicate(
            query_ts=self.ts, customs_district="SH-2200", hits=(hit,),
            query_text=rec.raw_text,
            referenced_ruling_ids=("GACC-2024-PAREF",),
        )
        self.assertEqual(verdict.caliber, ConflictCaliber.ANSWER_WITH_PARTIAL_ABOLITION_NOTICE)
        self.assertEqual(verdict.decision_status, "GROUNDED_ANSWER")
        self.assertEqual(verdict.resolved_hs_code, "8421.3990")
        issue = next(i for i in verdict.named_reference_issues if i.reference_id == "GACC-2024-PAREF")
        self.assertEqual(issue.action, "EXCLUDED_FROM_BASIS")
        self.assertEqual(issue.successor_ruling_id, "GACC-2026-PAREF2")
        self.assertFalse(issue.classification_shift)

    def test_recompute_targets_rejected(self) -> None:
        verdict = self.adj.adjudicate(
            query_ts=self.ts, customs_district="SH-2200", hits=(),
            recompute_target_ruling_ids=("GACC-2023-0101", "GACC-2026-EXPEXT"),
        )
        self.assertEqual(verdict.caliber, ConflictCaliber.RECOMPUTE_REJECTED)
        self.assertEqual(verdict.decision_status, "RECOMPUTE_REJECTED")
        codes = {t["reason_code"] for t in verdict.review_handoff["rejected_targets"]}
        self.assertEqual(codes, {"RULING_ALREADY_ABOLISHED", "EXTENSION_WINDOW_EXPIRED"})

    def test_concurrent_abolition_events_audited_and_isolated(self) -> None:
        events = SCENARIO_DOC["scenarios"]["concurrent_abolition_batch"]["events"]
        hits = (
            self._hit("GACC-2026-CONCA", hit_rank=1, lexical_rank=1, semantic_rank=2,
                      lexical_score=12.0, term_overlap_ratio=0.5),
            self._hit("GACC-2026-CONCB", hit_rank=2, lexical_rank=2, semantic_rank=1,
                      lexical_score=11.8, term_overlap_ratio=0.5),
        )
        before = self.adj.adjudicate(
            query_ts="2026-05-15T10:00:00Z", customs_district="GLOBAL", hits=hits,
            concurrent_abolition_events=events,
        )
        self.assertEqual(before.concurrent_abolitions_excluded, 2)
        self.assertTrue(
            all(e.disposition == "EXCLUDED_FUTURE_AT_QUERY" for e in before.abolition_event_audit)
        )
        # 事件落账并到达事后时点后，审计转为快照反映
        for evt in events:
            self.service.chain.abolish_ruling(
                evt["target_ruling_id"], expected_version=1, abolished_at=evt["abolished_at"]
            )
        after = self.adj.adjudicate(
            query_ts="2026-07-01T10:00:00Z", customs_district="GLOBAL", hits=hits,
            concurrent_abolition_events=events,
        )
        self.assertTrue(
            all(e.disposition == "REFLECTED_IN_SNAPSHOT" for e in after.abolition_event_audit)
        )


class TestM7EntryProducesAdjudicatedSlip(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmp.name) / "m7.sqlite3"
        self.service = CustomsRagLedgerService(db_path=self.db_path)
        self.service.seed_from_sample_dir(SAMPLE_DIR)
        for raw in SCENARIO_DOC["fixture_rulings"]:
            self.service.chain.register_ruling(raw)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_normal_igbt_consult_stays_direct_with_adjudication_block_and_signature(self) -> None:
        consults = json.loads(
            (SAMPLE_DIR / "broker_consultations.json").read_text(encoding="utf-8")
        )["consultations"]
        slip = self.service.consult_and_record(consults[0])
        self.assertEqual(slip.decision_status, "GROUNDED_ANSWER")
        self.assertEqual(slip.reply_caliber, "DIRECT_ANSWER")
        self.assertEqual(slip.resolved_hs_code, "8541.5900")
        adj = slip.conflict_adjudication
        self.assertEqual(adj["caliber"], "DIRECT_ANSWER")
        self.assertTrue(adj["snapshot_digest"])
        self.assertEqual(adj["policy_version"], "conflict-caliber-v1")
        # 废止链旧节点只作留痕，绝不进入已核验引用
        self.assertTrue(all(c["cited_ruling_id"] != "GACC-2023-0101" for c in slip.verified_citations))
        self.assertTrue(self.service.verify_slip_integrity(slip.reply_id))
        loaded = self.service.get_reply_slip(slip.reply_id)
        self.assertEqual(loaded.reply_caliber, "DIRECT_ANSWER")
        self.assertEqual(loaded.conflict_adjudication["caliber"], "DIRECT_ANSWER")
        self.assertTrue(self.service.verify_slip_integrity(slip.reply_id))

    def test_tie_conflict_override_persists_escalation_slip(self) -> None:
        tie = SCENARIO_DOC["scenarios"]["multi_hs_conflict_tie"]
        hits = (
            make_synthetic_hit(
                self.service.chain.get_ruling("GACC-2026-CFTIE1"),
                hit_rank=1, lexical_rank=1, semantic_rank=2,
                lexical_score=12.0, semantic_score=0.42, term_overlap_ratio=0.5,
            ),
            make_synthetic_hit(
                self.service.chain.get_ruling("GACC-2026-CFTIE2"),
                hit_rank=2, lexical_rank=2, semantic_rank=1,
                lexical_score=11.8, semantic_score=0.44, term_overlap_ratio=0.5,
            ),
        )
        response = HybridSearchResponse(
            query_text=tie["query_text"],
            query_ts=tie["query_ts"],
            broker_firm_id="BRK-SH-HAIGANG",
            customs_district="SH-2200",
            chain_version_digest=self.service.chain.current_chain_version_digest(),
            acl_epoch_digest=self.service.acl.current_acl_epoch_digest(),
            cache_hit=False,
            cache_invalidation_count=0,
            eligible_candidate_count=2,
            pruned_by_abolish_count=0,
            pruned_by_acl_count=0,
            hits=hits,
        )
        self.service.matcher.search = lambda request: response  # type: ignore[method-assign]
        slip = self.service.consult_and_record(
            {
                "session_id": "M7-TIE-001",
                "broker_firm_id": "BRK-SH-HAIGANG",
                "customs_district": "SH-2200",
                "query_ts": tie["query_ts"],
                "turns": [{"turn_index": 1, "speaker": "broker", "text": tie["query_text"] + " 归哪个税号？"}],
            }
        )
        self.assertEqual(slip.decision_status, "ESCALATE_CUSTOMS_REVIEW")
        self.assertEqual(slip.reply_caliber, "ESCALATE_CUSTOMS_REVIEW")
        self.assertIsNone(slip.resolved_hs_code)
        self.assertIsNone(slip.primary_ruling_id)
        self.assertIn("MULTI_HS_CONFLICT", slip.abstention_reason)
        self.assertEqual(
            slip.conflict_adjudication["review_handoff"]["handoff_type"],
            "CUSTOMS_CLASSIFICATION_REVIEW",
        )
        self.assertTrue(slip.zero_abolished_leakage)
        self.assertTrue(self.service.verify_slip_integrity(slip.reply_id))
        loaded = self.service.get_reply_slip(slip.reply_id)
        self.assertEqual(loaded.decision_status, "ESCALATE_CUSTOMS_REVIEW")
        self.assertEqual(len(loaded.conflict_adjudication["candidates"]), 2)

    def test_recompute_rejection_request_persists_rejected_slip(self) -> None:
        slip = self.service.consult_and_record(
            {
                "session_id": "M7-RECOMPUTE-001",
                "broker_firm_id": "BRK-SH-HAIGANG",
                "customs_district": "SH-2200",
                "query_ts": "2026-05-15T10:00:00Z",
                "turns": [
                    {"turn_index": 1, "speaker": "broker",
                     "text": "请对旧裁定 GACC-2023-0101 的 IGBT 归类结论重新计算答复。"}
                ],
                "recompute_target_ruling_ids": ["GACC-2023-0101"],
            }
        )
        self.assertEqual(slip.decision_status, "RECOMPUTE_REJECTED")
        self.assertEqual(slip.reply_caliber, "RECOMPUTE_REJECTED")
        self.assertIsNone(slip.resolved_hs_code)
        self.assertIn("RULING_ALREADY_ABOLISHED", slip.abstention_reason)
        self.assertTrue(self.service.verify_slip_integrity(slip.reply_id))

    def test_concurrent_events_carried_into_slip_adjudication(self) -> None:
        events = SCENARIO_DOC["scenarios"]["concurrent_abolition_batch"]["events"]
        slip = self.service.consult_and_record(
            {
                "session_id": "M7-CONC-001",
                "broker_firm_id": "BRK-SH-HAIGANG",
                "customs_district": "SH-2200",
                "query_ts": "2026-05-15T10:00:00Z",
                "turns": [
                    {"turn_index": 1, "speaker": "broker",
                     "text": "工业变频器 IGBT 功率模块 1200V 铜基板 归哪个税号？"}
                ],
                "concurrent_abolition_events": events,
            }
        )
        adj = slip.conflict_adjudication
        self.assertEqual(adj["concurrent_abolitions_excluded"], 2)
        self.assertTrue(
            all(e["disposition"] == "EXCLUDED_FUTURE_AT_QUERY"
                for e in adj["abolition_event_audit"])
        )
        # 正常 IGBT 咨询本身仍是直接答复，并发事件没有改变税号结论
        self.assertEqual(slip.resolved_hs_code, "8541.5900")
        self.assertTrue(self.service.verify_slip_integrity(slip.reply_id))

    def test_diagnostic_suite_reports_all_scenarios_matching(self) -> None:
        report = self.service.run_conflict_caliber_diagnostics(SAMPLE_DIR)
        self.assertTrue(report["all_matches"], json.dumps(report["scenarios"], ensure_ascii=False, indent=2))
        self.assertEqual(report["fixture_registration"]["errors"], [])
        self.assertTrue(report["cross_port_window_rule"]["cross_port_pair_registered"])
        self.assertTrue(report["cross_port_window_rule"]["same_port_overlap_blocked"])


class TestLiveConflictScenariosIsolated(unittest.TestCase):
    """只加载主样例 + 单一冲突情景夹具，走真实 M4 检索 -> M6 核验 -> M8 裁定 -> 落盘。"""

    def _service_with(self, ruling_ids: tuple[str, ...]):
        tmp = tempfile.TemporaryDirectory()
        service = CustomsRagLedgerService(db_path=Path(tmp.name) / "live.sqlite3")
        service.seed_from_sample_dir(SAMPLE_DIR)
        for rid in ruling_ids:
            raw = next(r for r in SCENARIO_DOC["fixture_rulings"] if r["ruling_id"] == rid)
            service.chain.register_ruling(raw)
        self.addCleanup(tmp.cleanup)
        return service

    def test_live_decisive_conflict_consult_issues_disclosure_slip(self) -> None:
        s = SCENARIO_DOC["scenarios"]["multi_hs_conflict_decisive"]
        service = self._service_with(("GACC-2026-CFDEC1", "GACC-2026-CFDEC2"))
        slip = service.consult_and_record(
            {
                "session_id": "LIVE-DEC-001",
                "broker_firm_id": "BRK-SH-HAIGANG",
                "customs_district": "SH-2200",
                "query_ts": s["query_ts"],
                "turns": [{"turn_index": 1, "speaker": "broker",
                           "text": s["query_text"] + " 应归入哪个税号？"}],
            }
        )
        self.assertEqual(slip.decision_status, "GROUNDED_ANSWER")
        self.assertEqual(slip.reply_caliber, "ANSWER_WITH_DIFFERENCE_DISCLOSURE")
        self.assertEqual(slip.resolved_hs_code, "8543.7099")
        self.assertEqual(slip.primary_ruling_id, "GACC-2026-CFDEC1")
        self.assertTrue(service.verify_slip_integrity(slip.reply_id))
        chal = [c for c in slip.conflict_adjudication["candidates"]
                if c["applicability"] == "COMPETITIVE_CONFLICT"]
        self.assertEqual([c["ruling_id"] for c in chal], ["GACC-2026-CFDEC2"])

    def test_live_tie_conflict_consult_issues_escalation_slip(self) -> None:
        s = SCENARIO_DOC["scenarios"]["multi_hs_conflict_tie"]
        service = self._service_with(("GACC-2026-CFTIE1", "GACC-2026-CFTIE2"))
        slip = service.consult_and_record(
            {
                "session_id": "LIVE-TIE-001",
                "broker_firm_id": "BRK-SH-HAIGANG",
                "customs_district": "SH-2200",
                "query_ts": s["query_ts"],
                "turns": [{"turn_index": 1, "speaker": "broker",
                           "text": s["query_text"] + " 该商品应归入哪个税号？请按现行归类预裁定口径判断。"}],
            }
        )
        self.assertEqual(slip.decision_status, "ESCALATE_CUSTOMS_REVIEW")
        self.assertEqual(slip.reply_caliber, "ESCALATE_CUSTOMS_REVIEW")
        self.assertIsNone(slip.resolved_hs_code)
        self.assertIsNone(slip.primary_ruling_id)
        self.assertTrue(slip.conflict_adjudication["review_handoff"]["conflict_candidates"])
        self.assertTrue(service.verify_slip_integrity(slip.reply_id))
        loaded = service.get_reply_slip(slip.reply_id)
        self.assertEqual(loaded.decision_status, "ESCALATE_CUSTOMS_REVIEW")


class TestConflictCaliberHttpAndCli(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmp.name) / "api_m8.sqlite3"
        self.service = CustomsRagLedgerService(db_path=self.db_path)
        self.service.seed_from_sample_dir(SAMPLE_DIR)
        self.router = TariffApiRouter(service=self.service, sample_dir=SAMPLE_DIR,
                                      export_dir=Path(self._tmp.name) / "exports")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_http_conflict_caliber_route(self) -> None:
        code, body = dispatch("POST", "/api/diagnostics/conflict-caliber", {}, router=self.router)
        self.assertEqual(code, 200)
        report = body["conflict_caliber"]
        self.assertTrue(report["all_matches"])
        route_paths = {r["path"] for r in dispatch("GET", "/routes", None, router=self.router)[1]["routes"]}
        self.assertIn("/api/diagnostics/conflict-caliber", route_paths)

    def test_http_reabolish_returns_409_typed_error(self) -> None:
        code, body = dispatch(
            "POST",
            "/api/rulings/abolish",
            {
                "ruling_id": "GACC-2023-0101",
                "expected_version": 2,
                "abolished_at": "2026-05-01T00:00:00Z",
            },
            router=self.router,
        )
        self.assertEqual(code, 409)
        self.assertEqual(body["error"], "RulingAlreadyAbolishedError")

    def test_cli_conflict_caliber_subcommand_emits_matching_report(self) -> None:
        import os

        env = dict(os.environ)
        env["PYTHONPATH"] = str(PROJECT_ROOT / "src")
        proc = subprocess.run(
            [sys.executable, "-m", "tariff_rag_engine.cli", "conflict-caliber"],
            cwd=str(PROJECT_ROOT),
            env=env,
            capture_output=True,
            text=True,
            timeout=180,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        payload = json.loads(proc.stdout)
        self.assertEqual(payload["mode"], "conflict_caliber")
        self.assertTrue(payload["report"]["all_matches"], proc.stdout[-2000:])


if __name__ == "__main__":
    unittest.main()
