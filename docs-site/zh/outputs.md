# 输出文件

先读 CLI 返回的状态、数量、下一步动作和可用路径。可选文件不存在时路径返回 JSON `null`。机器状态用于恢复，日常通常只需读报告和非空待办队列。

| 工作流 / 阶段 | 应保留的状态 | 面向用户的结果 / 可选导出 |
| --- | --- | --- |
| 单篇获取 | 正式 PDF、原始 BibTeX 和 provenance | 核验后的文件对，不生成报告目录 |
| 清单下载 | `fetch-ledger.jsonl` 中成功交付的记录包含 `pdf_sha256`、`bibtex_sha256` 和 `provenance_sha256` | 逐篇状态及所需的人工下载命令 |
| Corpus 发现 | 请求、`coverage.jsonl`、候选、证据包、来源错误和 manifest | 仅有缺失元数据时写 `pending-metadata.csv` |
| Corpus 复核 | 复核决定、`selected-papers.jsonl`、选集和复核 manifest | `pending-review.csv` 受哈希绑定，完成后仍保留空队列 |
| Corpus 获取 | 获取账本、选集绑定、交付 manifest 和正式文件对 | `paper-manifest.csv`；人工/重试队列仅在非空时生成 |
| Research 发现 | `research-plan.json`、`research-candidates.jsonl`、`citation-graph.json`、`search-saturation.json`、`research-run.json` | 此阶段不生成证据或 gap 报告 |
| [检索快照比较](research.md#compare-searches) | 保留各轮输入快照 | JSON 逐对列出相邻两轮的差异，可用 `--result-file` 将结果保存在运行目录之外 |
| Research 复核 / 全文 | 复核决定、冻结选集、阶段 manifest、`full-text-manifest.jsonl` 和内部解析缓存 | 非空复核/下载队列；状态区分获取与解析阻塞 |
| Research 证据 | `validated-evidence-reviews.jsonl`、`research-evidence.json` | 一份 `reports/report.md`；`--export-csv` 增加 `papers.csv`、`claim-coverage.csv` |
| 作者文献 | 含来源、身份、日期证据的 `author-discovery.json` | `report.md`；`--export-csv` 增加 `author-discovery.csv` |
| 文献库审计 | `audit.json` | `report.md`、非空人工队列；`--export-csv` 增加 `audit.csv` |
| 文献库更新 / 导入 / 整理 | 待审计划、暂存文件、provenance、备份和 apply journal | 审核后执行计划，保留备份供回滚 |

使用 `discover research --extend` 时，新运行清单的 `follow_up` 会记录上轮哈希和保留、新增、移除的候选数。再次打开运行时还会核验计划、引用图和检索饱和度记录。请保持原始快照和评审文件不变。

新 Research 运行标记 `output_version: 2`。没有该字段的旧运行继续使用旧报告布局，不重写冻结字节或哈希。新布局将 research manifest 和 nearest-work matrix 合并为可选 `papers.csv`；证据位置、claim 状态及适用的有界 gap 结论合并到 `report.md`，检索溯源保留在 `research-plan.json`。不带 CSV 导出选项重新运行时，只清除已知生成文件；待办解决后清除对应队列。不要用这些生成文件名保存手工编辑内容。

## 选择输出路径与恢复检索（开发版，尚未发布）

请为 `--output` 和 `--result-file` 分别指定路径，避开输入、配置、冻结论文列表和运行记录。`evidence validate` 间接引用的 PDF 和 Markdown 也受保护。`parse` 的报告应放在解析缓存之外。保存 `run status` 结果时，请避开旧版运行目录和已记录的输入输出文件。检测到结果路径冲突时，命令会在写入前终止，错误信息也不会写到冲突文件中。

使用 `discover candidates --run` 时，续跑请保持运行目录、检索参数和输出路径一致。复用已完成的步骤或从部分结果继续前，程序会核验输入和输出哈希。文件变化后，`run status` 会标记 `stale`，重跑时重新检索。不带 `--run` 时，仍可按检索参数复用同名输出。要重新检索所有来源，请加 `--fresh`。

## 可选 Markdown 规则

`acquire research` 会把选定 PDF 解析到七天 SHA-256 MinerU 缓存，用于内部证据评审。缓存 Markdown 属于分析状态，不是交付文件。普通 fetch、manual fetch 和论文集流程不会产生 Markdown。只有用户明确指定目标目录时才导出：

```powershell
python "$skill/scripts/arp.py" export-md `
  --pdf .\paper.pdf --output C:\Research\markdown
```
