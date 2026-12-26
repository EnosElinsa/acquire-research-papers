# 论文库与作者

下列 `arp` 是 `python <skill-directory>/scripts/arp.py` 的简写。

## 本地 PDF/BibTeX 论文库

```text
arp library audit <library-directory> --output <audit-directory>
arp library update <library-directory> --output <staging-directory>
arp library import <incoming-directory> --destination <library-directory> --output <plan.json>
arp library organize <library-directory> --output <plan.json>
arp library apply --plan <plan.json>
arp library apply --plan <plan.json> --rollback
```

论文库审计报告身份、重复、缺失和歧义，分别核验引用出版信息与 PDF 版本。BibTeX 已更新不能证明 PDF 已更新；注册库元数据仍属于发现证据。

更新只暂存正式文件，导入和整理只生成带哈希计划；明确执行 apply 后才修改文件，并保留备份。原始 BibTeX 字节、BOM、编码和换行保持不变。`--metadata` 可供离线核验，`update --verify-only` 不获取文件。有界 `--watch` 只观察用户已下载的 ScienceDirect PDF/BIB，使用单一人工队列，绝不自动操作页面。详见[论文库参考](https://github.com/EnosElinsa/acquire-research-papers/blob/main/skills/acquire-research-papers/references/library-mode.md)。

审计会区分期号和文章编号，并识别用不同横线表示的同一页码范围。如果本地文件在更新期间发生变化，请先复核标记出的文件对，再重新生成计划。

请保留计划和论文库内的 `.arp-backups` 备份。执行前会检查全部来源和目标。回滚前会预检整份计划，发现后续编辑或备份损坏时会停止，避免覆盖改动。请处理报告中的冲突后再重试。Linux 和 macOS 上新建的备份和恢复副本默认只允许所有者读写，共享前请检查权限。

## 预览执行或回滚操作 {#preview-plan}

应用计划前，用第一条命令检查将要执行的操作。应用之后，用第二条命令查看回滚会恢复或移除的文件。

```text
arp library apply --plan staging/plan.json --preview
arp library apply --plan staging/plan.json --rollback --preview
```

先看 `ready`。预览正常完成时退出码为 0，即使 `ready` 为假也一样。只要有一项冲突，整批操作就会停止。请根据 `items[].diagnostic` 排查。计划损坏或有其他进程正在写入时，预览本身可能失败，退出码为 64。

`items` 按实际操作顺序排列，回滚时逆序。`index` 保留原计划从 0 开始的序号。逐项查看 `changes`，可以看到回滚复制通常要删除目标副本（`remove_target`），回滚移动还可能需要恢复源文件（`restore_source`），回滚替换可能要从备份恢复原目标（`restore_target`）。`resume` 表示继续中断的操作，`unchanged` 表示无需处理。变更列表为空时也可能只需更新操作日志。

预览不创建论文库、备份或日志。请将 `--result-file` 与 `--background` 放在来源、目标和暂存目录之外。确认执行时再移除 `--preview`，命令会重新核验计划和文件。

## 离线预估论文库更新 {#preview-library}

暂存更新前，可以先估算需要获取的论文数量。第一条命令只读本地文件，第二条还会读取你提供的、以 DOI 为键的元数据。

```text
arp library update papers --preview
arp library update papers --preview --metadata evidence.json --result-file reports/updates.json
```

`summary.fetch_dois` 统计去重后的请求数，`fetch_copies` 统计受影响的本地副本数。例如，同一 DOI 的两份记录都缺 PDF，只需请求一次。`requests` 按 DOI 汇总，`items` 逐项说明原因。`review` 表示身份需要复核，包括 DOI 缺失或格式错误。`unknown` 表示版本证据不足。只有引文卷期信息符合要求，且 PDF 与标为 `publisher_metadata` 的证据中的 `pdf_sha256` 一致，才会计入 `verified`。只给独立核实过的出版社证据加这个标记。

预览不写审计报告、不暂存文件，也不生成计划。另存的结果文件和后台任务目录应放在论文库之外。准备暂存更新时，去掉 `--preview`，改用 `--output staging` 并沿用相同的元数据。省略 `--metadata` 时，普通更新和 `--verify-only` 可能联网查询元数据。执行计划前，可以把已生成的 `staging/plan.json` 与[冻结选集获取预览](acquisition.md#preview-acquisition)对照。

## 检查计划会影响哪些交付文件 {#plan-impact}

执行整理计划前，可以先对照当前交付目录，也可以加上上一轮的交付目录。下面的命令同时检查两者。

```text
arp acquire corpus --preview --selection review-2/selection-manifest.json --output delivery-2 --reuse-from delivery-1 --reuse-selection review-1/selection-manifest.json --library-plan staging/plan.json
```

即使没有匹配的 DOI，也请查看 `library_plan.impact`。例如，复制到独立论文库会保留原件。直接在交付目录内整理，可能让 PDF、BibTeX 和来源记录离开账本指定的位置。

| 字段 | 含义 |
| --- | --- |
| `invalidated_files` | 将被移走或被替换为不同内容的文件数，按路径去重。 |
| `conflicts` | 目标已有文件、路径已预留、哈希不符及目录冲突的总数。 |
| `details` | 从 0 开始的计划序号 `action_index`、目录 `scope`（`output` 或 `prior`）、相对路径、论文和原因。也包括本轮已移出选集的旧论文。 |
| `directory_conflicts` | 若出现，列出会阻止新交付目录与选集绑定的文件。请改用独立的论文库目录。 |
| `affected_papers` 和 `affected_actions` | 分别按选集条目 ID 和操作序号去重。同一次移动涉及两个目录也只算一次操作。 |

预览对照文件路径和哈希，保留计划及原有获取分类。正式应用计划时会重新完整检查。若还要复用原交付，请保留原件和目录布局。

## 作者论文

```text
arp discover author --spec <author.json> --output <discovery-directory>
```

作者规范支持身份 ID、机构/合作者、日期范围、主页及本地目录。ORCID、DBLP、主页和数据库记录保留身份歧义及来源错误；只按准确 DOI 去重，区分正式发表、early access 与预印本，期刊卷期日期优先于在线日期，只用明确关系关联不同版本，绝不声称绝对完整。`--records` 可提供离线证据。详见[作者参考](https://github.com/EnosElinsa/acquire-research-papers/blob/main/skills/acquire-research-papers/references/author-mode.md)。
