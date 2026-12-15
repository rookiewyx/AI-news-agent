# 变更记录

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
- `evaluate.py`、`eval/collected.json` 加入真实资讯快照的三组对照、首位命中率和 MRR@5，分别验证词法与混合模式的时间范围和无证据行为。临时分析脚本使用的查询时补索引接口已移除，后续用 `python evaluate.py --collected data/radar.sqlite3` 复测。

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
