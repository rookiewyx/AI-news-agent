# 项目目录与开发指南

## 从一条请求读起

[main.py](../main.py) 加载工作区配置并导出 `app` 和 `create_app`。[app/api.py](../app/api.py) 负责 HTTP 路由、工作区对象、后台任务的启动和关闭。各包的 `__init__.py` 不启动服务、不访问数据库。

| 想了解的行为 | 建议的阅读顺序 |
| --- | --- |
| 一条资讯问答如何生成 | [问答流程](../app/agent/assistant.py) → [查询计划](../app/retrieval/query_plan.py) → [检索策略](../app/retrieval/retrieval_policy.py) → [证据核验](../app/retrieval/evidence_check.py) |
| 模型请求如何计量 | [执行预算](../app/agent/agent_runtime.py) → [上下文组装](../app/agent/context_engine.py) → [SDK 适配](../app/agent/harness_runtime.py) |
| 工具如何限制检索范围 | [MCP 入口](../app/tools/radar_mcp.py) → [参数、权限与证据账本](../app/tools/research_tools.py) |
| 谁能把收藏发给模型 | [权限与数据边界](security.md) → [单次确认](../app/security/approvals.py) → [工具授权](../app/security/governance.py) → [输入筛查](../app/security/content.py) |
| 专题如何断点恢复 | [任务队列](../app/workflow/report_queue.py) → [执行器](../app/workflow/research_jobs.py) → [计划与检查点](../app/workflow/research_plan.py) |
| 论文如何进入本地库 | [采集源](../app/ingestion/catalog.py) → [全文解析](../app/ingestion/paper_text.py) → [数据存储](../app/storage/store.py) → [索引任务](../app/retrieval/index_worker.py) |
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
| 前端测试 | `node --test tests/frontend/test_execution_ui.mjs tests/frontend/test_dialogue.mjs tests/frontend/test_memory_governance.mjs` |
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

## 策略指纹为什么需要兼容

策略审批与检索实现及后端配置绑定。第八轮改写了导入和资源路径，直接按新文件计算指纹会让同一套逻辑的旧审批失效。

[策略模块](../app/improvement/improvement.py) 只对本轮迁移完成时的十份源文件组合及对应的六种原后端标识复用旧指纹。保持原有文件顺序并统一换行符。其他组合继续根据源码与后端计算签名，待审结果和已发布策略仍按原规则失效。该处理不改写历史审批记录。

后续修改检索实现时，保留这次迁移的固定摘要，不能把新代码的摘要填进兼容表。可以用 [审批回归测试](../tests/integration/test_improvement.py) 检查旧记录保留、代码变化和后端切换三种情形。
