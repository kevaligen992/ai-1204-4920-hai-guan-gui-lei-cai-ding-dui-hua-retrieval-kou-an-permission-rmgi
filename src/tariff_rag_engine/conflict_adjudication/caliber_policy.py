"""M8 答复口径裁定的纯策略内核：候选分类、竞争冲突门槛、主命中决定性与文案渲染。

全部函数无 IO、无随机数，便于单元测试逐分支锁定口径；阈值来自
``configs/tariff_rag_policy.json -> conflict`` 策略块。
"""

from __future__ import annotations

import unicodedata
from typing import Any, Sequence

from tariff_rag_engine.conflict_adjudication.contracts import (
    CandidateApplicability,
    ConflictCandidate,
)
from tariff_rag_engine.ruling_hybrid_matcher.contracts import RetrievedRulingHit

POLICY_VERSION = "conflict-caliber-v1"

DEFAULT_CONFLICT_POLICY: dict[str, Any] = {
    "policy_version": POLICY_VERSION,
    # 进入「竞争性税号冲突」的证据门槛：次席命中必须与主命中证据强度可比，
    # 避免把 top-k 中仅因共享零散词元而召回的异税号主题误判为冲突。
    "challenger_min_term_overlap": 0.25,
    "challenger_min_lexical_score": 1.0,
    "explicit_named_always_competitive": True,
    # 主命中决定性门槛（需同时满足通道双领先与至少一项实质证据余量）。
    "decisive_overlap_gap": 0.10,
    "decisive_lex_ratio": 1.6,
    "disclosure_min_confidence": 0.55,
    # 局部点名废止且替代链发生税号迁移时是否从严转复核。
    "escalate_on_operative_shift": True,
}


def conflict_policy(config: dict[str, Any] | None) -> dict[str, Any]:
    """合并用户策略与默认阈值（用户配置覆盖默认值）。"""
    merged = dict(DEFAULT_CONFLICT_POLICY)
    if config:
        for key, value in config.items():
            if key in DEFAULT_CONFLICT_POLICY or key == "policy_version":
                merged[key] = value
    return merged


def normalize_hs_code(code: str | None) -> str:
    """归一化税号：NFKC、全角点转半角、去空白，用于跨命中税号一致性比较。"""
    if code is None:
        return ""
    normalized = unicodedata.normalize("NFKC", str(code))
    return normalized.replace("．", ".").replace(" ", "").strip()


def port_scope_rank(scope: str, customs_district: str) -> int:
    """口岸适用优先级：申报关区本地裁定(0) < GLOBAL 全国裁定(1) < 其他口岸(2)。"""
    if not scope:
        return 3
    if scope == customs_district:
        return 0
    if scope == "GLOBAL":
        return 1
    return 2


def _hit_to_candidate(
    hit: RetrievedRulingHit,
    hit_rank: int,
    primary_hit: RetrievedRulingHit,
    primary_record_family: str | None,
    record_family: str | None,
    record_port_scope: str | None,
    district: str,
    explicit_ids: set[str],
    cfg: dict[str, Any],
) -> ConflictCandidate:
    primary_id = primary_hit.ruling_id
    is_primary = hit.ruling_id == primary_id
    normalized_hs = normalize_hs_code(hit.hs_code)
    primary_hs = normalize_hs_code(primary_hit.hs_code)

    applicability = CandidateApplicability.NON_COMPETITIVE.value
    reason = ""

    if is_primary:
        applicability = CandidateApplicability.PRIMARY.value
        reason = "retrieval_primary_grounded"

    # 同系跨口岸并行判定：主命中与当前命中同属一个归类家族但口岸范围不同，
    # 按业务口径互不视作时段冲突（真正的异税号竞争在下方分支处理）。
    primary_port = primary_hit.port_scope
    side_port = record_port_scope or hit.port_scope
    same_series_cross_port = (
        bool(primary_record_family)
        and record_family == primary_record_family
        and side_port != primary_port
    )

    if not is_primary:
        if same_series_cross_port:
            applicability = CandidateApplicability.PORT_PARALLEL.value
            reason = (
                f"same_series_diff_port:{record_family}:{primary_port}->{side_port};"
                "not_a_time_window_conflict"
            )
        elif normalized_hs == primary_hs:
            applicability = CandidateApplicability.NON_COMPETITIVE.value
            reason = "same_hs_code_corroboration"
        else:
            explicit_named = (
                bool(cfg.get("explicit_named_always_competitive", True))
                and hit.ruling_id in explicit_ids
            )
            overlap_ok = hit.term_overlap_ratio >= float(cfg["challenger_min_term_overlap"])
            lex_ok = hit.lexical_score >= float(cfg["challenger_min_lexical_score"])
            if explicit_named or (overlap_ok and lex_ok):
                applicability = CandidateApplicability.COMPETITIVE_CONFLICT.value
                reason = (
                    f"distinct_hs_competitive:{primary_hs}!= {normalized_hs};"
                    f"overlap={hit.term_overlap_ratio:.3f} lex={hit.lexical_score:.2f}"
                )
            else:
                reason = (
                    f"distinct_hs_below_competition_gate:{primary_hs}!={normalized_hs};"
                    f"overlap={hit.term_overlap_ratio:.3f}<{cfg['challenger_min_term_overlap']} "
                    f"or lex={hit.lexical_score:.2f}<{cfg['challenger_min_lexical_score']}"
                )

    # 主导含义：主命中在词法/语义两个通道的名次都更靠前（rank 数值更小）。
    dominates = (
        not is_primary
        and primary_hit.lexical_rank < hit.lexical_rank
        and primary_hit.semantic_rank < hit.semantic_rank
    )
    overlap_gap = round(primary_hit.term_overlap_ratio - hit.term_overlap_ratio, 6)

    return ConflictCandidate(
        ruling_id=hit.ruling_id,
        hs_code=normalized_hs or hit.hs_code,
        title=hit.title,
        port_scope=side_port,
        family_key=record_family,
        hit_rank=hit_rank,
        rrf_score=round(hit.rrf_score, 9),
        lexical_score=round(hit.lexical_score, 6),
        semantic_score=round(hit.semantic_score, 6),
        lexical_rank=hit.lexical_rank,
        semantic_rank=hit.semantic_rank,
        term_overlap_ratio=round(hit.term_overlap_ratio, 6),
        applicability=applicability,
        is_primary=is_primary,
        channel_dominates_primary=dominates,
        evidence_overlap_gap=overlap_gap,
        difference_reason=reason,
    )


def classify_candidates(
    hits: Sequence[RetrievedRulingHit],
    records_by_id: dict[str, Any],
    *,
    primary_ruling_id: str | None,
    customs_district: str,
    explicit_ruling_ids: Sequence[str] = (),
    config: dict[str, Any] | None = None,
) -> tuple[ConflictCandidate, ...]:
    """把检索命中逐条分类为 PRIMARY / COMPETITIVE_CONFLICT / PORT_PARALLEL / NON_COMPETITIVE。"""
    cfg = conflict_policy(config)
    if not hits:
        return ()
    primary_hit = next((h for h in hits if h.ruling_id == primary_ruling_id), hits[0])
    primary_rec = records_by_id.get(primary_hit.ruling_id)
    primary_family = getattr(primary_rec, "ruling_family_key", None)
    explicit_ids = {str(rid).strip().upper() for rid in explicit_ruling_ids}

    candidates: list[ConflictCandidate] = []
    for rank, hit in enumerate(hits, start=1):
        rec = records_by_id.get(hit.ruling_id)
        family = getattr(rec, "ruling_family_key", None)
        port_scope = getattr(rec, "port_scope", None)
        candidates.append(
            _hit_to_candidate(
                hit,
                rank,
                primary_hit,
                primary_family,
                family,
                port_scope,
                customs_district,
                explicit_ids,
                cfg,
            )
        )
    return tuple(candidates)


def strongest_challenger(candidates: Sequence[ConflictCandidate]) -> ConflictCandidate | None:
    """取竞争性异税号候选中排序最靠前（hit_rank 最小）者作为主比较对手。"""
    challengers = [
        c for c in candidates if c.applicability == CandidateApplicability.COMPETITIVE_CONFLICT.value
    ]
    if not challengers:
        return None
    return sorted(challengers, key=lambda c: (c.hit_rank, c.ruling_id))[0]


def primary_is_decisive(
    primary: ConflictCandidate,
    challenger: ConflictCandidate,
    cfg: dict[str, Any],
    calibrated_confidence: float,
) -> tuple[bool, dict[str, float]]:
    """判定主命中是否对冲突对手形成决定性证据领先。

    必须同时满足：
    - 主命中在 BM25 词法与语义两个通道的名次均严格更靠前（双通道主导）；
    - 存在实质证据余量（词元覆盖率差 ≥ 阈值，或词法分比 ≥ 阈值）；
    - 温度校准置信度不低于差异说明口径下限。
    """
    dominance = primary.lexical_rank < challenger.lexical_rank and primary.semantic_rank < challenger.semantic_rank
    overlap_gap = primary.term_overlap_ratio - challenger.term_overlap_ratio
    lex_ratio = primary.lexical_score / max(challenger.lexical_score, 1e-9)
    overlap_lead = overlap_gap >= float(cfg["decisive_overlap_gap"])
    lex_lead = lex_ratio >= float(cfg["decisive_lex_ratio"]) and primary.lexical_score > 0.0
    confidence_ok = calibrated_confidence >= float(cfg["disclosure_min_confidence"])
    decisive = bool(dominance and (overlap_lead or lex_lead) and confidence_ok)
    metrics = {
        "overlap_gap": round(overlap_gap, 6),
        "lexical_ratio": round(lex_ratio, 4),
        "calibrated_confidence": round(calibrated_confidence, 4),
        "channel_dominance": 1.0 if dominance else 0.0,
        "overlap_lead": 1.0 if overlap_lead else 0.0,
        "lex_lead": 1.0 if lex_lead else 0.0,
        "confidence_ok": 1.0 if confidence_ok else 0.0,
        "decisive": 1.0 if decisive else 0.0,
    }
    return decisive, metrics


def render_difference_notes(
    primary: ConflictCandidate,
    challengers: Sequence[ConflictCandidate],
    *,
    decisive: bool,
    district: str,
) -> tuple[str, ...]:
    """生成可直接附在答复单后的中文差异说明（不替申报人做最终决定）。"""
    notes: list[str] = []
    for side in challengers:
        port_hint = ""
        if side.port_scope != "GLOBAL":
            port_hint = f"，口岸范围 {side.port_scope}（申报关区 {district}）"
        notes.append(
            f"差异说明：竞争命中 {side.ruling_id} 给出税号 {side.hs_code}"
            f"（{side.title}）{port_hint}；"
            f"其检索位次 词法#{side.lexical_rank}/语义#{side.semantic_rank}、"
            f"词元覆盖 {side.term_overlap_ratio:.2f}、RRF {side.rrf_score:.5f}，"
            f"与主命中 {primary.ruling_id} 的税号 {primary.hs_code} 不一致。"
        )
    if decisive:
        notes.append(
            f"口径裁定：主命中 {primary.ruling_id} 在词法与语义两通道均居首且证据余量达到策略阈值，"
            f"按主命中税号 {primary.hs_code} 出具答复；上述异税号命中仅作差异披露，"
            "报关申报前应结合商品实际属性与主管海关意见复核，不得将差异税号自行并列申报。"
        )
    else:
        notes.append(
            "口径裁定：两份异税号命中证据强度近势、无单方可决定性领先，"
            "本答复单不给出确定性税号结论，已转关务复核并附候选比对交接表。"
        )
    return tuple(notes)


def build_review_handoff(
    *,
    reason_code: str,
    primary: ConflictCandidate | None,
    candidates: Sequence[ConflictCandidate],
    issues: Sequence[Any],
    district: str,
    query_ts: str,
) -> dict[str, Any]:
    """构造关务复核交接单要素。"""
    return {
        "handoff_type": "CUSTOMS_CLASSIFICATION_REVIEW",
        "reason_code": reason_code,
        "customs_district": district,
        "query_ts": query_ts,
        "suggested_primary_ruling_id": primary.ruling_id if primary else None,
        "suggested_primary_hs_code": primary.hs_code if primary else None,
        "conflict_candidates": [c.to_dict() for c in candidates if c.applicability in {
            CandidateApplicability.PRIMARY.value,
            CandidateApplicability.COMPETITIVE_CONFLICT.value,
            CandidateApplicability.PORT_PARALLEL.value,
        }],
        "named_reference_issues": [i.to_dict() for i in issues],
        "review_checklist": [
            "核对商品品名、规格、材质、用途与各候选裁定条文的吻合度",
            "核对各候选裁定在申报时点的生效/废止/替代状态与口岸授权范围",
            "核对税号差异对应的归类总规则、品目注释与本国子目注释",
            "由关务复核人确认唯一归类税号并签署复核意见",
        ],
    }
