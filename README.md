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

本地全文检索、自动采集、重点新闻和 Markdown 导出无需模型。要启用自然语言综合分析、工具调用或通用问答，可以选择官方 DeepSeek Harness 或已有的 Chat Completions 兼容服务。将 `.env.example` 复制为 `.env`，填入一组对应配置并重启。

#### 官方 DeepSeek Harness

在同一个虚拟环境安装 SDK 和匹配的原生运行时。当前集成锁定已验证的预览版 SDK。

```powershell
.\.venv\Scripts\python.exe -m pip install -r requirements-harness.txt
```

```dotenv
RADAR_AGENT_RUNTIME=deepseek-harness
DEEPSEEK_API_KEY=填写你的 DeepSeek API 密钥
DSH_MODEL=deepseek-v4-flash
```

启动后，在「偏好设置」的模型连接确认运行时。资讯研究和通用问答都可使用 Harness。每轮使用独立临时目录和 SDK 会话，通过标准输入输出连接本地 MCP 工具。模型能调用资讯搜索、收藏查询两项工具，最多执行 6 次允许的查询，最多保留 12 条可引用证据。整轮设 45 秒活动期限，启动和关停也分别有超时。会话文件与引用登记表随该轮结束清理，工作台只保留运行状态、耗时、工具名和引用数量等统计。

Harness 会把问题、浏览器携带的近期对话和调用所需证据发送给配置的模型服务。资讯研究另外开启一次独立的无工具模型调用来核验结论，活动期限为 20 秒。SDK、模型或核验失败时继续提供本地资料。自建服务可通过 `DEEPSEEK_BASE_URL` 指向兼容 Anthropic Messages API 的 Base URL。

官方参考 [DeepSeek Harness](https://www.deepseek.com/harness/en/) · [Python SDK](https://github.com/deepseek-ai/deepseek-harness/blob/master/python/sdk/README.md) · [MCP 工具接入](https://deepseekdocs.com/en/docs/features/mcp)

#### Chat Completions 兼容模型

将 `RADAR_AGENT_RUNTIME` 留空，使用以下配置。

```dotenv
AI_BASE_URL=https://api.openai.com/v1
AI_MODEL=填写服务商提供的工具调用模型名
AI_API_KEY=填写服务密钥
```

模型服务应兼容 `POST /chat/completions` 和 function calling。自建兼容服务使用其实际地址。启用模型后，提问、近期对话和必要证据会随请求发给所配置的服务。密钥只在后端加载。模型配置缺失、调用失败或证据核验失败时，资讯研究降级为本地资料摘录。

## 已实现的架构

```mermaid
flowchart LR
    A["公开 RSS / Atom / Daily Papers"] --> B["并发采集 · 超时 · 有限重试"]
    B --> C["清洗 · URL / 标题去重 · 版本更新"]
    C --> D["SQLite · FTS5 / BM25"]
    D --> E["当天简报 · 关注主题排序 · Markdown"]
    D --> F["LangGraph · 检索和上下文构建"]
    F --> G["兼容模型函数调用 / DeepSeek Harness SDK"]
    G <--> H["只读工具 · 搜索与收藏 · Harness 通过 MCP"]
    G --> I["引文逐字核验 · 无工具证据审核"]
    F --> J
    I --> J["回答 · 原文 · 运行记录"]
```

| 模块 | 实现 |
| --- | --- |
| 数据采集 | OpenAI News、Google DeepMind、Hugging Face Blog、Hugging Face Papers、arXiv cs.AI 和 LangGraph Releases。限制响应大小，单源失败仍提交其他来源。arXiv 的修订公告按 GUID 版本更新正文和全文索引，保留原条目及收藏。 |
| 检索 | SQLite FTS5 按标题、摘要和主题计算加权 BM25 排序。常见中文技术词扩展到英文同义词，并可按资讯类别筛选。 |
| Agent | LangGraph 运行检索、后端选择和证据核验。兼容模型路径最多 3 次生成调用。DeepSeek Harness 路径由官方 SDK 驱动内部循环。研究模式的有效草稿再走一次无工具核验。两条路径共享只读工具、6 次查询预算和本地降级逻辑。 |
| 记忆 | SQLite 保存主题偏好、收藏和采集记录。浏览器当前会话携带最近 6 条对话消息。 |
| 可观测性 | 来源成败、记录数量、耗时、调用节点、模型用量和降级原因。运行记录不写入用户问题和模型回复。 |
| 调度 | 单进程按北京时间轮询。采集互斥，SQLite 事务同批提交索引、逐源状态和采集报告。 |

## 岗位要求如何落到项目

2026 年 11 月 21 日查阅以下公开岗位。表中的项目对应关系是设计取舍。

| 官方 JD | 需求与对应实现 |
| --- | --- |
| [TikTok LIVE · AI Agent Engineer](https://lifeattiktok.com/search/7623706245396252981) | RAG、函数调用、记忆和评测。用全文索引、证据编号、函数工具、主题偏好和回归测试落地。 |
| [TikTok Shop · AI Agent Engineer](https://lifeattiktok.com/search/7667057616217311541) | Context Engineering、Agent Harness、工作流。用有界 LangGraph 循环、上下文窗口和固定采集流程落地。 |
| [OpenAI · Software Engineer, Agent Platform](https://openai.com/careers/software-engineer-agent-platform-san-francisco/) | 编排、重试、状态与可观测性。用并发采集、增量幂等、事务状态和可查看的运行轨迹落地。 |
| [Anthropic · Applied AI Engineer, Enterprise](https://job-boards.greenhouse.io/anthropic/jobs/5390795008) | 上下文工程、评测和部署。用证据上下文、引用回归与兼容模型接口落地。 |

技术参考包括 [LangGraph 概览](https://docs.langchain.com/oss/python/langgraph/overview)、[函数调用文档](https://developers.openai.com/api/docs/guides/function-calling)、[SQLite FTS5](https://sqlite.org/fts5.html) 与 [FastAPI 官方教程](https://fastapi.tiangolo.com/tutorial/)。

## 验证

```powershell
.\.venv\Scripts\python.exe -m unittest -v
```

测试覆盖浏览器所用 API、旧库迁移、按来源补采与重启、arXiv 修订及索引同步、收藏保留和证据降级。安装上面的可选依赖后，集成测试用真实 Harness SDK 和 MCP 子进程对接本地流式模型模拟服务，验证生成期的工具清单、检索回合及无工具核验。程序先核对引文确实出现在本轮证据中，再由模型判断每条结论是否得到完整支持。判断结果可能出错，可用答复展示的引文和原文链接人工复核。 [arXiv RSS 规范](https://info.arxiv.org/help/rss_specifications.html)

## 扩展方向

- **研究对比**：生成模型对比表，显式标注评测条件和原文证据。先标注一批中英文新闻问题，以 Recall@5、证据覆盖率和拒答准确率比较 BM25 与混合检索。
- **工具接入**：按 [MCP 架构](https://modelcontextprotocol.io/docs/learn/architecture) 暴露资讯搜索或接入文档工具。为推送、共享等写入类动作增加用户确认。
- **持续运行**：需要关机后仍定时采集时，把调度部署到常开主机。多用户阶段再把会话、队列和索引迁移到 PostgreSQL / pgvector、独立任务进程和 OpenTelemetry。
