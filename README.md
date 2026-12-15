# 前沿雷达 · 个人 AI 情报工作台

从六个公开来源跟踪 AI 论文和工程动态。可以按日期追问、逐条核对回答的原文依据，也可以把一个主题保存为研究任务，核对草稿后导出 Markdown。

**快速演示**　启动后打开「专题研究」，输入 `Agent` 并生成草稿。展开一条资料，核对标题、摘要、修订日期和原文链接，确认后导出。刷新页面或重启后仍能打开这份报告。未配置密钥时展示本地摘录，有模型时才会生成并审核研究结论。

**从正文到记忆**　在「资讯库」的 arXiv 论文卡片上点击「解析全文」，用正文里独有的术语提问，点击回答下的「定位正文」。可以选择「保存为记忆」，编辑后确认，再到「Agent 助手 → 长期记忆」开启召回。刷新页面后重新提问，可以展开本轮匹配的个人上下文。

[本次改动和逐文件说明](CHANGELOG.md) · [评测方法和结果](#验证) · [容器运行](#docker-compose)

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

### 论文全文与长期记忆

**论文**　手动解析已收录、采用数字编号的 arXiv 论文。优先使用 HTML，保留章节、段落锚点和表格行。HTML 不可用时尝试用 pypdf 提取 PDF 文字并保留页码。历史样例 DeepSeek-R1 固定到 v1，实时条目优先使用采集到的版本。原始文件只在处理期间保留，本地库保存文本、来源、版本、抓取时间与 SHA-256。可在阅读器中逐页查看、跳页或打开原文。再次请求同版本会复用缓存，采集到修订时正文和检索索引一起失效，已冻结的专题仍使用当时的片段。

每次仅解析一篇，文件上限 16 MiB，PDF 至多 150 页，文本至多 60 万字符、2,000 个片段，每片至多 1,000 字符。独立解析进程最多运行 15 秒。未支持扫描件 OCR，复杂公式、跨页表格或多栏 PDF 可能丢失顺序。章节定位依赖来源提供的锚点。检索优先用英文术语、缩写或原文短语，正文索引为分词 BM25，向量覆盖标题和摘要。

**长期记忆**　每条笔记需手动确认，保存在单人 SQLite 工作区，支持搜索、置顶、编辑和删除。自动召回默认关闭。开启后，问答优先召回置顶笔记，再按当前问题与笔记标题、正文的相关度及最近编辑时间补足。每轮最多 3 条，含标题共 1,200 字符。旧引文行与编号在召回时过滤。无模型时仅在回答下展示匹配片段。

开启召回且配置模型时，**匹配内容及置顶片段会发送给模型服务**。草稿请求用单独的 `personal_context` 字段传入。改写、核验、专题快照和 MCP 工具不读取笔记，运行记录只统计条数。记忆不能通过论文引文校验。关闭后停止自动召回，保留本地笔记。删除不会撤销已发给模型的内容，也不会清除浏览器当前对话。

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

中文文本经过 jieba 分词后进入 FTS5。已有数据库会自动重建全文索引并保留收藏。可选的本地多语言 MiniLM 通过 FastEmbed 编码，使用 sqlite-vec 计算余弦距离。对同一筛选范围内的 BM25 和向量排名使用 RRF。启动和采集后由后台任务分批建索引，批大小为 32。查询在同一份 SQLite 只读快照上合并文章、正文片段和向量三路候选。只要筛选范围内有未建索引的资料，该查询就先用 BM25，避免使用不完整的向量排名。已就绪时对符合条件的全部向量精确比较，耗时随语料规模增长。

研究问答的 BM25 使用提取的关键词，向量编码保留完整问题。正文单独检索，每篇选择最相关的一个片段。问答每路各取至多 40 条参与 RRF，按文章去重后重排，首轮返回至多 5 条。向量余弦距离上限为 0.72。研究问答和专题在 BM25 零命中且最近向量距离大于 0.54 时丢弃该批语义候选。这里的 0.54 是本地小样本上的经验值，更新语料或模型时需要重新验证。

```powershell
.\.venv\Scripts\python.exe -m pip install -r requirements-search.txt
.\.venv\Scripts\python.exe vector_index.py
```

第二步首次会下载量化模型。模型准备完成后重启，默认自动启用混合检索。用 `RADAR_HYBRID=0` 强制 BM25，向量不可用也会自动回退。自定义数据库目录时，用 `--cache-dir` 指定与数据库同级的 `embeddings` 目录。Harness 的 MCP 进程保持轻量的 SQLite 全文检索，问答进入 Harness 之前执行应用层混合检索。

追问在有模型和近期上下文时，尝试限时改写为完整独立问题。应用在改写前记录北京时间，按用户原话确定日期、类别、收藏和样例范围。MCP 工具只能进一步缩小范围，返回时复核证据但保留原编号。旧对话的引用编号和引文行会剥离。

### 本地 Reranker 重排

默认 `RADAR_RERANK=auto`。无需额外模型即可按 BM25 排名、向量排名与相似度、标题和正文覆盖度、版本号精确匹配重排前 20 条。准备好模型后，自动追加 BGE 交叉编码器，对轻量排序前 8 条分别打分，每篇输入最多 300 字符。重排在释放数据库连接后执行，保留候选范围、来源编号规则和后续候选。只有一条候选或按日期浏览时跳过推理。

```powershell
.\.venv\Scripts\python.exe -m pip install -r requirements-search.txt
.\.venv\Scripts\python.exe reranker.py
```

第二条命令下载并试跑 `BAAI/bge-reranker-v2-m3-int8`，成功才写入 `data/reranker/.ready`。自定义数据库位置时，把 `--cache-dir` 指向数据库同级的 `reranker` 目录。普通请求只用本地权重。可设 `RADAR_RERANK=light` 以缩短延迟，`off` 关闭重排，`cross` 显式尝试本地交叉编码。模型忙碌或不可用时，服务保留轻量排序。「来源与运行记录」可查看采用的重排方式、条数、耗时和回退原因。

## 专题研究

1. 设定主题和时间范围。网页默认最近 30 天，API 默认 7 天，`days=0` 表示全部。专题按最近一次修订或首发时间筛选，普通问答按首发时间筛选。首发未知时保留未知状态。
2. 提交后保存至多 5 条资料，包含标题、摘要、修订版本、原始链接及命中的正文片段。模型仅能使用这批证据，生成阶段关闭 MCP 工具，随后复用引文匹配、审核和一次修复。没有匹配资料时不会请求模型。
3. 运行中断后手动继续。已经保存的证据会复用，没有证据时才重新查库。重启不会自动触发付费请求。模型失败时可能得到明确标记的本地摘录。确认前不能通过导出接口下载。
4. 在「最近任务」中查看最新 20 个任务。主题、资料快照和草稿会保存在本机 SQLite。普通问答的输入与回复不写入运行统计。启用模型后，研究主题和本次资料会发送给配置的模型服务。

| HTTP 接口 | 行为 |
| --- | --- |
| `POST /api/articles/{id}/fulltext`、`GET /api/articles/{id}/fulltext` | 按文章 ID 解析或读取缓存。读取支持 `offset`、`limit`，每次最多 50 片 |
| `GET /api/memories?q=...`、`POST /api/memories` | 查询或新建记忆，提交 `title`、`content` 和可选的 `pinned` |
| `PUT /api/memories/{id}`、`DELETE /api/memories/{id}` | 更新或删除一条记忆 |
| `PUT /api/memories/settings` | 通过布尔值 `enabled` 控制普通问答是否召回 |
| `POST /api/reports` | 传入 `topic`、`days` 和客户端生成的 `request_id`。同一请求重试返回同一任务，参数冲突返回 409 |
| `GET /api/reports`、`GET /api/reports/{id}` | 列出最近任务，或读取单个任务和当前阶段 |
| `POST /api/reports/{id}/run` | 在本次请求内执行或续跑，重复运行已完成任务不会重复生成 |
| `POST /api/reports/{id}/approve`、`GET /api/reports/{id}/export` | 确认草稿，下载已确认的 Markdown |
| `GET /api/health` | 检查本地数据库并报告索引状态，无外部请求 |
| `PUT /api/runs/{run_id}/feedback` | 提交单一 `label`，可选 `helpful`、`irrelevant`、`date`、`citation`、`other`，重复反馈覆盖原值 |
| `GET /api/metrics` | 最近 100 次问答与报告生成，按模型、提示词版本和任务类型统计 |

## 已实现的架构

```mermaid
flowchart LR
    A["公开 RSS / Atom / Daily Papers"] --> B["并发采集 · 超时 · 有限重试"]
    B --> C["清洗 · URL / 标题去重 · 版本更新"]
    C --> D["SQLite · BM25 + 可选向量 RRF"]
    C --> W["后台索引 · 分批提交 · 版本检查"] --> D
    C --> T["按需解析 arXiv HTML / PDF · 章节与页码"] --> D
    D --> K["RRF 合并 · 轻量或 BGE 重排"]
    K --> R["专题任务 · 持久化证据快照"] --> S["无工具生成或本地摘录"]
    S --> V["引文校验与审核或摘录预览"] --> P["人工确认 · Markdown 导出"]
    D --> E["当天简报 · 关注主题排序 · Markdown"]
    K --> F["本地检索 · 上下文构建"]
    M["用户确认的本地记忆"] -->|开启后仅用于问答| F
    F --> G["DeepSeek Harness SDK · 生成"]
    G <--> H["MCP · 只读资讯搜索与收藏查询"]
    G -->|资讯研究| I["本地引用核对 · Harness 无工具审核与修复"]
    G -->|通用问答| J
    F -->|本地降级| J
    I --> J["回答 · 原文 · 运行记录"]
```

| 模块 | 实现 |
| --- | --- |
| 数据采集 | 六个公开来源，采用条件请求和三个并发槽。HTTP 304 更新来源成功状态，保留已有条目。单源失败仍提交其他来源。arXiv 按 GUID 版本更新摘要和全文索引，保留原条目及收藏。 |
| 检索 | 中文分词、加权 BM25、正文片段和向量 RRF、按需追问改写、轻量与可选交叉编码重排。 |
| Agent | DeepSeek Harness SDK 执行模型请求及工具调用循环。应用准备检索上下文、校验引用原文，通过 Harness 审核结论并在需要时修复一次。 |
| 记忆 | SQLite 保存用户确认的笔记，用独立 FTS5 索引进行可选召回。浏览器当前会话携带最近 6 条对话消息。 |
| 可观测性 | 逐阶段耗时、输入输出和缓存用量、反馈、降级原因。可选 OpenTelemetry 关联本地运行记录与导出的 Trace。 |
| 调度 | 单进程按北京时间轮询。采集互斥，SQLite 事务同批提交全文索引、向量失效、逐源状态和采集报告。 |

问答 API 保持兼容的 JSON 返回。客户端发送 `Accept: text/event-stream` 时，`POST /api/assistant` 依次提供检索、工具调用、核验事件和结果分片。研究正文分片在核验通过后发送，`done` 包含完整回答与来源。逐条绑定引用时容忍中英文等价标点和多余空白，展示从资料中匹配到的引文。坏条目单独过滤。修复最多尝试一次，审核不可用时保留已通过的结论或返回本地资料。SQLite 的 Web 入口、检索和采集保存在线程池运行。

「来源与运行记录」展示索引覆盖、候选规模与反馈。P95 为组内耗时按升序排列后的第 `ceil(0.95 × n)` 项，包含降级，计时到问答正文就绪为止，不含前端网络和专题初次选材。模型回答数仅表示返回路径。Token 用量只统计 SDK 已返回的事件，未分类和中断请求可能缺少用量，不可直接用于对账。

### 导出运行 Trace

安装 `requirements-telemetry.txt`，将 `RADAR_OTLP_ENDPOINT` 设为你的 OTLP/HTTP traces 端点，例如 `http://127.0.0.1:4318/v1/traces`。采集和问答的运行记录会附上可与 Collector 查询对应的 `trace_id`。Span 包含阶段、耗时和计数，问题与引文内容留在问答数据路径。

## Docker Compose

```powershell
docker compose up --build -d --wait
docker compose down
```

默认镜像以非 root 用户单进程运行，工作台仅发布在主机 `127.0.0.1:8765`。命名卷 `radar-data` 独立于宿主机项目内的 `data/`，普通 `down` 保留数据。镜像不打包 .env。Compose 会将配置的模型环境变量传入容器。设置 `RADAR_SCHEDULE=0` 可以禁用定时采集。不要用多进程或多个副本共享此库，启动恢复逻辑假设只有一个工作台。

若需容器内的混合检索，先构建带检索依赖的镜像，再在同一数据卷内下载模型。

```powershell
$env:RADAR_WITH_SEARCH = "1"
docker compose build radar
docker compose run --rm --no-deps radar python vector_index.py
# 可选，准备交叉编码器
docker compose run --rm --no-deps radar python reranker.py
docker compose up -d --wait --force-recreate
```

技术参考包括 [DeepSeek Harness Python SDK](https://github.com/deepseek-ai/deepseek-harness/blob/master/python/sdk/README.md)、[SQLite FTS5](https://sqlite.org/fts5.html) 与 [FastAPI 官方教程](https://fastapi.tiangolo.com/tutorial/)。

## 验证

```powershell
.\.venv\Scripts\python.exe -W always::ResourceWarning -m unittest -v
.\.venv\Scripts\python.exe evaluate.py --min-recall 0.90
.\.venv\Scripts\python.exe evaluate.py --hybrid --rerank light
.\.venv\Scripts\python.exe evaluate.py --hybrid --rerank cross --min-recall 0.90
```

测试覆盖旧库迁移、失败补采、条件请求、修订入库、SSE 事件、跨轮旧编号、逐条核验和降级。集成测试使用真实 Harness SDK、MCP 进程与本机模型模拟服务，无需 API 密钥。自动评测基于合成资料和人工标注用例，覆盖中文检索、指代、时效陷阱、引文和无证据拒答。GitHub Actions 运行回归测试与离线 BM25 门槛，预先准备模型后可在本机对照混合检索。离线评测结果以该数据集为准，真实模型的语义核验准确率需单独建立人工基线。 [arXiv RSS 规范](https://info.arxiv.org/help/rss_specifications.html)

### 本地采集语料对照

```powershell
.\.venv\Scripts\python.exe evaluate.py --collected data/radar.sqlite3 --rerank light
.\.venv\Scripts\python.exe evaluate.py --collected data/radar.sqlite3 --rerank cross
```

需要本机模型和可选检索依赖。脚本只读非样例文章，在临时目录重建索引。标注文件 [eval/collected.json](eval/collected.json) 给出 12 个中文问题及指定的英文文章标题。它们对应一次特定的采集快照，未随仓库发布个人数据库。缺少目标会报告 `missing_targets` 并以非零退出，换库时先更新标注。每题只有一个目标，因此这里的 Recall@5 等于前五命中率。MRR@5 取目标排名倒数的均值，未命中计零。

| 353 条本机资讯，2026-12-15 | 首位命中 | 前五命中 | MRR@5 |
| --- | ---: | ---: | ---: |
| 关键词 BM25 | 2/12 | 5/12 | 0.250 |
| 两路共用关键词 | 2/12 | 4/12 | 0.208 |
| 保留完整语义问题并过滤弱匹配 | 7/12 | 9/12 | 0.667 |
| 混合检索 + 轻量重排 | 7/12 | 11/12 | 0.736 |
| 混合检索 + 轻量重排 + BGE | 11/12 | 11/12 | 0.917 |

单机 CPU 实测，混合检索、轻量重排、BGE 三种配置的平均查询耗时分别约 16、22、1,438 毫秒，P95 约 18、36、3,196 毫秒。轻量与 BGE 分两次运行，计时包含首次模型加载，排除建索引时间。BGE 共打分 96 对，无回退。该语料只含采集到的文章元数据及摘要，未加入全文或用户记忆，测试衡量排序效果。

例如“哪篇论文评测了智能体做分子模拟的能力？”会被压缩成“Agent 评测”。保留完整语义后，目标 MDGYM 从前五之外升至第一。混合检索漏掉三题，重排后仍有一题未进前五，目标为 Jet-Long。此次题目根据标题设计并用于调试，三道领域外问题也参与了门槛选择。结果仅供开发对照，不能推断线上准确率。完整语料指纹由命令输出，本次以 `a15f6a8277d6` 开头。

合成集使用 8 篇资料和 52 个检索问题。BM25 前五命中 50 题，混合检索与追加 BGE 均命中 51 题，后两组首位命中也同为 51 题。混合检索加 BGE 时通过 27 项规则检查，39 题实际调用交叉编码器，其余 13 题因候选不足或无需排序而跳过。运行 `--rerank off` 可复现无重排基线。显式指定 `--rerank cross` 时，模型回退或全程未推理将使评测失败。CI 另设容器启动和数据持久化检查，可手动选择 `hybrid` 下载模型并验证检索。

全文解析和记忆独立测试覆盖版本失效、HTML 表格、PDF 页号、缓存、正文证据审核、专题导出、跨重启召回和日志隔离。在临时库解析 [DeepSeek-R1 v1](https://arxiv.org/html/2501.12948v1) 得到 163 个可定位片段，搜索 `GRPO` 命中正文。测试不依赖外部论文服务，使用本地 HTML 和程序生成的 PDF。

## 多用户阶段的迁移顺序

1. 先在 PostgreSQL 中保留文章 ID 和收藏外键，引入用户边界。迁移预分词文本、向量及其模型指纹，在相同数据快照上对照旧版检索和 Recall@5。
2. 用独立 Worker 运行采集，以日期和来源构成任务唯一键，保存租约及补采状态。影子运行阶段用运行记录和 Trace 对比入库条数、失败恢复与重复处理。
3. 先校对条目、收藏和索引结果，再切换写入口。保留原 SQLite 备份及切回路径。当前交付运行在本地 SQLite，生产迁移在出现多用户需求时执行。
