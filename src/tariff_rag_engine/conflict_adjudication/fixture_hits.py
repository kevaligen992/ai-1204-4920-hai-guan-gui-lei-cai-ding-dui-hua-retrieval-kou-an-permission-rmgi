"""为冲突裁定诊断与单元测试构造确定性的 :class:`RetrievedRulingHit`。

真实检索路径由 M4 产出命中；M8 裁定逻辑只依赖命中上的位序/分数/覆盖度与原文，
因此诊断套件与测试可用本助手按指定证据剖面构造命中，逐分支锁定答复口径。
"""

from __future__ import annotations

from tariff_rag_engine.abolish_chain_resolver.contracts import CustomsRulingRecord
from tariff_rag_engine.ruling_hybrid_matcher.contracts import RetrievedRulingHit


def make_synthetic_hit(
    record: CustomsRulingRecord,
    *,
    hit_rank: int = 1,
    rrf_score: float = 0.016,
    lexical_score: float = 10.0,
    semantic_score: float = 0.4,
    lexical_rank: int = 1,
    semantic_rank: int = 1,
    term_overlap_ratio: float = 0.5,
) -> RetrievedRulingHit:
    """基于已登记裁定记录构造命中，并把最佳证据切片锚定到原文中的税号区间。"""
    raw = record.raw_text or ""
    hs = record.hs_code or ""
    start = raw.find(hs) if hs else -1
    if start < 0:
        start = 0
    end = min(len(raw), start + len(hs)) if hs else min(len(raw), 80)
    excerpt = raw[start:end] if end > start else raw[: min(120, len(raw))]
    return RetrievedRulingHit(
        ruling_id=record.ruling_id,
        hs_code=record.hs_code,
        title=record.title,
        port_scope=record.port_scope,
        version=record.version,
        rrf_score=float(rrf_score),
        lexical_score=float(lexical_score),
        semantic_score=float(semantic_score),
        lexical_rank=int(lexical_rank),
        semantic_rank=int(semantic_rank),
        term_overlap_ratio=float(term_overlap_ratio),
        best_section_id=f"{record.ruling_id}#SYN",
        best_section_excerpt=excerpt,
        best_section_start=start,
        best_section_end=end,
        raw_text=raw,
    )
