# 中英检索留出集 v2

本集用于检查检索系统能否找到直接证据，并在资料不足时返回空结果。30 篇虚构资料包含模型、论文和工程动态各 10 篇。资料、问题和预期标签由独立的 AI 助手根据评测接口编写，编写时没有查看 v1 样本、业务测试、检索实现或用户资料。全部内容在首次运行检索前冻结。

固定时间为 `2026-10-21T14:00:00+08:00`。文件按字节将 CRLF 转换成 LF 再计算 SHA-256，其他空白也参与计算。

```text
eeee87050912487f551446d903b262d94b00b54f662242a42371b1189d2ba54b
```

## 题目与判定

| 分组 | 题数 | 要求 |
| --- | ---: | --- |
| version | 8 | 区分同系列型号和版本 |
| cross_language | 8 | 跨中英文查找直接证据 |
| compare | 6 | 同时返回两篇指定资料 |
| scope | 6 | 在限定范围内找到对应资料 |
| followup | 6 | 根据前一轮用户问题解析指代 |
| semantic | 6 | 用自然语言描述需求或研究问题 |
| no_evidence_domain | 6 | 资料库没有覆盖所问知识 |
| no_evidence_entity | 6 | 主题相关，但缺少点名的实体 |
| no_evidence_version | 6 | 同系列有资料，但缺少指定版本 |
| no_evidence_scope | 6 | 有相关资料，但全部在指定范围外 |

- 40 道正例的 `expected` 列出必须命中的资料编号，每篇资料至少一次作为正例。24 道负例的 `expected` 为空，仅当没有返回资料时通过。相似的实体或版本不能代替指名对象。
- `allowed` 列出筛选后可返回的全部资料，包含范围内与问题无关的资料。收藏、今天、昨天、本周、上周、论文六种范围各配一正一负。周一为一周起点。未给出该字段时范围为完整语料。
- `previous` 提供一轮用户问题。各题相互独立，不共享上下文。
- 正例的排序指标按题宏平均，负例单独统计 `no_evidence`。前五项没有越界资料即满足 `scope`，空结果也满足。看 `complete` 时，正例还须覆盖全部目标，负例须返回空列表。

## 使用

```shell
python -m app.improvement.evaluate_holdout --dataset v2 --verify-only
python -m unittest -v tests.integration.test_holdout_v2
python -m app.improvement.evaluate_holdout --dataset v2 --compare-guard
python -m app.improvement.evaluate_holdout --dataset v2 --compare-guard --hybrid --rerank cross --details
```

前两条命令只验证完整性。第三条运行 BM25，第四条需要提前缓存多语言向量模型和 BGE。省略 `--dataset` 时沿用 v1。首次比较前应固定待测代码和参数，记录数据集指纹及运行配置。查看逐题结果并据此调参后，v2 可继续用于回归测试，下一次盲测应另建独立版本。合成小样本只反映这些场景下的检索表现，不能推断真实流量中的准确率或最终回答质量。

## 首次运行记录

[2026-12-15 的本地 CPU 结果](results/holdout_v2_first_run.json) 使用 `sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2` 与 `BAAI/bge-reranker-v2-m3-int8`，不调用外部模型服务。文件包含各配置的分组汇总与评分前记录的代码指纹，未保存逐题详情。代码指纹使用 LF 换行的 SHA-256。

`results` 各组顶层为未过滤分数，`guarded` 是在相同候选上只做删除、不补位的分数。每次只执行一次向量检索或重排。`lost_positive_cases` 统计过滤前至少找对一个目标、过滤后所有正确目标都消失的正例数。多目标题另看 `all_at_5`，无证据题单独看 `no_evidence`。
