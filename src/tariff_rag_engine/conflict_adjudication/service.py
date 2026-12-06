"""M8 冲突与局部废止答复口径裁定服务门面。

裁定口径决策顺序（从严到宽、可解释）：

1. 重算目标命中「已废止再废 / 延展过期」守卫 -> ``RECOMPUTE_REJECTED``；
2. 上游 M6 已拒答（OOD / 证据不足 / 越权不可用）-> ``GROUNDING_ABSTENTION``，不覆盖；
3. 操作性点名参考已废止且替代链发生税号迁移 -> ``ESCALATE_CUSTOMS_REVIEW``；
4. 存在证据可比的异税号竞争命中且主命中无法决定性领先 -> ``ESCALATE_CUSTOMS_REVIEW``
   （从严全拒转关务复核，答复单转为复核交接单）；
5. 主命中决定性领先 -> ``ANSWER_WITH_DIFFERENCE_DISCLOSURE``（主命中答复 + 差异说明）；
6. 仅局部点名参考废止、现行主裁定自身依据核验成立 ->
   ``ANSWER_WITH_PARTIAL_ABOLITION_NOTICE``（剔除废止参考 + 替代追踪 + 影响说明）；
7. 仅有不同口岸同系并行命中 -> ``ANSWER_WITH_PORT_PARALLEL_NOTE``
   （跨口岸同系互不视作时段冲突，按申报口岸口径答复）；
8. 其余 -> ``DIRECT_ANSWER``。

所有生命周期判定都基于同一个 ``query_ts`` 点-in-time 快照与纯时间窗函数，
并发废止事件只做审计隔离、绝不直接进入候选或结论。
"""

from __future__ import annotations

from typing import Any, Sequence

from tariff_rag_engine.abolish_chain_resolver.contracts import (
    RecomputeRejectedError,
    RulingNotFoundError,
)
from tariff_rag_engine.abolish_chain_resolver.service import AbolishChainResolverService
from tariff_rag_engine.abolish_chain_resolver.supersession_dag_engine import (
    ruling_is_effective_at_timestamp,
)
from tariff_rag_engine.conflict_adjudication.caliber_policy import (
    POLICY_VERSION,
    build_review_handoff,
    classify_candidates,
    conflict_policy,
    normalize_hs_code,
    primary_is_decisive,
    render_difference_notes,
    strongest_challenger,
)
from tariff_rag_engine.conflict_adjudication.contracts import (
    AbolitionEventAudit,
    ConflictAdjudication,
    ConflictCaliber,
    NamedReferenceAction,
    NamedReferenceIssue,
    NamedReferenceIssueCode,
)
from tariff_rag_engine.conflict_adjudication.named_reference_scanner import scan_sources
from tariff_rag_engine.core.ruling_wal_db import parse_iso_utc
from tariff_rag_engine.grounding_quote_checker.contracts import (
    GroundingDecisionStatus,
    GroundingVerificationResult,
)
from tariff_rag_engine.ruling_hybrid_matcher.contracts import RetrievedRulingHit


class ConflictAdjudicationService:
    """对检索命中与点名废止局面执行确定性答复口径裁定。"""

    def __init__(
        self,
        chain_service: AbolishChainResolverService,
        config: dict[str, Any] | None = None,
    ) -> None:
        self._chain = chain_service
        self._config = config or {}
        self._policy = conflict_policy(self._config)
        self.policy_version = str(self._policy.get("policy_version", POLICY_VERSION))

    @property
    def policy(self) -> dict[str, Any]:
        return dict(self._policy)

    def adjudicate(
        self,
        *,
        query_ts: str,
        customs_district: str,
        hits: Sequence[RetrievedRulingHit],
        grounding: GroundingVerificationResult | None = None,
        referenced_ruling_ids: Sequence[str] = (),
        query_text: str = "",
        concurrent_abolition_events: Sequence[dict[str, Any]] = (),
        recompute_target_ruling_ids: Sequence[str] = (),
        retrieval_chain_digest: str | None = None,
        snapshot: Any | None = None,
        calibrated_confidence: float | None = None,
    ) -> ConflictAdjudication:
        """执行一次完整冲突/局部废止口径裁定，返回可直接落盘的结构化裁定。"""
        if snapshot is None:
            snapshot = self._chain.resolve_active_at(query_ts)
        snapshot_digest = str(getattr(snapshot, "chain_version_digest", "") or "")
        all_records = self._chain.list_all_rulings()
        records_by_id = {r.ruling_id: r for r in all_records}

        # 0. 重算准入守卫：已废止裁定再废/重算、延展过期 -> RECOMPUTE_REJECTED
        recompute_rejections = self._check_recompute_targets(recompute_target_ruling_ids, query_ts)
        event_audit = self._audit_abolition_events(concurrent_abolition_events, records_by_id, query_ts)
        excluded_events = sum(
            1
            for evt in event_audit
            if evt.disposition
            not in ("REFLECTED_IN_SNAPSHOT",)
        )

        if recompute_rejections:
            return self._build_recompute_rejection(
                rejections=recompute_rejections,
                event_audit=event_audit,
                excluded_events=excluded_events,
                snapshot_digest=snapshot_digest,
                retrieval_chain_digest=retrieval_chain_digest,
                query_ts=query_ts,
                district=customs_district,
            )

        primary_ruling_id = grounding.primary_ruling_id if grounding is not None else None
        candidates = classify_candidates(
            hits,
            records_by_id,
            primary_ruling_id=primary_ruling_id,
            customs_district=customs_district,
            explicit_ruling_ids=referenced_ruling_ids,
            config=self._config,
        )
        primary_candidate = next((c for c in candidates if c.is_primary), None)
        if primary_candidate is None and candidates:
            primary_candidate = candidates[0]

        # 点名参考只扫描咨询文本、主命中以及参与冲突/口岸并行的候选原文；
        # 无关背景命中（NON_COMPETITIVE）条文中的废止链不得混入本答复单。
        relevant_ids = {
            c.ruling_id
            for c in candidates
            if c.applicability in ("PRIMARY", "COMPETITIVE_CONFLICT", "PORT_PARALLEL")
        }
        relevant_hits = tuple(h for h in hits if h.ruling_id in relevant_ids)
        issues = self._resolve_named_references(
            query_text=query_text,
            hits=relevant_hits,
            referenced_ruling_ids=referenced_ruling_ids,
            records_by_id=records_by_id,
            query_ts=query_ts,
            primary_hs=primary_candidate.hs_code if primary_candidate else None,
        )

        confidence = (
            grounding.calibrated_confidence
            if grounding is not None
            else (float(calibrated_confidence) if calibrated_confidence is not None else 0.9)
        )

        # 1. 上游 M6 拒答优先：冲突裁定只做旁注，不把拒答改写成答复
        if grounding is not None and grounding.decision_status != GroundingDecisionStatus.GROUNDED_ANSWER:
            return ConflictAdjudication(
                caliber=ConflictCaliber.GROUNDING_ABSTENTION,
                decision_status=grounding.decision_status.value,
                reply_caliber=ConflictCaliber.GROUNDING_ABSTENTION.value,
                primary_ruling_id=grounding.primary_ruling_id,
                resolved_hs_code=grounding.resolved_hs_code,
                conflict_type_codes=self._collect_type_codes(candidates, issues, event_audit),
                candidates=candidates,
                named_reference_issues=issues,
                abolition_event_audit=event_audit,
                escalation_reason=grounding.abstention_reason,
                snapshot_digest=snapshot_digest,
                retrieval_chain_digest=retrieval_chain_digest,
                policy_version=self.policy_version,
                metrics=self._base_metrics(candidates, issues, excluded_events, confidence),
                concurrent_abolitions_excluded=excluded_events,
            )

        return self._decide_answer_caliber(
            candidates=candidates,
            issues=issues,
            event_audit=event_audit,
            excluded_events=excluded_events,
            confidence=confidence,
            query_ts=query_ts,
            district=customs_district,
            snapshot_digest=snapshot_digest,
            retrieval_chain_digest=retrieval_chain_digest,
        )

    # ------------------------------------------------------------------
    # 重算守卫
    # ------------------------------------------------------------------
    def _check_recompute_targets(
        self,
        targets: Sequence[str],
        query_ts: str,
    ) -> list[tuple[str, str, str, str | None]]:
        rejections: list[tuple[str, str, str, str | None]] = []
        for raw_id in targets:
            rid = str(raw_id).strip()
            if not rid:
                continue
            try:
                self._chain.assert_recompute_allowed(rid, query_ts)
            except RecomputeRejectedError as exc:
                rejections.append((rid, exc.reason_code, exc.detail, exc.active_successor_id))
            except RulingNotFoundError as exc:
                rejections.append((rid, "RULING_NOT_FOUND", f"ruling record missing: {exc}", None))
        return rejections

    def _build_recompute_rejection(
        self,
        *,
        rejections: Sequence[tuple[str, str, str, str | None]],
        event_audit: Sequence[AbolitionEventAudit],
        excluded_events: int,
        snapshot_digest: str,
        retrieval_chain_digest: str | None,
        query_ts: str,
        district: str,
    ) -> ConflictAdjudication:
        codes = tuple(
            "RECOMPUTE_ALREADY_ABOLISHED" if code == "RULING_ALREADY_ABOLISHED"
            else "RECOMPUTE_EXTENSION_EXPIRED" if code == "EXTENSION_WINDOW_EXPIRED"
            else f"RECOMPUTE_{code}"
            for _, code, _, _ in rejections
        )
        target_lines = [
            f"{rid}:{code}（{detail}）" + (f" 现行替代 {succ}" if succ else "")
            for rid, code, detail, succ in rejections
        ]
        reason = "RECOMPUTE_REJECTED:" + ";".join(f"{rid}={code}" for rid, code, _, _ in rejections)
        handoff = {
            "handoff_type": "RECOMPUTE_REJECTION",
            "customs_district": district,
            "query_ts": query_ts,
            "rejected_targets": [
                {"ruling_id": rid, "reason_code": code, "detail": detail, "active_successor_id": succ}
                for rid, code, detail, succ in rejections
            ],
            "instruction": "已废止裁定不得再次废止或重算；延展窗口过期的裁定不得据以重算答复，"
                           "请改按现行有效替代裁定发起新的匹配与核验。",
        }
        return ConflictAdjudication(
            caliber=ConflictCaliber.RECOMPUTE_REJECTED,
            decision_status="RECOMPUTE_REJECTED",
            reply_caliber=ConflictCaliber.RECOMPUTE_REJECTED.value,
            primary_ruling_id=None,
            resolved_hs_code=None,
            conflict_type_codes=codes,
            named_reference_issues=(),
            abolition_event_audit=tuple(event_audit),
            escalation_reason=reason,
            review_handoff=handoff,
            snapshot_digest=snapshot_digest,
            retrieval_chain_digest=retrieval_chain_digest,
            policy_version=self.policy_version,
            metrics={"recompute_rejected_targets": float(len(rejections)),
                     "concurrent_abolitions_excluded": float(excluded_events)},
            concurrent_abolitions_excluded=excluded_events,
        )

    # ------------------------------------------------------------------
    # 并发废止事件审计
    # ------------------------------------------------------------------
    def _audit_abolition_events(
        self,
        events: Sequence[dict[str, Any]],
        records_by_id: dict[str, Any],
        query_ts: str,
    ) -> tuple[AbolitionEventAudit, ...]:
        audit: list[AbolitionEventAudit] = []
        q_dt = parse_iso_utc(query_ts)
        for idx, event in enumerate(events, start=1):
            if not isinstance(event, dict):
                continue
            target = str(event.get("target_ruling_id") or event.get("ruling_id") or "").strip()
            event_id = str(event.get("event_id") or f"EVT-{target or idx}")
            abolished_at = event.get("abolished_at")
            rec = records_by_id.get(target)
            if not target or rec is None:
                audit.append(
                    AbolitionEventAudit(
                        event_id=event_id,
                        target_ruling_id=target,
                        abolished_at=str(abolished_at) if abolished_at else None,
                        disposition="REJECTED_TARGET_NOT_FOUND",
                        detail="废止事件目标裁定不存在，事件不得进入答复快照",
                    )
                )
                continue
            if abolished_at:
                try:
                    event_dt = parse_iso_utc(str(abolished_at))
                except Exception:  # noqa: BLE001 - 畸形时间按并发隔离处理
                    audit.append(
                        AbolitionEventAudit(
                            event_id=event_id, target_ruling_id=target,
                            abolished_at=str(abolished_at),
                            disposition="EXCLUDED_CONCURRENT_NOT_IN_SNAPSHOT",
                            detail="废止事件时间无法解析，按并发事件隔离",
                        )
                    )
                    continue
                if event_dt > q_dt:
                    audit.append(
                        AbolitionEventAudit(
                            event_id=event_id, target_ruling_id=target,
                            abolished_at=str(abolished_at),
                            disposition="EXCLUDED_FUTURE_AT_QUERY",
                            detail=f"废止生效点 {abolished_at} 晚于咨询时点 {query_ts}，"
                                   "点-in-time 答复不得预支未来废止",
                        )
                    )
                    continue
            active, reason = ruling_is_effective_at_timestamp(rec, query_ts)
            if active:
                audit.append(
                    AbolitionEventAudit(
                        event_id=event_id, target_ruling_id=target,
                        abolished_at=str(abolished_at) if abolished_at else None,
                        disposition="EXCLUDED_CONCURRENT_NOT_IN_SNAPSHOT",
                        detail="事件未反映在本次裁定的权威链快照中（并发提交晚于快照读取），已隔离不混入答复",
                    )
                )
            else:
                audit.append(
                    AbolitionEventAudit(
                        event_id=event_id, target_ruling_id=target,
                        abolished_at=str(abolished_at) if abolished_at else None,
                        disposition="REFLECTED_IN_SNAPSHOT",
                        detail=f"事件效果已包含在 query_ts 点-in-time 状态中（{reason}）",
                    )
                )
        return tuple(audit)

    # ------------------------------------------------------------------
    # 点名参考解析
    # ------------------------------------------------------------------
    def _resolve_named_references(
        self,
        *,
        query_text: str,
        hits: Sequence[RetrievedRulingHit],
        referenced_ruling_ids: Sequence[str],
        records_by_id: dict[str, Any],
        query_ts: str,
        primary_hs: str | None,
    ) -> tuple[NamedReferenceIssue, ...]:
        ruling_texts = {hit.ruling_id: hit.raw_text for hit in hits if getattr(hit, "raw_text", "")}
        scanned = scan_sources(
            query_text=query_text or "",
            ruling_texts=ruling_texts,
            explicit_ruling_ids=referenced_ruling_ids,
        )
        issues: list[NamedReferenceIssue] = []
        seen: set[str] = set()
        primary_hs_norm = normalize_hs_code(primary_hs)

        for ref in scanned:
            dedupe_key = f"{ref.reference_kind}:{ref.reference_id}"
            if dedupe_key in seen:
                continue
            seen.add(dedupe_key)

            if ref.reference_kind == "RULING_ID":
                issue = self._build_ruling_reference_issue(ref, records_by_id, query_ts)
            else:
                issue = self._build_hs_reference_issue(ref, records_by_id, query_ts, primary_hs_norm)
            if issue is not None:
                issues.append(issue)
        return tuple(issues)

    def _build_ruling_reference_issue(
        self,
        ref: Any,
        records_by_id: dict[str, Any],
        query_ts: str,
    ) -> NamedReferenceIssue | None:
        rid = ref.reference_id
        rec = records_by_id.get(rid)
        if rec is None:
            if ref.role == "REPEAL_CHAIN":
                return None
            return NamedReferenceIssue(
                reference_id=rid,
                reference_kind="RULING_ID",
                source=ref.source,
                context_excerpt=ref.context_excerpt,
                role=ref.role,
                issue_code=NamedReferenceIssueCode.NAMED_RULING_NOT_FOUND.value,
                status_at_query="RULING_NOT_FOUND",
                operative=ref.role == "OPERATIVE_BASIS",
                successor_ruling_id=None,
                successor_hs_code=None,
                classification_shift=False,
                action=NamedReferenceAction.EXCLUDED_FROM_BASIS.value,
                detail="点名裁定编号在库中不存在，不得作为归类依据",
            )

        active, status_reason, successor_id = self._chain.is_ruling_active_at(rid, query_ts)
        if active and ref.role != "REPEAL_CHAIN":
            return None

        successor_rec = records_by_id.get(successor_id) if successor_id else None
        successor_hs = normalize_hs_code(successor_rec.hs_code) if successor_rec else None
        current_hs = normalize_hs_code(rec.hs_code)
        shift = bool(successor_hs and current_hs and current_hs != successor_hs)

        # 废止/替代链宣告语境中的编号（如现行裁定「同时废止 OLD」）：
        # 只做链上留痕与替代追踪，永远不作为本次答复的冲突或依据问题升级。
        if ref.role == "REPEAL_CHAIN":
            return NamedReferenceIssue(
                reference_id=rid,
                reference_kind="RULING_ID",
                source=ref.source,
                context_excerpt=ref.context_excerpt,
                role=ref.role,
                issue_code=NamedReferenceIssueCode.REPEAL_CHAIN_MENTION.value,
                status_at_query=status_reason,
                operative=False,
                successor_ruling_id=successor_id or rec.superseded_by,
                successor_hs_code=successor_hs,
                classification_shift=shift,
                action=NamedReferenceAction.DISCLOSED_CHAIN_NOTICE.value,
                detail="废止/替代链宣告中的旧节点，已由现行链节点承接，不作为本次答复依据",
            )

        if status_reason == "EFFECTIVE_WINDOW_EXPIRED":
            code = NamedReferenceIssueCode.NAMED_RULING_EXPIRED.value
        elif status_reason == "NOT_YET_EFFECTIVE":
            code = NamedReferenceIssueCode.NAMED_RULING_NOT_YET_EFFECTIVE.value
        else:
            code = NamedReferenceIssueCode.NAMED_RULING_ABOLISHED.value

        operative = ref.role in ("OPERATIVE_BASIS", "UNKNOWN")
        escalate_shift = (
            operative
            and bool(self._policy.get("escalate_on_operative_shift", True))
            and shift
            and successor_id is not None
        )
        if escalate_shift:
            action = NamedReferenceAction.ESCALATE_OPERATIVE_SHIFT.value
            detail = (
                f"操作性点名参考 {rid} 在 {query_ts} 处于 {status_reason}，"
                f"现行替代 {successor_id} 税号由 {current_hs} 迁移为 {successor_hs}，"
                "归类依据链发生实质迁移，需关务复核"
            )
        else:
            action = NamedReferenceAction.EXCLUDED_FROM_BASIS.value
            detail = (
                f"操作性点名参考 {rid} 在 {query_ts} 处于 {status_reason}，"
                f"已移出归类依据链"
                + (f"，追踪到现行替代 {successor_id}（税号 {successor_hs}）" if successor_id else "，无现行替代")
            )
        return NamedReferenceIssue(
            reference_id=rid,
            reference_kind="RULING_ID",
            source=ref.source,
            context_excerpt=ref.context_excerpt,
            role=ref.role,
            issue_code=code,
            status_at_query=status_reason,
            operative=operative,
            successor_ruling_id=successor_id or rec.superseded_by,
            successor_hs_code=successor_hs,
            classification_shift=shift,
            action=action,
            detail=detail,
        )

    def _build_hs_reference_issue(
        self,
        ref: Any,
        records_by_id: dict[str, Any],
        query_ts: str,
        primary_hs_norm: str | None,
    ) -> NamedReferenceIssue | None:
        hs = ref.reference_id
        # 主裁定自身归类决定句中的税号由 M6 保形核验负责，不在此重复立案。
        if primary_hs_norm and hs == primary_hs_norm and ref.role == "REPEAL_CHAIN":
            return None
        matches = [r for r in records_by_id.values() if normalize_hs_code(r.hs_code) == hs]
        inactive_match = None
        for rec in matches:
            active, reason = ruling_is_effective_at_timestamp(rec, query_ts)
            if not active:
                inactive_match = (rec, reason)
                break
        if inactive_match is None:
            return None
        rec, reason = inactive_match
        active, status_reason, successor_id = self._chain.is_ruling_active_at(rec.ruling_id, query_ts)
        successor_rec = records_by_id.get(successor_id) if successor_id else None
        successor_hs = normalize_hs_code(successor_rec.hs_code) if successor_rec else None
        shift = bool(successor_hs and normalize_hs_code(rec.hs_code) != successor_hs)
        chain_role = ref.role == "REPEAL_CHAIN"
        return NamedReferenceIssue(
            reference_id=hs,
            reference_kind="HS_CODE",
            source=ref.source,
            context_excerpt=ref.context_excerpt,
            role=ref.role,
            issue_code=NamedReferenceIssueCode.REPEAL_CHAIN_MENTION.value
            if chain_role
            else (NamedReferenceIssueCode.NAMED_RULING_ABOLISHED.value
                  if reason in ("ABOLISHED_AT_QUERY_TIME", "STATUS_ABOLISHED")
                  else NamedReferenceIssueCode.NAMED_RULING_EXPIRED.value),
            status_at_query=status_reason or reason,
            operative=not chain_role and ref.role != "REPEAL_CHAIN",
            successor_ruling_id=successor_id or rec.superseded_by,
            successor_hs_code=successor_hs,
            classification_shift=shift,
            action=NamedReferenceAction.DISCLOSED_CHAIN_NOTICE.value
            if chain_role
            else NamedReferenceAction.EXCLUDED_FROM_BASIS.value,
            detail=f"税号点名 {hs} 映射到时点失效裁定 {rec.ruling_id}（{reason}）",
        )

    # ------------------------------------------------------------------
    # 口径决策
    # ------------------------------------------------------------------
    def _decide_answer_caliber(
        self,
        *,
        candidates: tuple[Any, ...],
        issues: tuple[NamedReferenceIssue, ...],
        event_audit: tuple[AbolitionEventAudit, ...],
        excluded_events: int,
        confidence: float,
        query_ts: str,
        district: str,
        snapshot_digest: str,
        retrieval_chain_digest: str | None,
    ) -> ConflictAdjudication:
        primary_candidate = next((c for c in candidates if c.is_primary), candidates[0] if candidates else None)
        competitive = [c for c in candidates if c.applicability == "COMPETITIVE_CONFLICT"]
        port_parallels = [c for c in candidates if c.applicability == "PORT_PARALLEL"]
        shift_issues = [i for i in issues if i.action == NamedReferenceAction.ESCALATE_OPERATIVE_SHIFT.value]
        partial_issues = [i for i in issues if i.action == NamedReferenceAction.EXCLUDED_FROM_BASIS.value]
        chain_notices = [i for i in issues if i.action == NamedReferenceAction.DISCLOSED_CHAIN_NOTICE.value]

        type_codes = self._collect_type_codes(candidates, issues, event_audit)
        metrics = self._base_metrics(candidates, issues, excluded_events, confidence)

        # 3. 操作性点名废止 + 税号迁移 -> 从严转复核
        if shift_issues and bool(self._policy.get("escalate_on_operative_shift", True)):
            ids = ",".join(i.reference_id for i in shift_issues)
            reason = f"OPERATIVE_NAMED_REFERENCE_ABOLISHED_CLASSIFICATION_SHIFT:{ids}"
            handoff = build_review_handoff(
                reason_code="OPERATIVE_NAMED_REFERENCE_CLASSIFICATION_SHIFT",
                primary=primary_candidate,
                candidates=candidates,
                issues=issues,
                district=district,
                query_ts=query_ts,
            )
            notes = tuple(
                f"局部废止裁定：点名参考 {i.reference_id}（{i.reference_kind}）在 {query_ts} 已"
                f"{i.status_at_query}，现行替代 {i.successor_ruling_id} 税号为 {i.successor_hs_code}，"
                f"与原归类口径 {i.reference_id if i.reference_kind == 'HS_CODE' else ''} 发生迁移；"
                "为防误导申报，本单不给确定性税号，转关务复核。"
                for i in shift_issues
            )
            return self._verdict(
                caliber=ConflictCaliber.ESCALATE_CUSTOMS_REVIEW,
                decision_status="ESCALATE_CUSTOMS_REVIEW",
                primary=None,
                hs=None,
                codes=type_codes,
                candidates=candidates,
                notes=notes,
                issues=issues,
                audit=event_audit,
                reason=reason,
                handoff=handoff,
                snapshot_digest=snapshot_digest,
                retrieval_digest=retrieval_chain_digest,
                metrics=metrics,
                excluded=excluded_events,
            )

        # 4/5. 多税号冲突：决定性领先 -> 主命中+差异说明；近势 -> 全拒转复核
        if competitive and primary_candidate is not None:
            challenger = strongest_challenger(candidates)
            assert challenger is not None
            decisive, lead_metrics = primary_is_decisive(
                primary_candidate, challenger, self._policy, confidence
            )
            metrics.update(lead_metrics)
            metrics["competitive_conflict_count"] = float(len(competitive))
            if decisive:
                notes = render_difference_notes(
                    primary_candidate, competitive, decisive=True, district=district
                )
                notes = self._append_chain_notice_notes(notes, chain_notices)
                return self._verdict(
                    caliber=ConflictCaliber.ANSWER_WITH_DIFFERENCE_DISCLOSURE,
                    decision_status="GROUNDED_ANSWER",
                    primary=primary_candidate.ruling_id,
                    hs=primary_candidate.hs_code,
                    codes=tuple(dict.fromkeys((*type_codes, "MULTI_HS_CODE_CONFLICT"))),
                    candidates=candidates,
                    notes=notes,
                    issues=issues,
                    audit=event_audit,
                    reason=None,
                    handoff={},
                    snapshot_digest=snapshot_digest,
                    retrieval_digest=retrieval_chain_digest,
                    metrics=metrics,
                    excluded=excluded_events,
                )
            reason = (
                "MULTI_HS_CONFLICT_NEAR_TIE_NO_DECIDING_LEAD:"
                f"primary={primary_candidate.ruling_id}({primary_candidate.hs_code}) vs "
                f"challenger={challenger.ruling_id}({challenger.hs_code})"
            )
            notes = render_difference_notes(
                primary_candidate, competitive, decisive=False, district=district
            )
            handoff = build_review_handoff(
                reason_code="MULTI_HS_CODE_CONFLICT_NEAR_TIE",
                primary=primary_candidate,
                candidates=candidates,
                issues=issues,
                district=district,
                query_ts=query_ts,
            )
            return self._verdict(
                caliber=ConflictCaliber.ESCALATE_CUSTOMS_REVIEW,
                decision_status="ESCALATE_CUSTOMS_REVIEW",
                primary=None,
                hs=None,
                codes=tuple(dict.fromkeys((*type_codes, "MULTI_HS_CODE_CONFLICT"))),
                candidates=candidates,
                notes=notes,
                issues=issues,
                audit=event_audit,
                reason=reason,
                handoff=handoff,
                snapshot_digest=snapshot_digest,
                retrieval_digest=retrieval_chain_digest,
                metrics=metrics,
                excluded=excluded_events,
            )

        # 6. 局部点名废止（非迁移、主裁定自身依据成立）-> 剔除+说明后照答
        if partial_issues and primary_candidate is not None:
            notes = tuple(
                f"局部废止说明：点名参考 {i.reference_id}（{i.reference_kind}）在 {query_ts} "
                f"处于 {i.status_at_query}，已从归类依据链剔除"
                + (f"；现行替代裁定 {i.successor_ruling_id}（税号 {i.successor_hs_code}）可作衔接核对"
                   if i.successor_ruling_id else "；暂无现行替代")
                + f"。本答复依据现行有效主裁定 {primary_candidate.ruling_id}（税号 {primary_candidate.hs_code}）"
                "经逐句保形核验的归类决定作出，废止参考不作为申报依据。"
                for i in partial_issues
            )
            notes = self._append_chain_notice_notes(notes, chain_notices)
            return self._verdict(
                caliber=ConflictCaliber.ANSWER_WITH_PARTIAL_ABOLITION_NOTICE,
                decision_status="GROUNDED_ANSWER",
                primary=primary_candidate.ruling_id,
                hs=primary_candidate.hs_code,
                codes=tuple(dict.fromkeys((*type_codes, "PARTIAL_NAMED_ABOLITION"))),
                candidates=candidates,
                notes=notes,
                issues=issues,
                audit=event_audit,
                reason=None,
                handoff={},
                snapshot_digest=snapshot_digest,
                retrieval_digest=retrieval_chain_digest,
                metrics=metrics,
                excluded=excluded_events,
            )

        # 7. 不同口岸同系并行 -> 口岸并行说明（不视作时段冲突）
        if port_parallels and primary_candidate is not None:
            notes = tuple(
                f"口岸并行说明：同系预裁定 {c.ruling_id}（口岸范围 {c.port_scope}，税号 {c.hs_code}）"
                f"与主命中 {primary_candidate.ruling_id}（口岸范围 {primary_candidate.port_scope}）"
                "分属不同口岸关区，按口径互不视作生效时段冲突；本次按申报关区 "
                f"{district} 适用的主命中口径 {primary_candidate.hs_code} 答复，"
                "其他口岸同系裁定仅供跨关区核对。"
                for c in port_parallels
            )
            notes = self._append_chain_notice_notes(notes, chain_notices)
            return self._verdict(
                caliber=ConflictCaliber.ANSWER_WITH_PORT_PARALLEL_NOTE,
                decision_status="GROUNDED_ANSWER",
                primary=primary_candidate.ruling_id,
                hs=primary_candidate.hs_code,
                codes=tuple(dict.fromkeys((*type_codes, "CROSS_PORT_SAME_SERIES"))),
                candidates=candidates,
                notes=notes,
                issues=issues,
                audit=event_audit,
                reason=None,
                handoff={},
                snapshot_digest=snapshot_digest,
                retrieval_digest=retrieval_chain_digest,
                metrics=metrics,
                excluded=excluded_events,
            )

        # 8. 无冲突：直接答复（废止链宣告仅作结构化留痕与提示）
        notes = self._append_chain_notice_notes((), chain_notices)
        return self._verdict(
            caliber=ConflictCaliber.DIRECT_ANSWER,
            decision_status="GROUNDED_ANSWER",
            primary=primary_candidate.ruling_id if primary_candidate else None,
            hs=primary_candidate.hs_code if primary_candidate else None,
            codes=type_codes,
            candidates=candidates,
            notes=notes,
            issues=issues,
            audit=event_audit,
            reason=None,
            handoff={},
            snapshot_digest=snapshot_digest,
            retrieval_digest=retrieval_chain_digest,
            metrics=metrics,
            excluded=excluded_events,
        )

    # ------------------------------------------------------------------
    # 小工具
    # ------------------------------------------------------------------
    @staticmethod
    def _append_chain_notice_notes(
        notes: Sequence[str],
        chain_notices: Sequence[NamedReferenceIssue],
    ) -> tuple[str, ...]:
        extra = tuple(
            f"废止链提示：点名编号 {i.reference_id} 的废止/替代宣告已在裁定原文中确认"
            + (f"，现行链节点为 {i.successor_ruling_id}" if i.successor_ruling_id else "")
            + "；该旧节点不进入本次答复引用。"
            for i in chain_notices
        )
        return tuple(notes) + extra

    @staticmethod
    def _collect_type_codes(
        candidates: Sequence[Any],
        issues: Sequence[NamedReferenceIssue],
        event_audit: Sequence[AbolitionEventAudit],
    ) -> tuple[str, ...]:
        codes: list[str] = []
        if any(c.applicability == "COMPETITIVE_CONFLICT" for c in candidates):
            codes.append("MULTI_HS_CODE_CONFLICT")
        if any(c.applicability == "PORT_PARALLEL" for c in candidates):
            codes.append("CROSS_PORT_SAME_SERIES")
        if any(i.action == NamedReferenceAction.ESCALATE_OPERATIVE_SHIFT.value for i in issues):
            codes.append("OPERATIVE_REFERENCE_CLASSIFICATION_SHIFT")
        if any(i.action == NamedReferenceAction.EXCLUDED_FROM_BASIS.value for i in issues):
            codes.append("PARTIAL_NAMED_ABOLITION")
        if any(e.disposition != "REFLECTED_IN_SNAPSHOT" for e in event_audit):
            codes.append("CONCURRENT_ABOLITION_EVENTS_ISOLATED")
        return tuple(codes)

    @staticmethod
    def _base_metrics(
        candidates: Sequence[Any],
        issues: Sequence[NamedReferenceIssue],
        excluded_events: int,
        confidence: float,
    ) -> dict[str, float]:
        return {
            "candidate_count": float(len(candidates)),
            "competitive_conflict_count": float(
                sum(1 for c in candidates if c.applicability == "COMPETITIVE_CONFLICT")
            ),
            "port_parallel_count": float(
                sum(1 for c in candidates if c.applicability == "PORT_PARALLEL")
            ),
            "named_reference_issue_count": float(len(issues)),
            "concurrent_abolitions_excluded": float(excluded_events),
            "calibrated_confidence": round(float(confidence), 4),
        }

    def _verdict(
        self,
        *,
        caliber: ConflictCaliber,
        decision_status: str,
        primary: str | None,
        hs: str | None,
        codes: tuple[str, ...],
        candidates: Sequence[ConflictCandidate],
        notes: Sequence[str],
        issues: Sequence[NamedReferenceIssue],
        audit: Sequence[AbolitionEventAudit],
        reason: str | None,
        handoff: dict[str, Any],
        snapshot_digest: str,
        retrieval_digest: str | None,
        metrics: dict[str, float],
        excluded: int,
    ) -> ConflictAdjudication:
        return ConflictAdjudication(
            caliber=caliber,
            decision_status=decision_status,
            reply_caliber=caliber.value,
            primary_ruling_id=primary,
            resolved_hs_code=hs,
            conflict_type_codes=codes,
            candidates=tuple(candidates),
            difference_notes=tuple(notes),
            named_reference_issues=tuple(issues),
            abolition_event_audit=tuple(audit),
            escalation_reason=reason,
            review_handoff=handoff,
            snapshot_digest=snapshot_digest,
            retrieval_chain_digest=retrieval_digest,
            policy_version=self.policy_version,
            metrics=metrics,
            concurrent_abolitions_excluded=excluded,
        )
