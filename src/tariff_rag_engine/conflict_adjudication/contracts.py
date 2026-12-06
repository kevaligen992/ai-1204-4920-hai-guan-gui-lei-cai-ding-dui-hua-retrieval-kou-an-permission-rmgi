"""M8 多税号冲突命中与局部点名废止的答复口径裁定契约。

本模块位于 M6 核验之后、M7 落盘之前，是「匹配与核验入口」面对以下两类局面时的
统一裁定层：

1. 同一咨询时点存在两份（或以上）生效、授权且证据强度可比的命中，但其归类税号不一致
   （多税号冲突命中）；
2. 主命中条文或报关员点名参考中出现已废止 / 已过期的预裁定（局部点名废止）。

裁定输出六种可落盘的答复口径（:class:`ConflictCaliber`），并把差异说明、复核交接单、
点名废止链与并发废止事件审计全部结构化进答复单 ``conflict_adjudication`` 字段。
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from enum import Enum
from typing import Any


class ConflictCaliber(str, Enum):
    """冲突与局部废止局面下系统裁定的答复口径。"""

    DIRECT_ANSWER = "DIRECT_ANSWER"
    """无竞争性税号冲突、无未决点名废止：按既有 GROUNDED_ANSWER 正常交出答复单。"""

    ANSWER_WITH_DIFFERENCE_DISCLOSURE = "ANSWER_WITH_DIFFERENCE_DISCLOSURE"
    """主命中证据决定性领先：按主命中税号答复，同时附结构化差异说明与申报核对提示。"""

    ANSWER_WITH_PARTIAL_ABOLITION_NOTICE = "ANSWER_WITH_PARTIAL_ABOLITION_NOTICE"
    """局部点名的参考裁定已废止/过期，但现行主裁定自身归类依据经保形核验成立：
    剔除废止参考、追踪现行替代并附局部废止影响说明后照答。"""

    ANSWER_WITH_PORT_PARALLEL_NOTE = "ANSWER_WITH_PORT_PARALLEL_NOTE"
    """同系预裁定分布于不同口岸，互不视作时段冲突；按申报口岸适用口径答复并附口岸并行说明。"""

    ESCALATE_CUSTOMS_REVIEW = "ESCALATE_CUSTOMS_REVIEW"
    """真实多税号冲突近势难决，或废止参考触及归类依据且替代链发生税号迁移：
    从严全拒给出税号结论，答复单转为关务复核交接单。"""

    RECOMPUTE_REJECTED = "RECOMPUTE_REJECTED"
    """重算目标为已废止裁定（再废）或延展窗口已过期裁定：拒绝重算并在答复单中留痕。"""

    GROUNDING_ABSTENTION = "GROUNDING_ABSTENTION"
    """上游 M6 已给出 OOD / 证据不足 / 越权不可用拒答，冲突裁定不覆盖其拒答结论。"""


class CandidateApplicability(str, Enum):
    """冲突候选在本次答复口径中的适用性归类。"""

    PRIMARY = "PRIMARY"
    COMPETITIVE_CONFLICT = "COMPETITIVE_CONFLICT"
    PORT_PARALLEL = "PORT_PARALLEL"
    NON_COMPETITIVE = "NON_COMPETITIVE"


class NamedReferenceIssueCode(str, Enum):
    """点名参考（裁定编号）在查询时点的问题码。"""

    NAMED_RULING_ABOLISHED = "NAMED_RULING_ABOLISHED"
    NAMED_RULING_EXPIRED = "NAMED_RULING_EXPIRED"
    NAMED_RULING_NOT_YET_EFFECTIVE = "NAMED_RULING_NOT_YET_EFFECTIVE"
    NAMED_RULING_NOT_FOUND = "NAMED_RULING_NOT_FOUND"
    REPEAL_CHAIN_MENTION = "REPEAL_CHAIN_MENTION"


class ReferenceRole(str, Enum):
    """点名参考在条文中的角色：归类依据性引用，还是废止/替代链宣告。"""

    OPERATIVE_BASIS = "OPERATIVE_BASIS"
    REPEAL_CHAIN = "REPEAL_CHAIN"
    UNKNOWN = "UNKNOWN"


class NamedReferenceAction(str, Enum):
    """对问题点名参考的处置动作。"""

    EXCLUDED_FROM_BASIS = "EXCLUDED_FROM_BASIS"
    DISCLOSED_CHAIN_NOTICE = "DISCLOSED_CHAIN_NOTICE"
    ESCALATE_OPERATIVE_SHIFT = "ESCALATE_OPERATIVE_SHIFT"
    KEPT_ACTIVE = "KEPT_ACTIVE"


class AbolitionEventDisposition(str, Enum):
    """并发废止事件相对本次点-in-time 裁定快照的处置。"""

    REFLECTED_IN_SNAPSHOT = "REFLECTED_IN_SNAPSHOT"
    EXCLUDED_FUTURE_AT_QUERY = "EXCLUDED_FUTURE_AT_QUERY"
    EXCLUDED_CONCURRENT_NOT_IN_SNAPSHOT = "EXCLUDED_CONCURRENT_NOT_IN_SNAPSHOT"
    REJECTED_ALREADY_ABOLISHED = "REJECTED_ALREADY_ABOLISHED"
    REJECTED_TARGET_NOT_FOUND = "REJECTED_TARGET_NOT_FOUND"


@dataclass(frozen=True)
class ConflictCandidate:
    """参与冲突裁定的单个检索命中及其证据位序与适用性判定。"""

    ruling_id: str
    hs_code: str
    title: str
    port_scope: str
    family_key: str | None
    hit_rank: int
    rrf_score: float
    lexical_score: float
    semantic_score: float
    lexical_rank: int
    semantic_rank: int
    term_overlap_ratio: float
    applicability: str
    is_primary: bool
    channel_dominates_primary: bool
    evidence_overlap_gap: float
    difference_reason: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class NamedReferenceIssue:
    """条文/咨询中点名的裁定参考及其在 query_ts 的废止态、角色与处置。"""

    reference_id: str
    reference_kind: str
    source: str
    context_excerpt: str
    role: str
    issue_code: str
    status_at_query: str
    operative: bool
    successor_ruling_id: str | None
    successor_hs_code: str | None
    classification_shift: bool
    action: str
    detail: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class AbolitionEventAudit:
    """并发废止事件的审计条目：证明哪些事件进入了裁定快照、哪些被隔离。"""

    event_id: str
    target_ruling_id: str
    abolished_at: str | None
    disposition: str
    detail: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class ConflictAdjudication:
    """M8 冲突与局部废止答复口径裁定结果，随答复单持久化并参与签名。"""

    caliber: ConflictCaliber
    decision_status: str
    reply_caliber: str
    primary_ruling_id: str | None
    resolved_hs_code: str | None
    conflict_type_codes: tuple[str, ...]
    candidates: tuple[ConflictCandidate, ...] = field(default_factory=tuple)
    difference_notes: tuple[str, ...] = field(default_factory=tuple)
    named_reference_issues: tuple[NamedReferenceIssue, ...] = field(default_factory=tuple)
    abolition_event_audit: tuple[AbolitionEventAudit, ...] = field(default_factory=tuple)
    escalation_reason: str | None = None
    review_handoff: dict[str, Any] = field(default_factory=dict)
    snapshot_digest: str = ""
    retrieval_chain_digest: str | None = None
    policy_version: str = ""
    metrics: dict[str, float] = field(default_factory=dict)
    concurrent_abolitions_excluded: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "caliber": self.caliber.value if isinstance(self.caliber, ConflictCaliber) else str(self.caliber),
            "decision_status": self.decision_status,
            "reply_caliber": self.reply_caliber,
            "primary_ruling_id": self.primary_ruling_id,
            "resolved_hs_code": self.resolved_hs_code,
            "conflict_type_codes": list(self.conflict_type_codes),
            "candidates": [c.to_dict() for c in self.candidates],
            "difference_notes": list(self.difference_notes),
            "named_reference_issues": [i.to_dict() for i in self.named_reference_issues],
            "abolition_event_audit": [e.to_dict() for e in self.abolition_event_audit],
            "escalation_reason": self.escalation_reason,
            "review_handoff": dict(self.review_handoff),
            "snapshot_digest": self.snapshot_digest,
            "retrieval_chain_digest": self.retrieval_chain_digest,
            "policy_version": self.policy_version,
            "metrics": dict(self.metrics),
            "concurrent_abolitions_excluded": self.concurrent_abolitions_excluded,
        }
