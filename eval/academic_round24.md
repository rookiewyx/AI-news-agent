# 第 24 轮 · 学术问答中的召回、拒答与成本

**旧题上的漏召回有所缓解，正文细节依然容易漏掉。** 旧 v1 的 20 道可答题中，首轮找齐来源的题数从 14 道恢复到 19 道。新 v2 的 24 道可答题中，Agent 仅有 11 道找齐标注段落，误拒 13 道。新题揭盲后未再调整检索、生成、核验或路由策略。

## 配对结果

| 题集 | 路径 | 完整正确 | 编造或曲解 / 声明 | 干扰文跑题 / 声明 | 误拒 / 可答 | 拒对 / 不可答 | Token | 延迟中位数 |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| [开发集](results/academic_dev_hybrid_r24.json) | RAG | 47/60 | 2/123 | 3/123 | 2/50 | 8/10 | 67,944 | 2,329 ms |
| 开发集 | Agent | 48/60 | 0/100 | 1/100 | 7/50 | 10/10 | 136,456 | 3,130.5 ms |
| [v1 回归](results/academic_blind_v1_live_r24.json) | RAG | 21/24 | 0/41 | 0/41 | 0/20 | 2/4 | 27,390 | 2,872 ms |
| v1 回归 | Agent | 22/24 | 0/36 | 0/36 | 2/20 | 4/4 | 49,976 | 4,370 ms |
| [v2 正文留出](results/academic_blind_v2_live_r24.json) | RAG | 15/30 | 1/38 | 4/38 | 8/24 | 6/6 | 38,265 | 5,764 ms |
| v2 正文留出 | Agent | 16/30 | 0/25 | 0/25 | 13/24 | 6/6 | 68,634 | 6,201 ms |

开发集与 v1 各含 10 篇目标摘录、110 篇干扰文。v2 有 4 篇目标论文、107 篇干扰文。三组 Agent 均比对应 RAG 多答对 1 题，代价是更高的 Token、延迟和误拒。单次对照不足以区分随机波动和稳定收益。

**计分审计**　开发集第 51、52、59 题均不可答，双方均为空回答。原裁判给出有效空标签但 `complete=false`，上表保留原判，拒对数独立按空回答统计。若统一只按题目标注处理双空，开发集两组将各多 3 题。这个敏感性分析不回写已归档结果。

## 从来源到结论

1. **初检。** 公开混合问答使用原有名词和版本检查。`coverage` 从 20 条候选中为尚未覆盖的专名留位，其余按已有排序回填到 5 条。无法覆盖要求时不放行。原生工具复用只读数据库、向量索引和重排器，按工具自己的查询与收窄后的权限范围复核。无模型路径、收藏及后端降级保留严格筛选。
2. **开发集回退。** 相比[第 23 轮](academic_ablation.md)，首轮找齐由 48/50 降至 46/50。第 29、50 题中，含 Olympiad-Math 的干扰论文先占据 `MATH` 槽，真正同时报告数学基准的第 10 篇未进入最终五条。第 34、45 题本轮完整正确。9 题首次未回答核心问题，8 题有获支持事实可补答，第 41、42 题补答后通过。结合全部引文复核之前，不向流式客户端发送待补事实。
3. **v1 回归。** [同一候选窗口回放](results/academic_blind_v1_regression_r24.json)中，原始前五、严格过滤、保位回填的找齐数分别为 19/20、14/20、19/20，宏平均 Recall@5 分别为 97.5%、82.5%、97.5%。[上一轮线上结果](results/academic_blind_live_hybrid.json)为 18/24，本轮为 22/24。第 09、11、16、17、18、19、20 题本轮均完整正确。开发集和 v1 都没有实际调用补查工具，不能据此推断工具提高了正确率。
4. **v2 正文。** [固定题集](datasets/academic_blind_v2.json)含 12 道事实题、8 道双文对照、4 道多跳、6 道不可答题。取 CoEvo-Mem、EvoMemState、Multi-Agent Harness Optimization 和 EvidenceTree 的 25 个已解析 HTML 段落，保留论文版本、章节、原始段号、链接和全文指纹。三篇在旧干扰集中出现过，入库时排除重复文献。目标论文只给出首句背景与指定正文，测的是选段场景。题目由实现者编写，所用论文与第 18 轮有重叠，未复用其 12 个探针段落。此组是新问题留出，不能视为第三方独立盲评。
5. **定位正文瓶颈。** v2 通过正式的 FTS、带标题和章节的子块向量、父段重排及引用绑定。RAG 与 Agent 首轮找齐论文分别为 13/24、14/24，进一步要求每篇都命中标注段落后为 10/24、11/24。第 8 题进行了两次补查，未补齐来源。`initial_passages`、`available_passages` 分别检查首轮和补查后候选。标注段落命中也不等于回答正确。
6. **路由。** `RADAR_FAST_RAG` 默认关闭。线上评测使用 `--router`，BGE 首条 logit 至少为 0 只是高置信启发式判断。快轨在开发集、v1、v2 分别只触发 2、1、1 次。快轨不挂工具，若有部分引文绑定失败则回到核验。逐字绑定无法检查数字解释或否定关系。样本太少，且简单题和复杂题存在选择差异，目前没有依据声称节约了整体成本。

## 运行与失败记录

开发集、v1、v2 分别保留 2、0、9 条先前未完成配对记录。v2 第 18 题遇到网络故障和裁判标签数量异常。两组都返回空声明时，裁判曾为两组各返回两个标签。最终实现对双空回答按可答性直接判分。此题双方均计误拒，`judge_skipped=both_empty`。其余已评分结果原样保留。非空配对遇到标签数量不符时，只向裁判原样重发同一对回答，最多两次。开发集和 v2 分别在续跑时补齐，原始失败记录及费用估算随结果保存。三组累计保守费用估算约为 1.35 元，包含裁判及失败预留，不等同于实际扣费。

## 如何读这些数字

每一对回答由同一个 DeepSeek Flash 生成，按题号交替先跑哪一组。裁判也是这个模型，隐藏组名并按题号哈希交换 A/B。两组共享语料、初始排序器和草稿格式。RAG 直接使用前五，Agent 走 `coverage`、每题至多两次工具和可选路由。二者都在临时数据库中运行，未读取个人对话、收藏或记忆。

- 完整正确要求裁判确认答全子问题且无多余错误。不可答题仅空声明合格。误拒率以可答题为分母。正确拒答以不可答题为分母。
- 裁判读取目标摘录和双方实际引用的原文。先将各自的引用编号解析为语料编号和正文段号，再把额外文献标为“非目标干扰文”。每条声明只能取 `supported`、`hallucination`、`distractor_drift` 之一。后两者的和保存在 `unsupported`。支持性和回答完整性分别打分。
- 幻觉率按编造、曲解或引用不足的声明数除以输出声明数计算。忠实引用无关干扰文单列。第 22、23 轮的裁判无法区分两者。小样本没有检出编造不能证明系统无幻觉。结果还受到同模型自评、请求波动和人工选材影响。
- `raw_claims`、`bound_claims` 记录首稿与绑定后条数，`verified_claims` 为最终可发布条数，修复后可能高于首稿条数。`off_topic` 为首次核验未回答核心问题，`final_off_topic` 为结束时仍未通过。快轨仅做绑定时也会计入最终条数，可用 `route` 区分。归档不保存问题、回答、工具参数或引文原文。
- Token 与延迟按每组成功配对的回答统计，包含检索、补查和修复，裁判用量单列。不同批次运行时本地负载、网络和模型缓存可能不同。`spent_upper_cny` 还计入裁判并为失败请求预留金额。续跑只补未计分的整对，保留 `previous_failures`，不按答案好坏挑选重试。

## 复现

不需要模型密钥即可复算保存的结果。离线校验覆盖语料指纹、题号、标注、引用范围、声明分类和汇总，无法重新判断原始声明语义。`blind` 是历史 v1 的兼容参数。

```powershell
python -m eval.evaluate_academic --verify --output eval/results/academic_dev_hybrid_r24.json
python -m eval.evaluate_academic --verify --output eval/results/academic_blind_v1_regression_r24.json
python -m eval.evaluate_academic --verify --output eval/results/academic_blind_v1_live_r24.json
python -m eval.evaluate_academic --verify --output eval/results/academic_blind_v2_live_r24.json
python -m eval.evaluate_academic --retrieval --dataset blind --large
```

重新运行混合检索需要已准备好的 MiniLM 与 BGE 本地模型。以下第一条仅回放检索，后三条将向官方 DeepSeek 发送公开题目和论文材料并计费。输出路径必须是新文件。每组单独限制预算，单位为分。

```powershell
python -m eval.evaluate_academic --retrieval --dataset blind --large --hybrid
python -m eval.evaluate_academic --live --large --hybrid --policy coverage --router --budget-fen 155 --output data/dev-repeat.json
python -m eval.evaluate_academic --live --dataset blind --large --hybrid --policy coverage --router --budget-fen 85 --output data/v1-repeat.json
python -m eval.evaluate_academic --live --dataset v2 --large --hybrid --policy coverage --router --budget-fen 125 --output data/v2-repeat.json
```

去掉 `--router` 可以单独测全慢轨。发生技术失败时，保持题集、模型、策略与提示词版本相同，添加 `--resume-from` 指定上次结果并换一个新的 `--output` 路径。续跑继承已消耗的预算。
