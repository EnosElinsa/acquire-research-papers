# 自动获取

自动获取从 DOI、准确的正式页面或经过哈希验证的冻结选集开始。每个出版社 adapter 必须把请求限制在批准的准确域名内。成功交付要求：

- 有效的出版社正式 PDF；
- 原样保留的出版社原始 BibTeX；
- DOI、题名、年份、venue 和作者范围一致；
- provenance 和 SHA-256 哈希能够证明两份文件属于同一论文。

Crossref、OpenAlex、Semantic Scholar、普通仓库和镜像都不能满足最终交付。

## 失败保持可见

无法访问的论文继续留在冻结清单中，并写入 `manual-download.csv`；临时网络或限流问题写入 `retryable-downloads.csv`。单篇失败不会中断其他论文。没有适配器的出版商以 `unsupported_adapter` 进入人工队列。处理人工队列的方法见[人工下载](manual-downloads.md)。

使用可重复的 `--defer-host <exact-hostname>` 暂缓本次访问指定出版社。条目继续保留在冻结选集并进入人工队列，已核验的交付继续有效。

## 绑定、重跑与中断

在首次访问出版社前，输出目录会绑定一个冻结选集。重新运行时，只有全部记录路径和哈希仍匹配才会跳过已交付论文。为了避免覆盖，包含未绑定 PDF、BibTeX 或 acquisition ledger 的旧目录会被拒绝；应使用干净目录或明确的迁移/导入流程。

账本在每篇论文处理完后立即保存，因此中断（Ctrl+C、宿主超时、浏览器被关闭）后用同一命令和同一输出目录重跑即可续跑；中断那一篇的残留文件会移到 `.arp-interrupted/`，不会被删除。

批量获取、清单下载和人工对账共用输出目录下的 `.arp-acquisition/.arp-run.lock`。如果已有任务在写入，请等它结束后再重试。进程退出时系统会释放锁，请保留锁文件。

清单下载会在访问主机前检查本地交付记录。PDF、BibTeX 和来源文件必须位于指定目录内，来自同一次交付，且哈希均匹配。命中已核验的本地记录时无需等待，即使主机已暂停也能复用。新的网络请求仍遵守暂停规则。

## 在新冻结选集中复用论文 {#reuse-delivery}

选集未变化时，在原输出目录重跑原命令即可。

第二轮评审完成后，保留第一轮的交付目录和冻结清单，同时传入下面两个复用选项。新旧交付目录必须分开，不能相互包含。

```text
arp acquire corpus --selection review-2/selection-manifest.json --output delivery-2 --reuse-from delivery-1 --reuse-selection review-1/selection-manifest.json
```

第一轮须已结束，状态为 `delivered` 或 `partial`。请在命令结束前保留原文件及路径。程序会先核对旧目录的绑定和账本，按 `selection_id` 匹配两轮都入选的论文。即使编号发生变化，也会在联系出版社前检查文件哈希、PDF 中的论文信息、原始引文及来源记录，再按新编号逐字节复制这三份文件。移出选集的论文留在旧目录。新增和此前未成功的论文按正常流程处理，仍遵守 `--defer-host`。

`reused_from_prior` 表示新目录中从旧交付复制并已核验的论文总数，包含重跑时保留的副本。每条复用记录用 `reused_from_selection_sha256` 标明原选集哈希。`arp acquire selection` 支持相同选项，还可以加 `--run tracking-2` 跟踪输入和输出。运行记录、后台任务目录和结果报告都要放在旧交付目录之外。

第一轮若曾中断，请先续跑到结束。若 PDF 无法读出标题或需要核对的 DOI，或文件未通过校验，请检查原件，也可以同时去掉两个复用选项，按正常流程获取。复制完成后，新目录中已核验的文件可以独立使用。

## 离线预览本批任务 {#preview-acquisition}

给 `acquire corpus` 或 `acquire selection` 加上 `--preview`，就能预览首次获取或断点续跑。命令只读选集和已有交付，不启动浏览器、不联系出版社，也不会创建输出目录或改写账本。

```text
arp acquire corpus --preview --selection review-2/selection-manifest.json --output delivery-2 --reuse-from delivery-1 --reuse-selection review-1/selection-manifest.json
```

`counts` 汇总各类数量，`items` 按选集顺序列出原因和目标路径。每篇论文只归入一类。

| 动作 | 正式执行时的处理方式 |
| --- | --- |
| `keep` | 保留与当前账本核验一致的交付。 |
| `adopt` | 将核验通过的本地文件补记到账本，例如人工下载的论文。 |
| `copy` | 从旧交付复制已经核验的文件。 |
| `acquire` | 排入获取队列。主机暂停或访问权限仍可能影响下载。 |
| `wait` | 跳过这次请求，等到[已记录的重试时间](#retry-after)后再运行。 |
| `defer` | 根据 `--defer-host` 转入人工队列。 |
| `not_retried` | 保留此前的拒绝记录。加 `--retry-manual` 可重新尝试。 |

`removed` 列出本轮移出选集的论文，旧目录仍保留原件。`quarantine: true` 表示正式执行时会移走上次中断留下的文件。若绑定关系、文件或哈希有冲突，请先处理报错。

已有[论文库计划](library-and-authors.md#preview-library)时，可加 `--library-plan staging/plan.json` 对照 DOI。程序校验计划格式和摘要。`matched_papers` 按匹配的 DOI 去重，`matched_actions` 统计相关文件操作数。匹配计划不会触发复制，也不代表暂存文件已核验。另看 `library_plan.impact`，了解[计划会影响哪些文件](library-and-authors.md#plan-impact)。

如需保存 JSON，使用 `--result-file reports/batch.json`，将报告放在检查范围之外。预览时请省略 `--run`。正式执行时移除 `--preview` 和 `--library-plan`。预览不会预留路径，实际执行会重新检查文件。

## 主机、节奏与暂停

批量下载最多同时联系四个出版社主机（`--parallel-hosts N`；设为 `1` 恢复逐篇下载），每个主机仍一次只处理一篇论文。同一主机的请求会间隔进行；按 robots.txt 要求，www.usenix.org 的请求间隔 10 秒。遇到 HTTP 429、连续三次临时失败或机构登录失败后，该主机在本次运行剩余部分暂停。同一次运行中的 IEEE 论文共用一个专用浏览器，机构登录只需完成一次。

IEEE 的 PDF 或引用请求超时、浏览器意外失败时，会在五秒后自动重试一次；靠这次重试交付的论文会在 provenance 中记下 `acquisition_retries`。登录和权限失败从不自动重复。

运行时间超过 Agent 命令超时的命令，可以用 `--background <任务目录>` 在独立进程中运行；`arp job status` 报告进度和最终结果，并把结果中的状态、错误码和说明放到最外层，`arp job list` 列出全部任务。任何命令都可以加 `--result-file <路径>`，把 JSON 结果同时写入该文件。

### 分开存放报告与已核验的文件

为结果文件取一个独立的文件名，例如 `out/result.json`。文件应放在论文集和研究运行目录之外，避开输入、配置、已下载的文件、下载账本和任务记录。请完整拼写 `--background` 并只传一次。若返回 `started` 且 `metadata_written: false`，进程已经启动。请直接查看任务目录中的进度、输出和退出记录，避免重复启动。

注册库优先使用 DOI。没有 DOI 时，官方链接不同的同名论文会分开保存。已知别名和带页面锚点的链接可以命中同一条记录。打开旧库时会自动补齐链接索引。旧版已覆盖的文件需要重新获取。先前交付的文件通过校验后会保留原有目录布局。

## 遇到 HTTP 429 后何时重试 {#retry-after}

批量运行 `fetch --input-file`、`acquire corpus`、`acquire selection` 或 `acquire research` 时，若服务端通过 `Retry-After` 给出正数秒数或未来的 HTTP 日期，工具就会记录重试时间。交付目录中的 `.arp-acquisition/retry-after.json` 只保存主机名和 UTC 时间。研究任务使用运行目录下的 `acquisition` 子目录。请随交付目录保留这个文件。各目录独立记录。

每次重跑会在启动时检查时间。doi.org 限流时，各出版社需要经过该服务的 DOI 请求都会暂停，出版社直链仍可使用。若解析服务和出版社都限流，需等到两者中较晚的重试时间。已核验的本地文件、旧交付中可复制的论文以及其他可访问的主机都会继续处理。`--retry-manual` 可以重试先前遭拒的论文，仍会遵守有效的限流时间。

```text
arp acquire corpus --preview --selection review-2/selection-manifest.json --output delivery-2
```

若有论文需要等待，预览会返回 `counts.wait`，并在每篇的 `reason` 中标明 `retry_after`。`retry_at` 是该篇的重试时间，`next_retry_at` 是本批论文中最早的未来重试时间。账本和 `retryable-downloads.csv` 也会逐篇列出时间。例如，`retry_at` 为 `2027-01-01T09:10:00+00:00` 时，可在当天 UTC 09:10 起重跑原命令。其他论文可能还需继续等待。

命令结束后不会自动启动任务。若 429 没有提供有效等待时间，该主机只在本批剩余时间内暂停。若等待记录无法读取，请先检查或恢复文件。请把报告、后台任务和 `--run` 目录放在 `.arp-acquisition` 之外。

## 查看后台任务的重试倒计时 {#job-retries}

```text
arp job status --job jobs/batch
arp job list
```

每次查询都会重新计算 `retry_in_seconds`。`retry_due` 表示至少有一项记录已到重试时间。例如，两个主机分别要求等到 UTC 09:10 和 09:20，在 09:12 查询时会显示 `retry_due: true`，`next_retry_at` 为 09:20，第二个主机还要等 480 秒。全部到期后，倒计时为 0，仍可看到最后一个时间。

已结束的任务使用当时保存的结果。论文集和研究任务会在 `retry_deadlines` 中列出所有不同的重试时间。旧结果可能只有最早的时间。清单执行期间，`job status` 可根据最近的进度估算等待时间，`job list` 只汇总最终结果。若其他任务已更新同一交付目录，重跑前可用 `--preview` 核实当前情况。

## DOI 清单

`arp fetch --input-file <清单.txt> --output <目录>` 逐行读取 DOI 或正式页面地址（跳过空行和 `#` 注释），全部交付到同一目录，并在同一进程中完成：整份清单共用一个 IEEE 浏览器和一次机构登录，请求间隔与主机暂停规则同批量下载。`fetch-ledger.jsonl` 为每篇论文写一行，结果中为每篇需要用户下载的论文给出 `manual-fetch` 命令。用同一命令重跑时，只获取该目录中尚未核验的论文。`--layout flat` 把 `<短题名>--<id>.pdf`、`.bib`、`.provenance.json` 直接放进输出目录，不再为每篇论文建子目录，路径更短。
