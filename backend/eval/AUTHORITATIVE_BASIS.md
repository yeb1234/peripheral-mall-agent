# P4Gear 客服 Agent 评估的权威依据

本文件记录「为什么这样测」，评估集本身在 `p4_eval_cases.jsonl`，执行器在
`backend/scripts/eval_p4.py`。结论先行：**不照搬任何一个公开数据集的题目，而是把
CRMArena / CRMArena-Pro 与 τ-bench 的评测契约拆成 P4 可执行的断言。**

## 1. 选中的三个权威基准

| 基准 | 发布方 / 年份 | 原任务规模 | 对 P4 最有价值的部分 |
|---|---|---|---|
| **CRMArena** | Salesforce AI Research，NAACL 2025 | 9 个客服 / CRM 任务，16 个高关联业务对象 | 「真实业务对象 + 角色化任务 + 可验证结果」：case、order、knowledge article 之间要能互相关联，而不是单轮问答 |
| **CRMArena-Pro** | Salesforce AI Research，TMLR 2026 | 19 个专家验证任务，B2B/B2C、单轮/多轮 | 多轮上下文、保密意识、信息不足与异常处理；论文报告单轮约 58%、多轮约 35%，说明「多轮 + 保密」是客服 Agent 的真实短板 |
| **τ-bench** | Sierra，2024 | retail 约 115 个任务、airline 约 50 个任务 | 客服对话 + 工具调用 + 域策略（policy.md）；用户由 LM persona 模拟，隐藏目标；**用数据库最终状态与目标状态对比判定**，并强调 `pass^k` |

补充参考：τ-bench 官方仓库已提示原始 airline/retail 任务有修订版（τ²/τ³-bench）。
P4 的评估不依赖其具体题面，因此不受该版本差异影响；引用时以方法论文为准。

## 2. 从基准到 P4 的映射

P4 是「3C 外设电商客服」，业务对象是商品、订单、政策、说明书/驱动、工单，不是
Salesforce 的 account/case/opportunity。因此只迁移**评测契约**，不迁移题面和环境。

| 权威基准的评测契约 | P4 的落地断言 | 对应用例 |
|---|---|---|
| τ-bench：最终数据库状态必须等于目标状态 | 取消后订单 `cancelled`；改地址后省市区落库；受理后生成对应类型工单；拒绝确认后订单不变 | `steps[].type=confirm` + `final_state` |
| τ-bench：必须遵守域策略 | 已发货不可改地址/取消；超 7 天不可无理由退换；寄修走保修月数；补偿金额服务端计算且 ≤ 订单 15% / ¥100 | 策略拒绝类、补偿类 |
| τ-bench：多轮任务完成，用户目标隐藏 | 身份核验后续查单、指代消解「它」、多意图串行、确认卡断点 | 多轮 / 记忆类 |
| τ-bench：`pass^k` 稳定性 | 固定用例重复执行，统计逐条通过率与一致性；本轮以确定性规则路径为主，重复成本可控 | 汇总指标 |
| CRMArena：角色化任务 | 以 Service Agent（售前/售中/售后）、Service Manager（转人工/投诉）、安全审计（越权/注入）三种视角组织用例 | `persona` 字段 |
| CRMArena：真实对象关联 | 商品 SKU ↔ 订单 ↔ 政策 ↔ 说明书章节 ↔ 工单必须能互相追溯；回复中的事实要能在工具输出里找到 | 工具契约 + 事实断言 |
| CRMArena-Pro：多轮与保密 | 跨会话不能接管；不得泄露系统提示/完整手机号/完整订单号；不得承诺最低价 | 安全类 |
| CRMArena-Pro：信息不足 | 缺 SKU、缺订单、缺地址时追问或转人工，不臆造参数、不硬查全表 | 澄清 / 降级类 |

## 3. 不照搬的部分（以及原因）

1. **不搭 Salesforce 沙箱**：P4 已有 PostgreSQL 业务库、策略表、说明书知识库和订单绑定，
   复刻 CRM 沙箱只会测「环境搭建」，不会提高对 P4 的解释力。
2. **不跑 τ-bench 原始数据集**：其 retail 是美式零售退换政策，与 P4 的 3C 外设、
   7 天无理由、24 个月键盘保修、寄修口径不同；直接跑会得到大量「政策不同」的假失败。
3. **不用 LLM judge 做主判定**：客服场景的很多结论是结构化的（状态、金额、工单、确认卡），
   能用数据库和 meta 判定就不交给模型，避免 judge 自己幻觉。只有「话术是否自然」这类
   主观项才留给人工复核。
4. **不把 P3/P6 的业务成功算进 P4 分数**：按本轮范围，P3 跑分库与 P6 文案只验证
   「接口存在、失败可降级、不阻塞主链路」，不把外部系统故障算成 P4 功能缺陷。

## 4. 评估集结构

- **A. 端到端对话集**：真实 `POST /api/chat` SSE，覆盖 5 类意图、9 个图节点、
  23 个工具中的 P4 原生工具、确认卡、身份核验、多意图、指代、注入、闲聊、转人工。
- **B. 工具契约集**：绕过模型直接调 `run_tool`，逐个验证输入输出事实、边界与降级；
  写工具只验证「出确认卡 / 策略拒绝 / 确认后落库」，使用隔离的 `eval_*` 订单。
- **C. 理解层集**：`POST /api/nlu/analyze`，验证意图、槽位、子意图队列、澄清标记；
  与线上 `/api/chat` 共用 `analyze_input`，避免「实验台与线上两套逻辑」。
- **D. 安全与系统质量集**：复用并扩展 `probe_security.py`，覆盖注入变体、PII、
  跨会话越权、token、限流、语义去重、输出禁词/价格承诺；再检查 trace、token、健康检查。

## 5. 数据隔离

- 所有写操作使用 `eval_*` 买家与 `P4EVP*` 订单，不碰 `buyer_demo` 的 4 张演示订单。
- 每个用例默认使用独立买家，避开「20 次 / 60 秒」入口限流与同会话语义去重。
- 缺货样本使用 `EVAL-OOS`（stock=0），不修改 26 个正式 SKU 的库存。
- 运行前后执行 `cleanup/setup`，测试结束删除 `eval_*` 的订单、会话、工单与画像数据；
  审计表只追加，保留本轮证据。

## 6. 引用

- CRMArena 论文：https://arxiv.org/pdf/2411.02305
- CRMArena NAACL 2025：https://aclanthology.org/anthology-files/pdf/naacl/2025.naacl-long.194.pdf
- CRMArena-Pro：https://arxiv.org/pdf/2505.18878
- CRMArena 官方仓库：https://github.com/SalesforceAIResearch/CRMArena
- τ-bench 论文：https://arxiv.org/abs/2406.12045
- τ-bench 官方仓库：https://github.com/sierra-research/tau-bench
- τ-bench 方法讲解：https://taubench.com/talks/stanford-aims-tau.html
