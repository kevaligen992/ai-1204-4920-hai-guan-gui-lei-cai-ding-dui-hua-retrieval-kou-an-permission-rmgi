"""M5 预裁定生效/废止替代链与版本指纹失效服务门面。"""

from __future__ import annotations

from typing import Any, Sequence

from tariff_rag_engine.abolish_chain_resolver.contracts import (
    ChainResolutionSnapshot,
    CustomsRulingRecord,
    RecomputeRejectedError,
    RulingLifecycleStatus,
    RulingNotFoundError,
)
from tariff_rag_engine.abolish_chain_resolver.supersession_dag_engine import (
    SupersessionWalRepository,
    ruling_is_effective_at_timestamp,
)
from tariff_rag_engine.core.ruling_wal_db import RulingWalDatabase


class AbolishChainResolverService:
    """管理预裁定生效窗、废止替代 DAG、乐观锁更新与缓存失效指纹。"""

    def __init__(self, db: RulingWalDatabase) -> None:
        self._repo = SupersessionWalRepository(db)

    def register_ruling(self, raw_ruling: CustomsRulingRecord | dict[str, Any]) -> CustomsRulingRecord:
        """注册单份预裁定（拦截重叠生效窗与成环替代边）。"""
        record = self._coerce_ruling(raw_ruling)
        return self._repo.insert_ruling(record)

    def bulk_register_rulings(
        self,
        rulings: Sequence[CustomsRulingRecord | dict[str, Any]],
    ) -> list[CustomsRulingRecord]:
        """批量注册预裁定集合。"""
        return [self.register_ruling(item) for item in rulings]

    def link_supersession(self, from_ruling_id: str, to_ruling_id: str) -> str:
        """追加替代边并验证无环，返回变更后的最新链指纹。"""
        self._repo.add_supersession_edge(from_ruling_id, to_ruling_id)
        return self._repo.compute_chain_version_digest()

    def update_ruling_with_optimistic_lock(
        self,
        ruling_id: str,
        expected_version: int,
        *,
        title: str | None = None,
        hs_code: str | None = None,
        raw_text: str | None = None,
        effective_until: str | None = None,
    ) -> CustomsRulingRecord:
        """带乐观锁版本号检查的预裁定修订。"""
        return self._repo.optimistic_update_ruling(
            ruling_id=ruling_id,
            expected_version=expected_version,
            title=title,
            hs_code=hs_code,
            raw_text=raw_text,
            effective_until=effective_until,
        )

    def abolish_ruling(
        self,
        ruling_id: str,
        expected_version: int,
        abolished_at: str,
        successor_ruling: CustomsRulingRecord | dict[str, Any] | None = None,
    ) -> tuple[CustomsRulingRecord, CustomsRulingRecord | None, str]:
        """原子废止旧裁定并可选写入替代裁定，返回新链版本指纹。"""
        successor_obj = self._coerce_ruling(successor_ruling) if successor_ruling is not None else None
        abolished, created = self._repo.abolish_ruling_atomic(
            ruling_id=ruling_id,
            expected_version=expected_version,
            abolished_at=abolished_at,
            successor=successor_obj,
        )
        return abolished, created, self._repo.compute_chain_version_digest()

    def get_ruling(self, ruling_id: str) -> CustomsRulingRecord | None:
        return self._repo.get_ruling(ruling_id)

    def list_all_rulings(self) -> list[CustomsRulingRecord]:
        return self._repo.list_all_rulings()

    def current_chain_version_digest(self) -> str:
        return self._repo.compute_chain_version_digest()

    def is_ruling_active_at(self, ruling_id: str, query_ts: str) -> tuple[bool, str, str | None]:
        """供核验层查询单份裁定在 query_ts 是否有效，若已废止则追踪其现行替代编号。"""
        record = self._repo.get_ruling(ruling_id)
        if record is None:
            return (False, "RULING_NOT_FOUND", None)
        active, reason = ruling_is_effective_at_timestamp(record, query_ts)
        if active:
            return (True, reason, None)
        terminal = self._trace_active_successor(ruling_id, query_ts)
        return (False, reason, terminal)

    def assert_recompute_allowed(
        self,
        ruling_id: str,
        query_ts: str,
    ) -> CustomsRulingRecord:
        """重算准入守卫：已废止裁定再废/重算、或延展生效窗在 query_ts 已过期时拒绝重算。

        合法情形（裁定在 query_ts 处于生效态）返回原记录；否则抛出
        :class:`RecomputeRejectedError`，错误码供冲突裁定层输出 RECOMPUTE_REJECTED 答复单。
        """
        record = self._repo.get_ruling(ruling_id)
        if record is None:
            raise RulingNotFoundError(ruling_id)
        if record.status == RulingLifecycleStatus.ABOLISHED or record.abolished_at is not None:
            raise RecomputeRejectedError(
                ruling_id=ruling_id,
                reason_code="RULING_ALREADY_ABOLISHED",
                detail=f"ruling was abolished at {record.abolished_at or 'unknown'}",
                active_successor_id=record.superseded_by,
            )
        active, reason = ruling_is_effective_at_timestamp(record, query_ts)
        if not active:
            successor = self._trace_active_successor(ruling_id, query_ts)
            if reason == "EFFECTIVE_WINDOW_EXPIRED":
                raise RecomputeRejectedError(
                    ruling_id=ruling_id,
                    reason_code="EXTENSION_WINDOW_EXPIRED",
                    detail=(
                        f"extended effective window [{record.effective_from}, "
                        f"{record.effective_until}) has expired at {query_ts}"
                    ),
                    active_successor_id=successor,
                )
            raise RecomputeRejectedError(
                ruling_id=ruling_id,
                reason_code=reason,
                detail=f"ruling is not effective at {query_ts}: {reason}",
                active_successor_id=successor,
            )
        return record

    def resolve_active_at(self, query_ts: str) -> ChainResolutionSnapshot:
        """按查询时点裁剪废止与过期裁定，返回生效集合、替代映射与链指纹。"""
        all_rulings = self._repo.list_all_rulings()
        active_list: list[CustomsRulingRecord] = []
        inactive_ids: list[str] = []
        by_id = {r.ruling_id: r for r in all_rulings}

        for rec in all_rulings:
            ok, _ = ruling_is_effective_at_timestamp(rec, query_ts)
            if ok:
                active_list.append(rec)
            else:
                inactive_ids.append(rec.ruling_id)

        successor_map: dict[str, str] = {}
        for inactive_id in inactive_ids:
            terminal = self._trace_active_successor_in_map(inactive_id, by_id, query_ts)
            if terminal is not None:
                successor_map[inactive_id] = terminal

        return ChainResolutionSnapshot(
            query_ts=query_ts,
            chain_version_digest=self._repo.compute_chain_version_digest(),
            active_rulings=tuple(active_list),
            abolished_or_expired_ids=tuple(sorted(inactive_ids)),
            successor_map=successor_map,
        )

    def _trace_active_successor(self, start_id: str, query_ts: str) -> str | None:
        by_id = {r.ruling_id: r for r in self._repo.list_all_rulings()}
        return self._trace_active_successor_in_map(start_id, by_id, query_ts)

    @staticmethod
    def _trace_active_successor_in_map(
        start_id: str,
        by_id: dict[str, CustomsRulingRecord],
        query_ts: str,
    ) -> str | None:
        visited: set[str] = set()
        cursor = start_id
        while cursor in by_id and cursor not in visited:
            visited.add(cursor)
            nxt = by_id[cursor].superseded_by
            if not nxt or nxt not in by_id:
                return None
            ok, _ = ruling_is_effective_at_timestamp(by_id[nxt], query_ts)
            if ok:
                return nxt
            cursor = nxt
        return None

    @staticmethod
    def _coerce_ruling(raw: CustomsRulingRecord | dict[str, Any]) -> CustomsRulingRecord:
        if isinstance(raw, CustomsRulingRecord):
            return raw
        return CustomsRulingRecord(
            ruling_id=str(raw["ruling_id"]),
            ruling_family_key=str(raw["ruling_family_key"]),
            hs_code=str(raw["hs_code"]),
            title=str(raw["title"]),
            port_scope=str(raw.get("port_scope", "GLOBAL")),
            allowed_broker_firms=tuple(str(f) for f in raw.get("allowed_broker_firms", ())),
            effective_from=str(raw["effective_from"]),
            effective_until=str(raw["effective_until"]) if raw.get("effective_until") else None,
            status=RulingLifecycleStatus(str(raw.get("status", "ACTIVE"))),
            abolished_at=str(raw["abolished_at"]) if raw.get("abolished_at") else None,
            superseded_by=str(raw["superseded_by"]) if raw.get("superseded_by") else None,
            version=int(raw.get("version", 1)),
            raw_text=str(raw.get("raw_text", "")),
        )
