# 第十七轮运行时对照基准

## 测量范围

同一台 Windows 主机，Python 3.11.1。使用 [本机模拟服务](../tests/fixtures/models.py)和临时 SQLite 样例库。两条路径都从 `Execution.invoke` 开始计时，直到收到完整回答、完成脱敏和用量统计。服务返回固定内容，不读取个人论文库或调用线上模型。

| 场景 | Harness 首次 | 原生 HTTP 首次 | Harness 后续中位数 | 原生 HTTP 后续中位数 |
| --- | ---: | ---: | ---: | ---: |
| 一次模型请求，无工具 | 946.2 ms | 51.8 ms | 1,034.8 ms | 6.4 ms |
| 两次模型请求，一次本地检索 | 4,151.6 ms | 19.7 ms | 3,832.8 ms | 15.6 ms |

[原始样本](results/runtime_v1_local.json)包含每组首次调用和之后五次计时。首次指该场景第一次调用，两个场景在同一进程中依次运行。每次交替调用顺序。单次模型请求固定返回 50 个输入和 16 个输出 Token。带工具场景必须实际执行一次 `search_news`，检查第一条证据链接、调用数、总用量和最终响应，检查失败时脚本报错。

Harness 使用真实 SDK、Messages 事件流和按需启动的 stdio MCP。原生模式用 HTTPX 发送 Chat Completions 请求，结构化生成等待完整 JSON，进程内执行相同的只读工具。两者共享样例查询、预算和本机模拟服务。模拟服务使用标准库默认 HTTP/1.0，无法量化线上持久连接带来的收益。

**结果仅衡量本机整条运行路径的开销。** 进程初始化、协议封装、工具传输和前后处理均有差异，无法单独归因。样本量不支持稳定的尾延迟估计。这里没有测量真实模型推理、回答质量、服务商成本或浏览器首字延迟。

## 复现

完整对照需要安装 `requirements.txt` 中的 SDK 和 MCP。运行时使用固定的模拟凭据和回环端点。

```powershell
.\.venv\Scripts\python.exe -m eval.evaluate_runtime --samples 5
.\.venv\Scripts\python.exe -m unittest tests.integration.test_native_runtime tests.e2e.test_harness -v
```

[测试](../tests/integration/test_native_runtime.py)使用事件同步验证上游尚未结束时首段已可见，并检查核验前不披露草稿、跨片段脱敏、连接中断、授权和预算。它不依赖固定的机器速度。

## 线上对照的统计口径

- `first_content_ms` 记录成功模型问答从服务端开始处理到首段可展示文本的时间。无提前输出时用完整回答准备时间。研究模式计入首批核验。浏览器传输和渲染时间另计。
- `duration_ms` 记录整体处理时间。模型操作次数、HTTP 请求次数、工具次数分别记录。缺失的用量无法用于推算真实账单。
- 后续质量对照应冻结问题、论文版本、正确证据和预算，按相同主模型与核验模型配对。分别报告正确率、完整率、拒答率、延迟和每次成功任务的成本。当前样本不计入真实论文盲测。
