# 可观测：Langfuse v4 / OpenTelemetry / Token 计量

[← 返回文档索引](README.md)

P4Gear 的观测目标只有三条，全部落在代码里，不依赖人工埋日志：

1. **一次对话 = 一个 trace**：`chat.turn` 是根 span，意图理解、主管路由、子 Agent、工具、模型调用都是它的子 span，能在 Langfuse 里按耗时逐层展开。
2. **token 有账**：所有模型调用收敛在 `OpenAIClient._create` 一个漏斗，读 `response.usage` 写进 generation 的 `usage_details`（input / output / total），trace 自动汇总；embedding 也单独计量。
3. **跨系统可关联**：入站接受 W3C `traceparent` / `X-Trace-Id` / `X-Task-Id`，出站调 P3（MCP）与 P6（HTTP）自动注入 `traceparent` + `X-Trace-Id` + `X-Task-Id`；每轮日志固定打印 `trace_id` 与 `task_id`，不再靠日志时间猜。

## 1. 链路结构

```text
POST /api/chat  (traceparent / X-Trace-Id / X-Task-Id 可选)
  └─ chat.turn                         AGENT     一轮对话根 span，带 session/user/task 元数据
      ├─ agent.understand              AGENT     第一层语义理解（规则/NLU）
      ├─ agent.supervisor              AGENT     主管路由
      ├─ agent.presale                 AGENT     子 Agent（售前/售中/售后同名）
      │   ├─ agent.presale.select_tool GENERATION 模型选工具 → usage_details
      │   ├─ tool.search_products      TOOL      工具调用
      │   │   └─ embedding.bge-m3      EMBEDDING 向量化 → input tokens
      │   └─ tool.<write_tool>         TOOL      写类工具只出确认卡，不执行
      ├─ agent.collect                 AGENT     补槽/收敛
      └─ agent.compose                 AGENT     回复组装（如触发模型则再有 generation）

POST /api/chat/confirm (confirm_id)
  └─ chat.confirm                      AGENT     接回出卡时的 trace_id
      └─ tool.confirm_execute          TOOL      用户确认后真正落库
```

一次真实对话（`trace_id=7e81ea2e74bf446884c300f70c49cd01`）的实测结构：

| span | 类型 | 耗时 | 说明 |
| --- | --- | --- | --- |
| `chat.turn` | AGENT | 20.8s | 根 span，`is_app_root=true` |
| `agent.presale` | AGENT | 20.6s | 子 Agent 全流程 |
| `agent.presale.select_tool` | GENERATION | 18.0s | tokens `input=2037 / output=48 / total=2085` |
| `tool.search_products` | TOOL | 1.47s | 商品检索 |
| `embedding.bge-m3` | EMBEDDING | 0.19s / 0.72s | 第二次命中远端，`input=10` |
| `agent.understand` / `supervisor` / `collect` / `compose` | AGENT | ~0ms | 规则路径，无模型调用 |

## 2. 配置

`backend/.env`：

```ini
LANGFUSE_ENABLED=true
LANGFUSE_HOST=http://127.0.0.1:1275
LANGFUSE_PUBLIC_KEY=pk-lf-...
LANGFUSE_SECRET_KEY=sk-lf-...
LANGFUSE_ENVIRONMENT=p4gear      # UI 里按 environment 过滤本项目
LANGFUSE_RELEASE=p4gear@local
LANGFUSE_SAMPLE_RATE=1.0
LANGFUSE_CAPTURE_PAYLOADS=true   # 本地自托管可开；接云端前建议 false
```

行为约定：

- **没配 key / SDK 导入失败 / `auth_check` 失败** → `observability` 自动 no-op，只在启动日志打一行原因，业务照常跑。
- `LANGFUSE_CAPTURE_PAYLOADS=false` 时只记结构、角色和长度，不落对话正文与模型输出。
- 观测初始化是懒加载的：第一次对话或 `/api/health` 才建客户端，不拖慢进程启动。

`/api/health` 会返回当前状态：

```json
"observability": {"enabled": true, "host": "http://127.0.0.1:1275", "environment": "p4gear", "reason": ""}
```

## 3. Token 计量口径

| 来源 | 字段 | 落点 |
| --- | --- | --- |
| `OpenAIClient._create` | `response.usage.prompt_tokens` | generation `usage_details.input` |
| 同上 | `response.usage.completion_tokens` | generation `usage_details.output` |
| 同上 | `response.usage.total_tokens` | generation `usage_details.total` |
| `embedding_client.embed` | 硅基流动 `usage.total_tokens`（仅未命中缓存的新文本） | embedding `usage_details.input/total` |

`chat_turn` 返回的 `tokens` 是本轮所有 generation 的累加；SSE `meta` 里同时带 `trace_id`、`trace_url`、`tokens`，前端控制台与演示页可以直接看到「这轮花了多少」。

## 4. 跨系统关联契约

### 入站（别的系统调 P4）

优先级：`traceparent` → `X-Trace-Id` → `X-Task-Id`（按任务号确定性派生）→ 新建。

```http
POST /api/chat
traceparent: 00-<32位trace_id>-<16位span_id>-01
X-Task-Id: task-20261130-001
```

- 响应头回 `X-Trace-Id`；
- SSE `meta.trace_id` / `meta.trace_url` 与响应头一致；
- `X-Task-Id` 会写进 trace 元数据 `inbound_task_id`，与业务生成的 `task_id` 分开保留。

### 出站（P4 调 P3 / P6）

- P3：MCP Streamable HTTP 客户端挂 `httpx.AsyncClient(headers=outbound_headers())`；
- P6：文案生成与健康检查同样注入；
- 头部包含 `traceparent`、`X-Trace-Id`、`X-Task-Id`（本轮已知任务号时）。

下游只要接 OTel，就能把 P3 跑分 / P6 文案生成挂到同一棵 trace 上；没接也不影响调用，头会被忽略。

> 测试边界：本轮验收只覆盖 P4 自身（P4 的 span 树、token 计量、入站 trace 贯通）。
> P3 / P6 仅保留出站 trace 头注入接口，不改动它们的功能，也不做跨系统联调；
> 后续接入时按上面的头部契约对接即可。

### 日志

每轮固定一行，字段顺序稳定，可直接 grep：

```text
chat_turn task_id=0070a1730ad14d6084477ab08783a19c trace_id=7e81ea2e74bf446884c300f70c49cd01 session=dd3fe3ccab524380a698565192194cf7 intent=presale tokens={'input': 2037, 'output': 48, 'total': 2085} deduped=False
```

数据库 `messages.meta` 也写入了 `trace_id`，历史会话可以反查 Langfuse。

## 5. 验收方式

本机 Langfuse 4.88.0 的写入模型是 **OTel events**：事件先落 ClickHouse `events_full`，旧 `traces` / `observations` 表由 worker 的 event propagation 任务物化。当前实例该任务处于 `LANGFUSE_MIGRATION_V4_WRITE_MODE=events_only` 且报 `No partitions available for processing`，所以：

- `GET /api/public/traces/{id}` 返回 404 是**预期**，不要拿它验收；
- UI 读 `events_full`，trace 能正常显示；
- 命令行验收直接查 `events_full`。

```powershell
$u = 'http://127.0.0.1:8123/?user=clickhouse&password=<CLICKHOUSE_PASSWORD>'
$q = "SELECT name,type,span_id,parent_span_id,round((end_time-start_time)*1000,1) AS ms,toString(usage_details) AS usage FROM events_full WHERE trace_id='<TRACE_ID>' ORDER BY start_time FORMAT TSV"
$r = Invoke-WebRequest -Uri $u -Method Post -Body $q -UseBasicParsing
[Text.Encoding]::UTF8.GetString($r.RawContentStream.ToArray())
```

UI 地址（`trace_url` 同款）：

```text
http://127.0.0.1:1275/project/747b83d2-e06d-4906-8ebe-463ca9bd02a9/traces/<TRACE_ID>
```

## 6. 排障

| 现象 | 先看什么 | 处理 |
| --- | --- | --- |
| `/api/health` 的 `observability.enabled=false` | `reason` 字段 | 补 key / 起 Langfuse / 检查 `LANGFUSE_HOST` |
| trace 里只有根 span，没有子 span | 该轮是否命中语义去重 | 去重命中不调模型、不跑图，只有根 span 是正常的 |
| generation 没有 usage | 模型端点是否返回 `usage` | 部分自建端点不返回 usage，span 仍有耗时与输入输出 |
| UI 能看到 trace，REST `/api/public/traces` 404 | 见第 5 节 | 用 `events_full` 或 UI 验收 |
| P3/P6 侧看不到关联 | 下游是否启用 OTel | P4 已注入标准头，下游未接则忽略 |

## 7. 代码位置

| 文件 | 作用 |
| --- | --- |
| `backend/app/core/observability.py` | 客户端懒加载、turn/span/generation 上下文、usage 解析、traceparent 解析与出站注入、节点包装 |
| `backend/app/agents/llm.py` | 所有模型调用的唯一漏斗：generation span + `response.usage` |
| `backend/app/services/chat_service.py` | `chat_turn` 根 trace、`confirm_action` 接回原 trace、消息 meta 写 `trace_id` |
| `backend/app/agents/graph.py` | 9 个图节点统一 `traced_node` 包装 |
| `backend/app/agents/tools/executor.py` | `tool.<name>` / `tool.confirm_execute` span，确认卡保存出卡 trace |
| `backend/app/routers/chat.py` | 入站 trace 解析、SSE meta 与响应头回传 |
| `backend/app/core/p3_client.py` / `p6_client.py` | 出站 `traceparent` / `X-Trace-Id` 注入 |
| `backend/app/core/embedding_client.py` | embedding span 与 token 计量 |
