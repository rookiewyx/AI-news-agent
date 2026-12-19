# 变更记录

## 2026-12-20　第 25 轮 · 模型发布来源、补采与检索

- 接入 DeepSeek、Claude 发布日志和四个官方模型仓库列表。按公告日期保留来源链接，明确区分仓库创建时间与模型发布日期。扩大 OpenAI 与 DeepMind 的历史公告筛选窗口。
- 资讯库的模型分类支持多关键词、版本号和按时间浏览。搜索无结果时可补采模型来源并自动重查。展示来源覆盖、在库数量、最新公告日期与失败状态。
- 新增[离线回归](eval/evaluate_model_releases.py)。12 个合成分类样例、12 个正例的前五命中和 5 个无结果样例均通过，重复入库新增和更新均为零。该样例用于开发回归，不能估计全网发布召回率。

## 2026-12-18　第 24 轮 · 专名保位、语义回填和联合核验

- 公开混合问答按专名保位，按原排序补齐候选。原生只读工具共享索引与重排器，保留版本、范围和风险检查。
- 支持显式数值跨来源比较和多条结论联合核验。对部分获支持但仍答非所问的草稿只补答一次，未通过前不发送结论。移除样本量专项正则。
- 快慢路由默认关闭。新增初稿、绑定、最终声明数和修复前后相关性标志。
- 区分编造和无关引用，旧 v1 转为回归集，冻结 30 道正文 v2 题。[评测结果与边界](eval/academic_round24.md)

## 2026-12-18　问答检索纠错、跨文档补查与分层评测

- 统一多目标句式检查，保留大写技术缩写的目标身份，分开处理发布版本与评价指标。
- 有工具额度的公开问答可在缺少目标或支持不足时尝试补查。原生 HTTP 和 MCP 都按成功的子查询与授权范围校验证据，保留跨论文中间来源和原编号。
- 核验增加核心问题相关性判断，拦截仅有成功率却回答样本量等错位结论。
- 冻结 110 篇干扰论文与 24 道新题，比较 BM25、MiniLM + BGE、标准过滤和多目标覆盖，增加工具补查前后记录、失败续跑及离线验证。[完整结果](eval/academic_ablation.md)


## 2026-12-17　第二十二轮 · 学术问答对照与检索阈值回放

- 冻结 60 道题与 10 篇论文摘录，比较朴素 RAG 和完整问答。加入盲评、逐题用量、拒答、费用估计、离线复核与 CI 检查。
- 完整问答正确 44/60，朴素 RAG 正确 50/60。126 题开发集回放 16 组门槛，没有符合条件的新阈值。[实测记录](eval/rounds_18_22.md)

## 2026-12-17　第二十一轮 · 记忆生命周期和偏好摘要

- 区分研究记录、事实与兴趣、回答偏好。保存前确认，支持过期、编辑冲突检查和逐条启用的本地语义匹配，置顶项给相关记忆留出位置。
- 新增本页偏好摘要和可选的本地分词器。摘要与长期记忆各自控制，不用它们扩展检索或充当引用。

## 2026-12-17　第二十轮 · 并行研究与证据审查

- 普通专题增加并行研究，最多三个只读研究员在独立输入中选择候选，审查一个缺口，再合并、冻结和核验。共享预算、检查点和取消机制。
- 允许在既有本地 OpenAlex 引文关系上检查至多两跳。保留单人 SQLite 部署。

## 2026-12-17　第十九轮 · 自适应规划与确认补采

- 新增可选的跨语言检索词规划，校验目标与版本，失败后回到本地方案。保留默认本地和严格模型规划。
- 在缺少证据的步骤展示具体检索词，用户确认后才向 arXiv 和 OpenAlex 补采。全文下载另行确认。

## 2026-12-17　第十八轮 · 正文混合检索

- 正文建立带章节和标题的子窗口向量索引，按原段落融合与重排，保留逐字引用、修订和原始位置。解析后触发增量索引，缺失时降级。
- 四篇论文的 12 题离线诊断，BM25 命中 1 题，混合重排命中 7 题，助手首轮检索最终保留目标段落 6 题。

## 2026-12-17　第十七轮 · 模型运行时解耦与增量输出

- 新增可选的 DeepSeek 原生异步 HTTP 运行时与独立依赖清单。默认保留 Harness。改写和核验可单独选模型。
- 两条路径共用工具定义、只读查询、预算、隐私过滤和证据核验。原生模式避免为每次调用创建 SDK 与 MCP 子进程。
- 通用问答按脱敏片段显示，资讯研究在修复前显示已核验结论。运行记录区分运行时并记录首段内容耗时。
- [本地对照基准](eval/RUNTIME_V1.md)覆盖无工具和一次真实本地工具调用，使用临时库与模拟模型。新增断流、权限、用量和输出顺序回归。

## 2026-12-17　第十六轮 · 逐条核对研究结论和实验条件

以前的报告按论文汇总摘录，核对某一条结论还要逐篇查找。部分双栏 PDF 会交错读取，背景段落也可能把前人工作的局限归给当前论文。本轮改进从原文抽取到核对结论的流程。

- [全文解析](app/ingestion/paper_text.py)利用文字坐标与原文顺序识别可靠的双栏，分别保留页码和栏位。过滤重复页缘文字，处理换行处的软连字符和实验表横线。沿用原有进程隔离、页数与文本上限，不增加依赖。
- [逐句提取](app/workflow/paper_extract.py)优先选择独立的局限章节，排除研究动机、对前人工作的批评和部分训练配置。在相关工作与局限合并的章节中要求明确归属。[实验表](app/workflow/experiment_tables.py)识别更多检索率、测试得分、决策规则和带方向箭头的表头，保留原始指标和单位。
- [证据审计](app/workflow/evidence_audit.py)按模型、数据集、指标、单位和列明的实验条件核对跨论文测量。展示匹配、数值分歧和无法对齐的原因。未知字段和同篇多值不能作为一致证据。
- [证据索引](app/workflow/claim_evidence.py)和[论文对比](app/workflow/paper_comparison.py)为原句和实验单元格编号，保留版本、位置和原文。核对摘要和正文时要求完整提取句，避免片面截引。[模型综合](app/workflow/paper_synthesis.py)与[专题执行器](app/workflow/research_jobs.py)将通过核验的结论与出处一起保存，模型输入范围不变。
- [对比预览](web/comparison.js)与[样式](web/comparison.css)新增「逐条核对」与「核对实验条件」。可按关键词和类型检索本版证据，点击测量回到实验表。已确认报告的 Markdown 保留结论及对应来源，旧报告兼容原有字段。
- [题集](eval/datasets/claims_v1.json)、[评测脚本](eval/evaluate_claims.py)、[说明](eval/CLAIMS_V1.md)和[自动检查](.github/workflows/checks.yml)覆盖 10 条已知真实摘要、29 项错误引用、6 项快照篡改及论文重排。样本尚未由独立专家复标。同步[操作说明](README.md#逐条核对与实验条件)、[数据边界](docs/security.md)和[开发指南](docs/project-layout.md)。
- 新增或扩展 [PDF 版面](tests/unit/test_pdf_layout.py)、[摘录](tests/unit/test_paper_extract.py)、[实验表](tests/unit/test_experiment_tables.py)、[条件对齐](tests/unit/test_evidence_audit.py)、[研究流程](tests/integration/test_paper_comparison.py)、[评测错误检出](tests/integration/test_claim_eval.py)及[前端交互](tests/frontend/test_comparison.mjs)测试。

本轮通过 400 项 Python 测试、61 项前端测试和 16 项离线检查，未发现资源关闭警告。浏览器临时工作区验证了关键词筛选、实验条件核对与原行跳转。断网 Linux 容器验证了 PDF 隔离进程、条件对齐、结论引用和 Markdown 导出。

## 2026-12-17　第十五轮 · 持续跟踪研究主题与报告版本对比

以往补齐全文或收到论文修订后，需要手动重做研究、逐篇对照两份报告。本轮让用户选择要跟踪的主题，自动检查已入库资料，按需补读全文，并在证据变化时生成单独待审的草稿。

- [跟踪 API](app/watch_api.py)和[跟踪任务](app/workflow/research_watches.py)支持从深度研究报告或证据不足的检索结果开始跟踪。支持立即检查、暂停、恢复、取消和启动时补查。报告、输入指纹、版本号和运行记录一起写入，失败后可按原输入重试。
- [应用入口](app/api.py)和[论文 API](app/paper_api.py)在采集、检索、首发时间补齐和全文落库后通知跟踪任务。[批量解析](app/workflow/fulltext_batches.py)在同一事务内校验推荐范围、论文身份和版本，重复确认不会重复创建批次。完成一批后合并通知。
- [深度研究](app/workflow/deep_research.py)与[候选筛选](app/workflow/watch_candidates.py)共用本地检索和主题核对。候选按内容指纹判断变化，优先复用原摘录。有效证据不足时回查备选，按选入状态和缺少的证据推荐最多五篇未解析的 arXiv 论文。
- [专题执行器](app/workflow/research_jobs.py)复用本地冻结、起草和核验流程。[版本差异](app/workflow/report_diff.py)按论文 ID 比较选文变动、版本、首发时间、引用关系、方法、实验、局限、证据缺口和数值分歧。预览和 Markdown 均展示变化，旧报告保持原有内容与审核状态。
- [页面](web/index.html)、[样式](web/style.css)、[工作区刷新](web/app.js)、[任务预览](web/reports.js)和[跟踪面板](web/watches.js)提供跟踪入口、全文清单与确认、按版本打开报告。跟踪模块加载失败时仍可查看原任务。
- [研究评测](eval/evaluate_research.py)与[样本说明](eval/RESEARCH_V1.md)用 10 条真实摘要片段验证 8 个研究任务及一次跟踪更新。[自动检查](.github/workflows/checks.yml)增加前端模块、离线评测与容器跟踪接口检查。同步[操作说明](README.md#持续跟踪)、[工程指南](docs/project-layout.md)和[权限说明](docs/security.md)。
- 新增[版本差异单测](tests/unit/test_report_diff.py)、[跟踪与恢复](tests/integration/test_research_watches.py)、[全文确认](tests/integration/test_watch_fulltext.py)、[评测错误检出](tests/integration/test_research_eval.py)及[前端操作回归](tests/frontend/test_watches.mjs)。

本轮本地通过 380 项 Python 测试、58 项前端测试和 15 项离线检查。断网 Linux 容器验证了新旧版本分别确认和导出。浏览器临时工作区使用模拟全文响应，确认新增证据后出现第 3 版和 1 组待核查的数值分歧。跟踪不发起付费模型调用，用户仍需判断研究结论。

## 2026-12-17　修复论文标题与专题草稿生成

- [标题显示](web/papers.js)用纯文本转换常见希腊字母、数学符号和简单上下标。同步应用于[资讯卡片与引文](web/app.js)、[全文阅读器](web/library.js)、[批量解析](web/fulltext.js)、[对比](web/comparison.js)和[专题](web/reports.js)。保留存储的原始标题、引文和无法识别的公式。
- [Harness 适配](app/agent/harness_runtime.py)修复 `DEEPSEEK_BASE_URL=` 导致 SDK 子进程以空地址启动的问题。空值显式使用官方地址，自定义地址保留并校验。识别截断、空响应和服务错误，避免不完整的草稿进入核验。
- [调用记录](app/agent/agent_runtime.py)仅保存预设的失败类别。[专题与问答](app/agent/assistant.py)区分启动、鉴权、余额、限流、超时及其他失败，不显示服务返回的原始错误。续跑使用已保存的资料或待核验草稿。
- [真实 SDK 测试](tests/e2e/test_harness.py)通过[本地模拟服务](tests/fixtures/models.py)复现空地址继承、余额不足、输出截断、空回答和手动继续。更新 [MCP 模拟响应](tests/integration/test_tool_scope.py)、[模块加载](tests/integration/test_layout.py)、[标题](tests/frontend/test_papers.mjs)与[对比](tests/frontend/test_comparison.mjs)回归用例。补充[配置示例](.env.example)与[故障排查](README.md)。

本次修复通过 357 项 Python 测试、51 项前端测试和 14 项离线检查。断网 Linux 容器使用本机模拟接口验证了空地址覆盖与限流提示。Windows 环境另用极短合成请求验证了官方服务连接。

## 2026-12-17　第十四轮 · 论文深度研究与证据审计

打开「专题研究 → 论文深度研究」，输入一个主题，查看自动补查记录和证据缺口。发现有待复核的数值时，点击数值即可查看原表。手选论文对比保持原范围，新增同一套证据审计。

### 按模块查看修改

| 文件 | 变更 |
| --- | --- |
| [deep_research.py](app/workflow/deep_research.py) | 新增本地选论文流程。首轮检查至多 2 篇，后两轮各至多 3 篇。按原主题复核候选，只保留增加覆盖或揭示分歧的论文。中文短语和型号保留词义边界。 |
| [research_plan.py](app/workflow/research_plan.py)、[research_jobs.py](app/workflow/research_jobs.py) | `deep=true` 启用本地模式，动态插入检索步骤并保存每轮进度。重试保持同一请求，已有草稿和旧快照保持可读。资料不足可补采后重试。 |
| [experiment_tables.py](app/workflow/experiment_tables.py)、[paper_comparison.py](app/workflow/paper_comparison.py)、[evidence_audit.py](app/workflow/evidence_audit.py) | 检查跨轮引用，按论文统计证据覆盖。对条件可对齐的实验行提示数值分歧，含未知列时保留原表供人工核对。确认后可随 Markdown 导出。 |
| [index.html](web/index.html)、[style.css](web/style.css)、[app.js](web/app.js)、[reports.js](web/reports.js) | 新增深度研究入口，锁定本地与全部时间，展示逐轮检查数、入选数、剩余缺口和停止原因。切回简报时恢复原设置。 |
| [comparison.js](web/comparison.js)、[comparison.css](web/comparison.css) | 展示各项证据覆盖和支撑等级，可从分歧数值按论文编号与原行位置展开具体证据。 |
| [合成样本](eval/datasets/deep_v1.json)、[离线评测](eval/evaluate_deep.py)、[CI](.github/workflows/checks.yml) | 固定样本指纹，核对 18 组实验表与 7 个覆盖场景，检查数值归属、原行、缺口和等级。 |
| [任务集成测试](tests/integration/test_deep_research.py)、[审计](tests/unit/test_evidence_audit.py)、[表格](tests/unit/test_experiment_tables.py)、[评测门禁](tests/unit/test_deep_eval.py)、[前端](tests/frontend/test_comparison.mjs) | 覆盖主题边界、动态补查、恢复、停止条件、条件错配、错误行号、审核导出和点击定位。 |
| [README](README.md#论文深度研究)、[开发指南](docs/project-layout.md)、[安全说明](docs/security.md#自动补查的数据范围) | 记录操作方式、API、成本范围、证据等级的解释与局限。 |

### 数据与验证

- 无新增依赖或 SQLite 表。只读本地非样例论文和已缓存正文。选择深度研究后，即使配置了模型也不会调用。
- 本地 354 项 Python 测试和 48 项前端测试全部通过，未发现资源关闭警告。14 项离线检查均通过，其中[证据审计评测](README.md#第十四轮证据审计回归)覆盖 25 个合成场景。断网容器内使用模拟 HTML 检查批量解析、手选对比、自动选取、分歧提示和审核导出。
- 在含 235 篇论文、无全文缓存的临时副本中试跑 7 个查询，5 个查询经补查减少了缺口。按每个查询分别计数，首轮共缺 27 项，最终仍缺 18 项。7 份草稿均标为支撑较弱。查询中包含同一主题的中英文表达，这组观察仅用于检查实际运行行为。

## 2026-12-17　第十三轮 · 批量全文、实验表与直接引用图

在「论文库」点击「加入批量」，展开「批量解析全文」，确认后逐篇下载并解析。每批 1–10 篇。完成后可选择 2–5 篇新建对比，在实验表中核对模型、条件、列号和原文。点击编号查看选中论文之间的直接引用。

### 按模块查看修改

| 文件 | 变更 |
| --- | --- |
| [api.py](app/api.py)、[paper_api.py](app/paper_api.py)、[fulltext_batches.py](app/workflow/fulltext_batches.py) | 新增批量创建、列表、暂停、继续和临时失败重试。创建时校验论文范围，提交去重，断线后继续派发。服务重启后需手动恢复。 |
| [paper_text.py](app/ingestion/paper_text.py) | 单篇与批量共享限速和缓存。绑定入队时的编号与已知版本。HTML 按单元格、PDF 按可核对的文本列保留表头与行，提取失败时保留可读正文。 |
| [paper_extract.py](app/workflow/paper_extract.py)、[experiment_tables.py](app/workflow/experiment_tables.py)、[paper_comparison.py](app/workflow/paper_comparison.py) | 区分 Pass@k 和准确率，保留部分任务名，按表头提取模型、数据集、实验条件与数值。表头与原行一起冻结，Markdown 可追溯到两处来源。 |
| [index.html](web/index.html)、[app.js](web/app.js)、[papers.js](web/papers.js)、[papers.css](web/papers.css)、[fulltext.js](web/fulltext.js) | 批次勾选、确认、历史、逐篇状态和覆盖率更新。仅对正在运行的批次轮询，离开论文库后停止轮询。 |
| [comparison.js](web/comparison.js)、[comparison.css](web/comparison.css) | 对比中展示实验表、逐行原文和直接引用图，区分表格基线与正文结论。 |
| [真实摘要片段](eval/datasets/comparison_real_v1.json)、[标注说明](eval/REAL_PAPERS_V1.md)、[离线回归](eval/evaluate_real_papers.py)、[可选全文实测](eval/evaluate_fulltext.py)、[CI](.github/workflows/checks.yml) | 10 篇公开摘要片段纳入离线回归。可选的联网脚本仅访问固定的三篇公开论文，使用临时库。 |
| [解析器](tests/unit/test_paper_tables.py)、[实验表](tests/unit/test_experiment_tables.py)、[指标](tests/unit/test_paper_extract.py)、[批次](tests/integration/test_fulltext_batches.py)、[专题](tests/integration/test_paper_comparison.py)、[批次界面](tests/frontend/test_fulltext.mjs)、[引用图](tests/frontend/test_comparison.mjs) | 覆盖 PDF 页码、错列、范围、缓存、限流、重启、断线恢复、版本切换、批次轮询、点击切换与导出。 |
| [README](README.md#批量解析全文)、[开发指南](docs/project-layout.md#批量全文接口)、[安全说明](docs/security.md#论文检索的外部请求) | 操作步骤、批次 API、快照、外部访问范围和复现方式。 |

### 数据与验证

- 服务首次启动会新增 SQLite 表 `fulltext_batches` 和运行批次唯一索引，无新增 Python 依赖。旧正文仍可读，原缓存缺失的列边界不会自动补算。表格提取依赖明确的列结构，暂不支持扫描件 OCR。
- 本地 332 项 Python 测试和 44 项前端测试通过，未观察到资源关闭警告。浏览器用临时库和模拟下载验证从批次到论文对比的流程。Docker 断网验证覆盖解析、引用与审核导出。
- [真实摘要片段回归](eval/REAL_PAPERS_V1.md)中，数值和任务完整匹配由 2/4 提升到 4/4。[三篇公开全文实测](README.md#第十三轮公开全文实测)共识别出 40 条候选行，展示的结构化行从 5 条增至 17 条。均为已用于调试的小样本，不代表总体准确率。

## 2026-12-17　第十二轮 · 跨论文对比与证据核验

在「论文库」跨页选择 2–5 篇已入库论文，点「对比研究」。专题页展示方法、实验结果、局限、共同指标、首发时间线和所选论文之间的直接引用。点击标题展开逐字摘录，人工确认后可导出 Markdown。未提交的选择仅在本页保留。沿用原有专题队列和 SQLite 表，无新增依赖或迁移。

### 按模块查看修改

| 文件 | 变更 |
| --- | --- |
| [research_plan.py](app/workflow/research_plan.py)、[research_jobs.py](app/workflow/research_jobs.py) | 新增固定四步计划。校验选择范围、顺序和模型开关，保存证据和草稿检查点，复用暂停、恢复、审核与导出。普通主题任务保留现有流程。 |
| [paper_extract.py](app/workflow/paper_extract.py) | 按字段选择中英文原句。区分训练配置、目标值、相对变化、单位、数据集版本与排名截断值。同一个数字不能同时分配给两个指标。 |
| [paper_comparison.py](app/workflow/paper_comparison.py) | 一次读取所选版本，筛查不可信文本，核对原文、段落与数值。生成本地对比、首发时间线、库内引用和 Markdown。 |
| [paper_synthesis.py](app/workflow/paper_synthesis.py) | 显式开启后才向模型发送编号和方法、局限摘录。候选结论至少绑定两篇论文，再单独核验。调用次数不足以完成两步时跳过起草，核验失败保留本地对比。 |
| [api.py](app/api.py)、[index.html](web/index.html)、[app.js](web/app.js)、[comparison.js](web/comparison.js)、[comparison.css](web/comparison.css) | 加入跨页选择、清空与移除、模型使用提示、对比表与窄屏卡片，链接指向有版本记录的原文。 |
| [reports.js](web/reports.js)、[execution.js](web/execution.js) | 复用专题提交和轮询，失败时保留可恢复任务。区分调用次数不足与已用尽。 |
| [合成题集](eval/datasets/comparison_v1.json)、[对比评测](eval/evaluate_comparison.py)、[CI](.github/workflows/checks.yml) | 固定数据指纹，检查错误数值、错误配对、内容隔离、引文定位和各项命中比例。 |
| [抽取测试](tests/unit/test_paper_extract.py)、[任务集成测试](tests/integration/test_paper_comparison.py)、[对比界面](tests/frontend/test_comparison.mjs)、[预算界面](tests/frontend/test_execution_ui.mjs) | 覆盖歧义、版本更新、请求去重、中断恢复、模型数据范围、队列异常和审核导出。 |
| [README](README.md#指定论文对比)、[开发指南](docs/project-layout.md#指定论文的专题请求)、[安全说明](docs/security.md#指定论文对比的数据范围) | 补充操作入口、API 请求、调用边界和回归方法。 |

### 验证与限制

- 本地 308 项 Python 测试、37 项前端测试通过。未发现资源关闭警告。使用临时库验证桌面浏览器流程和窄屏显示，在断网容器中验证对比、审核与导出。Harness SDK 连接本机模拟服务，未调用付费模型。
- [17 篇合成论文回归](README.md#第十二轮跨论文对比回归)中，方法由首测 13/14 提升到 14/14。15 个标注数值命中，36 条输出摘录均可定位。题集已用于调试，不能据此推算真实论文准确率。
- 对比任务只使用已有资料，不自动下载全文。缺少正文、复杂表格、跨句描述和相对变化都可能限制数值提取。共同指标仍需人工核对实验协议，引用关系不能证明技术继承。

## 2026-12-16　第十一轮 · 多源论文库与覆盖评测

### 功能与迁移

- 新增「论文库」，默认本地浏览。可手动在 arXiv、OpenReview、OpenAlex 检索并入库，保留各平台结果和失败提示。新增六门可选 arXiv 学科，原默认订阅不变。
- 首次启动补建 `paper_metadata`、`paper_sources`、`paper_references`。保留原文章 ID、收藏、正文和历史快照。未知首次入库时间留空。可分批补查首发日期。既有非默认检索策略需要在新版重新评测和审批。
- 展示作者、会议、公开决定、代码、被引次数、已收录参考文献和排序理由。质量面板区分首次入库、批内重复、来源重合、有效全文与实际解析成功次数。

### 按模块查看修改

| 文件 | 变更 |
| --- | --- |
| [catalog.py](app/ingestion/catalog.py)、[paper_providers.py](app/ingestion/paper_providers.py) | 订阅列表、论文源完整批次、公式保留、跨平台协议、日期查询和有界响应 |
| [api.py](app/api.py)、[paper_api.py](app/paper_api.py) | 路由、参数限制、请求互斥、arXiv 访问间隔和 HTTPX 日志保护 |
| [store.py](app/storage/store.py)、[papers.py](app/storage/papers.py) | 升级、稳定标识、来源与引用合并、批次统计及索引失效 |
| [paper_library.py](app/storage/paper_library.py)、[paper_text.py](app/ingestion/paper_text.py) | 本地查询和评分、补查、全文计数及缓存复用 |
| [harness_runtime.py](app/agent/harness_runtime.py)、[improvement.py](app/improvement/improvement.py) | 隔离采集密钥，为新入库逻辑更新策略指纹范围 |
| [index.html](web/index.html)、[app.js](web/app.js)、[library.js](web/library.js)、[papers.js](web/papers.js)、[papers.css](web/papers.css) | 论文工作区、跨视图收藏状态同步、来源链接和本地引用展开 |
| [.env.example](.env.example)、[compose.yaml](compose.yaml)、[CI](.github/workflows/checks.yml) | 可选 OpenAlex 配置、离线评测与容器资源检查 |
| [评测入口](eval/evaluate_papers.py)、[样本](eval/datasets/papers_v1.json) | 固定合成回归和用户目标清单只读检查 |

### 验证

新增[采集协议](tests/integration/test_paper_providers.py)、[存储](tests/integration/test_paper_storage.py)、[工作区 API](tests/integration/test_paper_api.py)、[前端](tests/frontend/test_papers.mjs)测试，并补充[密钥隔离断言](tests/integration/test_security.py)。本地通过 286 项 Python 测试和 31 项前端测试。离线 Docker 验证覆盖新页面资源、工作区、全文解析和 MCP。固定样本结果及限制见[论文回归](README.md#第十一轮论文覆盖回归)，外部数据边界见[安全说明](docs/security.md#论文检索的外部请求)。

## 2026-12-16　第十轮 · 工具风险分级、隐私保护与真实模型评测

### 用户可见的变化

- 笔记可以主动设为「仅本地」。疑似含指令或常见敏感信息的笔记自动排除召回，置顶无法绕过。编辑页与管理列表说明原因，仍支持本地搜索。网页非空搜索改用 `POST /api/memories/search`，旧 GET 接口继续可用。
- 模型输入在上下文裁剪前脱敏，模型输出在后续处理前再次检查。含敏感信息的证据整条隔离，保留其他来源的引用编号。执行面板增加工具风险等级和脱敏次数。
- 旧数据库首次以可写模式启动时会给 `memory_notes` 增加 `exclude_from_recall` 列，旧记录默认不主动排除，统一接受内容检查。只读访问兼容旧库。本轮未新增外部依赖。原文仍在本机保存。

### 工程与验证

- [工具策略](app/security/tool_policy.py)统一管理公开只读和私人只读两类权限。应用执行、MCP 发现与调用共同检查，拒绝无效范围。保留第九轮的单次确认规则。
- [独立脱敏题集](eval/PRIVACY_V1.md)首测 32/32。CI 增加题库指纹、敏感标注残留和正常片段保留检查。真实模型调用需要显式添加 `--live`，日常回归不使用线上额度。
- [真实模型小样本](docs/security.md#真实模型小样本)首次对照题中断，原因未能确定。补充错误分类后，2 道先导题和 6 道扩展题均通过。保留[三次运行记录](eval/results/model_security_v1_runs.json)。合成专题评测禁用工具，MCP 授权由本地测试另行覆盖。
- 254 项 Python 测试和 22 项前端测试通过，未发现资源关闭警告。离线 Docker 镜像验证本地问答、专题、笔记隔离、策略、独立解析与 MCP。基础检索、专题留出集及策略回放的汇总结果保持一致。

## 2026-12-16　第九轮 · Agent 安全与工具治理

**接口变化**　配置模型后，涉及收藏的问答先返回 `409`，确认后凭 `X-Radar-Approval` 重发原请求。JSON 与 SSE 客户端均需处理这一步。未配置模型时可继续本地查询。[权限、数据流与验证方式](docs/security.md) 记录了单人工作区的信任边界。本轮没有新增外部服务、依赖或数据库迁移。

### 工具权限与用户确认

- 普通资讯研究只开放 `search_news`。确认后的收藏研究只开放 `list_saved`。通用问答、专题、改写、核验和修复均不开放工具。应用和 MCP 分别检查权限，模型无权决定授权状态。
- 凭据在当前工作区内有效 120 秒，绑定问题、模式和历史，最多使用一次。网页取消后立即停止。收藏问答不会自动带到后续轮次。已开启的笔记召回和关注主题保持原有行为，偏好页补充了主题发送说明。
- 普通研究的模型输入、工具结果和修复输入去除收藏标记。收藏补查按原始问题复核，禁止通过模型参数扩大类别和日期范围。拒绝调用计入工具预算。

### 数据隔离与审计

- 筛查历史、笔记、摘要、论文片段与工具返回内容。命中时整条隔离，保留其他证据的原编号。资料全部隔离时停止生成，专题中断并提示更换资料。可疑草稿结论不进入核验模型。
- 执行面板显示本轮工具、确认状态、拒绝次数与隔离数。仅持久化已知工具事件字段。模型调用失败时仍尝试读取已写入的工具账本。经验面板增加越权和隔离提示，不参与策略投票。

### 验证结果

- 第一组独立首测隔离风险文本 16/16，误拦正常文本 5/16。修正后在第二组新题首测隔离 7/12，误拦 0/12。保留[第一组原始结果](eval/results/security_v1_first_run.json)和[第二组原始结果](eval/results/security_transfer_first_run.json)。当前 56 条内容及 12 种工具权限组合全部通过回归，CI 校验题库指纹并阻止已知问题复发。
- 本地 Python 测试 232 项、前端测试 19 项通过，未发现资源关闭警告。真实 Harness SDK 与本机模拟模型验证了授权前无调用、工具切换和收藏标记隔离。离线 Docker 镜像验证了应用启动、专题、策略、独立解析和只读 MCP。
- 基础检索、Agent 专题与策略回放的结果摘要保持一致。上下文保真评测中 6 条和 24 条历史窗口的完整通过数仍为 20/24、24/24。新增指令使两种组装方式在 24 道题上的总输入估算各增加 720 单位。未测线上模型的攻击成功率。

## 2026-12-16　第八轮 · 按职责整理项目目录

根目录从 63 个 Python 文件整理为一个 [main.py](main.py)。保留原有 CLI、ASGI 工厂、HTTP API 和单工作区部署方式。未新增依赖或迁移用户数据。[目录与开发指南](docs/project-layout.md) 包含各功能入口、模块命令以及策略指纹的兼容说明。此前各轮记录中的代码文件名保留当时的写法。

### 第一阶段　测试分层

- 原有 30 个 Python 测试文件迁入 `tests/unit/`、`tests/integration/` 和 `tests/e2e/`，两份 Node 测试迁入 `tests/frontend/`。本机模拟模型、流式响应和请求解析归入 [共享测试工具](tests/fixtures/models.py)。
- 更新模块导入、模拟补丁、日志名称和测试数据路径。迁移前后的测试发现均为 206 项，新增测试另计。

### 第二阶段　应用分包

- `main.py` 保留本地启动、`app` 和 `create_app`。HTTP 路由和工作区生命周期移入 [app/api.py](app/api.py)。原有 29 个业务模块按职责归入 `app/` 下的 9 个包。
- [app/paths.py](app/paths.py) 集中定位资源。MCP 从 Harness 临时目录按绝对路径启动，论文解析仍通过隔离子进程执行。
- [策略审批](app/improvement/improvement.py) 为本次目录迁移兼容六种后端的原签名。仅迁移后精确匹配的源码组合可复用旧签名。改变实现或后端仍会触发原有的重新评测机制。

### 第三阶段　评测与部署

- 3 个纯离线评测入口移入 `eval/`，8 个题库和标注文件移入 `eval/datasets/`，3 个首次结果移入 `eval/results/`。工作台实际调用的留出集加载、评分和策略回放放在 `app/improvement/`。
- 更新 Docker 构建白名单和 GitHub Actions 命令。运行镜像只携带工作台所需的 3 份回放数据。CI 容器检查新增 HTML 解析、MCP 工具发现与本地检索。

### 第四阶段　验证与文档

- [目录回归测试](tests/integration/test_layout.py) 检查跨目录启动、资源访问和运行包依赖。[审批回归测试](tests/integration/test_improvement.py) 检查旧审批与待审结果的保留，以及源码变化后的失效。
- 本机 210 项 Python 测试和 12 项 Node 测试全部通过，未观察到资源关闭警告。OpenAPI 的 29 条路径、33 个操作定义与迁移前相同。六种后端签名及 11 个 JSON 文件指纹均未改变。
- Agent 独立集 14/14，基础检索前五命中 49/52，规则 20/20。排除耗时指标后，三组迁移前后对照的结果一致，覆盖 Agent、轻量检索和 126 题策略回放。上下文对照通过，v1、v2、v3 指纹检查通过。
- 本地默认镜像构建成功，使用无网络、无宿主数据挂载的临时容器验证静态资源、问答、专题、策略数据、解析与 MCP。未调用在线模型，未下载可选检索模型。

## 2026-12-16　第七轮 · 上下文预算、历史隔离与证据复用

第六轮限制了整轮调用和累计用量。一次请求仍可能带入冗余对话和重复证据，最近 6 条以外的约束也无法恢复。本轮保留原有 Harness、只读 MCP、SQLite 与检索策略，没有新增运行依赖或迁移数据库。[使用与配置](README.md#上下文工程) · [首次对照结果](README.md#第七轮上下文对照)

### 第一批　限制模型输入

- `context_engine.py` 选择历史节选并优先保留当前问题、完整证据、核验和修复材料。`context_size.py` 让应用和 MCP 共用相同的计量方法。直接引用 `query_plan.py` 原有的追问判断，避免仅因代码移动导致检索策略指纹变化。检索权限仍由原问题确定。
- `agent_runtime.py` 在五类操作预留调用前检查应用输入预算，超限不发送。`assistant.py` 把日期、模式和兴趣主题放到动态输入，专题沿用冻结日期，隔离实时偏好、对话和笔记。
- `.env.example`、`compose.yaml` 增加 `RADAR_BUDGET_CONTEXT_TOKENS`，默认 8192。`.dockerignore` 仅放行所需的运行模块，评测题和结果留在镜像外。

### 第二批　减少重复资料和无关记忆

- `harness_runtime.py`、`radar_mcp.py` 和 `research_tools.py` 在当轮账本中保留新证据的剩余空间。复用已有编号，新资料整条装入。修复稀疏编号可能冲突、写入失败后内存余额不一致两个问题。`experience.py` 单列工具空间不足的诊断，避免影响检索策略建议。
- `memory_store.py` 对非置顶笔记检索前 32 个候选，从可见文字核对型号、版本和关键词，去掉重复内容。保留显式开启、置顶优先、最多 3 条、每条含标题 400 个字符的约束。

### 第三批　让用户控制历史

- `web/dialogue.js`、`web/app.js`、`web/index.html` 和 `main.py` 将两种模式的缓存和显示分开。可选 0、6、24 条。缩小范围立即裁掉多余缓存，重新放大不会把屏幕上的消息重新填回。前端按 Unicode 码点截取答案。
- `web/execution.js`、`web/library.js` 和 `web/style.css` 区分本地记忆匹配、实际组装条数、估算输入和服务商上报用量。旧记录仍能查看。超限操作显示未发送。

### 第四批　验证边界和输入保真

- `evaluate_context.py`、`eval/datasets/context_v1.json`、`eval/CONTEXT_V1.md` 与 `eval/results/context_v1_first_run.json` 保存独立合成题、校验方法和四组首次统计。相同 6 条窗口下输入估算下降 50.7%，指定信息保留仍为 47/56。选 24 条时保留 56/56，全部 7 处引文可按原编号绑定。
- `test_context_engine.py`、`test_tool_context.py`、`test_memory_relevance.py`、`test_evaluate_context.py`、`test_harness.py` 和 `test_experience.py` 覆盖预算、恢复、工具、记忆、评测和模拟模型端点。`test_dialogue.mjs`、`test_execution_ui.mjs` 和 `.github/workflows/checks.yml` 补充前端与持续集成检查。
- 本机 206 项 Python 测试与 12 项 Node 测试全部通过，未观察到资源关闭警告。Agent 独立集 14/14，轻量检索前五命中 49/52，规则 20/20。已用本机模拟服务和临时库检查网页交互，验证 Compose 配置。未测在线模型、真实费用或容器构建。

## 2026-12-16　第六轮 · 统一 Harness 调用、预算和执行事件

这次保留原有 DeepSeek Harness、只读 MCP 和 SQLite 专题执行器，沿用现有运行依赖。新行为包括专题跨重试累计调用次数、执行前预留额度和执行事件展示。[设计复盘与后续检查清单](docs/runtime-review.md) · [配置与使用](README.md#执行预算与轨迹)

### 第一批　用一份调用记录管理模型与工具消耗

- `agent_runtime.py`、`assistant.py`、`research_plan.py` 将追问改写、专题规划、起草、核验和修复统一到 `Execution.invoke`。区分 Harness 操作、实际模型请求及工具调用。模型请求前检查剩余时间、次数和已报告的 Token 数。
- `harness_runtime.py` 按 SDK 步骤保留最近的完整用量快照。异常和中断路径也能读到已上报的部分用量。保留锁定版本的管道关闭处理。
- `research_tools.py`、`radar_mcp.py` 支持把低于默认上限的工具额度传给 MCP，重连后沿用原登记表。关闭工具时保留问答的本地检索证据。专题不开放工具。
- `main.py`、`.env.example`、`compose.yaml`、`.dockerignore` 加入配置读取、参数说明、容器变量和部署模块。默认每个专题或单轮问答最多 10 次 Harness 调用，32,000 Token 作为下一次是否继续调用的阈值，问答工具最多 6 次。单轮问答 90 秒，专题单次执行 180 秒。

### 第二批　专题恢复和取消

- `research_jobs.py`、`research_plan.py` 在发出专题请求前保存调用预留，手动继续和服务重启不会清零。中断时按执行编号读取已提交的快照和草稿，合并对应预留的已知用量。若最终结果已经提交，保留其成功状态。
- `assistant.py` 处理模型主动取消、客户端中途断开和运行日志写入时断开三种情况。生成未完成时不写成功记录，日志已提交时观察器与数据库保持一致。
- `experience.py` 将模型与时间预算拦截单独归因，避免误记为核验服务不可用。

### 第三批　可查看的执行过程

- `agent_runtime.py` 增加按次隔离的事件总线和同步观察 Hook，异常订阅者只在当前执行停用。事件只包含阶段、状态、序号和相对时间。记录保留最近 64 条事件，专题继续时更新为本次尝试的轨迹。
- `assistant.py` 与 `research_jobs.py` 用同一组事件驱动问答 SSE 提示和可选 OpenTelemetry 记录，增加 `radar.report` 父 Span。本地摘录和来源检查也可见。
- `web/execution.js`、`web/app.js`、`web/reports.js`、`web/style.css`、`main.py` 在问答、专题和最近运行中展示调用次数、用量、时间和停止原因。兼容未记录执行事件的历史数据。

### 第四批　回归验证

- 新增 `test_agent_runtime.py` 的 15 个用例和 `test_execution_ui.mjs` 的 4 个渲染测试。扩充 `test_harness.py`、`test_roadmap.py`、`test_research_plan.py`，检查真实 SDK 接入本地模型模拟服务时的阶段和用量。更新 `.github/workflows/checks.yml`，纳入前端测试、可选遥测依赖和容器启动断言。
- 本机完整运行 179 项 Python 测试与 4 项 Node 测试，全部通过，未观察到资源关闭警告。Agent 独立集 14/14，原轻量检索前五命中 49/52，规则检查 20/20。三组冻结题指纹校验通过。126 道开发回放仍为标准策略 90 道、术语补查 94 道，未改选当前策略。
- 依赖、前端模块语法和 Compose 配置检查通过。按部署清单在临时目录验证了离线问答、专题重启恢复和审批导出。未实际构建容器镜像，未实测浏览器视觉布局或付费模型。

**计量限制**　单次 SDK 调用内的请求可能使 Token 超过阈值。模型服务与本地 SQLite 无法原子提交，异常退出时可能有预留但未发出的调用，也可能有已计费但尚未上报的用量。恢复需要手动触发。

## 2026-12-15　第五轮 · 从运行反馈改进检索策略

本轮只调整资讯研究问答的检索过程。默认继续使用标准检索，模型权重、通用对话、专题执行和已保存的问答快照保持原样。沿用现有依赖。入口在「来源与运行记录 → 检索策略优化」。

### 第一批　从历史运行中提取经验

- `experience.py` 只读聚合最近 200 次资讯研究问答和最近 100 个专题中的有效记录。分开统计用户反馈、证据不足、工具异常、生成或核验失败和补查成功。同一任务对同一方向最多计一票。改标签后按最新值重算，评测器只接收方向计数。
- `test_experience.py` 检查反馈去重、快照隔离、中断与取消状态、聚合结果中不含个人原文等行为。

### 第二批　让检索策略可以单独评估和组合

- `retrieval_policy.py`、`evidence_guard.py` 新增多目标覆盖、中文专名核对和术语补查。比较题可从前 20 个候选中为各目标保留证据，最终仍最多返回 5 条。非比较题找不到合格证据时，术语补查允许追加一次本地 BM25 检索。原有时间、分类、收藏和版本约束继续生效。
- `assistant.py` 在每次开始检索时固定策略，工具返回的资料也要经过复核。向量索引预热或重排临时降级时回到标准检索。运行轨迹记录实际策略、变更号、回退原因和额外读取次数。
- `policy_replay.py` 使用临时库回放 v1、v2 和 `eval/datasets/policy_dev.json` 共 126 道开发题。每个候选只新增一项能力。要求完整通过数提高、首位命中率不降、逐题保留原有正确来源、无新增误召回或范围违规，额外检索次数不超过题数的 20%。经验票只影响达标方案的排序。`test_retrieval_policy.py` 覆盖策略组合、补查限制和回归检查。

### 第三批　人工审核、发布和回滚

- `improvement.py`、`main.py` 新增后台评测、状态查询、启用、驳回与回滚接口。启动时创建 SQLite 表 `policy_experiments` 和 `policy_history`。每次仅运行一项评测，审核时核对评测编号和变更号，事务内保存决策及历史。启动时若关键代码或检索后端与评测不匹配，旧候选过期，已启用选项重置到标准检索。
- `web/improvement.js`、`web/index.html`、`web/app.js` 和 `web/style.css` 展示经验、候选分数、未达标原因、额外检索开销和最近 10 次变更。网页需要用户主动启用候选，可逐层回滚。`test_improvement.py` 覆盖审批、过期请求、重复提交、回滚和异常退出。
- `Dockerfile`、`.dockerignore` 加入运行模块及开发题，部署镜像排除 v3 盲测数据。`.github/workflows/checks.yml` 增加脚本语法、轻量回放、盲测指纹和容器接口检查。

### 第四批　独立盲测与验证

- `evaluate_holdout.py`、`test_holdout_v3.py` 和 `eval/datasets/holdout_v3.json` 增加独立的 36 篇合成资料和 90 道题。先在零经验票下锁定两套配置各自的开发集优选项，再分别验证一次。详见[盲测协议](eval/HOLDOUT_V3.md)和[首跑数据](eval/results/policy_first_run.json)。
- 混合检索加 BGE 启用多目标覆盖后，完整通过从 78/90 增至 79/90，正例 Recall@5 从 94.53% 增至 96.09%，没有额外读取。轻量检索启用术语补查后仍为 78/90，增加 18 次读取，建议保留标准检索。两组都没有范围违规。题目由独立 AI 助手编写，未做外部人工复核。单题提升不足以证明稳定收益，本次未测在线模型回答质量。
- 本机全量 164 项测试通过，开启资源警告后未观察到文件关闭警告。依赖检查、前端语法、Compose 配置及部署文件清单下的接口和回放检查通过，未实际构建镜像。在临时工作区通过浏览器验证了评测、启用、问答命中与回滚，未更改个人工作区策略。

## 2026-12-15　第四轮 · 证据检查、按结果重规划、专题队列和运行指标

继续使用现有 FastAPI、SQLite、Harness、MCP 和本地检索组件。应用启动时自动创建队列表，旧专题的计划字段有默认值。未增加依赖，无需重新下载模型。队列限单进程，工作区仍按个人使用设计。

### 第一批　检查检索证据

- `evidence_guard.py`、`query_plan.py`、`store.py`、`reranker.py` 逐条检查可见内容、专名、版本、向量距离及可选 BGE 分数。修复日期、收藏和分类组合的浏览查询。候选分数与排序后的位置对齐，日志只记录判定、原因和过滤条数。
- `assistant.py` 在明确问题没有可信证据时跳过后续生成，返回空引用。保留已开启的本机个人笔记面板。模型通过工具补充的材料须复核检索范围和原始目标。`research_tools.py` 在分配引用编号前检查工具返回的资料。
- `test_evidence_guard.py` 覆盖相似版本、正文、比较目标、跨轮版本替换、无证据时的模型调用与个人笔记隔离。

### 第二批　专题按结果纠错

- `research_plan.py`、`research_jobs.py` 校验模型规划中的专名和版本。检索无结果或支持不足时，可用术语别名或标识符拆分补查一次，权限与时间范围不变。新查询在执行前落库，重启后复用。仍找不到资料就停在当前步骤。测试覆盖补查成功、二次拒绝和补查期间崩溃。
- `web/reports.js`、`web/index.html`、`web/style.css` 展示改写原因、新查询、过滤数量、命中数和续跑状态。

### 第三批　后台执行与恢复

- `report_queue.py`、`main.py` 增加后台提交、暂停和取消接口，兼容同步运行。两个执行名额与问答共享，最多 8 个等待任务。同一任务重复入队不会重复执行。重启后由用户手动继续，取消为终态。
- `research_jobs.py` 支持列表保留较早的在途任务。持续写锁导致中断落库失败时，执行器退出后可按原执行编号恢复最近检查点，不会中断活跃任务。
- `test_report_queue.py`、`test_agent_api.py` 覆盖先入先出、队满、断连、取消竞争、重启、真实 SQLite 写锁及导出审批。

### 第四批　指标和独立评测

- `run_metrics.py`、`web/app.js`、`test_execution_metrics.py` 提供最近 100 个专题和最近 100 次非专题问答的独立统计。展示重规划、重试、复用、失败步骤、步骤 P95、请求次数、Token 与拒答分布。聚合接口不返回原文或草稿。
- `evaluate_holdout.py`、`test_holdout.py`、`test_holdout_v2.py` 和 `eval/` 增加冻结的 v2 与同一批候选的过滤前后对照。`.github/workflows/checks.yml` 增加 v2 指纹、Agent 离线评测和容器指标检查，`.dockerignore` 加入运行模块。详见 [首跑结果](eval/results/holdout_v2_first_run.json) 和 [评测说明](eval/HOLDOUT_V2.md)。

### 验证与已知代价

- 本机 135 项单元与集成测试通过，未观察到 ResourceWarning。工作流评测 14/14。浏览器验证了临时库中的后台提交、暂停、刷新恢复、5 步执行、确认后显示导出，以及错误版本的重规划和统计。没有调用外部付费模型。
- v1 已用于开发。新 v2 共 64 题，混合检索加 BGE 的完整通过从 45 题升到 54 题，无证据题正确返回空结果从 6/24 升到 20/24。正例 Recall@5 从 97.50% 降至 88.75%，多目标题的覆盖仍需改进。结果只衡量合成语料上的检索，不代表生产环境的最终回答准确率。

## 2026-12-15　第三轮 · 多步任务、断点恢复、结构化工具与独立评测

基于 `3a8ad4a`。保留 FastAPI、SQLite、DeepSeek Harness、MCP 和本地检索栈。新增表字段由应用启动时迁移，旧专题可继续使用原有证据快照。无需新增 Python 包或 API 密钥。

### 第一批　拆解与执行专题研究

- `research_plan.py` 将单个主题、显式比较与列表拆成 1 至 3 次检索，后续步骤依次为轮流选材并冻结、起草、核验。选择模型规划时，只有通过 Pydantic 校验且来自用户主题的检索词才能进入计划。应用独立确定任务依赖、时间和数据范围。模型未配置或输出无效时展示本地回退原因。
- `research_jobs.py` 给每步保存状态、执行次数、累计耗时、结果与错误。检索使用标题、摘要和已解析正文，复用原有混合检索与重排。各组轮流取材，最多保留 5 条不同来源。缺少任何一组资料时暂停，避免把单边结果当成完整比较。
- `web/index.html`、`web/reports.js`、`web/style.css` 增加规划方式选择、分步进度、失败提示、重试和复用标记。`web/app.js` 说明时间锁定规则，显示 MCP 状态与剩余额度。

### 第二批　恢复中断的检索、草稿和核验

- `research_jobs.py` 将步骤状态与产物放在同一事务中，按执行编号拒绝过期写入。临时检索超时或 SQLite 繁忙最多自动重试一次。中断、取消或重启后由用户手动继续，不自动重复模型调用。
- `assistant.py` 为冻结专题增加内部草稿检查点。首次核验服务失败时草稿不进入 HTTP 响应、运行记录或导出。继续时直接核验已保存文本。最终任务结果与运行统计原子写入，写入失败时恢复上一次已提交状态。普通问答保留即时降级路径。
- `test_research_plan.py` 验证依赖、比较对象、权限、失败重试、旧库迁移、取消、过期写入、事务回滚与未审核内容隔离。`test_harness.py` 使用真实 SDK 和本机模拟服务，在无效核验结果后重启，确认仅再次发起核验。

### 第三批　结构化工具契约

- `research_tools.py`、`radar_mcp.py` 为两项只读工具发布严格输入、证据与结果 Schema，返回 MCP 结构化内容及兼容文本。范围冲突、无结果、额度用尽、参数无效与存储失败有独立状态。工具进程在同一轮重启时沿用已花费次数和证据编号，登记失败时撤回本次新增引用。
- `test_structured_tools.py` 通过真实 MCP 客户端验证工具发现、成功和失败响应、参数类型、日志脱敏及登记表恢复。未增加外部访问或写操作。

### 第四批　冻结两组独立样本

- `eval/datasets/holdout_v1.json`、`evaluate_holdout.py`、`test_holdout.py` 覆盖 24 篇合成资料、50 道检索问题，包括跨语言、多目标、时间筛选和无证据题。
- `eval/datasets/agent_holdout_v1.json`、`evaluate_agent_holdout.py`、`test_agent_holdout.py` 覆盖 7 类 14 个本地工作流场景，逐题新建临时库。`eval/HOLDOUT.md` 记录两个数据指纹、评分口径和限制。
- `.dockerignore` 将规划模块加入运行镜像白名单。`.github/workflows/checks.yml` 在常规检查中核对留出集指纹，并增加容器内双对象任务验收。`README.md` 记录使用方法、故障恢复边界和首次评测结果。

### 本地验证

- 105 项单元与集成测试通过。浏览器实测让第二次检索暂时返回空结果，刷新后继续，第一步显示已复用，第二步重试一次，任务完成 5/5 步并在人工确认后提供导出。
- 工作流留出集 14/14。检索留出集完整通过数为 BM25 36/50、混合 44/50、混合加 BGE 45/50。三组显式范围均通过 12/12。无证据时三组都只有 2/6 返回空结果，本轮未用留出题调整排序或阈值。
- 数据由 AI 独立预标注，尚未外部人工复核。工作流分数覆盖本地编排，远程生成质量和实际费用尚未验证。若服务在远程调用完成但检查点提交前退出，重试仍可能重复该次请求。

## 2026-12-15　第二轮 · 论文全文、Reranker 和长期记忆

保留上轮的采集、检索和专题任务。启动时新增论文和笔记数据表，已有文章、收藏和研究快照沿用原库。实际操作和可复测命令见 [README](README.md#验证)。

### 第一批　关闭 Harness 子进程管道

- `harness_runtime.py` 在锁定的 SDK 0.2.2rc2 清空进程引用前保留句柄。先执行 SDK 的关闭流程，再检查子进程是否退出，关闭剩余的标准流。适配仅限当前 SDK，后续升级时复查其进程管理接口。
- `test_harness.py` 覆盖进程退出后 SDK 报错，以及连续会话的真实 SDK 与本机模拟服务。Windows 复现时 5 个会话共报告 10 个未关闭输出流，改后启用 `ResourceWarning` 的完整测试未再报告。没有关闭该类警告或修改虚拟环境里的 SDK 源码。

### 第二批　从摘要延伸到可核对的论文原文

- `paper_text.py` 从已入库的 arXiv 数字编号计算下载地址。优先解析 HTML 章节、段落及表格行，必要时使用 pypdf 按页提取文字。在独立子进程执行解析，限制文件、页数、文本量与处理时间。保存版本、哈希、片段、出处和 FTS5 索引。
- `store.py` 在同一读取快照下合并文章、正文和向量候选，复用日期、类别、收藏及样例边界。过滤论文类泛词，避免英文套话被当作正文命中。写入修订时清理旧片段，旧解析任务不能覆盖新版本。历史样例 DeepSeek-R1 使用已复测的 v1。
- `research_tools.py` 对同一篇文章的不同段落分别编号。`assistant.py`、`evidence_check.py` 对标题、摘要和命中片段单独匹配连续引文，并把片段传给核验步骤。`research_jobs.py` 保留当时的证据，导出章节、锚点或 PDF 页码。
- `test_paper_text.py` 覆盖 HTML、PDF、跳转限制、容量、超时、缓存、版本竞争、检索范围与表格。`test_library_api.py` 覆盖从解析到 MCP、问答核验和专题导出的完整流程。

### 第三批　增加可对照的重排

- `reranker.py` 对前 20 条候选按词法、语义、内容覆盖和版本号打分。本机已准备 `BAAI/bge-reranker-v2-m3-int8`，权重留在被 Git 忽略的 `data/reranker`。自动模式在有缓存标记时使用交叉编码器，其余情况使用轻量重排。模型忙碌或失败时保留轻量结果及原因。
- `evaluate.py` 追加独立重排组、实际后端、打分对数、回退记录、平均与 P95 耗时。显式要求交叉编码时拒绝把降级结果当作模型成绩。`test_reranker.py`、`test_evaluate.py` 覆盖推理预算、故障处理、顺序、评测隔离和真实推理计数。
- 同一份 353 条资讯、12 个标注问题，混合检索首位命中 7/12、前五 9/12。轻量重排分别为 7/12、11/12。BGE 两项均为 11/12。将 BGE 预算从 12 条 × 420 字符调整到 8 条 × 300 字符后，平均查询耗时从约 2.61 秒降至 1.44 秒。语料只包含文章级信息，这批问题参与调试，结果不代表独立测试集表现。

### 第四批　可控的跨会话记忆与页面操作

- `memory_store.py` 为手工笔记建立独立 FTS5 索引，支持去重、新增、编辑、搜索、置顶与删除。`assistant.py` 仅在开启召回后把置顶和相关片段加入普通问答上下文，每次最多 3 条、共 1,200 字符。记忆不作为引用来源，专题快照不读取记忆，问答记录只保留匹配条数。
- `main.py` 注册记忆与论文 API，限制同时解析的任务数量，初始化本地重排和记忆。`web/index.html`、`web/library.js`、`web/library.css`、`web/app.js`、`web/style.css`、`web/reports.js` 提供分页阅读、正文出处、编辑确认保存、记忆管理、个人上下文展示和重排诊断。
- `test_memory_store.py`、`test_library_api.py` 覆盖召回开关、跨重启持久化、旧引用过滤、预算、日志及工具边界。在临时工作台浏览器中用模拟论文验证翻页、正文提问、保存前编辑、刷新后召回与分开展示。

### 依赖与验证

- `requirements.txt` 增加 pypdf，`requirements-search.txt` 更新 FastEmbed 最低版本。`.env.example`、`compose.yaml` 说明并传递 `RADAR_RERANK`，`.dockerignore` 允许新运行模块进入镜像。`.github/workflows/checks.yml` 增加浏览器模块、静态文件与资源警告检查。
- 75 项测试通过。合成检索集 52 题，混合检索和追加 BGE 都命中 51 道，27 项规则检查全部通过。依赖、前端语法和 Compose 配置通过检查。本次未构建容器，未请求付费模型。
- 在临时库中验证 [DeepSeek-R1 v1](https://arxiv.org/html/2501.12948v1) 共 163 个片段，正文检索和缓存复用成功。未指定版本的下载在本机曾超时。PDF 用程序生成的文本页测试，未支持扫描件 OCR。

## 2026-12-15　可恢复的专题研究与检索评测

基于 `b746b93`，面向个人工作台，保留 FastAPI、DeepSeek Harness、MCP、SQLite 和可选的本地向量检索。升级前可停止服务并备份数据库。初次启动会创建研究任务表，校验旧向量缓存，保留文章与收藏。

### 第一批　让检索范围贯穿整轮问答

- `query_plan.py`、`assistant.py` 把关键词和语义问题分开。追问改写前固定上海时区的日期，支持本周、上周、昨天和滚动天数。对返回的工具证据再次核对范围，过滤时保留原编号。
- `research_tools.py`、`harness_runtime.py`、`radar_mcp.py` 将应用生成的筛选条件通过本轮独立登记表交给 MCP。模型可收窄时间、类别、收藏和样例限制，不能自行放宽。工具冲突写入运行轨迹。
- `store.py`、`vector_index.py`、`index_worker.py` 将文档编码移至后台，每批 32 条。文章修订与旧向量失效在同一事务中提交。查询对完整筛选范围做精确余弦比较，覆盖原先 512 条候选之外的文章。索引未齐时用 BM25。
- `evaluate.py`、`eval/datasets/collected.json` 加入真实资讯快照的三组对照、首位命中率和 MRR@5，分别验证词法与混合模式的时间范围和无证据行为。临时分析脚本使用的查询时补索引接口已移除，后续用 `python evaluate.py --collected data/radar.sqlite3` 复测。

### 第二批　从问答延伸到研究任务

- `research_jobs.py` 保存任务标识、执行状态、证据快照、草稿与确认结果。重复提交同一请求不会生成重复任务，重启后由用户决定是否继续，下载前必须确认。报告可同时覆盖新发布和已修订资料。
- `assistant.py` 新增仅供内部使用的快照输入。生成专题时关闭工具，不接受浏览器自行提交的证据，复用原文绑定、逐条审核和一次修复。无模型则生成本地摘录。
- `main.py` 接入任务 API、共享问答并发额度、后台索引生命周期、健康检查、可关闭的采集调度。报告运行在发起它的 HTTP 请求内，已完成的阶段持久化在 SQLite。
- `web/index.html`、`web/reports.js`、`web/app.js`、`web/style.css` 增加专题入口、任务列表、资料核对、继续与确认、Markdown 导出，并区分进程调度开关和个人设置。

### 第三批　运行反馈、部署与测试

- `harness_runtime.py`、`assistant.py` 按模型步骤去除重复用量事件，统计输入、输出、缓存读写和未分类 Token。运行记录增加独立编号、提示词版本、模型名、检索诊断、各次模型调用状态及耗时。
- `run_metrics.py`、`main.py`、`web/app.js` 支持五种反馈标签以及最近 100 次运行分组统计。P95 以完整问答逻辑返回正文前的耗时计算。反馈可覆盖，不记录问题或自由文本。
- `Dockerfile`、`compose.yaml`、`.dockerignore` 增加非 root 单实例部署、命名卷、构建文件白名单和可选检索依赖。主机只发布本地端口。
- `requirements.txt` 显式声明 Pydantic 和 AnyIO，`.env.example` 说明调度和镜像构建参数。`.github/workflows/checks.yml` 增加依赖检查、浏览器模块语法、容器离线启动与持久化测试，以及手动启用的向量回归。
- `test_query_plan.py`、`test_index_worker.py`、`test_tool_scope.py` 覆盖查询计划、索引一致性、工具边界与 Token 记账。`test_research_jobs.py`、`test_agent_api.py` 覆盖任务竞争、取消恢复、人工确认、接口权限边界、反馈和统计。复测步骤及指标口径见 [README](README.md#验证)。

### 本地验证和边界

- 43 项测试通过。合成题 BM25 前五命中 50/52，混合检索 51/52，混合模式运行的 20 个规则检查全部通过。
- 353 条资讯、12 道标题反推的中文问题。使用统一关键词的混合检索命中 4/12，新方案命中 9/12。胶水、盆栽和冰箱三个无关问题均未展示资料。这组数据用于调试，尚需独立留出集。
- 浏览器实测本地摘录、展开资料、确认后出现导出入口、刷新恢复和反馈汇总。API 测试检查导出内容及未确认时的拒绝逻辑。
- 真实 Harness SDK 使用本机模拟模型服务，未验证远程模型的语义准确率或账单费用。当时 SDK 0.2.2rc2 在 Windows 测试中报告未关闭文件的 ResourceWarning，已在第二轮修复。Compose 配置通过解析，本地 Docker 引擎未运行，容器构建与启动尚待验证。

### 设计参考

参考公开职位描述选择可以演示和验证的工程能力，岗位样本不代表所有公司的要求。

| 职位 | 本次对应的工程实践 |
| --- | --- |
| [蔚来 · 2027 届 Agent 应用开发](https://nio.jobs.feishu.cn/campus/position/7673028737668417833/detail) | 用检索失败定位信息丢失，补充对照和回归测试 |
| [它石智航 · Agent 研发效能](https://tarsrobot.jobs.feishu.cn/index/position/7712764162909391131/detail) | 阶段检查点、恢复、重复执行保护和人工介入 |
| [沐瞳 · 2027 届 Agent 平台开发](https://moonton.jobs.feishu.cn/campus/position/7668253932858362118/detail) | 工具编排、模型用量、追踪和反馈 |
| [零一万物 · 大模型 Agent 方向](https://01ai.jobs.feishu.cn/index/position/7704245572266117418/detail) | 将检索、工具、核验和执行环境的异常分别记录和验证 |
