"""M8 多税号冲突命中与局部点名废止的答复口径裁定子包。

公开入口：

- :class:`ConflictAdjudicationService`：对匹配/核验结果执行冲突与局部废止口径裁定；
- :class:`ConflictCaliber`：六种答复口径枚举；
- :class:`ConflictAdjudication`：随答复单落盘并参与签名的结构化裁定结果。
"""

from tariff_rag_engine.conflict_adjudication.contracts import (
    AbolitionEventAudit,
    CandidateApplicability,
    ConflictAdjudication,
    ConflictCandidate,
    ConflictCaliber,
    NamedReferenceAction,
    NamedReferenceIssue,
    NamedReferenceIssueCode,
    ReferenceRole,
)
from tariff_rag_engine.conflict_adjudication.service import ConflictAdjudicationService

__all__ = [
    "AbolitionEventAudit",
    "CandidateApplicability",
    "ConflictAdjudication",
    "ConflictAdjudicationService",
    "ConflictCandidate",
    "ConflictCaliber",
    "NamedReferenceAction",
    "NamedReferenceIssue",
    "NamedReferenceIssueCode",
    "ReferenceRole",
]
