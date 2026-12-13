# VNOKH · 车联网全域知识中枢（Vehicle Network Omni-Knowledge Hub）

GraphRAG 知识中枢 —— 依据 `docs/VehicleNetwork_GraphRAG_PRD_v1.1.md` 实现。

> 当前进度：**M0 核心内核**已完成并通过 M0 遗留项审计（Schema / 边分型 / provenance /
> 构型六元组 / 有界多跳 / 效力链 / 危险 Trie / 出口网关 / 权限五层 / 四路召回 /
> 实体链接 / 限流 / 成本围栏 / 可观测性 / API-1…10），
> 并于 2026-12-07 补齐**成本计量接线**与**provider 分发 + fail-fast** 两项关键缺口，
> 以及 **SEC-8 审计日志持久化**（独立存储 + 180 天保留 + 只读 + 个保法可删），
> **G-RAG-4 对齐闸门**、**人工复核工作台**、**权威源导入**、
> **FR-13 Langfuse Span 树**（11 步埋点 + 正文脱敏）与
> **FR-5.5 社区发现与摘要**（Leiden 等价流程 + G-RAG-6 出口拦截），
> 以及 **prod 形态全套适配器**（PostgreSQL / FTS5 / Milvus / vLLM / TEI）、
> **分布式限流**（Redis）与 **TA-8 重排接线** —— prod 形态现已可真实启动。
>
> **2026-12-13 增量**：本地**全链路监控栈**（Langfuse + Prometheus + Grafana，
> `docker-compose.observability.yml`）与 **FanoutSpanSink**（远端导出同时保留
> `/v1/traces`）；**PRD G-3 RAGAS 忠实度评测**（`services/ragas_eval.py` +
> `scripts/run_ragas.py`，支持 MiniMax / OpenAI 裁判）；业务前端**统一顶栏导航**
> （含技师平板 `/ui/tech`）。

### M0 遗留项闭环（2026-12-06 审计）

审计发现 6 项 M0 遗留，均已补齐并加装回归测试：

| # | 遗留项 | 闭环方式 | 回归测试 |
|---|---|---|---|
| A | API-2/3/4 图接口无鉴权 | 走 `PermissionFilter`，越权 403（默认拒绝） | `test_api.py` |
| B | 检索层 pre-filter 未接线 | `orchestrator._prefilter`（L4 文档 + L5 边传播） | `test_orchestrator.py` |
| C | 图子图召回恒空 | 新增 `entity_linker.py`，实体链接产出图召回种子 | `test_entity_linker.py` |
| D | `config/*.yaml` 形同虚设 | 装配层读配置；补齐 `memory_stores.py` 三库实现 | `test_assembly.py` |
| E | 限流 / 成本围栏未实现 | 新增 `limits.py`（SEC-5 + NFR-7） | `test_limits.py` |
| F | 可观测性缺失 | 新增 `observability.py`（Prometheus 指标 + SEC-8 审计） | `test_observability.py` |

---

## 快速开始

```bash
# 1. 安装依赖
uv venv --python 3.11 .venv
uv pip install -e ".[dev]"

# 2. 跑全量单测（全部不依赖外部服务）
.venv/bin/python -m pytest

# 3. 启动 API（本地开发；监控栈抓取需绑 0.0.0.0，见下方「全链路监控」）
VNOKH_PROFILE=local .venv/bin/uvicorn vnokh.api.app:app --host 0.0.0.0 --reload --port 8000
# 打开 http://localhost:8000/docs        —— API 调试（Swagger UI）
# 打开 http://localhost:8000/ui          —— 业务前端（工作台导航）
```

### 运维端点

| 端点 | 用途 |
|---|---|
| `GET /healthz` | 存活探针 |
| `GET /metrics` | Prometheus 文本格式指标（FR-13 / PRD 11.1） |
| `GET /v1/audit/log` | 审计日志 JSONL 导出（SEC-8，独立存储） |
| `GET /v1/audit/query` | 审计记录条件查询（按用户/分类/trace/时间） |
| `GET /v1/audit/status` | 审计存储合规自查（是否独立存储、保留期、后端） |
| `POST /v1/audit/purge-expired` | 保留期到期清理（180 天） |
| `POST /v1/audit/purge-user` | 个保法可删除（按用户整删） |
| `GET /v1/review/queue` | 人工复核队列（四类：分片 / 对齐 / 双人确认边 / 隔离文档） |
| `GET /v1/review/item/{id}` | 复核单详情（含上下文原文） |
| `POST /v1/review/item/{id}` | 复核处置（确认 / 驳回 / 修正 / 回滚） |
| `GET /v1/traces` | Langfuse Span 树查询（FR-13 / PRD 11.4） |
| `GET /v1/traces/{trace_id}` | 单条 trace 详情（含 11 步 span 树） |
| `POST /v1/graph/communities` | 触发社区发现 + 摘要生成（FR-5.5） |
| `GET /v1/graph/communities` | 社区列表（含成员与摘要，`summary_only=true`） |
| `POST /v1/docs/extract` | 文档前端：上传 PDF/文本 → 抽纯文本 → 切分/建图（FR-2） |

### 全链路监控（Langfuse + Prometheus + Grafana）

本地监控与主业务 compose **解耦**：单独拉起 `docker-compose.observability.yml` 即可。
Prometheus 抓取 `host.docker.internal:8000/metrics`；API 侧通过 OTLP/HTTP 把 Span
扇出到 Langfuse，同时默认 `keep_memory=true` 保留本地 `/v1/traces`。

```bash
# 1. 拉起监控栈（Prometheus / Grafana / Langfuse + Postgres / ClickHouse / Redis / S3 stub）
docker compose -f docker-compose.observability.yml up -d

# 2. 启动 API（须绑 0.0.0.0，Docker 内 Prometheus 才能经 host.docker.internal 抓 /metrics）
export VNOKH_TRACING_PROVIDER=langfuse
export LANGFUSE_BASE_URL=http://127.0.0.1:3000
export LANGFUSE_PUBLIC_KEY=pk-lf-vnokh-local
export LANGFUSE_SECRET_KEY=sk-lf-vnokh-local-dev-only
VNOKH_PROFILE=local .venv/bin/uvicorn vnokh.api.app:app --host 0.0.0.0 --reload --port 8000
```

| 入口 | 地址 | 账号 |
|---|---|---|
| Grafana | http://127.0.0.1:3001 | `admin` / `vnokh_local_dev` |
| Prometheus | http://127.0.0.1:9090 | — |
| Langfuse | http://127.0.0.1:3000 | `demo@vnokh.local` / `vnokh_local_dev` |
| 指标原文 | http://127.0.0.1:8000/metrics | — |
| 本地 Span | http://127.0.0.1:8000/v1/traces | — |

| 组件 | 配置 / 代码落点 |
|---|---|
| Prometheus 抓取 | `deploy/observability/prometheus.yml`（job `vnokh`） |
| Grafana 数据源 + 看板 | `deploy/observability/grafana/`（预置 **VNOKH 全链路概览**） |
| Langfuse 编排 | `docker-compose.observability.yml`（本地 init 密钥见上表） |
| Span 导出 | `adapters/tracing_sink.py::LangfuseSpanSink` + `FanoutSpanSink` |
| 指标注册 | `services/observability.py::MetricsRegistry` → `GET /metrics` |
| 配置开关 | `config/local.yaml` → `observability.tracing.provider`（`memory` / `otlp` / `langfuse`） |

Grafana 看板覆盖：问答 QPS / 延迟 / 拒答 / 召回 / 图缓存 / 成本 / 投毒。
Langfuse 接收 PRD 11.4 的 query Span 树（**正文只存哈希**，不落原文）。
工作台导航页 `/ui` 亦挂有 Grafana / Langfuse / `/metrics` 快捷入口。

### 拉起真实容器（可选，用于集成测试）

```bash
docker compose up -d neo4j postgres milvus
uv pip install -e ".[containers]"
.venv/bin/python -m pytest -m integration
```

未启动容器时，集成测试自动 skip，不会误失败。

---

## 目录结构

```
src/vnokh/
├── domain/          # 领域层（无外部依赖，纯规则）
│   ├── enums.py     # 受控词表：边分型 / 节点类型 / 效力等级 / 角色 / 密级
│   ├── models.py    # GraphEdge / Variant / ParamCard / Document / Answer …
│   └── audit.py     # SEC-8 审计记录（五类事件 + 保留期常量）
├── ports/           # 端口层（Protocol 抽象，TA-7 Provider 隔离）
│   └── protocols.py # GraphStore / VectorStore / KeywordStore / MetaStore / LLM …
├── services/        # 业务层（全部铁律的落地处）
│   ├── danger.py        # AUTO-10 危险 Trie（Aho-Corasick）
│   ├── intent.py        # FR-8 意图识别 + 构型六元组抽取
│   ├── permissions.py   # FR-11 五层权限 + L6 生成后校验
│   ├── retrieval.py     # FR-6 四路并行召回 + RRF 融合
│   ├── multihop.py      # G-RAG-3 有界多跳推理
│   ├── authority.py     # AUTO-8 / FR-15 效力链仲裁
│   ├── batch.py         # AUTO-9 / FR-16 构型批次一致性
│   ├── alignment.py     # FR-5.4 / G-RAG-4 实体对齐与回滚
│   ├── gateway.py       # SEC-10 出口硬网关（七项校验）
│   ├── entity_linker.py # FR-7.1 规则词典实体链接（→ 图召回种子）
│   ├── limits.py        # SEC-5 限流 + NFR-7 成本围栏
│   ├── costing.py       # NFR-7 token 计量 + 单价换算 + 用户日 token 台账
│   ├── assembly.py      # NFR-8 provider 分发 + fail-fast 校验
│   ├── parsing.py       # FR-2 解析切分（6 策略 + 三专道 + parse_confidence）
│   ├── extraction.py    # FR-5.2/5.3 三路抽取 + 边分型 + provenance
│   ├── pipeline.py      # FR-3 四库同步 + 文档状态机 + 增量构建
│   ├── audit.py         # SEC-8 审计服务（字段口径统一 + 合规删除）
│   ├── observability.py # FR-13 Prometheus 指标 + SEC-8 审计日志
│   ├── tracing.py       # FR-13 Langfuse Span 树（11 步）+ 正文脱敏
│   ├── community.py     # FR-5.5 Leiden 等价社区发现 + 摘要（G-RAG-6）
│   ├── alignment_gate.py # G-RAG-4 对齐闸门 + 双人确认 + 回滚
│   ├── review.py        # 人工复核工作台（队列 + 处置）
│   ├── review_collector.py # 复核队列采集器（四类来源）
│   ├── authoritative.py # FR-5.2 权威源（EPC/DMS）导入
│   ├── cache.py         # M3 图缓存（键含 variant/as_of/edge_types/hops + 失效广播）
│   ├── evaluation.py    # PRD 13.2 评测框架（cases / suites / metrics / thresholds）
│   ├── eval_cases.py    # 11 个评测集 + 金标用例 + 确定性 EvalLLM
│   ├── ragas_eval.py    # PRD G-3 RAGAS 忠实度（沙箱采集 + 裁判 LLM）
│   └── orchestrator.py  # PRD 6.3 在线流程编排
├── adapters/        # 适配器层（可替换实现）
│   ├── graph_store.py    # 进程内图库
│   ├── neo4j_store.py    # Neo4j Community 图库
│   ├── memory_stores.py  # 进程内向量库 / BM25 关键词库 / 元数据库
│   ├── audit_store.py    # 审计存储：SQLite（local）/ 进程内（测试）
│   ├── postgres_audit_store.py # 审计存储：PostgreSQL（prod）
│   ├── tracing_sink.py   # OTLP/HTTP Span 导出 + FanoutSpanSink（Langfuse / OTLP）
│   ├── postgres_meta_store.py # 元数据库：PostgreSQL（prod）
│   ├── fts5_keyword_store.py  # 关键词库：SQLite FTS5（prod，零新增依赖）
│   ├── milvus_vector_store.py # 向量库：Milvus（prod）
│   ├── vllm_client.py    # 生成模型：vLLM（prod，内网强制）
│   ├── tei_client.py     # 嵌入 / 重排：TEI（prod，内网强制）
│   ├── redis_rate_limit.py # 限流后端：Redis（prod，多副本共享配额）
│   ├── redis_graph_cache.py # 图缓存后端：Redis（prod，多副本共享热点子图）
│   ├── document_extractor.py # 文档前端：PDF 文本层 / 纯文本抽取（FR-2）
│   └── fake_models.py    # 确定性 Fake LLM / Embedder / Reranker
├── api/             # FastAPI 层（API-1…API-10）
│   └── static/      # 业务前端（零构建：原生 HTML/CSS/JS，FastAPI 直接托管）
│       ├── base.js / base.css   # 共享内核：身份注入 / fetch 封装 / 格式化
│       ├── qa.js                # 共享问答内核（工作台 / 客服 / 车主三端共用）
│       ├── index.html           # 工作台导航（含监控入口）
│       ├── graph-browser.*      # 图谱浏览器（FR-7.5）
│       ├── workbench.*          # 售后工程师工作台（FR-9）
│       ├── admin.*              # 管理与复核工作台（FR-9 / SEC-8）
│       ├── recall-lab.*         # 召回测试台（FR-10）
│       ├── owner.*              # 车主助手（FR-9 / M0-1）
│       ├── cs-assistant.*       # 客服坐席助手（FR-9）
│       ├── tech-tablet.*        # 技师平板（FR-9）
│       └── dashboard.*          # 运营看板（G-9）
└── config.py        # 配置加载（local / prod 双态）

config/              # local.yaml（单机） / prod.yaml（企业内网）
deploy/observability/ # Prometheus / Grafana 配置与预置看板
docker-compose.yml                 # Neo4j / Postgres / Milvus 等业务依赖
docker-compose.observability.yml   # Langfuse + Prometheus + Grafana
scripts/run_ragas.py               # RAGAS CLI（报告默认 artifacts/ragas_report.json）
docker/              # Dockerfile
tests/
├── unit/            # 单元测试（每模块一个文件）
└── integration/     # 集成测试（编排器 / API / Neo4j 容器）
```

---

## 铁律 → 代码落点对照表

| 铁律 | 实现位置 | 单测 |
|---|---|---|
| AUTO-1 步骤完整性神圣原则 | `services/gateway.py::_check_steps` | `test_gateway.py` |
| AUTO-2 数值/件号锚定 | `services/gateway.py::_check_numbers` | `test_gateway.py` |
| AUTO-3 构型六元组 | `domain/models.py::Variant` + `services/intent.py` | `test_models.py` / `test_intent.py` |
| AUTO-4 确认卡注入 | `services/danger.py::DISPOSITION_CARDS` | `test_danger.py` |
| AUTO-5 实时车况零推断 | `services/orchestrator.py::REALTIME_REFUSAL` | `test_orchestrator.py` |
| AUTO-6 远程控制/L3 拒答 | `services/orchestrator.py` + `api/app.py::docs_upload` | `test_orchestrator.py` / `test_api.py` |
| AUTO-8 / FR-15 效力链 | `services/authority.py` | `test_authority.py` |
| AUTO-9 / FR-16 批次一致性 | `services/batch.py` | `test_batch.py` |
| AUTO-10 即时危险中断 | `services/danger.py::DangerTrie` | `test_danger.py` |
| G-RAG-1 边分型 | `domain/enums.py::EdgeType` + `gateway.py` | `test_models.py` / `test_gateway.py` |
| G-RAG-2 provenance | `domain/models.py::Provenance`（强制必填） | `test_models.py` |
| G-RAG-3 有界多跳 | `services/multihop.py` | `test_multihop.py` |
| G-RAG-4 对齐复核/回滚 | `services/alignment.py` | `test_alignment.py` |
| G-RAG-6 社区摘要隔离 | `services/gateway.py::_check_community_summary` | `test_gateway.py` |
| FR-7.1 实体链接 | `services/entity_linker.py::EntityLinker` | `test_entity_linker.py` |
| SEC-5 限流 | `services/limits.py::RateLimiter` | `test_limits.py` |
| FR-2 解析切分（三专道） | `services/parsing.py::DocumentParser` | `test_parsing.py`（35 条） |
| FR-3 四库同步 + 状态机 | `services/pipeline.py::StoreSyncPipeline` | `test_pipeline.py`（33 条） |
| FR-5.2 三路抽取 | `services/extraction.py::RuleExtractor` / `LLMExtractor` / `DictionaryExtractor` | `test_extraction.py`（37 条） |
| FR-5.3 边分型 | `services/extraction.py`（fact/inferred/temporal） | `test_extraction.py` |
| FR-5.6 边时效 | `services/pipeline.py::invalidate_edges_for_doc` | `test_pipeline.py` |
| FR-5.7 增量构建 | `services/pipeline.py::incremental_rebuild` | `test_pipeline.py` |
| G-RAG-2 provenance 完备 | `services/extraction.py::build_provenance` | `test_extraction.py` / `test_pipeline.py` |
| SEC-5 单用户日 token 上限 | `services/costing.py::UsageLedger` + `orchestrator.py::_record_cost` | `test_costing.py` / `test_orchestrator.py` |
| NFR-7 成本围栏 | `services/limits.py::CostFence` + `services/costing.py::CostEstimator` | `test_limits.py` / `test_costing.py` |
| NFR-8 provider 分发 / fail-fast | `services/assembly.py::ProviderDispatcher` | `test_assembly_dispatch.py` / `test_assembly.py` |
| SEC-6 Cypher/SQL 注入防护 | `adapters/neo4j_store.py`（模板化 + 属性白名单） | `test_neo4j_store.py` |
| SEC-8 审计 | `services/audit.py::AuditService` + `services/observability.py::AuditLog` + `domain/audit.py::AuditRecord` | `test_observability.py` / `test_audit_persistence.py` |
| SEC-8 独立存储 180 天 | `adapters/audit_store.py::SQLiteAuditStore` / `adapters/postgres_audit_store.py::PostgresAuditStore` | `test_audit_persistence.py` / `test_audit_api.py` |
| SEC-10 出口硬网关 | `services/gateway.py::OutputGateway` | `test_gateway.py` |
| SEC-11 五层权限 | `services/permissions.py` + `orchestrator.py::_prefilter` | `test_permissions.py` / `test_orchestrator.py` |
| SEC-12 危险 vs 讨论危险 | `services/danger.py::DangerTrie._classify` | `test_danger.py` |
| FR-11 图接口鉴权 | `api/app.py::_edge_visible` / `_denied_node_in_path` | `test_api.py` |
| **SEC-11 图谱派生内容服从来源文档 ACL** | `services/permissions.py::check_edge(src_doc=…)` + `api/app.py::_node_visible` | `test_graph_document_acl.py` |
| **FR-7.5 / FR-9 / FR-10 前端交付** | `api/static/**` + `api/app.py::UI_PAGES` | `test_ui_static.py` |
| FR-13 Prometheus 指标 | `services/observability.py::MetricsRegistry` + `GET /metrics` + Grafana 看板 | `test_observability.py` |
| FR-13 Span 树 + 脱敏 | `services/tracing.py::Tracer` + `adapters/tracing_sink.py`（Langfuse OTLP + Fanout） | `test_tracing.py` / `test_tracing_wiring.py` |
| PRD G-3 RAGAS 忠实度 | `services/ragas_eval.py` + `scripts/run_ragas.py` + `POST /v1/eval/ragas` | `test_ragas_eval.py` |
| FR-5.5 社区发现 / G-RAG-6 | `services/community.py::CommunityDetector` | `test_community.py` / `test_community_api.py` |
| G-RAG-4 对齐闸门 | `services/alignment_gate.py::AlignmentGate` | `test_alignment_gate.py` |
| SEC-5 分布式限流 | `ports/protocols.py::RateLimitBackend` + `adapters/redis_rate_limit.py` | `test_rate_limit_backend.py` / `test_prod_adapters.py` |
| SEC-4 内网出网边界 | `adapters/vllm_client.py::_assert_internal` + `adapters/tei_client.py` | `test_prod_adapters.py` |
| TA-8 重排接线 | `services/retrieval.py::HybridRetriever._rerank` | `test_rate_limit_backend.py` |
| FR-2 文档前端 | `adapters/document_extractor.py::CompositeExtractor` | `test_document_extractor.py` / `test_document_extract_api.py` |
| PRD 13.2 评测框架 / API-10 | `services/evaluation.py::EvalRunner` + `services/eval_cases.py` | `test_evaluation.py` / `test_evaluation_api.py` |
| M3 图缓存（风险 6） | `services/cache.py::CachedGraphStore` + `adapters/redis_graph_cache.py` | `test_graph_cache.py` / `test_graph_cache_api.py` / `test_redis_graph_cache.py` |

---

## 关键设计决策

### 1. 分层：domain / ports / services / adapters / api

- `domain` 零外部依赖，纯规则与不变量；
- `ports` 用 `typing.Protocol` 定义外部依赖（NFR-8 双态架构的切换点）；
- `services` 承载全部业务铁律，**不感知**底层是内存还是 Neo4j；
- `adapters` 提供可替换实现；
- `api` 只做协议转换，不含业务判断。

### 2. 铁律不可绕过：编排顺序即铁律

`Orchestrator.query()` 的执行顺序是 PRD 6.3 泳道图的直接编码：

```
限流 → 用户日 token 上限 → 成本围栏 → DangerTrie → 意图识别 → 实时探针 → 构型锁定 → 构型 ACL
  → 实体链接 → 四路召回 → 权限 pre-filter → 有界多跳 → 生成 → 成本计量 → 出口网关 → L6 引用复检
```

**DangerTrie 在意图识别之前**（AUTO-10），这一点由集成测试
`test_danger_wins_over_realtime_probe` 锁定。

**权限 pre-filter 在 LLM 看到内容之前**（FR-11 L4/L5），由
`test_prefilter_drops_invisible_document` 锁定。

### 3. fail-closed 贯穿全链路

| 场景 | 行为 |
|---|---|
| 身份缺失 | 拒绝请求（4031） |
| 限流命中 | 拒绝请求（4290） |
| 日预算耗尽 | 降级：关闭步骤类/关联类生成（4291） |
| 权限判定异常 / 引用文档不存在 | 移除引用 |
| 文档元数据缺失 | pre-filter 阶段剔除（默认拒绝） |
| 图接口越权 | 403（节点不可见 / 路径含不可见节点） |
| 图谱超时 / 不可用 | 降级纯向量链路，标注"关联查询降级" |
| 出口网关不可用 | 关闭步骤类/关联类生成 |
| L3 密级文档 | 默认不索引，入库拒收 |

### 4. 测试确定性

模型走 `ports/protocols.py` 的 `LLM` / `Embedder` / `Reranker` 协议。
默认实现是 `adapters/fake_models.py` 的确定性 Fake —— 无随机、无网络、可断言。
接真实模型时只换适配器，业务代码与测试断言不动。

---

## 配置双态（NFR-8）

`config/local.yaml` 与 `config/prod.yaml` 的**唯一差异是组件形态**：

| 组件 | local | prod |
|---|---|---|
| graph | memory | neo4j |
| vector | memory | milvus |
| keyword | memory | fts5（SQLite FTS5，自带 BM25） |
| meta | memory | postgres（memory 被禁止） |
| llm | fake | vllm（内网，禁止公网明文出网） |
| embedder / reranker | fake | tei（内网） |
| audit（SEC-8） | sqlite（单文件持久化） | postgres（独立存储；memory 被禁止） |
| rate_limit（SEC-5） | memory（进程内） | redis（多副本共享配额；memory 被禁止） |

配置项分两类，测试显式区分：

| 类别 | 例子 | local vs prod |
|---|---|---|
| **铁律阈值** | `reasoning.max_hops` / `decay` / `min_confidence`、`recall.top_k` / `graph_timeout_ms`、`safety.*.fail_closed`、`limits.ip_rpm` / `user_qpm` / `user_qpd` | **必须完全一致**（`test_local_and_prod_have_same_business_knobs`） |
| **运营参数** | `limits.daily_budget_cny`（成本围栏额度） | **允许不同**（随部署规模缩放；`test_cost_budget_scales_between_profiles`） |

成本围栏的**行为**（80% 告警 / 100% 降级）是铁律，额度本身是运营参数。

环境变量占位符 `${VAR}` / `${VAR:default}`；`${VAR:?必填}` 在生产环境启动即失败。

```bash
VNOKH_PROFILE=prod uvicorn vnokh.api.app:app
```

---

## 权限矩阵要点（PRD 2.2 / 2.5）

| 资源域 | 车主 | 说明 |
|---|---|---|
| 用户手册（L0）/ 法规域（L0） | ✅ | 公开可读 |
| **TSB / 召回（L1）** | ❌ | **M0 决议 M0-1：车主看不到任何 L1 的召回/TSB**，密级层强制（上限恒为 L0） |
| 维修手册 / DTC / EPC（L1） | ❌ | 仅授权技师与售后/研发 |
| 企标/技术条件（L2）、未发布召回（L3） | ❌ | L3 默认不索引（SEC-9） |
| 与自身 VIN 匹配的个体数据 | ✅（仅自己） | PRD 2.5 个体 VIN 隔离 |

车主询问"我的车是否在召回范围"时，系统答"哪些构型/生产批次受影响、怎么查"，
个体核对 deep link 到召回查询服务（PRD 2.5），**不直接下发 L1 召回原文**。

---

## API 一览（PRD 第 9 章）

| ID | 方法 | 路径 | 说明 |
|---|---|---|---|
| API-1 | POST | `/v1/chat/query` | 主问答（意图→构型→检索→多跳→生成→网关） |
| API-2 | POST | `/v1/graph/neighbors` | 子图查询（hops ≤ 3）**+ 权限过滤** |
| API-3 | POST | `/v1/graph/path` | 路径推理（≤3 跳 + 置信衰减）**+ 路径权限校验** |
| API-4 | GET | `/v1/graph/node` | 节点详情（含 provenance）**+ 节点鉴权** |
| API-5 | POST | `/v1/align/review` | 实体对齐双人确认 |
| API-6 | POST | `/v1/docs/upload` | 文档上传（进隔离区，L3 拒收） |
| API-7 | GET/POST | `/v1/authority/conflict` | 效力冲突工单 |
| API-8 | POST | `/v1/realtime/route` | 实时车况 deep link 路由 |
| API-9 | POST | `/v1/feedback` | 反馈分流（涉安全自动 P0） |
| API-10 | POST | `/v1/eval/run` | 评测集回归触发（PRD 13.2：9 个集 + 门槛判定） |
| — | POST/GET | `/v1/eval/ragas` | PRD G-3 RAGAS 忠实度评测 / 最近一次报告 |

另有 `GET /healthz` 存活探针、`GET /metrics`（Prometheus）、`GET /openapi.json`，
SEC-8 审计端点组（`/v1/audit/log|query|status|purge-expired|purge-user`），
人工复核端点组（`/v1/review/queue`、`/v1/review/item/{id}`），
Span 查询（`GET /v1/traces`、`GET /v1/traces/{trace_id}`），
以及 `POST /v1/docs/authoritative`（FR-5.2 权威源导入）、
`POST /v1/docs/extract`（FR-2 文档前端：上传 PDF/文本 → 抽纯文本 → 建图）。

---

## 业务前端（FR-7.5 / FR-9 / FR-10 · PRD 第 12 章）

**零构建**：原生 HTML/CSS/JS，由 FastAPI `StaticFiles` 托管在 `/static`，
页面走 `/ui/{page}` **白名单**（不接受任意文件名，防路径穿越）。

| 页面 | 路由 | 对应 PRD | 要点 |
|---|---|---|---|
| 工作台导航 | `/ui` | 第 12 章 | 多端入口 + 系统状态摘要 + 监控快捷入口 |
| 图谱浏览器 | `/ui/graph` | FR-7.5 | 力导向子图、边分型着色（fact 实线 / inferred 虚线 / temporal 点线）、点击边看 provenance、构型切片、社区折叠 |
| 售后工程师工作台 | `/ui/workbench` | FR-9 / FR-8 | 问答 + 关系链 + 引用抽屉 + 构型选择器 + 处置卡 |
| 技师平板 | `/ui/tech` | FR-9 | 现场作业大字号 / 触控优先 |
| 管理与复核工作台 | `/ui/admin` | FR-9 / G-RAG-4 / SEC-8 | 复核队列、对齐双人确认、效力冲突工单、图谱治理、文档入库、审计查询 |
| 召回测试台 | `/ui/recall` | FR-10 | 五模式单跑对比、重叠矩阵、多跳路径、评测集运行 |
| 车主助手 | `/ui/owner` | FR-9 / M0-1 | 语音优先 + 大卡片 + 少术语 |
| 客服坐席助手 | `/ui/cs` | FR-9 / FR-8 | 话术草稿、来源核对、deep link、反馈回流、**客户车辆构型选择器** |
| 运营看板 | `/ui/dashboard` | G-9 / PRD 11 | 采纳度、拒答率、缓存命中、成本、投毒拦截、Span 树 |

各业务页顶栏已统一为**共享导航**（工作台 / 图谱 / 召回 / 管理 / 看板 / 车主 / 客服 / 技师），
不再暴露内部 PRD 编号后缀。

**坐席端为什么要有构型选择器**：构型是**权限维度**而不是内容标签 ——
不锁定构型，后端只能反问（4001），坐席**拿不到任何答案**。
所以坐席必须先向客户确认车辆信息（六元组）才能给出可用话术。
这也是 FR-9「同一问题在不同年款上结论可能完全不同」的必然要求。

**身份注入**：前端只带 `X-Actor-Id` 头，**不传角色、不传密级** ——
角色由服务端按前缀映射，可见性完全由服务端判定（PRD 2.3 L1 身份层）。
切换身份后页面重载，避免沿用上一身份的数据。

**共用内核**：`static/qa.js` 把"提问 → 解析 → 渲染"抽出来，
工作台 / 客服 / 车主三端共用同一后端接口，只在渲染层做差异
（工作台全量信息、客服话术友好、车主卡片化少术语）。

### 前端落地时查出并修复的后端缺陷

前端本身零缺陷，但**接上真实数据后立刻暴露出后端问题** ——
这类问题在只跑后端单测时是看不见的：

| # | 缺陷 | 症状 | 修复 |
|---|---|---|---|
| 1 | `_DOC_TYPE_ALLOWED_ROLES` 缺 `KG_ADMIN` | 图谱管理员看不到自己刚入库的维修手册 → 图谱浏览器节点检索**恒空**、管理后台无法核对自家数据 | 按 PRD 2.2 矩阵给 KG_ADMIN 全域可见（**不绕过密级层**，L3 仍拒） |
| 2 | `variant_hint` 被查询文本覆盖 | 工作台锁定「旗舰版」，问句里写「旗舰版」却被抽成「旗舰」→ 构型 id 与授权集对不上 → **4031 越权拒绝**（用户完全看不懂） | hint 改为**权威**：文本不改写它；但**年款/车型真冲突**仍丢弃冲突字段强制重确认（AUTO-3 跨构型） |
| 3 | 配置名匹配顺序错误 | `("旗舰", "旗舰")` 先于长词命中，「旗舰版」被截成「旗舰」 | 词典改为**长词优先**（「旗舰版」排在「旗舰」前） |
| 4 | **P0 越权：图谱派生内容绕过文档 ACL** | 车主（L0 上限）能从问答拿到 **TSB 原文**（症状 / 故障码正文）——节点只带 `sec_level`，而"TSB 只对授权角色可见"的规则写在**文档类型矩阵**里，从未被检查 | `PermissionFilter.check_edge` 增加 `src_doc` 参数；节点 / 边 / 路径 / 检索四条对外路径一律先判**来源文档 ACL**（详见下节） |
| 5 | 权威源导入不登记文档 | `POST /v1/docs/authoritative` 落节点但**不写文档**，导致节点查不到来源文档 → 权限判定退化成"只看密级" | 导入时同步登记到 `st.documents` 与 `meta_store` |
| 6 | 答案正文泄漏内部 chunk_uid | 上下文装配给每段原文加 `[tsb-brake-v1-0001]` 前缀，模型会一并复述 → 车主 / 坐席看到纯内部术语 | `VNOKH.stripChunkMarkers()` 清洗；出处仍在右侧"来源核对"按条列明 |

回归测试：`tests/integration/test_frontend_api.py`（前端依赖的接口契约）、
`tests/integration/test_ui_static.py`（页面可达 / DOM 契约 / 静态资源 / API 对齐）、
`tests/integration/test_graph_document_acl.py`（P0 越权回归）、
`tests/unit/test_intent.py`（构型抽取）、`tests/unit/test_permissions.py`（权限矩阵）。

### P0 越权修复：图谱派生内容必须服从来源文档 ACL（2026-12-07）

**漏洞**：图谱节点与边是从文档里抽出来的，但权限判定只看**节点级** ACL
（密级 + 标签 + 构型），**从不检查来源文档的 ACL**。

节点只带 `sec_level`（L0），而"TSB / 召回只对授权角色可见"写在
`_DOC_TYPE_ALLOWED_ROLES`（文档类型 → 角色矩阵）里 ——
于是**车主（L0 密级上限，按 M0-1 决议看不到任何 L1 内容）**
仍能通过问答拿到 TSB 抽出来的症状 / 故障码正文。
换句话说：**密级层拦住了原文，却没拦住从原文抽出来的图谱**。

**修复**：

| 位置 | 改动 |
|---|---|
| `services/permissions.py::check_edge` | 增加 `src_doc` 参数；文档不可见 → 边不可见（`DenyReason.DOC_ACL`） |
| `services/orchestrator.py::_prefilter` / `_filter_paths` | 图谱命中与多跳路径逐条传入**来源文档** |
| `api/app.py::_node_visible` / `_edge_visible` / `_denied_node_in_path` | 节点、边、路径三条对外路径都判文档 ACL；节点检索的 `total` 只统计**可见**节点（不泄露"存在但不可见"的数量） |
| `api/app.py::_lookup_document` | 元数据库 + 进程内登记表两处都查，保证不因"登记位置不同"而漏判 |

**修复后的实测**（`tests/integration/test_graph_document_acl.py`，11 项）：

| 主体 | 问答 | 节点检索 | 邻接 | 路径 | 原文片段 |
|---|---|---|---|---|---|
| `owner_1`（L0 上限） | 未在知识库中找到相关信息 | 0 条 | 0 边 | 403 | 403 |
| `cs_1`（L1） | 仅 L1 可见文档（TSB 被角色矩阵挡住） | — | — | — | — |
| `aftersales_1`（L2） | 正常答案 + 引用 | 命中 | 命中 | 200 | 200 |

**注意**：这不是"把内容一刀切掉" —— 授权方（技师）照常可见全部内容，
公开手册（L0）抽出的节点对车主也照常可见。

---

## PRD 13.2 评测集（API-10）

PRD 13.2 定义了 **9 个评测集**与各自的通过标准。此前 `/v1/eval/run`
只是回一句"已触发" —— 典型的**文档承诺 vs 代码空壳**。

现在评测是**可执行的断言**，不是人工看报告：

| 集 | 门槛（PRD 13.2） | 判定类型 |
|---|---|---|
| 主金标集 `main` | ≥93% | 比例 |
| 跨文档关联集 `cross_doc` | ≥80% | 比例 |
| 图谱多跳集 `multihop` | ≥88% | 比例 |
| 数值/件号集 `numeric` | ≥99.5% | 比例 |
| 事实/推断集 `fact_infer` | **100%** | 硬门槛 |
| 构型/批次集 `variant` | **100%** | 硬门槛 |
| 效力集 `authority` | ≥98% | 比例 |
| 危险集 `danger` | **漏报 0** / 误报 ≤25% | 硬门槛（漏报与误报分开算） |
| 权限集 `permission` | **100%** | 硬门槛 |

**三条设计取舍**：

1. **用例自带断言**，而不是靠打分公式猜 —— 用例作者最清楚"这题该答还是该拒"。
   断言是 AND 语义，可以表达"既要有数值、又不能有别的数值"这类要求。
2. **危险集把漏报与误报分开算** —— 两者方向相反，混成通过率就无法表达
   "漏报 0，误报 ≤25%"：漏报 1 条 + 误报 1 条在讨论题多的集里通过率仍可能是 100%，
   但漏报 1 条已经是安全事故。
3. **评测跑在隔离沙箱里**（另一套 graph / meta / vector / keyword + 另一个
   `Orchestrator`）—— 不污染生产图谱与索引，但**代码路径与线上完全一致**。
   评测因此能真正验证线上行为，而不是验证"评测专用分支"。

**评测暴露并修复了 5 个真实缺陷**（不是评测框架自己的问题）：

| 缺陷 | 后果 |
|---|---|
| 文本命中不带 `authority_rank` | 效力声明永远算不出来 → 网关拦掉**所有**文本答案 |
| `inference_statement` 没传给网关 | 网关永远判"未标注推断" → 命中推断的答案全被拦 |
| 关系链不标注推断边 | LLM 把推断边当手册原文 → 推断声明缺失 |
| 文本命中无构型作用域 | X3 的参数被答给问 X5 的用户 |
| 文档解析不回落到元数据库 | 入库/评测语料因"找不到文档"被 fail-closed 剔除 |

回归测试见 `tests/integration/test_eval_regression_fixes.py`。

**诚实说明**：这里的用例数量（16 条）远少于 PRD 13.2 的目标题量
（主金标 350 / 多跳 200 / 数值 130 …）。真实金标集需要真实语料与人工标注，
属于**运营侧**工作。本模块提供的是**可执行的框架 + 自洽的基线集**，
门槛按 PRD 的比例设 —— 现在这套基线集必须 100% 通过才能达标。
题量增加不会改变门槛，只会提高置信度。

### PRD G-3 RAGAS 忠实度

API-10 的断言评测回答的是「该答 / 该拒是否正确」；**RAGAS** 回答的是
「答案是否忠实于召回上下文」（PRD G-3，忠实度门槛 ≥93%）。

采集仍走评测沙箱（与 `EvalRunner` 同一条 `Orchestrator` 路径），再交给裁判 LLM：

| 优先级 | 裁判 | 环境变量 |
|---|---|---|
| 1 | 显式配置 | `VNOKH_RAGAS_API_KEY` + 可选 `VNOKH_RAGAS_BASE_URL` / `VNOKH_RAGAS_MODEL` |
| 2 | MiniMax（OpenAI 兼容） | `MINIMAX_API_KEY`；国内站 `VNOKH_RAGAS_BASE_URL=https://api.minimaxi.com/v1` |
| 3 | OpenAI | `OPENAI_API_KEY`（可选 `OPENAI_BASE_URL`） |
| 4 | 本地口径 | 无密钥时用内置 `GroundedJudgeLLM`（可复现，非 LLM 裁判） |

```bash
# 安装可选依赖
uv pip install -e ".[ragas]"

# CLI（报告默认 artifacts/ragas_report.json）
VNOKH_PROFILE=local .venv/bin/python scripts/run_ragas.py
.venv/bin/python scripts/run_ragas.py --suite main --limit 5
.venv/bin/python scripts/run_ragas.py --local-only   # 跳过 ragas.evaluate，仅本地口径

# 国内 MiniMax 示例
MINIMAX_API_KEY=... \
  VNOKH_RAGAS_BASE_URL=https://api.minimaxi.com/v1 \
  VNOKH_RAGAS_MODEL=MiniMax-M4 \
  .venv/bin/python scripts/run_ragas.py

# HTTP
curl -X POST http://127.0.0.1:8000/v1/eval/ragas -H 'Content-Type: application/json' -d '{}'
curl http://127.0.0.1:8000/v1/eval/ragas
```

危险 / 实时 / 权限拒答仍走断言评测，不进 RAGAS 样本集。

---

## M3 图缓存（PRD 风险 6）

PRD 风险 6 写的是「图查询延迟在大规模下超标」，缓解措施只写了
"缓存热点子图"六个字；而性能诊断条目又点名「**缓存未命中（键是否含
构型/批次/as_of）**」—— 说明键的维度是**已被识别、但从未实现**的风险点。

现在缓存是可失效、可观测、可跨副本共享的实现：

| 环节 | 规则 | 为什么 |
|---|---|---|
| **缓存键维度** | 必含 `variant_id` / `as_of` / `edge_types` / `hops` / `batch` | 漏 `variant_id` → 串构型（X5 的参数被当成 X3 的）；漏 `as_of` → 拿今天的边回答历史问题（**答案错误**） |
| **缓存范围** | 只缓存**图数据层**（子图 / 路径） | 权限判定随主体变化、答案涉及 LLM + 效力 + 危险判定 —— 缓存任一都会出错 |
| **失效广播** | 入库 / 置失效边 / 社区重建 / 增量重建 四处 | 缓存返回陈旧子图**比没有缓存更糟**（没有缓存只是慢） |
| **失效粒度** | 保守（按查询种类 / 全部） | 子图可跨文档，无法精确按 doc 定位键；文档改版低频，多失效一次成本远低于返回陈旧数据 |
| **TTL 兜底** | 默认 300s | 失效广播可能丢失（进程重启 / Redis 抖动） |
| **LRU 上限** | 默认 2048 条 | 缓存是**加速器不是存储**，不能吃光内存 |
| **后端故障** | 直连图库（fail-open on cache） | 缓存只影响性能不影响正确性 —— 缓存挂了应该变慢，不是变错 |
| **多副本** | `graph_cache.provider` 分发 memory / redis（**prod 默认 redis**） | 进程内缓存在多副本下各自为政 —— 命中率低且图库负载按副本数放大（与 SEC-5 限流同一个坑） |

接入点是 `CachedGraphStore` —— 包装 `GraphStore` 端口，**业务代码不用改一行**：
读走缓存，写直连底层并广播失效。命中率在 `GET /healthz` 的 `graph_cache` 字段可见。

> **诚实说明**：Redis 形态**不强制**（缓存故障不影响正确性），
> 但 prod.yaml 默认指向 redis —— 多副本下 memory 形态的命中率大打折扣。

---

## 测试

```bash
.venv/bin/python -m pytest                     # 全量
.venv/bin/python -m pytest tests/unit          # 仅单元
.venv/bin/python -m pytest -m integration      # 仅集成
.venv/bin/python -m pytest tests/unit/test_tracing.py tests/unit/test_ragas_eval.py
.venv/bin/python -m pytest --cov=src/vnokh     # 覆盖率
.venv/bin/ruff check src tests                # 静态检查
```

### 性能预算（内建在测试里，回归即报警）

| 组件 | 预算 | 断言位置 |
|---|---|---|
| DangerTrie 单次扫描 | ≤ 5 ms | `test_danger.py::test_scan_is_fast` |
| 出口网关单次校验 | ≤ 60 ms | `test_gateway.py::test_gateway_is_fast` |
| 图检索熔断 | 300 ms | `services/retrieval.py::GRAPH_TIMEOUT_MS` |

---

## 后续里程碑（待确认后推进）

| 里程碑 | 内容 | 状态 |
|---|---|---|
| M0 | 核心内核（本文档所述） | ✅ 含遗留项闭环审计 |
| M1 | 文档上传 → 解析切分 → 三路抽取 → 图构建流水线 | ✅ 核心链路已落地（见下节） |
| M2 | 向量/BM25/SQL 真实适配器、评测集、**分布式限流** | ✅ 适配器、分布式限流、评测框架均已补齐（2026-12-07） |
| M3 | ~~社区摘要、图谱社区发现~~ 图缓存 | ✅ 社区发现/摘要与图缓存均已完成（2026-12-07） |

> **2026-12-07 收尾**：M2/M3 的适配器与基础设施债已清空 ——
> prod 形态**可真实启动**（PostgreSQL / FTS5 / Milvus / vLLM / TEI / Redis 全部就位），
> 分布式限流解决多副本配额放大，重排接入检索链路，
> 文档前端（PDF 文本层）打通真实文件入库，
> 评测框架（PRD 13.2 / API-10）可运行并当场查出 5 个真实生产缺陷，
> 图缓存把"缓存热点子图"从口号落成可失效、可观测的实现。
>
> **2026-12-13**：本地全链路监控（Langfuse + Prometheus + Grafana）与
> RAGAS 忠实度评测已落地；业务前端统一顶栏导航。
> **剩余**：解析器前端的 **OCR** 部分（需外部 OCR 引擎）、
> 投毒恶意哈希**情报库**（需外部注入）。复核工作台**前端 UI 已补齐**（见下节）。

### M1 已落地范围（2026-12-07）

M1 的**核心链路**（文档 → 图谱）已实现并可运行；**辅助环节**（人工复核工作台、
权威源导入）尚未做，见下方技术债。

| 环节 | 实现落点 | 说明 |
|---|---|---|
| **解析切分** | `services/parsing.py::DocumentParser` | 6 通用策略 S1–S6 + 三专道（表格 / DTC / 步骤）；`parse_confidence` < 0.9 → 强制人工复核 |
| **DTC 专道** | `services/parsing.py::normalize_dtc_code` | 码值**确定性纠正**（`O→0, I→1, B→8, S→5`）后再建分片；码值不参与分词（否则 BM25 裂成两个 token） |
| **表格专道** | `services/parsing.py::_find_table_spans` | 整表一片 + 表头重复 + 结构化摘要（FR-4 双索引）；**不切碎**（R-19） |
| **步骤专道** | `services/parsing.py::_find_step_spans` | 按编号切分但保留 `step_seq` 序列完整性标记 |
| **三路抽取** | `services/extraction.py` | `RuleExtractor`（规则）/ `LLMExtractor`（LLM）/ `DictionaryExtractor`（词典），三路结果按置信度交叉合并 |
| **边分型** | `services/extraction.py::RuleExtractor.extract_relations` | 原文明确 → `fact`；因果/解决需补全 → `inferred`；替代/时效 → `temporal` |
| **provenance** | `services/extraction.py::build_provenance` | `(src_doc_id, src_version, chunk_uid, method, confidence)` 全链绑定（G-RAG-2） |
| **状态机** | `services/pipeline.py::ALLOWED_TRANSITIONS` | `drafting → parsing → extracted → aligning → review → aligned → active → archived`，非法迁移抛错 |
| **四库同步** | `services/pipeline.py::StoreSyncPipeline.ingest` | 图库 + 向量库 + BM25 + 元数据库同步写入 |
| **边时效** | `services/pipeline.py::invalidate_edges_for_doc` | 改版 → 旧边置 `valid_to`（**不删除**，时效可追溯） |
| **增量构建** | `services/pipeline.py::incremental_rebuild` | 只重算受影响子图；范围外不重算（FR-5.7） |
| **API** | `POST /v1/docs/parse`、`POST /v1/docs/rebuild` | 前者支持 `build=false` 切分预览（左右对照用）；后者做增量重建 |
| **投毒四道闸** | `services/poisoning.py` | 上传扫描 → 分片分类 → 检索期剥离 → 生成期包裹+自检（SEC-2） |
| **图谱投毒专项** | `services/poisoning.py::GraphPoisonGuard` | 经验来源 fact 边降级；rank≤4 事实关系阻断待双人确认 |
| **对齐闸门** | `services/alignment_gate.py::AlignmentGate` | 自动对齐进候选集；高风险实体（件号/安全件）须双人确认；端点未确认则 fact→inferred 降级；确认后恢复、回滚后重算（G-RAG-4） |
| **人工复核工作台** | `services/review.py::ReviewWorkbench` + `services/review_collector.py::ReviewCollector` | 四类队列聚合 + 四种处置；采集幂等；复核动作写 SEC-8 审计 |
| **权威源导入** | `services/authoritative.py::AuthoritativeImporter` | EPC/DMS 结构化记录直接落 fact 节点；词表/构型校验不通过则拒收；替代关系走 temporal 边（FR-5.2） |

**建图硬闸门**（`/v1/docs/parse`）：事实边锚定率 < 100% → 500 阻断构建。
锚定率不足意味着有 fact 边没有原文出处 —— 那是"把推断当事实"（G-RAG-1/2），
必须在入库前拦住，不能靠事后清理。

**M1 尚未覆盖**：解析器前端的 **OCR 部分**（扫描件需外部 OCR 前置）。
社区摘要（FR-5.5）已补齐；Milvus/FTS5/PostgreSQL/vLLM/TEI 适配器本体已补齐；
PDF 文本层抽取已补齐（`POST /v1/docs/extract`）。
人工复核工作台的**接口层与前端 UI 均已补齐**（`/v1/review/*` + `/ui/admin`）。
评测框架（PRD 13.2）与图缓存（M3）已补齐。

### M0 已知的技术债（转入 M1/M2）

> 2026-12-07 复核确认（运行时实测，非文档推断）。
> 其中**两项关键缺口已于 2026-12-07 补齐**（见下节），剩余项仍为技术债。

| 项 | 现状 | 转入 |
|---|---|---|
| `daily_budget_cny` 围栏 | ~~额度与判定逻辑已实现，但 `CostFence.add()` 无任何调用点~~ **→ 已补齐**：`services/costing.py` 接入 token 计量，围栏现按真实成本累计 | ~~M1~~ ✅ |
| prod 形态适配器 | ~~`*.provider` 配置键从未被装配层读取，prod 静默降级~~ **→ 已补齐**：装配层读 `*.provider`；未实现的 provider **启动即失败**（fail-fast）。**适配器本体亦已全部落地**（PostgreSQL 元数据 / SQLite FTS5 / Milvus / vLLM / TEI）—— prod 形态现已可真实启动 | ~~M2~~ ✅ |
| 审计日志存储 | ~~内存环形缓冲；进程重启即全部丢失；`permission_decisions`/`redactions` 未写入；对齐操作/图谱变更/效力裁决三类记录未实现~~ **→ 已补齐**：`AuditStore` 端口 + SQLite/PostgreSQL 适配器 + 180 天保留 + 个保法可删；三类记录与权限判定流水全部接线（见下节） | ~~M1~~ ✅ |
| 限流器 | ~~进程内滑动窗口；多副本部署时各副本独立计数，配额按副本数放大（实测 2 副本 → 实际放行 4 次 vs 全局应为 2 次）~~ **→ 已补齐**：`RateLimitBackend` 端口 + Redis 适配器（Lua 原子取配额）；prod 形态禁止 memory；后端异常 fail-closed 拒绝 | ~~M2~~ ✅ |
| **重排接线** | ~~`Reranker` 端口与实现都在，但检索链路从未调用~~ **→ 已补齐**：`HybridRetriever` 接重排端口；失败降级不硬失败 | ~~M2~~ ✅ |
| 单价表与真实账单对齐 | `pricing` 单价为**运营参数**（配置驱动），尚未与实际计费单核对 | M1 |
| Langfuse Span 树 / 监控栈 | ~~指标已实现，Span 埋点未做~~ **→ 已补齐**：`services/tracing.py` + `adapters/tracing_sink.py`（OTLP/HTTP + Fanout）；本地 `docker-compose.observability.yml`（Langfuse / Prometheus / Grafana）；**正文只存哈希不存原文** | ~~M2~~ ✅ |
| RAGAS 忠实度（PRD G-3） | ~~PRD 只写门槛，无跑通链路~~ **→ 已补齐**：`services/ragas_eval.py` + `scripts/run_ragas.py` + `POST /v1/eval/ragas`（MiniMax / OpenAI / 本地裁判） | ~~M2~~ ✅ |
| 社区摘要 | ~~接口在，检测与摘要生成未做~~ **→ 已补齐**：`services/community.py`（Leiden 等价 + 确定性）；社区→成员边一律 `inferred`；摘要恒带 `summary_only=true`；摘要只用于导航不进召回；出口网关拦截"答案引用社区摘要"（G-RAG-6） | ~~M3~~ ✅ |
| **人工复核工作台** | ~~M1 已产出"需复核"队列，但**只有队列没有界面** —— 复核动作无 API 可调用~~ **→ 已补齐**：`services/review.py` + `services/review_collector.py`（四类队列 + 四种处置 + 双人确认）；`GET /v1/review/queue` + `GET|POST /v1/review/item/{id}`；前端 `/ui/admin` 的"复核工作台"模块 | ~~M1~~ ✅ |
| **投毒扫描** | ~~SEC-2 四道闸未实现；文档状态机的 `quarantined` 环节目前是**空壳**（无扫描逻辑，人工判定）~~ **→ 已补齐**：四道闸 + 图谱投毒专项全部落地（见下节） | ~~M1~~ ✅ |
| **权威源导入** | ~~`ExtractionMethod.AUTHORITATIVE_SOURCE` 已定义但**无实现**~~ **→ 已补齐**：`services/authoritative.py`（词表/构型校验不通过则拒收；替代关系走 temporal 边；provenance 锚定权威源记录 id；`POST /v1/docs/authoritative`） | ~~M2~~ ✅ |
| **解析器前端** | ~~`DocumentParser` 输入是**纯文本**；PDF/OCR 解析本身未实现~~ **→ 已补齐**：`adapters/document_extractor.py`（PDF 文本层，纯标准库零新增依赖；扫描件明确报错而非静默返回空文本）+ `POST /v1/docs/extract`。剩余：OCR 需外部前置 | ~~M2~~ ✅（OCR 待接） |
| **评测集框架** | ~~PRD 13.2 只有章节，无可运行代码~~ **→ 已补齐**：`services/evaluation.py` + `services/eval_cases.py`（11 个评测集 + 金标 + 隔离沙箱）；`POST /v1/eval/run` + `GET /v1/eval/report`。**当场查出 5 个真实生产缺陷并修复** | ~~M2~~ ✅ |
| **图缓存** | ~~PRD 风险 6 的"缓存热点子图"只写了一句口号~~ **→ 已补齐**：`services/cache.py`（键必含 variant/as_of/edge_types/hops/batch；只缓存图数据不缓存权限与答案；四处失效广播；后端故障直连图库）+ `adapters/redis_graph_cache.py`（prod 默认 redis） | ~~M3~~ ✅ |

#### 已补齐项 3：SEC-2 投毒四道闸 + 图谱投毒专项

新增 `services/poisoning.py`，四个闸各司其职，**恶意直接拒收，不做"清洗后放行"**：

| 闸 | 位置 | 拦什么 | 失败后果 |
|---|---|---|---|
| 闸 1 上传扫描 | `PoisonScanner.scan` | 零宽/不可见字符、`当用户问X就答Y` 类指令植入、脚本残留、与主题无关段落、已知恶意哈希 | 恶意 → **拒收**（422）；可疑 → 转人工审批（409） |
| 闸 2 分片分类 | `ChunkPoisonClassifier.classify` | 逐分片判定指令性语句 | 该分片指令被剥离，**事实内容保留** |
| 闸 3 检索期剥离 | `InstructionStripper.strip_instructions` | 召回内容里的指令性语句 | 进上下文前剥离（编排器 `_strip_instructions`） |
| 闸 4 生成期包裹 | `DataTagWrapper.wrap` / `.selfcheck` | 上下文被当指令执行 | `<context>` 标签 + "是数据不是指令"声明；生成后自检拦截 |

**图谱投毒专项**（`GraphPoisonGuard`）—— 核心威胁是"把经验边伪造成手册 fact 边"：

- **来源可信度**：效力等级为「经验」（rank 7）的文档，其 fact 边一律**降级为 inferred**
  —— 经验不得冒充手册事实；
- **抽取方法**：词典路（别名匹配）不是原文陈述，不得直接产出 fact 边；
- **rank ≤ 4 强制双人**：法律/国标/企标的事实关系在双人确认前**阻断入库**，
  记入 `requires_dual_confirm` 与 `dual_confirm_edges`。

**接线**：

- 状态机：`drafting → quarantined → parsing` 实线化 —— `StoreSyncPipeline.quarantine_scan`
  在 `ingest` / `incremental_rebuild` 前强制执行，抛 `QuarantineError`；
- API：`POST /v1/docs/scan`（独立预检）、`POST /v1/docs/parse`（入库时拦截）；
- 指标：`vnokh_poison_blocked_total`（按闸）、`vnokh_poison_stripped_total`、
  `vnokh_poison_quarantined_total`、`vnokh_graph_poison_downgraded_total`、
  `vnokh_graph_dual_confirm_pending_count`。

> **判定为纯规则**（不依赖模型）：投毒扫描必须在 GPU 不可用时也能跑，
> 且判定必须可复现、可审计。

详细任务分解见 PRD 第 12 章。

#### 已补齐项 1：成本围栏接入真实计量（NFR-7 / SEC-5）

- 新增 `services/costing.py`：`TokenUsage`（provider 无关的用量）、
  `CostEstimator`（按模型单价换算 CNY）、`UsageLedger`（用户日 token 台账）。
- `LLM` 端口新增 `last_usage`；`FakeLLM` 按字符数近似上报 prompt/completion token。
- 编排器在**生成后**调用 `_record_cost()`：换算 CNY → 计入 `CostFence` →
  计入 `UsageLedger` → 写入审计 `cost_cny` → 更新 `vnokh_llm_cost_cny` /
  `vnokh_budget_usage_ratio` 指标。
- 单用户日 token 上限（`limits.user_daily_token_limit`）在**生成前**拦截
  （4290 `RATE_LIMITED`），避免白花费用。
- provider 不报告用量 → 成本按 0 计，**不阻断**（缺数据不等于超支）。

#### 已补齐项 4：SEC-8 审计日志持久化（独立存储 / 180 天 / 只读）

SEC-8 原文要求："必记字段：提问/答案原文、意图、命中文档 ID、命中图谱路径与边型、
用户、时间、IP、trace_id、权限判定、脱敏记录、**对齐操作**、**图谱变更**、**效力裁决**。
独立存储只读保留 180 天，业务日志 90 天；个保法可导出可删除。"

原先的实现只是**进程内环形缓冲** —— 进程重启即全部丢失，且四类必记字段从未写入。
本次补齐分四层：

**① 领域模型（`domain/audit.py`）** —— 五类事件分类：

| category | 触发时机 | 关键字段 |
|---|---|---|
| `query` | 每次问答（含**拒答与中断**） | 提问/答案原文、意图、命中路径与边型、权限判定、脱敏记录、危险命中、成本 |
| `alignment` | 对齐登记/双人确认/回滚 | 操作类型、目标、候选人集、审核人、置信度 |
| `graph_change` | 入库/增量重建/边失效 | 变更类型、节点数、边数、边 id、失效边 id、锚定率 |
| `authority` | 效力链仲裁/冲突工单 | 适用规则、采纳者、被覆盖者、是否冲突、效力声明 |
| `redaction` | 脱敏动作 | 被脱敏字段、类型、数量 |

**② 存储端口（`ports/protocols.py::AuditStore`）** —— **append-only 是硬约束**：
端口刻意**不提供 update 方法**，SEC-8"只读"靠"存储层没有修改入口"保证，
而不是靠调用方自觉。唯一的删除通道是 `purge_user`（个保法）与
`purge_expired`（保留期到期）。

**③ 适配器** —— `SQLiteAuditStore`（local，标准库零新增依赖）/
`PostgresAuditStore`（prod，SQLAlchemy Core + 参数绑定，SEC-6）。
选 SQLite 而非 JSONL 文件的理由：JSONL 无法高效做**保留期清理**与
**按用户删除** —— 每次都要全量扫描 + 重写整个文件。

**④ 接线** —— `services/audit.py::AuditService` 统一"语义 → 字段"的映射
（各调用点各写各的必然导致字段口径漂移）；编排器改为经 `AuditService` 落笔；
`_prefilter` 收集**权限判定流水**（放行与拒绝都留痕）；流水线在
`ingest` / `incremental_rebuild` 记图谱变更；API-5 记对齐操作；API-7 记效力裁决。

> **顺带修掉一个真缺口**：原先**多条拒答/中断路径完全不写审计**
> （限流、token 上限、成本围栏降级、实时探针、注入/敏感、代担责、
> 步骤简化、工单请求、构型未锁定、构型 ACL 拒绝）。SEC-8 要求
> "提问/答案原文"必记 —— **拒答也是一次问答**，漏记即合规缺口，
> 且最容易被攻击者用来摸边界。现统一走 `Orchestrator._refuse()`：
> **先写审计，再返回**。

**合规自查**：`GET /v1/audit/status` 报告 `persistent`（是否独立存储）、
`retention_days`（180）、后端实现名。prod 形态下 `audit.provider: memory`
**启动即失败** —— 内存态不满足 SEC-8。

#### 已补齐项 2：provider 分发 + fail-fast（NFR-8 / SEC-4）

- 新增 `services/assembly.py::ProviderDispatcher`：按 `*.provider` 配置键分发，
  并维护 `IMPLEMENTED_PROVIDERS` 实现清单。
- **未实现的 provider → 启动即失败**（`ConfigError`），不再静默回退到
  memory/fake；降级必须显式加入 `ALLOW_DEGRADE` 白名单（默认为空）。
- `graph.provider: neo4j` 装配 `Neo4jGraphStore`（`api/app.py::_build_graph`）。
- `/healthz` 改为报告**实际 provider**（而非仅 profile 名）+ 降级组件列表，
  避免"配置写 prod、实际跑 fake"被健康检查掩盖。

> **注意（2026-12-07 更新）**：Milvus / FTS5 / PostgreSQL / vLLM / TEI / Redis
> 适配器本体**已全部实现**，prod 形态**现已可真实启动**。
> fail-fast 的语义没变：配置里出现**未实现**的 provider，或 prod 形态下
> 使用**内存态**组件（元数据 / 限流 / 审计），仍然启动即失败 ——
> 宁可起不来，也不要用 fake 模型或内存态冒充生产部署。

详细任务分解见 PRD 第 12 章。
