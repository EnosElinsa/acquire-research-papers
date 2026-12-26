# 文献调研

可靠的文献调研不能只运行一次完整句子搜索。[快速开始](quick-start.md#准备一次文献调研)给出了完整 brief 和四条命令。

## 四轮检索

设计中的 skill 工作流包含四轮互补检索：

1. **直接术语：**研究问题本身、近义词、缩写和旧称。
2. **机制拆解：**分别搜索并重新组合场景、机制、决策变量、目标和约束。
3. **引用扩展：**从高相关种子论文查看后向参考文献、前向引用、Related Work 和引用图近邻。
4. **主动证伪：**专门寻找可能推翻 gap 的早期工作、等价机制或反例。

`discover research` 生成的关键词检索只含 brief 自身的词：研究问题加场景和机制、全部维度合并、只用机制和场景、以及去掉所提机制后的同一问题（用于证伪）。brief 中 `queries` 和 `synonyms` 的每一项各增加一次检索。引用扩展通过引用图完成，不作为关键词检索。`analysis.max_candidates` 限制保留的候选数。`scope.venues` 可以写刊名、ISSN，或 `T-RO` 这类预设名。`scope.publication_types: [review]`、`scope.doi_prefixes`、`scope.title_terms` 的过滤方式与 `discover candidates` 相同。

`analysis.rows_per_query` 限制每个来源每次查询的返回量，本地过滤和去重后可能更少。Crossref 和 Semantic Scholar 使用年份区间，OpenAlex 可以指定离散年份。只有 Crossref 在服务端按 DOI 前缀过滤。期刊过滤取决于来源及可用的 ISSN 或刊名。程序会对关键词检索和引用图返回的每篇论文重新核对范围。指定单个 ISSN 时，仅在记录缺少 ISSN 时才用已知的对应刊名匹配。

标题和摘要足以提出候选并做初筛。若要判断某篇论文直接支持、反驳或已经解决某个研究问题，必须阅读正文，记录章节或页码，并保留简短摘录。Gap 结论必须限定在已经搜索的范围内，并列出最接近的反例。

## 分阶段流程

Research mode 是明确分阶段、可恢复的流程，不是无人参与的一键系统综述：

- `discover research` 使用 Crossref 以及已配置的 Semantic Scholar/OpenAlex 搜索，按 DOI 去重，并执行有边界的后向参考文献、前向引用和 related-paper 扩展。可选来源可以独立失败，只留下脱敏诊断，不会抹掉其他来源的结果。它写出 `research-plan.json`、`research-candidates.jsonl`、`citation-graph.json`、`search-saturation.json` 和 `research-run.json`，并返回 `status: review_required`。
- `review research` 要求当前 Agent 对每个哈希绑定候选明确给出 include/exclude 决定，然后只冻结需要全文核验的最相近论文。规范化决定和审核清单也会通过哈希绑定到选集。
- `acquire research` 复用正式出版社获取流程，保留人工和重试队列，并通过内容寻址的 MinerU 缓存解析已核验 PDF。获取待办和解析待办分别计数；顶层状态指向最早尚未完成的关口，混合失败也不会互相遮蔽。
- `evidence research` 校验论文 ID、PDF 和 Markdown 哈希、claim ID、阅读范围、位置和摘录，之后填充证据图、最相近工作矩阵、claim 覆盖表和有边界的 gap 报告。`--export-csv` 增加 `papers.csv` 和 `claim-coverage.csv`。

标题和摘要仍然只能用于提出和初筛候选。直接支持或反驳必须有正文摘录以及章节或页码。因出版社访问或 MinerU 失败而未完成的论文会继续保留在同一个冻结任务中，不会被静默删除或替换。

## 检索饱和度

`search-saturation.json` 说明检索停止时是否仍在发现新论文。`discover research` 会输出其中的 `saturation_signals` 和 `next_actions`，证据报告也会在“Search saturation”一节重复这些内容。

| 记录部分 | 内容 |
| --- | --- |
| `query_passes` | 每轮查询的范围内结果数，以及其中新增的论文数 |
| `citation_frontier` | 每个引用图扩展步骤（种子和方向）的同类数据，以及因 `analysis.graph_seed_limit` 未扩展的种子 |
| `coverage` | 年份分布（近期指检索范围内最近三年）、被引至少 100 次的论文，以及有摘要的候选数 |
| `boundary_papers` | 只来自单一检索路径或缺少摘要的候选 |

评审前先处理这些信号：

| 信号 | 含义 | 处理方式 |
| --- | --- | --- |
| `search_still_growing` | 最后一轮查询仍新增至少三篇论文，且新增数不少于该轮结果的 30% | 用近义词、旧术语或 venue 名称扩大 brief |
| `citation_frontier_growing` | 最后一个引用图步骤仍新增同样多的论文 | 提高 `analysis.graph_seed_limit` 或 `analysis.graph_neighbors_per_direction` |
| `seeds_not_expanded` | 有候选种子因种子上限被跳过 | 提高 `analysis.graph_seed_limit` |
| `candidate_limit_reached` | 候选数达到上限，排名靠后的论文被截掉 | 检查排序或收窄 brief |
| `provider_failures` | 请求失败、响应格式异常或候选身份冲突 | 查看诊断并扩展检索以重试。已通过校验的记录会保留 |
| `no_recent_work` / `no_earlier_work` | 没有候选落在检索范围内最近三年，或全部候选都在最近三年 | 补充当前或较早的术语和 venue |
| `no_candidates` | 没有匹配的论文 | 评审前先检查范围、关键词和来源诊断 |
| `graph_unavailable` | 没有可用的引用图来源 | 检查引用图来源配置 |
| `stable_within_bounds` | 增长和上限类信号都没有出现 | 进入评审 |

`stable_within_bounds` 只描述给定查询和限制下观察到的增长情况，无法据此估算召回率或排除其他相关工作。

## 继续检索

将原 brief 复制为 `wider.yaml`，补充同义词、旧术语或种子论文。保持 `research_question` 和 `question_type` 不变。

```text
arp discover research --brief wider.yaml --extend run-1 --output run-2
arp review research --run run-2 --decisions run-2-decisions.jsonl
```

省略 `--output` 时，程序会在 `run-1/follow-ups/<id>/` 下创建快照。后续评审、获取和证据导入都使用返回的 `run_manifest` 所在目录。请为新快照中的**每篇候选论文**重新写评审决定。原运行的文件保持不变。

程序先按新范围筛选旧候选，再合并新结果，重新排序并应用 `analysis.max_candidates` 上限。`follow_up` 记录保留、新增、超出范围及因排名被截掉的旧候选数（`dropped_by_limit`）。新论文排名靠前时，旧论文可能被挤出。仅缩小关键词范围仍会保留符合范围的旧候选。要完全替换检索或刷新所有来源，请去掉 `--extend`，在新目录从头运行。

来源、范围、检索词或引用图方向以及请求深度一致时，程序复用成功请求，重试失败请求。候选为空或被截断时，下次会重新请求。缺少可核验请求历史的旧版运行只能提供候选。范围未变且某类检索没有新的有效观测时，会保留该类上次的增长提示。步骤统计只计算本轮执行的请求。

首次扩展 0.19 之前的快照时，会重新请求内置来源，防止沿用误记为成功的异常响应。明确返回空列表仍是有效结果。遇到身份冲突会跳过冲突记录，保留同一请求中的其他有效结果。`--result-file` 须放在所有输入和输出运行目录之外，并与 brief、决策和证据文件分开，出错时也遵循此规则。

请保留 PDF、解析后的 Markdown 和评审文件。证据导入会核对磁盘上的两份文件，并要求全文清单与选集逐篇对应。再次导入时还会检查证据清单和已验证的评审记录。如果解析缓存过期，请重新运行 `acquire research`，复核内容变化后再提交证据。

## 比较检索快照 {#compare-searches}

CLI 支持比较同一研究问题的多轮检索。按时间从早到晚传入至少两个连续快照。每个 `--run` 都指向对应轮次的运行目录。

```text
arp compare research --run run-1 --run run-2 --run run-3 --result-file changes.json
```

命令默认只读取本地发现阶段的文件，输出 JSON。可选的 `--result-file` 必须位于所有输入目录之外。`steps` 中每项对应相邻两轮。论文如果第二轮跌出、第三轮回归，两次变化都会保留。

- 先看 `counts`。`added` 和 `removed` 按候选 ID 统计进出排名的论文。`outside_scope` 表示超出筛选范围，`dropped_by_limit` 表示受候选数量上限影响。补充 DOI 后论文的候选 ID 可能变化。如果旧记录已超出范围，但同一 DOI 的新记录重新入选，`follow_up` 会分别统计一次过滤和一次新增，比较时按 ID 计为保留。
- `changed` 列出保留论文的前后排名、变化的元数据字段、来源、查询词和引用图路径。排名从 1 开始，各类变化可以重叠。比如一篇论文由第 5 名升到第 2 名且新增一条查询路径，`reranked` 和 `routes_changed` 各计一次。
- 对照 `signals_before` 和 `signals_after` 查看检索上限、来源失败等信号。缺少可核验的记录时显示 `null`。如果查询只能追溯到检索类别或路径 ID，`limited_route_detail` 为真。

新一轮扩展会记录上轮 brief、候选文件和可用的检索文件哈希。0.18.0 生成的扩展只记录 brief 和候选文件哈希，报告标记 `lineage: brief_and_candidates_only`。这时，若不同轮次的两份文件内容完全相同，需要自行确认顺序。比较结果不会继承评审决定。

### 哪些查询持续带来新论文

在同一份比较结果中查看 `query_trends.queries`。每条查询按原文分别统计。例如，`measured_rounds` 为 3、`rounds_with_new` 为 2，表示有实测数据的三轮中有两轮带来了新论文。展开 `rounds` 核对检索深度、失败和复用的请求数。轮次按命令行顺序从 1 开始。

发现阶段在 `search-saturation.json` 中记录 `query_activity`。每轮在排名截断前去重，论文计入本轮最先发现它的查询的 `new`。一篇论文退出后重新出现，跨轮相加时可能被重复统计。正常的空结果计为零。汇总只计入完整成功的 `complete` 和部分成功的 `partial` 轮次，解读时要考虑缺失来源。失败的 `failed`、全部复用的 `reused` 和没有可用来源的 `unavailable` 都不能证明已搜尽。`measured_rounds` 为零表示尚无实测数据。缺少记录的旧快照列在 `unmeasured_runs`。

### 新发现的论文有多少最终入选

加上 `--include-review` 后，命令会核验每轮的本地评审记录并汇总结果。报告不包含评审人和评审理由。

```text
arp compare research --run run-1 --run run-2 --include-review --result-file impact.json
```

- 先看 `review_trends.runs`。每轮分为未评审（`unreviewed`）、部分评审（`partial`）和已冻结（`frozen`）。`included`、`excluded`、`pending` 分别表示已纳入、已排除和待评审的数量。选集冻结后才有 `selected` 数值，入选不代表下载成功。
- 展开某条查询的 `rounds[].review`。例如 `new` 为 5、`ranked` 为 3、`selected` 为 1，表示两篇因排名上限被截掉，保留的三篇中有一篇最终入选。每篇新论文只记到本轮最先发现它的查询。仅靠引文扩展发现的论文只计入整轮统计。
- 每条查询的 `selected` 只汇总可测量、有 `ranked_new_ids` 记录且已冻结的轮次（`frozen_rounds`）。没有符合条件的轮次时，结果为 `null`。查询失败、来源不可用或全部复用时，`review` 为 `null`。旧快照若缺少论文与查询的对应记录，会列在 `unattributed_runs`。查询顺序、检索范围和排名上限都会影响统计，不能据此推断召回率或因果关系。
- 相邻两轮均已冻结时，`steps[].selection_changes` 按 ID 统计保留、新增和移除的论文。比如 `added` 为 3、`added_from_new_candidates` 为 1，说明新增入选的三篇中有两篇上轮就已进入候选。任一轮尚未冻结时，此字段为 `null`。

请将评审输入保存在独立文件中。续审时会用已有哈希核验评审记录、研究问题和候选快照。选集冻结后，重复提交相同决定不会改写文件。冻结文件缺失或不一致时，请恢复整套快照，或在新运行中重新评审。写入报错时程序会尝试恢复上次评审。断电或存储持续故障仍需依靠备份。

### 检索是否找到了更多相关论文 {#evaluate-searches}

为同一个问题准备一份固定的独立标注，`question_type` 和 `research_question` 必须与快照完全一致。记得加入每轮都漏掉的已知相关论文。只用自己选中的论文做标注，可能高估精确率和召回率。用 UTF-8 保存为 `labels.json`，与运行目录和输出文件分开。以下示例使用四条合成标注。

```json
{
  "schema_version": 1,
  "question_type": "related-work",
  "research_question": "Streaming speech recognition",
  "labels": [
    {"doi": "10.1000/streaming", "relevant": true},
    {"doi": "10.1000/online", "relevant": true},
    {"doi": "10.1000/incremental", "relevant": true},
    {"doi": "10.1000/offline", "relevant": false}
  ]
}
```

```text
arp schema research-labels.schema.json
arp compare research --run run-1 --run run-2 --labels labels.json --result-file quality.json
```

每条记录填写一个不带链接前缀的 DOI，或从候选快照复制 24 位小写十六进制 `candidate_id`。没有 DOI 的论文也可按 ID 标注。同一篇论文用两种形式重复标注时，程序会报错。报告中的 `labels_sha256` 可用于核对标注文件。

先看 `evaluation.runs`。每轮按排名截断后保存的候选计算。假设候选中有一篇已标注相关、一篇已标注不相关，另有两篇未标注，使用上面的标注文件可得以下结果。

| 指标 | 算法 | 示例 |
| --- | --- | --- |
| `judged_fraction` 标注覆盖率 | 已标注候选数 / 全部候选数 | 2/4 |
| `precision` 精确率 | 相关候选数 / 已标注候选数 | 1/2 |
| `recall` 标注集召回率 | 相关候选数 / 标注集中的相关论文总数 | 1/3 |
| `missed` 漏掉的相关论文数 | 标注集中未进入本轮排名的相关论文数 | 2 |

分母为零时返回 `null`。解读结果时还要看未标注数 `unjudged` 和摘要缺失率 `missing_abstract_rate`。`sources` 按合并后的来源记录分组，同一篇论文可能出现在多个组中，缺少来源时显示 `source: null`。分组包括从前几轮继承的元数据，不能据此判断某个来源单独检索的表现。

- 对比 `steps[].evaluation` 的 `relevant_added` 和 `relevant_removed`。相关论文回归排名会计入新增，只有在所给快照中首次出现时才计入 `relevant_first_seen`。留意 `scope_changed`、检索深度、排名上限和来源失败情况。即使筛选范围变化，召回率的分母也保持不变。
- `evaluation.relevant_seen` 统计所有输入排名中出现过的相关论文，跨轮去重。`never_seen` 表示从未进入排名的相关论文数。`query_trends.queries[].rounds[].evaluation` 只统计本轮由该查询最先发现且进入排名的论文。没有归属记录、检索失败或全部复用时显示 `null`，仍可评估整轮排名。
- 加上 `--include-review` 可在选集冻结后评估 `selection`。`review_comparison` 只对既有明确评审决定又有独立标注的论文计算分歧率。不加该选项时命令不读取评审。

[三组合成回归样例](https://github.com/EnosElinsa/acquire-research-papers/blob/main/tests/integration/test_research_quality_cases.py)覆盖固定排名上限时相关论文被挤出、重试找回相关论文，以及调整 `max_candidates` 后的排名变化。森林测绘样例还检查了同分和重复 DOI。若标注中有相关论文，但排名为空，召回率为零，精确率无定义。指标只适用于所给标注集，不能外推到全部文献。

遇到异常检索或引文结果时，会保留同批有效记录，扩展时重试受影响的请求。空快照或被截断的快照不会阻止重试。若怀疑旧版曾将错误记为成功，请去掉 `--extend`，换新目录重新检索。

### 比较各检索来源 {#provider-results}

用[独立标注对照检索结果](#evaluate-searches)。`evaluation.runs[].providers` 按来源和检索方式（关键词 `keyword` 或引文图 `graph`）分组。`returned` 统计该来源本轮实际找到、通过范围筛选并去重的候选数。`ranked` 统计其中进入合并排名的数量。两者之差为 `dropped_by_limit`。

对照截断前的 `evaluation` 和保留结果的 `ranked_evaluation`，可以判断排名上限是否挤掉了相关论文。两组召回率都以标注集中全部相关论文为分母。比如，标注集中共 4 篇相关论文，某来源找到 3 篇，合并排名后保留 2 篇，召回率就从 0.75 降至 0.50。

同一论文可分别计入多个实际命中的来源，各组数量不能直接相加。仅继承旧元数据不会计入本轮命中。比较前请核对实际请求数 `attempted`、复用数 `reused` 和失败数 `failed`。`partial` 只衡量可用部分。全部复用或全部失败且无有效结果时没有实测分数。旧快照缺少来源活动记录时显示 `providers: null`。引文图检索可能共用种子，结果也受先前关键词检索影响。

## 参考

完整的 Agent 契约（包括评审和证据记录的 schema）见 [skill 的 research 参考](https://github.com/EnosElinsa/acquire-research-papers/blob/main/skills/acquire-research-papers/references/research-mode.md)。
