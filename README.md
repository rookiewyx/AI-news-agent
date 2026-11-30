# 前沿雷达 · 个人 AI 情报工作台

每天获取模型发布、研究论文与 Agent 工程动态。在一个工作台内阅读简报、检索历史资讯、保存原文，并向助手继续追问。

## 运行

需要 Python 3.11 或更高版本。解压后进入 `frontier-agent` 目录，在 PowerShell 执行。

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe main.py
```

浏览器访问 [工作台](http://127.0.0.1:8765)。点击 **采集资讯** 即可拉取公开资讯，首次启动使用带出处的历史样例。首次成功入库后切换到实时资讯库，样例收藏仍可在收藏页回看。实时简报优先使用当天资料，缺少当天资料时展示近 7 天。

默认每天北京时间 08:00 采集。可以在 **偏好设置** 修改时间、关闭自动采集、设置关注主题。服务需要保持运行。当天成功过的来源会跳过后续定时补采。失败的来源先在 5 分钟后重试，仍失败则再等 30 分钟试一次。源状态、最近成功时间及同日补采计划保存在数据库中，重启后继续执行。手动采集会尝试所有来源。使用 `python main.py --no-schedule` 可临时禁用后台轮询。

[OpenAPI 调试页面](http://127.0.0.1:8765/docs) 提供采集、检索、问答、收藏、偏好和运行记录接口。默认单实例，仅监听 `127.0.0.1`。数据库位于 `data/radar.sqlite3`，可在停止服务后备份。

### 接入模型

本地全文检索、自动采集、重点新闻和 Markdown 导出无需模型。资讯研究和通用问答通过官方 DeepSeek Harness 运行。`requirements.txt` 会安装项目锁定的预览版 SDK 和匹配的原生运行时。将 `.env.example` 复制为 `.env`，填入以下配置并重启。

```dotenv
DEEPSEEK_API_KEY=填写你的 DeepSeek API 密钥
DSH_MODEL=deepseek-v4-flash
```

启动后，在「偏好设置」的模型连接查看配置状态。生成阶段使用独立临时目录和 SDK 会话，通过标准输入输出连接本地 MCP 工具。模型能调用资讯搜索、收藏查询两项工具，最多执行 6 次查询，最多保留 12 条可引用证据。生成阶段限时 45 秒，整个问答流程限时 90 秒。会话文件与引用登记表随该阶段结束清理，运行记录保存状态、耗时、工具名和引用数量等统计。

Harness 会把问题、近期对话和调用所需证据发送给配置的模型服务。追问改写、证据核验及一次必要的修复各自使用未加载工具的 Harness 会话。各阶段返回的 Token 用量合并到运行记录。自建服务可通过 `DEEPSEEK_BASE_URL` 指定兼容 Anthropic Messages API 的地址，并需支持流式响应。缺少密钥、生成失败或证据未通过核验时，资讯研究返回可用的本地资料。

官方参考 [DeepSeek Harness](https://www.deepseek.com/harness/en/) · [Python SDK](https://github.com/deepseek-ai/deepseek-harness/blob/master/python/sdk/README.md) · [MCP 工具接入](https://deepseekdocs.com/en/docs/features/mcp)

### 启用本地混合检索

中文文本经过 jieba 分词后进入 FTS5。已有数据库会自动重建全文索引并保留收藏。可选的本地多语言 MiniLM 通过 FastEmbed 编码，使用 sqlite-vec 计算余弦距离。对同一筛选范围内的 BM25 和向量排名使用 RRF。向量候选范围限制为最近的 512 条，每次检索最多增量补建 64 条向量。BM25 始终可检索完整的符合筛选条件的资料。

```powershell
.\.venv\Scripts\python.exe -m pip install -r requirements-search.txt
.\.venv\Scripts\python.exe vector_index.py
```

第二步首次会下载量化模型。模型准备完成后重启，默认自动启用混合检索。用 `RADAR_HYBRID=0` 强制 BM25，向量不可用也会自动回退。自定义数据库目录时，用 `--cache-dir` 指定与数据库同级的 `embeddings` 目录。Harness 的 MCP 进程保持轻量的 SQLite 全文检索，问答进入 Harness 之前执行应用层混合检索。

追问在有模型和近期上下文时，尝试限时改写为独立检索词。时间范围仍由应用侧确定，旧对话的引用编号和引文行会剥离。

## 已实现的架构

```mermaid
flowchart LR
    A["公开 RSS / Atom / Daily Papers"] --> B["并发采集 · 超时 · 有限重试"]
    B --> C["清洗 · URL / 标题去重 · 版本更新"]
    C --> D["SQLite · BM25 + 可选向量 RRF"]
    D --> E["当天简报 · 关注主题排序 · Markdown"]
    D --> F["本地检索 · 上下文构建"]
    F --> G["DeepSeek Harness SDK · 生成"]
    G <--> H["MCP · 只读资讯搜索与收藏查询"]
    G -->|资讯研究| I["本地引用核对 · Harness 无工具审核与修复"]
    G -->|通用问答| J
    F -->|本地降级| J
    I --> J["回答 · 原文 · 运行记录"]
```

| 模块 | 实现 |
| --- | --- |
| 数据采集 | 六个公开来源，采用条件请求和三个并发槽。HTTP 304 更新来源成功状态，保留已有条目。单源失败仍提交其他来源。arXiv 按 GUID 版本更新正文和全文索引，保留原条目及收藏。 |
| 检索 | 中文分词、加权 BM25、双语技术词扩展、按需追问改写及可选本地向量 RRF。 |
| Agent | DeepSeek Harness SDK 执行模型请求及工具调用循环。应用准备检索上下文、校验引用原文，通过 Harness 审核结论并在需要时修复一次。 |
| 记忆 | SQLite 保存主题偏好、收藏和采集记录。浏览器当前会话携带最近 6 条对话消息。 |
| 可观测性 | 逐阶段耗时、合并模型用量和降级原因。可选 OpenTelemetry 关联本地运行记录与导出的 Trace。 |
| 调度 | 单进程按北京时间轮询。采集互斥，SQLite 事务同批提交索引、逐源状态和采集报告。 |

问答 API 保持兼容的 JSON 返回。客户端发送 `Accept: text/event-stream` 时，`POST /api/assistant` 依次提供检索、工具调用、核验事件和结果分片。研究正文分片在核验通过后发送，`done` 包含完整回答与来源。逐条绑定引用时容忍中英文等价标点和多余空白，展示从资料中匹配到的引文。坏条目单独过滤。修复最多尝试一次，审核不可用时保留已通过的结论或返回本地资料。SQLite 的 Web 入口、检索和采集保存在线程池运行。

### 导出运行 Trace

安装 `requirements-telemetry.txt`，将 `RADAR_OTLP_ENDPOINT` 设为你的 OTLP/HTTP traces 端点，例如 `http://127.0.0.1:4318/v1/traces`。采集和问答的运行记录会附上可与 Collector 查询对应的 `trace_id`。Span 包含阶段、耗时和计数，问题与引文内容留在问答数据路径。

## 岗位要求如何落到项目

2026 年 11 月 21 日查阅以下公开岗位。表中的项目对应关系是设计取舍。

| 官方 JD | 需求与对应实现 |
| --- | --- |
| [TikTok LIVE · AI Agent Engineer](https://lifeattiktok.com/search/7623706245396252981) | RAG、函数调用、记忆和评测。用全文索引、证据编号、函数工具、主题偏好和回归测试落地。 |
| [TikTok Shop · AI Agent Engineer](https://lifeattiktok.com/search/7667057616217311541) | Context Engineering、Agent Harness、工作流。用 DeepSeek Harness 会话、上下文窗口和固定采集流程落地。 |
| [OpenAI · Software Engineer, Agent Platform](https://openai.com/careers/software-engineer-agent-platform-san-francisco/) | 编排、重试、状态与可观测性。用并发采集、增量幂等、事务状态和可查看的运行轨迹落地。 |
| [Anthropic · Applied AI Engineer, Enterprise](https://job-boards.greenhouse.io/anthropic/jobs/5390795008) | 上下文工程、评测和部署。用证据上下文、引用回归与可复现的 SDK 配置落地。 |

技术参考包括 [DeepSeek Harness Python SDK](https://github.com/deepseek-ai/deepseek-harness/blob/master/python/sdk/README.md)、[SQLite FTS5](https://sqlite.org/fts5.html) 与 [FastAPI 官方教程](https://fastapi.tiangolo.com/tutorial/)。

## 验证

```powershell
.\.venv\Scripts\python.exe -m unittest -v
.\.venv\Scripts\python.exe evaluate.py --min-recall 0.90
.\.venv\Scripts\python.exe evaluate.py --hybrid
```

测试覆盖旧库迁移、失败补采、条件请求、修订入库、SSE 事件、跨轮旧编号、逐条核验和降级。集成测试使用真实 Harness SDK、MCP 进程与本机模型模拟服务，无需 API 密钥。自动评测基于合成资料和人工标注用例，覆盖中文检索、指代、时效陷阱、引文和无证据拒答。GitHub Actions 运行回归测试与离线 BM25 门槛，预先准备模型后可在本机对照混合检索。离线评测结果以该数据集为准，真实模型的语义核验准确率需单独建立人工基线。 [arXiv RSS 规范](https://info.arxiv.org/help/rss_specifications.html)

## 多用户阶段的迁移顺序

1. 先在 PostgreSQL 中保留文章 ID 和收藏外键，引入用户边界。迁移预分词文本、向量及其模型指纹，在相同数据快照上对照旧版检索和 Recall@5。
2. 用独立 Worker 运行采集，以日期和来源构成任务唯一键，保存租约及补采状态。影子运行阶段用运行记录和 Trace 对比入库条数、失败恢复与重复处理。
3. 先校对条目、收藏和索引结果，再切换写入口。保留原 SQLite 备份及切回路径。当前交付运行在本地 SQLite，生产迁移在出现多用户需求时执行。
