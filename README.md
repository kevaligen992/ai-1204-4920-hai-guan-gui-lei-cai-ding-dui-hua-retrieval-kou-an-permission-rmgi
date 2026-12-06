> 本地环境准备见 [RUNNING.md](RUNNING.md)。当前执行环境不提供 Docker，不要先尝试 `docker compose`。

# tariff_rag_engine

海关归类裁定对话检索与口岸权限废止版本失效引擎（Python 3.11 纯标准库实现）。

## 业务定位

面向报关行多轮税则归类咨询场景，将报关员多轮商品追问与海关预裁定生效/废止替代链、口岸关区授权表联动：在检索打分之前先按查询时点裁剪已废止或未生效裁定，再按口岸关区与报关行半开授权有效期 `[valid_from, valid_until)` 前置裁剪越权裁定，随后在合法子集上执行税则 BM25 + 语义向量 RRF 秩融合检索，并对输出答复逐句执行原文字符级 `[start, end)` 保形引用核验与温度校准 OOD 拒答；M8 冲突口径裁定层对「两份冲突税号命中」与「局部点名参考已废止」给出确定性答复口径（主命中+差异说明 / 局部废止附说明照答 / 跨口岸同系并行说明 / 从严全拒转关务复核 / 重算拒绝），最终在 SQLite WAL 持久层落盘防篡改签名的归类答复单并支持原子 JSON 导出。

## 架构与八大独立模块

| 模块编号 | 子包路径 | 职责摘要 |
| --- | --- | --- |
| M1 | `src/tariff_rag_engine/ruling_section_parser` | 预裁定公告条文切分、全角税号与中英混排字符级 `[start, end)` 保形 Offset 映射 |
| M2 | `src/tariff_rag_engine/turn_context_merger` | 报关员多轮归类追问指代消解、商品属性槽位继承与显式覆盖追踪 |
| M3 | `src/tariff_rag_engine/port_scope_acl_gate` | 口岸关区与报关行 SQLite WAL 授权管理、半开有效期 `[start, end)` 边界校验与检索前置裁剪 |
| M4 | `src/tariff_rag_engine/ruling_hybrid_matcher` | 权限与生效态前置裁剪后的 BM25 + 语义向量 RRF 秩融合与版本指纹缓存失效 |
| M5 | `src/tariff_rag_engine/abolish_chain_resolver` | 预裁定生效/废止替代 DAG 环检测、**同家族同口岸范围**生效窗重叠拦截（不同口岸同系并行不视作时段冲突）、乐观锁修订、已废止再废拒绝与重算准入守卫、链指纹计算 |
| M6 | `src/tariff_rag_engine/grounding_quote_checker` | 逐句税号证据保形核验（零废止裁定引用）与温度缩放置信度校准 OOD 拒答 |
| M8 | `src/tariff_rag_engine/conflict_adjudication` | 多税号冲突命中与局部点名废止的答复口径裁定：竞争候选门槛、主命中决定性判定、点名参考条款角色扫描、并发废止事件快照审计与关务复核交接单 |
| M7 | `src/tariff_rag_engine/customs_rag_ledger` | 全链路编排、M8 口径覆盖、零废止/零越权泄漏终审门禁、防篡改签名答复单落盘与原子 JSON 导出 |

## 冲突与局部废止答复口径（M8 裁定表）

| 局面 | 裁定口径 `reply_caliber` | 答复单 `decision_status` | 处置 |
| --- | --- | --- | --- |
| 无竞争性异税号命中、无未决点名废止（废止链宣告仅留痕） | `DIRECT_ANSWER` | `GROUNDED_ANSWER` | 正常交出主命中税号答复单 |
| 两份以上生效授权命中给出不同税号，但主命中双通道领先且证据余量达阈值、校准置信度达标 | `ANSWER_WITH_DIFFERENCE_DISCLOSURE` | `GROUNDED_ANSWER` | 按主命中税号答复，附结构化差异说明与申报核对提示 |
| 主裁定操作性点名参考已废止/过期，但现行替代税号一致且主裁定自身归类依据经 M6 核验 | `ANSWER_WITH_PARTIAL_ABOLITION_NOTICE` | `GROUNDED_ANSWER` | 剔除废止参考、追踪替代链、附局部废止影响说明后照答 |
| 同家族预裁定分布于不同口岸（`port_scope` 不同）且窗口重叠 | `ANSWER_WITH_PORT_PARALLEL_NOTE` | `GROUNDED_ANSWER` | 不视作时段冲突，按申报关区适用口径答复并附口岸并行说明 |
| 异税号竞争近势难决，或操作性废止参考的替代链发生税号迁移 | `ESCALATE_CUSTOMS_REVIEW` | `ESCALATE_CUSTOMS_REVIEW` | 不给税号结论，答复单转为含候选比对与核对清单的关务复核交接单 |
| 重算目标为已废止裁定（再废）或延展窗口已过期裁定 | `RECOMPUTE_REJECTED` | `RECOMPUTE_REJECTED` | 拒绝重算并在答复单 `review_handoff` 留痕，引导改按现行替代重算 |
| 上游 M6 已 OOD / 证据不足 / 越权不可用拒答 | `GROUNDING_ABSTENTION` | 沿用 M6 状态 | M8 只附裁定旁注，不覆盖拒答 |

配套不变量：

- **跨口岸同系**：M5 生效窗互斥域为 `(ruling_family_key, port_scope)`；SH-2200 与 SZ-5300 同系裁定允许窗口重叠，同口岸（含同为 `GLOBAL`）同家族重叠仍拦截。
- **已废止再废 / 延展过期**：`abolish_ruling` 对 `ABOLISHED` 记录（版本校验通过后）抛 `RulingAlreadyAbolishedError`（API/CLI 映射 409）；`chain.assert_recompute_allowed(ruling_id, query_ts)` 对已废止或 `EFFECTIVE_WINDOW_EXPIRED`（延展到期）目标抛 `RecomputeRejectedError`。
- **并发废止不混入答复**：M8 以单一 `query_ts` 点-in-time 链快照评估全部状态；请求携带的并发废止事件批次只做审计——`abolished_at > query_ts` 记 `EXCLUDED_FUTURE_AT_QUERY`、快照未反映的并发提交记 `EXCLUDED_CONCURRENT_NOT_IN_SNAPSHOT`、已包含在时点状态中记 `REFLECTED_IN_SNAPSHOT`，事件本身不参与候选与结论。

### 冲突口径自检套件

```bash
# 8 类冲突/局部废止情景：跨口岸同系、决定性差异披露、势均转复核、
# 局部废止延续照答、废止+税号迁移转复核、已废止再废、延展过期重算拒绝、并发废止隔离
PYTHONPATH=src python3 -m tariff_rag_engine.cli conflict-caliber
```

每个情景输出 `expected_caliber` / `actual_caliber` / `matches` 与完整 `conflict_adjudication` 结构化裁定；API 等价路由为 `POST /api/diagnostics/conflict-caliber`。

## 快速启动与验证

### 1. 运行单元测试（无需第三方包）

```bash
PYTHONPATH=src python3 -m unittest discover -s tests -p "test_*.py" -v
```

### 2. 运行 CLI 演示与退化陷阱自检

```bash
# 正常多轮咨询、缓存命中、废止替代链演进与缓存失效
PYTHONPATH=src python3 -m tariff_rag_engine.cli demo

# 8 类边界退化与陷阱拦截诊断
PYTHONPATH=src python3 -m tariff_rag_engine.cli degraded

# 多税号冲突 / 局部点名废止答复口径裁定套件（8 情景全部 matches=true）
PYTHONPATH=src python3 -m tariff_rag_engine.cli conflict-caliber
```

其他子命令：

```bash
# 单次自定义多轮咨询
PYTHONPATH=src python3 -m tariff_rag_engine.cli consult \
  --db ./data/tariff_rag.sqlite3 \
  --broker-firm-id BRK-SH-HAIGANG \
  --customs-district SH-2200 \
  --turn "工业变频器用IGBT功率模块，1200V，铜基板" \
  --turn "门极驱动改为直流24V，按保税港区进口申报"

# 乐观锁废止指定预裁定
PYTHONPATH=src python3 -m tariff_rag_engine.cli abolish \
  --db ./data/tariff_rag.sqlite3 \
  --ruling-id SH2200-2025-0318 \
  --expected-version 1 \
  --abolished-at 2026-06-01T00:00:00Z

# 查询并原子导出台账 JSON
PYTHONPATH=src python3 -m tariff_rag_engine.cli ledger \
  --db ./data/tariff_rag.sqlite3 \
  --export-path ./exports/tariff_ledger.json
```

### 3. 启动 HTTP API 服务

```bash
PYTHONPATH=src python3 -m tariff_rag_engine.api --host 0.0.0.0 --port 8000
```

或通过 Docker Compose 一键部署（宿主机默认映射端口 `18220 -> 8000`，兼容 Apple Silicon arm64 与 x86_64）：

```bash
docker compose up --build -d
curl http://127.0.0.1:18220/healthz
curl http://127.0.0.1:18220/routes
```

## 文档索引

- 契约与状态传播规范：[docs/SPEC.md](docs/SPEC.md)
- `docs/ARCHITECTURE.md`：子系统边界、关键工程约束与回归测试索引。
- 策略配置：[configs/tariff_rag_policy.json](configs/tariff_rag_policy.json)（含 `conflict` 口径阈值块）
- 冲突口径情景样例：[sample_data/conflict_adjudication_scenarios.json](sample_data/conflict_adjudication_scenarios.json)
