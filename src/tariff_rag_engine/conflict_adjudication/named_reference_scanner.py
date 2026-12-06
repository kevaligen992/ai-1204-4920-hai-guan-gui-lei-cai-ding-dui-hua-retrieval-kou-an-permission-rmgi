"""点名参考扫描器：从预裁定条文与报关员咨询文本中提取被点名的裁定编号/税号及条款角色。

扫描只服务于 M8 的冲突裁定与口径说明，不替代 M1 的字符级保形 Offset 核验；
所有正则先经 NFKC 规范化（全角数字/全角点号归一），上下文摘录取自规范化文本。
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from typing import Sequence

# 兼容 GACC-2023-0101、SH2200-2025-0318、GACC-2024-PAREF 等编号形态：
# 前缀（字母+可选口岸数字）- 四位年份 - 3~12 位字母数字后缀（允许后缀含字母数字）。
RULING_ID_RE = re.compile(
    r"(?<![A-Z0-9-])([A-Z]{2,8}\d{0,4})-(\d{4})-([A-Z0-9]{3,12})(?![A-Z0-9-])"
)
HS_CODE_RE = re.compile(r"(?<!\d)(\d{4})[.．\s]?(\d{4}(?:\d{2})?)(?!\d)")

# 废止/替代链宣告语境：被点名编号是被收口/被替代的旧裁定，而非当前归类依据。
REPEAL_CUE_RE = re.compile(
    r"(?:同时废止|予以废止|已废止|废止\s*[A-Z0-9\-]{6,}|作废|停止执行|"
    r"被.{0,12}替代|由\s*[A-Z0-9\-]{6,}\s*替代|取代|旧版|原(?:预)?裁定|"
    r"替代(?:旧版|原)?|废止替代链)"
)
# 归类依据性引用语境：点名参考被当作归类口径/依据沿用或援引。
OPERATIVE_CUE_RE = re.compile(
    r"(?:参照|参考|沿用|援引|引用|根据|依据|按照|依照|按).{0,24}?"
    r"(?:预裁定|裁定|公告|编号|口径|决定|条款|文号)?"
)
# 归类决定句式中出现的税号属于裁定自身结论，不是外部点名参考。
DECISION_CLAUSE_RE = re.compile(r"(?:归类决定|归入税则号列|应归入|税则号列|归入)")
CLAUSE_BOUNDARY_RE = re.compile(r"[。；;！？!?\n\r]+")
MAX_CONTEXT_CHARS = 160


@dataclass(frozen=True)
class ScannedReference:
    """扫描到的一个点名参考及其语境角色。"""

    reference_id: str
    reference_kind: str  # RULING_ID / HS_CODE
    context_excerpt: str
    role: str  # OPERATIVE_BASIS / REPEAL_CHAIN / UNKNOWN
    source: str


def normalize_text(text: str) -> str:
    """NFKC 归一并把全角点号统一为半角点号，便于编号/税号正则命中。"""
    normalized = unicodedata.normalize("NFKC", str(text))
    return normalized.replace("．", ".")


def _clause_window(text: str, start: int, end: int, radius: int = 46) -> str:
    """提取匹配所在分句作为上下文；分句过长时退化为以匹配为中心的定长窗口。

    以句末标点（。；！？与换行）为分句边界，避免相邻句子中的「废止」线索
    跨句污染本参考的角色判定；截取出的上下文压缩空白并限制长度。
    """
    boundary_positions = [m.start() for m in CLAUSE_BOUNDARY_RE.finditer(text)]
    seg_start = 0
    for pos in boundary_positions:
        if pos < start:
            seg_start = pos + 1
        else:
            break
    seg_end = len(text)
    for pos in boundary_positions:
        if pos >= end:
            seg_end = pos
            break

    excerpt = text[seg_start:seg_end].strip()
    if len(excerpt) > MAX_CONTEXT_CHARS:
        left = max(0, start - radius)
        right = min(len(text), end + radius)
        excerpt = text[left:right].strip()
    return re.sub(r"\s+", " ", excerpt)[:MAX_CONTEXT_CHARS]


def classify_context_role(context: str, *, reference_id: str, kind: str) -> str:
    """根据上下文线索判定点名参考是依据性引用还是废止链宣告。

    废止线索优先（同一句中明确「废止 X / 由 Y 替代」时，X 是链上旧节点）；
    否则命中参照/依据类线索判为 OPERATIVE_BASIS；税号出现在归类决定句中视为裁定自身结论。
    """
    if REPEAL_CUE_RE.search(context):
        # 「由 GACC-NEW 替代 GACC-OLD」句式中，紧邻替代动词的编号才是被替代者；
        # 扫描器对每个编号各自取窗，窗口内只要出现废止/替代线索即按链宣告处理。
        return "REPEAL_CHAIN"
    if kind == "HS_CODE" and DECISION_CLAUSE_RE.search(context):
        return "REPEAL_CHAIN"  # 自身归类决定中的税号，按「非外部依据引用」中性隔离
    if OPERATIVE_CUE_RE.search(context):
        return "OPERATIVE_BASIS"
    return "UNKNOWN"


def scan_named_references(text: str, source: str) -> tuple[ScannedReference, ...]:
    """扫描单段文本中的全部裁定编号与税号点名（去重保序）。"""
    if not text:
        return ()
    normalized = normalize_text(text)
    found: list[ScannedReference] = []
    seen: set[tuple[str, str]] = set()

    for match in RULING_ID_RE.finditer(normalized.upper()):
        # normalized.upper() 后下标与 normalized 一致（ASCII 编号场景）
        rid = match.group(0)
        key = ("RULING_ID", rid)
        if key in seen:
            continue
        seen.add(key)
        context = _clause_window(normalized, match.start(), match.end())
        role = classify_context_role(context, reference_id=rid, kind="RULING_ID")
        found.append(
            ScannedReference(
                reference_id=rid,
                reference_kind="RULING_ID",
                context_excerpt=context,
                role=role,
                source=source,
            )
        )

    for match in HS_CODE_RE.finditer(normalized):
        hs = f"{match.group(1)}.{match.group(2)}"
        key = ("HS_CODE", hs)
        if key in seen:
            continue
        seen.add(key)
        context = _clause_window(normalized, match.start(), match.end())
        role = classify_context_role(context, reference_id=hs, kind="HS_CODE")
        found.append(
            ScannedReference(
                reference_id=hs,
                reference_kind="HS_CODE",
                context_excerpt=context,
                role=role,
                source=source,
            )
        )
    return tuple(found)


def scan_sources(
    *,
    query_text: str,
    ruling_texts: dict[str, str],
    explicit_ruling_ids: tuple[str, ...] | Sequence[str] = (),
) -> tuple[ScannedReference, ...]:
    """汇总咨询文本、各命中裁定原文与报关员显式指名编号的点名参考。

    同一编号在多个来源出现时合并为一条（保留最强角色：OPERATIVE_BASIS > UNKNOWN >
    REPEAL_CHAIN，并保留首个非空上下文与全部来源标记由调用方按需处理）。
    """
    from collections import OrderedDict

    merged: "OrderedDict[tuple[str, str], ScannedReference]" = OrderedDict()
    sources: list[tuple[str, str]] = [("QUERY_TURN", query_text)]
    sources.extend((f"RULING_TEXT:{rid}", raw) for rid, raw in ruling_texts.items())

    for source, text in sources:
        for ref in scan_named_references(text, source):
            key = (ref.reference_kind, ref.reference_id)
            existing = merged.get(key)
            if existing is None:
                merged[key] = ref
                continue
            role_rank = {"OPERATIVE_BASIS": 3, "UNKNOWN": 2, "REPEAL_CHAIN": 1}
            role = ref.role if role_rank.get(ref.role, 0) > role_rank.get(existing.role, 0) else existing.role
            context = existing.context_excerpt or ref.context_excerpt
            merged[key] = ScannedReference(
                reference_id=existing.reference_id,
                reference_kind=existing.reference_kind,
                context_excerpt=context,
                role=role,
                source=f"{existing.source}|{ref.source}" if ref.source not in existing.source else existing.source,
            )

    for rid in explicit_ruling_ids:
        rid = str(rid).strip().upper()
        if not rid:
            continue
        key = ("RULING_ID", rid)
        if key in merged:
            existing = merged[key]
            # 报关员在多轮中显式指名，视为依据性点名，除非原文语境已明确是废止链宣告。
            if existing.role == "REPEAL_CHAIN":
                continue
            merged[key] = ScannedReference(
                reference_id=rid,
                reference_kind="RULING_ID",
                context_excerpt=existing.context_excerpt,
                role="OPERATIVE_BASIS",
                source=f"{existing.source}|EXPLICIT_REQUEST"
                if "EXPLICIT_REQUEST" not in existing.source
                else existing.source,
            )
        else:
            merged[key] = ScannedReference(
                reference_id=rid,
                reference_kind="RULING_ID",
                context_excerpt="",
                role="OPERATIVE_BASIS",
                source="EXPLICIT_REQUEST",
            )
    return tuple(merged.values())
