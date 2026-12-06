"""M7 端到端海关归类裁定咨询编排、归类答复单落盘与原子导出服务门面。"""

from __future__ import annotations

import json
import tempfile
import uuid
from pathlib import Path
from typing import Any

from tariff_rag_engine.abolish_chain_resolver.contracts import (
    EffectiveWindowOverlapError,
    RulingAlreadyAbolishedError,
    StaleRulingVersionError,
    SupersessionCycleError,
)
from tariff_rag_engine.abolish_chain_resolver.service import AbolishChainResolverService
from tariff_rag_engine.conflict_adjudication.contracts import ConflictCaliber
from tariff_rag_engine.conflict_adjudication.fixture_hits import make_synthetic_hit
from tariff_rag_engine.conflict_adjudication.service import ConflictAdjudicationService
from tariff_rag_engine.core.ruling_wal_db import RulingWalDatabase, load_engine_policy
from tariff_rag_engine.customs_rag_ledger.contracts import (
    ConsultationRequest,
    LedgerExportSummary,
    TariffReplySlip,
)
from tariff_rag_engine.customs_rag_ledger.reply_audit_recorder import (
    ReplyLedgerWalStore,
    verify_zero_leakage_invariants,
)
from tariff_rag_engine.grounding_quote_checker.service import GroundingQuoteCheckerService
from tariff_rag_engine.port_scope_acl_gate.contracts import BrokerPrincipal, RulingScopeDescriptor
from tariff_rag_engine.port_scope_acl_gate.service import PortScopeAclGateService
from tariff_rag_engine.ruling_hybrid_matcher.contracts import HybridSearchRequest
from tariff_rag_engine.ruling_hybrid_matcher.service import RulingHybridMatcherService
from tariff_rag_engine.ruling_section_parser.service import RulingSectionParserService
from tariff_rag_engine.turn_context_merger.service import TurnContextMergerService


class CustomsRagLedgerService:
    """编排 M1..M6 全链路并落盘防篡改签名的归类答复单台账。"""

    def __init__(
        self,
        db_path: Path | str,
        policy: dict[str, Any] | None = None,
    ) -> None:
        self.policy = policy or load_engine_policy()
        self.db = RulingWalDatabase(db_path)
        self.parser = RulingSectionParserService(
            max_section_chars=int(self.policy.get("parser", {}).get("max_section_chars", 480))
        )
        self.dialogue = TurnContextMergerService(
            max_history_turns=int(self.policy.get("dialogue", {}).get("max_history_turns", 12))
        )
        self.acl = PortScopeAclGateService(self.db)
        self.chain = AbolishChainResolverService(self.db)
        self.matcher = RulingHybridMatcherService(
            parser_service=self.parser,
            acl_service=self.acl,
            chain_service=self.chain,
            config=self.policy.get("retrieval", {}),
        )
        self.grounding = GroundingQuoteCheckerService(
            parser_service=self.parser,
            chain_service=self.chain,
            config=self.policy.get("grounding", {}),
        )
        self.conflict_adjudicator = ConflictAdjudicationService(
            chain_service=self.chain,
            config=self.policy.get("conflict", {}),
        )
        self._store = ReplyLedgerWalStore(self.db)

    def seed_from_sample_dir(self, sample_dir: Path | str) -> dict[str, Any]:
        """从样例目录导入预裁定生效/废止链与口岸 ACL 授权表（幂等可重入）。"""
        base = Path(sample_dir)
        rulings_doc = json.loads((base / "advance_rulings_chain.json").read_text(encoding="utf-8"))
        grants_doc = json.loads((base / "port_acl_grants.json").read_text(encoding="utf-8"))
        loaded_rulings = self.chain.bulk_register_rulings(rulings_doc["rulings"])
        loaded_grants = self.acl.bulk_register_grants(grants_doc["grants"])
        return {
            "rulings_loaded": len(loaded_rulings),
            "grants_loaded": len(loaded_grants),
            "chain_version_digest": self.chain.current_chain_version_digest(),
            "acl_epoch_digest": self.acl.current_acl_epoch_digest(),
            "journal_mode": self.db.journal_mode(),
        }

    def consult_and_record(self, request: ConsultationRequest | dict[str, Any]) -> TariffReplySlip:
        """执行完整多轮归类咨询、口岸权限裁剪、废止剔除、逐句核验并落盘答复单。"""
        req = self._coerce_request(request)
        merged = self.dialogue.merge_turns(
            session_id=req.session_id,
            turns=req.turns,
            default_port_district=req.customs_district,
        )
        search_res = self.matcher.search(
            HybridSearchRequest(
                query_text=merged.rewritten_query,
                broker_firm_id=req.broker_firm_id,
                customs_district=req.customs_district,
                query_ts=req.query_ts,
                top_k=req.top_k,
                lexical_scale=req.lexical_scale,
                semantic_scale=req.semantic_scale,
            )
        )
        grounding_res = self.grounding.compose_and_verify_from_hits(
            authorized_hits=search_res.hits,
            query_ts=req.query_ts,
            customs_domain_signal=merged.customs_domain_signal,
            explicit_requested_rulings=merged.referenced_ruling_ids,
        )

        principal = BrokerPrincipal(
            broker_firm_id=req.broker_firm_id,
            customs_district=req.customs_district,
        )
        zero_abolished, zero_unauth = verify_zero_leakage_invariants(
            principal=principal,
            query_ts=req.query_ts,
            verified_citations=grounding_res.verified_sentences,
            acl_service=self.acl,
            chain_service=self.chain,
        )

        # M8 冲突与局部点名废止口径裁定：基于同一 query_ts 快照对多税号竞争命中、
        # 局部废止参考、跨口岸同系并行、并发废止事件与重算守卫给出答复口径。
        adjudication = self.conflict_adjudicator.adjudicate(
            query_ts=req.query_ts,
            customs_district=req.customs_district,
            hits=search_res.hits,
            grounding=grounding_res,
            referenced_ruling_ids=merged.referenced_ruling_ids,
            query_text=merged.rewritten_query,
            concurrent_abolition_events=req.concurrent_abolition_events,
            recompute_target_ruling_ids=req.recompute_target_ruling_ids,
            retrieval_chain_digest=search_res.chain_version_digest,
        )

        reply_id = f"SLIP-{uuid.uuid4().hex[:12].upper()}"
        draft_slip = TariffReplySlip(
            reply_id=reply_id,
            session_id=req.session_id,
            broker_firm_id=req.broker_firm_id,
            customs_district=req.customs_district,
            query_ts=req.query_ts,
            rewritten_query=merged.rewritten_query,
            active_slots=merged.active_slots,
            decision_status=adjudication.decision_status,
            resolved_hs_code=adjudication.resolved_hs_code,
            primary_ruling_id=adjudication.primary_ruling_id,
            calibrated_confidence=grounding_res.calibrated_confidence,
            abstention_reason=adjudication.escalation_reason,
            acl_epoch_digest=search_res.acl_epoch_digest,
            chain_version_digest=search_res.chain_version_digest,
            cache_hit=search_res.cache_hit,
            eligible_candidate_count=search_res.eligible_candidate_count,
            pruned_by_abolish_count=search_res.pruned_by_abolish_count,
            pruned_by_acl_count=search_res.pruned_by_acl_count,
            zero_abolished_leakage=zero_abolished,
            zero_unauthorized_leakage=zero_unauth,
            verified_citations=tuple(s.to_dict() for s in grounding_res.verified_sentences),
            blocked_citations=tuple(s.to_dict() for s in grounding_res.blocked_sentences),
            reply_caliber=adjudication.reply_caliber,
            conflict_adjudication=adjudication.to_dict(),
        )
        return self._store.persist_reply_slip(draft_slip)

    def get_reply_slip(self, reply_id: str) -> TariffReplySlip | None:
        return self._store.get_reply_slip(reply_id)

    def list_reply_slips(self, limit: int = 50) -> list[TariffReplySlip]:
        return self._store.list_reply_slips(limit=limit)

    def verify_slip_integrity(self, reply_id: str) -> bool:
        return self._store.verify_stored_signature(reply_id)

    def export_ledger_json(self, target_path: Path | str, limit: int = 200) -> LedgerExportSummary:
        return self._store.export_ledger_atomic(target_path=target_path, limit=limit)

    def run_degraded_diagnostics(self, sample_dir: Path | str) -> dict[str, Any]:
        """执行退化/边界对抗套件，验证全部 8 类陷阱拦截能力。"""
        base = Path(sample_dir)
        degraded = json.loads((base / "degraded_scenarios.json").read_text(encoding="utf-8"))["scenarios"]
        report: dict[str, Any] = {}

        # 1.  替代链环检测
        cyc = degraded["cyclic_abolish_chain"]
        try:
            self.chain.link_supersession(cyc["from_ruling_id"], cyc["to_ruling_id"])
            report["cyclic_abolish_chain"] = {"blocked": False}
        except SupersessionCycleError as exc:
            report["cyclic_abolish_chain"] = {
                "blocked": True,
                "trap": "",
                "cycle_path": list(exc.cycle_path),
            }

        # 2.  跨口岸越权探测 + 半开右边界精确拒访
        probe = degraded["cross_port_unauthorized_probe"]
        cross_slip = self.consult_and_record(
            {
                "session_id": "DEG-CROSS-PORT",
                "broker_firm_id": probe["broker_firm_id"],
                "customs_district": probe["customs_district"],
                "query_ts": probe["query_ts"],
                "turns": probe["turns"],
            }
        )
        b_probe = probe["boundary_probe"]
        boundary_acl = self.acl.prune_candidates_before_retrieval(
            principal=BrokerPrincipal(b_probe["broker_firm_id"], b_probe["customs_district"]),
            candidates=[RulingScopeDescriptor("GACC-2025-0201", "GLOBAL")],
            query_ts=b_probe["exact_end_ts"],
        )
        report["cross_port_unauthorized_probe"] = {
            "trap": "",
            "cross_port_decision": cross_slip.decision_status,
            "zero_unauthorized_leakage": cross_slip.zero_unauthorized_leakage,
            "boundary_authorized_count": len(boundary_acl.authorized_ruling_ids),
            "boundary_reason": boundary_acl.decisions[0].reason_code if boundary_acl.decisions else "",
        }

        # 3.  同家族生效窗重叠拦截
        ov = degraded["effective_window_overlap"]["ruling"]
        try:
            self.chain.register_ruling(ov)
            report["effective_window_overlap"] = {"blocked": False}
        except EffectiveWindowOverlapError as exc:
            report["effective_window_overlap"] = {
                "blocked": True,
                "trap": "",
                "conflict_ruling_id": exc.conflict_ruling_id,
            }

        # 4.  乐观锁过期版本号拦截
        stale = degraded["stale_optimistic_commit"]
        try:
            self.chain.update_ruling_with_optimistic_lock(
                stale["target_ruling_id"],
                expected_version=stale["stale_expected_version"],
                title=stale["new_title"],
            )
            report["stale_optimistic_commit"] = {"blocked": False}
        except StaleRulingVersionError as exc:
            report["stale_optimistic_commit"] = {
                "blocked": True,
                "trap": "",
                "expected_version": exc.expected_version,
                "actual_version": exc.actual_version,
            }

        # 5. 废止裁定引用陷阱核验
        cit_trap = degraded["abolished_citation_trap"]
        hits_for_trap = self.matcher.search(
            HybridSearchRequest(
                query_text="IGBT 功率模块 8541.5900",
                broker_firm_id="BRK-SH-HAIGANG",
                customs_district="SH-2200",
                query_ts=cit_trap["query_ts"],
            )
        ).hits
        trap_ver = self.grounding.verify_draft_sentences(
            draft_sentences=cit_trap["draft_sentences"],
            authorized_hits=hits_for_trap,
            query_ts=cit_trap["query_ts"],
            customs_domain_signal=0.9,
        )
        report["abolished_citation_trap"] = {
            "abolished_citations_blocked": trap_ver.abolished_citations_blocked,
            "verified_ruling_ids": [s.cited_ruling_id for s in trap_ver.verified_sentences],
            "blocked_ruling_ids": [s.cited_ruling_id for s in trap_ver.blocked_sentences],
        }

        # 6.  温度校准 OOD 无关查询拒答
        ood = degraded["ood_unrelated_query"]
        ood_slip = self.consult_and_record(
            {
                "session_id": "DEG-OOD-001",
                "broker_firm_id": ood["broker_firm_id"],
                "customs_district": ood["customs_district"],
                "query_ts": ood["query_ts"],
                "turns": ood["turns"],
            }
        )
        report["ood_unrelated_query"] = {
            "trap": "",
            "decision_status": ood_slip.decision_status,
            "resolved_hs_code": ood_slip.resolved_hs_code,
            "calibrated_confidence": round(ood_slip.calibrated_confidence, 4),
        }

        # 7.  单通道 300x 缩放 RRF 排序不变
        sc = degraded["channel_scale_distortion_300x"]
        base_res = self.matcher.search(
            HybridSearchRequest(
                query_text=sc["query_text"],
                broker_firm_id=sc["broker_firm_id"],
                customs_district=sc["customs_district"],
                query_ts=sc["query_ts"],
                lexical_scale=1.0,
                semantic_scale=1.0,
                use_cache=False,
            )
        )
        scaled_res = self.matcher.search(
            HybridSearchRequest(
                query_text=sc["query_text"],
                broker_firm_id=sc["broker_firm_id"],
                customs_district=sc["customs_district"],
                query_ts=sc["query_ts"],
                lexical_scale=float(sc["lexical_scale"]),
                semantic_scale=float(sc["semantic_scale"]),
                use_cache=False,
            )
        )
        base_ids = [h.ruling_id for h in base_res.hits]
        scaled_ids = [h.ruling_id for h in scaled_res.hits]
        report["channel_scale_distortion_300x"] = {
            "trap": "",
            "order_invariant": base_ids == scaled_ids and len(base_ids) > 0,
            "base_order": base_ids,
            "scaled_order": scaled_ids,
        }

        # 8.  全角税号与中英混排保形 Offset 零漂移
        fw = degraded["mixed_fullwidth_unicode_offset"]
        parsed_fw = self.parser.parse_ruling(fw["ruling_id"], fw["raw_text"])
        report["mixed_fullwidth_unicode_offset"] = {
            "trap": "",
            "max_offset_drift": parsed_fw.max_offset_drift,
            "extracted_hs_codes": [s.normalized_hs_code for s in parsed_fw.hs_spans],
            "raw_hs_excerpts": [
                fw["raw_text"][s.raw_start : s.raw_end] for s in parsed_fw.hs_spans
            ],
        }
        return report

    def run_conflict_caliber_diagnostics(self, sample_dir: Path | str) -> dict[str, Any]:
        """运行 M8 冲突/局部废止答复口径套件（在隔离临时库中执行，不污染当前台账）。"""
        base = Path(sample_dir)
        doc = json.loads(
            (base / "conflict_adjudication_scenarios.json").read_text(encoding="utf-8")
        )
        scenarios = doc["scenarios"]
        report: dict[str, Any] = {
            "mode": "conflict_caliber",
            "dataset": doc.get("dataset", "conflict_caliber_scenarios"),
            "policy_version": self.conflict_adjudicator.policy_version,
            "fixture_registration": {},
            "scenarios": {},
        }

        with tempfile.TemporaryDirectory(prefix="conflict_diag_") as tmp:
            diag = CustomsRagLedgerService(db_path=Path(tmp) / "conflict_diag.sqlite3")
            diag.seed_from_sample_dir(base)
            registered: list[str] = []
            registration_errors: list[dict[str, str]] = []
            for raw_ruling in doc["fixture_rulings"]:
                try:
                    rec = diag.chain.register_ruling(raw_ruling)
                    registered.append(rec.ruling_id)
                except Exception as exc:  # noqa: BLE001 - 诊断套件需逐夹具收集
                    registration_errors.append(
                        {
                            "ruling_id": str(raw_ruling.get("ruling_id")),
                            "error": type(exc).__name__,
                            "detail": str(exc),
                        }
                    )
            report["fixture_registration"] = {
                "registered_count": len(registered),
                "registered": registered,
                "errors": registration_errors,
            }

            # 跨口岸同系窗口重叠：SH/SZ 并行裁定必须双双注册成功
            cps = scenarios["cross_port_same_series"]
            sh_rec = diag.chain.get_ruling("SH2200-2026-CPS01")
            sz_rec = diag.chain.get_ruling("SZ5300-2026-CPS02")
            same_port_probe: dict[str, Any] = {
                "cross_port_pair_registered": sh_rec is not None and sz_rec is not None,
            }
            dup_probe = {
                "ruling_id": "SH2200-2026-CPS-DUP",
                "ruling_family_key": "FAM-CPS-CENTRIFUGAL-PUMP",
                "hs_code": "8413.7090",
                "title": "同口岸同系重叠窗探针",
                "port_scope": "SH-2200",
                "allowed_broker_firms": [],
                "effective_from": "2026-03-01T00:00:00Z",
                "effective_until": "2027-03-01T00:00:00Z",
                "status": "ACTIVE",
                "version": 1,
                "raw_text": "同口岸同系生效窗重叠探针。",
            }
            try:
                diag.chain.register_ruling(dup_probe)
                same_port_probe["same_port_overlap_blocked"] = False
            except EffectiveWindowOverlapError as exc:
                same_port_probe["same_port_overlap_blocked"] = True
                same_port_probe["conflict_ruling_id"] = exc.conflict_ruling_id
            report["cross_port_window_rule"] = same_port_probe

            # 1. 跨口岸同系 -> PORT_PARALLEL_NOTE（确定性合成命中）
            report["scenarios"]["cross_port_same_series"] = self._diag_synthetic_caliber(
                diag,
                scenario=cps,
                hit_specs=[
                    ("SH2200-2026-CPS01", dict(hit_rank=1, lexical_rank=1, semantic_rank=1,
                                              lexical_score=16.0, semantic_score=0.5,
                                              term_overlap_ratio=0.6)),
                    ("SZ5300-2026-CPS02", dict(hit_rank=2, lexical_rank=2, semantic_rank=2,
                                              lexical_score=15.0, semantic_score=0.48,
                                              term_overlap_ratio=0.58)),
                ],
                query_ts=cps["query_ts"],
                district=cps["customs_district"],
            )

            # 2. 决定性多税号冲突 -> 差异说明答复
            dec = scenarios["multi_hs_conflict_decisive"]
            report["scenarios"]["multi_hs_conflict_decisive"] = self._diag_synthetic_caliber(
                diag,
                scenario=dec,
                hit_specs=[
                    (dec["primary_id"], dict(hit_rank=1, lexical_rank=1, semantic_rank=1,
                                             lexical_score=22.0, semantic_score=0.62,
                                             term_overlap_ratio=0.66)),
                    (dec["challenger_id"], dict(hit_rank=2, lexical_rank=2, semantic_rank=2,
                                                lexical_score=6.5, semantic_score=0.3,
                                                term_overlap_ratio=0.30)),
                ],
                query_ts=dec["query_ts"],
                district="GLOBAL",
            )

            # 3. 势均多税号冲突 -> 转关务复核
            tie = scenarios["multi_hs_conflict_tie"]
            report["scenarios"]["multi_hs_conflict_tie"] = self._diag_synthetic_caliber(
                diag,
                scenario=tie,
                hit_specs=[
                    (tie["primary_id"], dict(hit_rank=1, lexical_rank=1, semantic_rank=2,
                                             lexical_score=12.0, semantic_score=0.42,
                                             term_overlap_ratio=0.5)),
                    (tie["challenger_id"], dict(hit_rank=2, lexical_rank=2, semantic_rank=1,
                                                lexical_score=11.8, semantic_score=0.44,
                                                term_overlap_ratio=0.5)),
                ],
                query_ts=tie["query_ts"],
                district="GLOBAL",
            )

            # 4. 局部点名废止 + 税号迁移 -> 转复核（合成主命中携带真实条文）
            shift = scenarios["partial_named_abolition_shift"]
            shift_rec = diag.chain.get_ruling(shift["primary_id"])
            shift_hit = make_synthetic_hit(
                shift_rec, hit_rank=1, lexical_rank=1, semantic_rank=1,
                lexical_score=12.0, semantic_score=0.4, term_overlap_ratio=0.5,
            )
            shift_adj = diag.conflict_adjudicator.adjudicate(
                query_ts=shift["query_ts"],
                customs_district="GLOBAL",
                hits=[shift_hit],
                query_text=shift_rec.raw_text,
            )
            report["scenarios"]["partial_named_abolition_shift"] = self._diag_shape(
                scenario=shift,
                caliber=shift_adj.caliber.value,
                adjudication=shift_adj.to_dict(),
                extra={
                    "escalation_reason": shift_adj.escalation_reason,
                    "issue_actions": [i.action for i in shift_adj.named_reference_issues],
                },
            )

            # 5. 已废止裁定再废 -> 写守卫拒绝；重算守卫 -> RECOMPUTE_REJECTED
            ra = scenarios["recompute_already_abolished"]
            write_result: dict[str, Any] = {"attempted": ra["target_ruling_id"]}
            try:
                diag.chain.abolish_ruling(
                    ruling_id=ra["target_ruling_id"],
                    expected_version=int(ra["expected_version"]),
                    abolished_at=ra["abolished_at"],
                )
                write_result["blocked"] = False
            except RulingAlreadyAbolishedError as exc:
                write_result["blocked"] = True
                write_result["error"] = type(exc).__name__
                write_result["abolished_at"] = exc.abolished_at
            except Exception as exc:  # noqa: BLE001
                write_result["blocked"] = True
                write_result["error"] = type(exc).__name__
                write_result["detail"] = str(exc)
            ra_adj = diag.conflict_adjudicator.adjudicate(
                query_ts=ra["query_ts"],
                customs_district="SH-2200",
                hits=(),
                recompute_target_ruling_ids=[ra["target_ruling_id"]],
            )
            ra_codes = ra_adj.review_handoff.get("rejected_targets", [])
            report["scenarios"]["recompute_already_abolished"] = {
                "expected_caliber": ConflictCaliber.RECOMPUTE_REJECTED.value,
                "actual_caliber": ra_adj.caliber.value,
                "matches": (
                    ra_adj.caliber == ConflictCaliber.RECOMPUTE_REJECTED
                    and write_result.get("error") == ra["expected_write_error"]
                    and any(t.get("reason_code") == ra["expected_recompute_code"] for t in ra_codes)
                ),
                "write_guard": write_result,
                "recompute_codes": [t.get("reason_code") for t in ra_codes],
                "adjudication": ra_adj.to_dict(),
            }

            # 6. 延展过期 -> 重算拒绝
            ex = scenarios["recompute_extension_expired"]
            ex_adj = diag.conflict_adjudicator.adjudicate(
                query_ts=ex["query_ts"],
                customs_district="GLOBAL",
                hits=(),
                recompute_target_ruling_ids=[ex["target_ruling_id"]],
            )
            ex_codes = ex_adj.review_handoff.get("rejected_targets", [])
            report["scenarios"]["recompute_extension_expired"] = {
                "expected_caliber": ConflictCaliber.RECOMPUTE_REJECTED.value,
                "actual_caliber": ex_adj.caliber.value,
                "matches": (
                    ex_adj.caliber == ConflictCaliber.RECOMPUTE_REJECTED
                    and any(t.get("reason_code") == ex["expected_recompute_code"] for t in ex_codes)
                ),
                "recompute_codes": [t.get("reason_code") for t in ex_codes],
                "adjudication": ex_adj.to_dict(),
            }

            # 7. 并发废止批次：事前隔离 / 事后入快照 / 重复再废拒绝
            cb = scenarios["concurrent_abolition_batch"]
            conc_a = diag.chain.get_ruling("GACC-2026-CONCA")
            conc_b = diag.chain.get_ruling("GACC-2026-CONCB")
            before_hits = [
                make_synthetic_hit(conc_a, hit_rank=1, lexical_rank=1, semantic_rank=2,
                                   lexical_score=12.0, term_overlap_ratio=0.5),
                make_synthetic_hit(conc_b, hit_rank=2, lexical_rank=2, semantic_rank=1,
                                   lexical_score=11.8, term_overlap_ratio=0.5),
            ]
            before_adj = diag.conflict_adjudicator.adjudicate(
                query_ts=cb["query_ts_before"],
                customs_district="GLOBAL",
                hits=before_hits,
                query_text="非标自动化组装流水线多功能机械手末端执行器",
                concurrent_abolition_events=cb["events"],
            )
            apply_results = []
            for evt in cb["events"]:
                try:
                    diag.chain.abolish_ruling(
                        ruling_id=evt["target_ruling_id"],
                        expected_version=int(evt["expected_version"]),
                        abolished_at=evt["abolished_at"],
                    )
                    apply_results.append({"event_id": evt["event_id"], "applied": True})
                except Exception as exc:  # noqa: BLE001
                    apply_results.append({"event_id": evt["event_id"], "applied": False,
                                          "error": type(exc).__name__, "detail": str(exc)})
            dup = cb["duplicate_abolish"]
            dup_result: dict[str, Any] = {}
            try:
                diag.chain.abolish_ruling(
                    ruling_id=dup["target_ruling_id"],
                    expected_version=int(dup["expected_version"]),
                    abolished_at=dup["abolished_at"],
                )
                dup_result["blocked"] = False
            except RulingAlreadyAbolishedError as exc:
                dup_result["blocked"] = True
                dup_result["error"] = type(exc).__name__
            except Exception as exc:  # noqa: BLE001
                dup_result["blocked"] = True
                dup_result["error"] = type(exc).__name__
                dup_result["detail"] = str(exc)
            after_adj = diag.conflict_adjudicator.adjudicate(
                query_ts=cb["query_ts_after"],
                customs_district="GLOBAL",
                hits=before_hits,
                concurrent_abolition_events=cb["events"],
            )
            report["scenarios"]["concurrent_abolition_batch"] = {
                "expected_excluded_before": cb["expected_excluded_before"],
                "excluded_before": before_adj.concurrent_abolitions_excluded,
                "dispositions_before": [e.disposition for e in before_adj.abolition_event_audit],
                "dispositions_after": [e.disposition for e in after_adj.abolition_event_audit],
                "events_applied": apply_results,
                "duplicate_reabolish": dup_result,
                "matches": (
                    before_adj.concurrent_abolitions_excluded == cb["expected_excluded_before"]
                    and all(e.disposition == "EXCLUDED_FUTURE_AT_QUERY"
                            for e in before_adj.abolition_event_audit)
                    and all(e.disposition == "REFLECTED_IN_SNAPSHOT"
                            for e in after_adj.abolition_event_audit)
                    and dup_result.get("blocked") is True
                    and dup_result.get("error") == "RulingAlreadyAbolishedError"
                ),
                "before_adjudication": before_adj.to_dict(),
            }

        # 8. 局部点名废止延续：在仅含主样例 + PA 三件套的独立库上跑真实咨询入口
        pa = scenarios["partial_named_abolition_continued"]
        with tempfile.TemporaryDirectory(prefix="pa_consult_") as pa_tmp:
            pa_service = CustomsRagLedgerService(db_path=Path(pa_tmp) / "pa.sqlite3")
            pa_service.seed_from_sample_dir(base)
            for rid in ("GACC-2026-PAMAIN", "GACC-2024-PAREF", "GACC-2026-PAREF2"):
                raw = next(r for r in doc["fixture_rulings"] if r["ruling_id"] == rid)
                pa_service.chain.register_ruling(raw)
            pa_slip = pa_service.consult_and_record(
                {
                    "session_id": "DIAG-PA-CONTINUED",
                    "broker_firm_id": pa["broker_firm_id"],
                    "customs_district": pa["customs_district"],
                    "query_ts": pa["query_ts"],
                    "turns": pa["turns"],
                }
            )
            adj_dict = pa_slip.conflict_adjudication
            issue_refs = {i["reference_id"]: i for i in adj_dict.get("named_reference_issues", [])}
            pa_issue = issue_refs.get(pa["expected_issue_reference"])
            report["scenarios"]["partial_named_abolition_continued"] = {
                "expected_caliber": pa["expected_caliber"],
                "actual_caliber": pa_slip.reply_caliber,
                "decision_status": pa_slip.decision_status,
                "resolved_hs_code": pa_slip.resolved_hs_code,
                "primary_ruling_id": pa_slip.primary_ruling_id,
                "signature_valid": pa_service.verify_slip_integrity(pa_slip.reply_id),
                "expected_issue_reference": pa["expected_issue_reference"],
                "issue": pa_issue,
                "matches": (
                    pa_slip.reply_caliber == pa["expected_caliber"]
                    and pa_slip.decision_status == "GROUNDED_ANSWER"
                    and pa_slip.resolved_hs_code == pa["expected_hs_code"]
                    and pa_slip.primary_ruling_id == "GACC-2026-PAMAIN"
                    and bool(pa_slip.zero_abolished_leakage)
                    and pa_issue is not None
                    and pa_issue.get("successor_ruling_id") == pa["expected_successor"]
                    and pa_service.verify_slip_integrity(pa_slip.reply_id)
                ),
                "reply_slip": pa_slip.to_dict(),
            }

        report["all_matches"] = all(
            bool(v.get("matches"))
            for k, v in report["scenarios"].items()
            if isinstance(v, dict) and "matches" in v
        )
        return report

    def _diag_synthetic_caliber(
        self,
        diag: CustomsRagLedgerService,
        *,
        scenario: dict[str, Any],
        hit_specs: list[tuple[str, dict[str, Any]]],
        query_ts: str,
        district: str,
    ) -> dict[str, Any]:
        """用指定证据剖面的合成命中执行一次 M8 裁定并汇总是否符合预期口径。"""
        hits = []
        for ruling_id, overrides in hit_specs:
            rec = diag.chain.get_ruling(ruling_id)
            if rec is None:
                continue
            params = dict(
                hit_rank=overrides.get("hit_rank", 1),
                rrf_score=overrides.get("rrf_score", 0.016),
                lexical_score=overrides.get("lexical_score", 10.0),
                semantic_score=overrides.get("semantic_score", 0.4),
                lexical_rank=overrides.get("lexical_rank", 1),
                semantic_rank=overrides.get("semantic_rank", 1),
                term_overlap_ratio=overrides.get("term_overlap_ratio", 0.5),
            )
            hits.append(make_synthetic_hit(rec, **params))
        adjudication = diag.conflict_adjudicator.adjudicate(
            query_ts=query_ts,
            customs_district=district,
            hits=tuple(hits),
            query_text=scenario.get("query_text", ""),
        )
        return self._diag_shape(
            scenario=scenario,
            caliber=adjudication.caliber.value,
            adjudication=adjudication.to_dict(),
            extra={
                "decision_status": adjudication.decision_status,
                "resolved_hs_code": adjudication.resolved_hs_code,
                "escalation_reason": adjudication.escalation_reason,
                "lead_metrics": {
                    k: v for k, v in adjudication.metrics.items()
                    if k in {"overlap_gap", "lexical_ratio", "channel_dominance", "decisive"}
                },
            },
        )

    @staticmethod
    def _diag_shape(
        *,
        scenario: dict[str, Any],
        caliber: str,
        adjudication: dict[str, Any],
        extra: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        expected = scenario.get("expected_caliber")
        result: dict[str, Any] = {
            "expected_caliber": expected,
            "actual_caliber": caliber,
            "matches": expected == caliber,
            "adjudication": adjudication,
        }
        if extra:
            result.update(extra)
        return result

    @staticmethod
    def _coerce_request(raw: ConsultationRequest | dict[str, Any]) -> ConsultationRequest:
        if isinstance(raw, ConsultationRequest):
            return raw
        return ConsultationRequest(
            session_id=str(raw["session_id"]),
            broker_firm_id=str(raw["broker_firm_id"]),
            customs_district=str(raw["customs_district"]),
            query_ts=str(raw["query_ts"]),
            turns=tuple(raw["turns"]),
            top_k=int(raw.get("top_k", 5)),
            lexical_scale=float(raw.get("lexical_scale", 1.0)),
            semantic_scale=float(raw.get("semantic_scale", 1.0)),
            concurrent_abolition_events=tuple(raw.get("concurrent_abolition_events", ()) or ()),
            recompute_target_ruling_ids=tuple(str(x) for x in raw.get("recompute_target_ruling_ids", ()) or ()),
        )
