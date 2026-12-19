# 项目目录与开发指南

## 从一条请求读起

[main.py](../main.py) 加载工作区配置并导出 `app` 和 `create_app`。[app/api.py](../app/api.py) 负责 HTTP 路由、工作区对象、后台任务的启动和关闭。各包的 `__init__.py` 不启动服务、不访问数据库。

| 想了解的行为 | 建议的阅读顺序 |
| --- | --- |
| 正文段落怎样成为引用 | [原文与段落](../app/ingestion/paper_text.py) → [子窗口与融合](../app/retrieval/passages.py) → [文章级合并](../app/storage/store.py) |
| 自适应规划和并行研究如何协作 | [专题执行器](../app/workflow/research_jobs.py) → [研究任务](../app/workflow/research_team.py) → [联网补采确认](../app/paper_api.py) |
| 如何复现第十八至二十二轮实验 | [实测报告](../eval/rounds_18_22.md) → [离线校准](../eval/calibrate_retrieval.py) → [线上配对评测](../eval/evaluate_academic.py) |
| 如何复现第二十三至二十四轮实验 | [第 23 轮 · 多来源问答与检索消融](../eval/academic_ablation.md) → [第 24 轮 · 召回、拒答与正文留出评测](../eval/academic_round24.md) |
| 模型发布如何采集与回填 | [固定来源与采集](../app/ingestion/catalog.py) → [公告和官方仓库解析](../app/ingestion/model_releases.py) → [模型检索回归](../eval/evaluate_model_releases.py) |
| 一条资讯问答如何生成 | [问答流程](../app/agent/assistant.py) → [查询计划](../app/retrieval/query_plan.py) → [检索策略](../app/retrieval/retrieval_policy.py) → [证据核验](../app/retrieval/evidence_check.py) |
| 模型请求如何计量 | [执行预算](../app/agent/agent_runtime.py) → [上下文组装](../app/agent/context_engine.py) → [SDK 适配](../app/agent/harness_runtime.py) |
| 工具如何限制检索范围 | [MCP 入口](../app/tools/radar_mcp.py) → [参数、权限与证据账本](../app/tools/research_tools.py) |
| 谁能把收藏发给模型 | [权限与数据边界](security.md) → [单次确认](../app/security/approvals.py) → [工具授权](../app/security/governance.py) → [输入筛查](../app/security/content.py) |
| 专题如何断点恢复 | [任务队列](../app/workflow/report_queue.py) → [执行器](../app/workflow/research_jobs.py) → [计划与检查点](../app/workflow/research_plan.py) |
| 如何自动选论文及决定何时停止 | [专题入口](../web/reports.js) → [轮次与候选筛选](../app/workflow/deep_research.py) → [证据绑定](../app/workflow/paper_comparison.py) → [支撑等级与分歧](../app/workflow/evidence_audit.py) |
| 主题跟踪和版本对比 | [跟踪面板](../web/watches.js) → [请求契约](../app/watch_api.py) → [检查与发布](../app/workflow/research_watches.py) → [变化检测和补读排序](../app/workflow/watch_candidates.py) → [版本对比](../app/workflow/report_diff.py) |
| 如何定位结论对应的原文 | [版本与摘录绑定](../app/workflow/paper_comparison.py) → [证据编号及出处](../app/workflow/claim_evidence.py) → [结论核验](../app/workflow/research_jobs.py) → [原句、实验行和协议](../web/comparison.js) |
| 如何指定论文进行对比 | [选择与预览](../web/comparison.js) → [专题执行器](../app/workflow/research_jobs.py) → [逐句抽取](../app/workflow/paper_extract.py) → [证据绑定与并列](../app/workflow/paper_comparison.py) → [可选模型综合](../app/workflow/paper_synthesis.py) |
| 批量全文与表格 | [批次面板](../web/fulltext.js) → [论文 API](../app/paper_api.py) → [逐篇执行与恢复](../app/workflow/fulltext_batches.py) → [隔离解析](../app/ingestion/paper_text.py) → [实验表](../app/workflow/experiment_tables.py) |
| 论文如何进入本地库 | [采集源](../app/ingestion/catalog.py) → [全文解析](../app/ingestion/paper_text.py) → [数据存储](../app/storage/store.py) → [索引任务](../app/retrieval/index_worker.py) |
| 如何主动查论文与核对来源 | [论文库页面](../web/papers.js) → [论文 API](../app/paper_api.py) → [外部适配器](../app/ingestion/paper_providers.py) → [标识、元数据与引用](../app/storage/papers.py) → [本地排序与质量统计](../app/storage/paper_library.py) |
| 回答如何使用用户笔记 | [笔记保存和召回](../app/memory/memory_store.py) → [问答流程](../app/agent/assistant.py) |
| 如何复盘一次失败 | [运行指标](../app/observability/run_metrics.py) → [链路追踪](../app/observability/telemetry.py) → [经验归因](../app/improvement/experience.py) |
| 如何发布策略 | [开发集回放](../app/improvement/policy_replay.py) → [审核与回滚](../app/improvement/improvement.py) |

## 常用命令

在仓库根目录使用已安装依赖的 Python 3.11 环境。Windows 未激活虚拟环境时，将下表中的 `python` 换成 `.\.venv\Scripts\python.exe`。使用 `-m` 可让 Python 按完整包名解析导入。

| 任务 | 命令 |
| --- | --- |
| 本地启动 | `python main.py` |
| 关闭定时采集并指定端口 | `python main.py --no-schedule --port 8765` |
| ASGI 工厂 | `python -m uvicorn main:create_app --factory --host 127.0.0.1 --port 8765 --workers 1` |
| 全量 Python 测试 | `python -B -W always::ResourceWarning -m unittest discover -v` |
| 只测一个模块 | `python -m unittest -v tests.integration.test_improvement` |
| 前端测试 | `node --test tests/frontend/test_execution_ui.mjs tests/frontend/test_dialogue.mjs tests/frontend/test_memory_governance.mjs tests/frontend/test_papers.mjs tests/frontend/test_comparison.mjs tests/frontend/test_fulltext.mjs` |
| 批量全文与表格测试 | `python -m unittest tests.integration.test_fulltext_batches tests.unit.test_paper_tables tests.unit.test_experiment_tables` |
| 深度研究与证据审计 | `python -m eval.evaluate_deep`，`python -m unittest tests.integration.test_deep_research tests.unit.test_evidence_audit tests.unit.test_deep_eval` |
| 持续研究与版本 | `python -m eval.evaluate_research`，`python -m unittest tests.integration.test_research_watches tests.integration.test_watch_fulltext tests.integration.test_research_eval tests.unit.test_report_diff`，`node --test tests/frontend/test_watches.mjs` |
| 逐条证据与版面解析 | `python -m eval.evaluate_claims`，`python -m unittest tests.integration.test_claim_eval tests.unit.test_pdf_layout tests.unit.test_evidence_audit tests.integration.test_paper_comparison`，`node --test tests/frontend/test_comparison.mjs` |
| 真实论文样本 | `python -m eval.evaluate_real_papers` 离线复现短摘要测试。`python -m eval.evaluate_fulltext` 列出公开全文样本，带 `--live` 才联网 |
| 论文对比与证据归属 | `python -m eval.evaluate_comparison`，另可运行 `python -m unittest tests.unit.test_paper_extract tests.integration.test_paper_comparison` |
| 论文覆盖、合并与重放 | `python -m eval.evaluate_papers`，也可[只读评测本地目标清单](../README.md#第十一轮论文覆盖回归) |
| 模型发布分类、前五命中与去重 | `python -m eval.evaluate_model_releases`，使用[合成样例](../eval/datasets/model_releases_v1.json)和临时数据库 |
| 基础检索与规则 | `python -m eval.evaluate --min-recall 0.90` |
| Agent 专题流程 | `python -m eval.evaluate_agent_holdout` |
| 上下文保真 | `python -m eval.evaluate_context` |
| 内容隔离与工具权限 | `python -m eval.evaluate_security` |
| 第二组独立样本回归 | `python -m eval.evaluate_security --transfer` |
| 敏感信息脱敏与语义保留 | `python -m eval.evaluate_privacy` |
| 查看合成题调用上限，默认不联网 | `python -m eval.evaluate_model_security` |
| 留出集指纹 | `python -m app.improvement.evaluate_holdout --dataset v3 --verify-only` |
| 策略回放 | `python -m app.improvement.policy_replay --rerank light` |
| 可选向量模型准备 | `python -m app.retrieval.vector_index` |
| 可选重排模型准备 | `python -m app.retrieval.reranker` |

以前直接运行的 `evaluate*.py`、`policy_replay.py`、`vector_index.py` 和 `reranker.py` 已迁移。上表列出对应的模块命令，原有选项继续有效。模型准备命令需要安装可选依赖并可能下载模型。

## 开发与部署边界

- **测试**　`tests/unit/` 放纯逻辑或独立数据检查，`tests/integration/` 覆盖 SQLite、组件和 API 协作，`tests/e2e/` 覆盖完整流程和本地 SDK 模拟服务。共用模拟代码位于 [tests/fixtures/models.py](../tests/fixtures/models.py)。补丁应指向使用符号的位置，例如 `app.api.VectorIndex`。
- **评测**　`eval/datasets/` 保存题目和标注，`eval/results/` 保存首次结果。工作台需要执行本地策略回放，因此 [留出集加载与评分](../app/improvement/evaluate_holdout.py) 和回放逻辑随应用发布。运行时不导入 `eval` 或 `tests` 包。镜像只携带 v1、v2 和 `policy_dev.json` 三份回放数据。
- **资源**　[app/paths.py](../app/paths.py) 根据源码位置定位网页、默认缓存和评测文件。`RADAR_DB` 可用绝对路径或相对仓库根目录的路径。`data/`、`.env` 和 Docker 命名卷保持原位置。切换代码后重启原服务即可，无需新建数据库。
- **子进程**　Harness 在临时目录中运行。它通过绝对路径以隔离模式启动 MCP，只有直接启动脚本时才从脚本位置添加项目导入目录。论文解析器继续以隔离模式读取标准输入，顶层导入须能在独立 Python 进程中运行。
- **部署**　新增运行包时同时核对 [.dockerignore](../.dockerignore)、[Dockerfile](../Dockerfile) 和 [CI](../.github/workflows/checks.yml)。容器检查涵盖静态资源、数据库持久化、离线问答、专题、独立解析和 MCP 检索。

## 论文库接口

| 方法与路径 | 用途 | 数据范围 |
| --- | --- | --- |
| `GET /api/papers/quality` | 学科、覆盖率、独有来源、最近批次和解析计数 | 本地真实论文，排除历史样例 |
| `POST /api/papers/browse` | `query`、`sort`、`offset`、`limit`，全量候选打分后分页 | 本地库，每页最多 60 篇。传入精确文章 ID 可以展开已收录的参考文献 |
| `PUT /api/papers/subscriptions` | `{"categories":["cs.AI","cs.IR"]}` | 保存订阅，不立即发起请求 |
| `POST /api/papers/search` | `{"query":"agent memory","providers":["arxiv","openalex","openreview"],"page":1,"limit":10}` | 仅提交给选中的平台。`categories` 只过滤 arXiv。每平台最多 20 篇，每次提交一页，最多 10 页 |
| `POST /api/papers/backfill` | 空请求体或 `{}`，最多 20 个缺失日期的 arXiv ID | 服务端选择编号，按批轮换。仅写入缺失的首发日期和年份 |

采集、联网检索、日期补查共享工作区互斥锁。并发提交返回 `409`。单个平台失败时，响应的 `sources` 逐一说明状态，调用方须检查 `state`。`matched` 表示本次命中的不同论文数，`added` 和 `updated` 是实际变更。主动检索不覆盖定时任务进度。

## 报告内的证据编号

新生成的对比报告将证据、核验后的结论和实验条件一起写入原有 `research_jobs.result`。`comparison.claims` 中每个 `id` 对应当前报告的一条摘录或一个指标单元格。`comparison.assertions[].evidence` 引用这些编号，`origin` 区分本地归纳与模型综合。`comparison.audit.alignment` 按跨论文的测量对计数，示例通过论文编号和原行序号定位。读取旧报告时允许这些字段缺失。跨报告跟踪继续按论文 ID 对照，不能将证据编号跨报告复用。

## 持续研究的存储与调度

[跟踪接口](../README.md#持续跟踪)随应用启动创建 `research_watches` 和 `watch_versions`。前者保存规范化主题、开关、最近成功检查的候选指纹和推荐。后者按主题和版本号关联已有的 `research_jobs`。取消跟踪只级联删除关联行。报告仍可按 ID 访问。

单进程内，入库通知由一个后台任务合并，检查共用现有执行名额。扫描不持有长事务。候选没有变化时跳过报告快照读取，输入有变化时复用仍匹配的冻结摘录，重新做主题和引文校验。增量任务在内存完成冻结、起草与核验。新报告、版本、运行记录和候选指纹在一次 SQLite 写事务中提交。中断后可从最后一次成功检查继续。普通手动研究沿用逐步持久化和原有任务队列。

## 批量全文接口

| 请求 | 行为 |
| --- | --- |
| `POST /api/papers/batches` | 传 `{"request_id":"batch-001","paper_ids":["0123456789abcdef01234567"]}`，将示例编号替换为真实文章 ID。1–10 篇，返回 202 和批次，自动启动。同一请求编号重放不会启动第二次，变更顺序或选择返回 409 |
| `GET /api/papers/batches` | `items` 包括最近五批及更早未结束的任务。每批含 `id`、`request_id`、`status`、`message` 及逐篇的 `items` |
| `POST /api/papers/batches/{id}/pause` | 进入 `pausing`，处理完当前篇后暂停，若已无待处理项则完成 |
| `POST /api/papers/batches/{id}/resume` | 只继续 `paused` 中的未完成项。重启恢复时先检查已提交的全文缓存 |
| `POST /api/papers/batches/{id}/retry` | 在 `completed` 后仅重试 `retryable=true` 的临时错误，每篇最多重试一次 |

SQLite 表 `fulltext_batches` 在服务初始化时创建。运行中批次通过唯一索引互斥，下载不持有数据库事务。`completed` 表示已处理完所有条目，需逐篇检查 `done`、`cached` 或 `failed`。遇到 429 时先结束当前篇，剩余条目暂停，不自动重放请求。历史批次记录提交时的版本，当前库的有效全文以 `GET /api/papers/quality` 为准。

解析器在内部定位串中保留表头编号和各列长度，不改变原始段落正文。`read_passages(..., layout=True)` 只供结构化提取使用。专题冻结表头和行，`comparison.papers[].experiments` 保留原文、位置、列号、模型、数据集、条件与数值。表格基线单独展示，不混入 `shared_metrics`。

## 指定论文的专题请求

从 `POST /api/papers/browse` 的 `items` 中选择 2–5 个不同的 `id`。通过 `POST /api/reports` 创建任务，下面两个示例 ID 需替换为本库的值。

```json
{
  "topic": "智能体记忆方法对比",
  "request_id": "memory-pair-001",
  "paper_ids": ["0123456789abcdef01234567", "123456789abcdef012345678"],
  "planner": "local",
  "days": 0,
  "synthesis": "local"
}
```

`paper_ids` 决定证据范围与编号。指定论文时 `planner` 只允许 `local`，`days` 只允许 0，均可省略。`synthesis` 默认 `local`，显式传 `model` 才可能请求外部模型。`topic` 用作任务标题。无效或重复 ID 返回 422。更换论文顺序或模型选项时须更换 `request_id`，否则返回 409。

调用 `POST /api/reports/{id}/enqueue` 后用 `GET /api/reports/{id}` 读取进度。结果的 `comparison` 含 `papers`、`shared_metrics`、`timeline`、`references` 和 `notes`。`number` 对应 `sources` 中的编号，`ordinal=0` 表示摘要，正数表示正文片段。`POST /api/reports/{id}/approve` 人工确认后，调用 `GET /api/reports/{id}/export` 导出 Markdown。普通专题不传 `paper_ids`，原有接口继续可用。

## 策略指纹为什么需要兼容

策略审批与检索实现及后端配置绑定。第八轮改写了导入和资源路径，直接按新文件计算指纹会让同一套逻辑的旧审批失效。

[策略模块](../app/improvement/improvement.py) 只对第八轮迁移完成时的十份源文件组合及对应的六种原后端标识复用旧指纹。第十一轮改变了实际入库规则，并将 `storage/papers.py` 纳入计算范围。启动时旧待审候选过期，已启用的非默认策略回到标准检索。保留原有审核记录。

后续修改检索实现时，保留这次迁移的固定摘要，不能把新代码的摘要填进兼容表。可以用 [审批回归测试](../tests/integration/test_improvement.py) 检查旧记录保留、代码变化和后端切换三种情形。
