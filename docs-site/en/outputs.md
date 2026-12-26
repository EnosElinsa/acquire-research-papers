# Outputs

Read the CLI result for current status, counts, next actions and available paths. An absent optional path is JSON `null`. Keep machine state for recovery; normally read only the report and nonempty action queues.

| Workflow / stage | State to retain | Human result / optional export |
| --- | --- | --- |
| Single paper | Verified PDF, raw publisher BibTeX and provenance | The verified pair; no report tree |
| List download | `fetch-ledger.jsonl` with `pdf_sha256`, `bibtex_sha256` and `provenance_sha256` for delivered entries | Per-paper status and any manual download commands |
| Corpus discovery | Request, `coverage.jsonl`, candidates, evidence packets, discovery errors and manifest | `pending-metadata.csv` only when blocked metadata exists |
| Corpus review | Reviewed candidates, `selected-papers.jsonl`, selection and review manifests | `pending-review.csv` stays hash-bound, including an empty completed queue |
| Corpus acquisition | Acquisition ledger, selection binding, delivery manifest and official pairs | `paper-manifest.csv`; manual/retry queues only when nonempty |
| Research discovery | `research-plan.json`, `research-candidates.jsonl`, `citation-graph.json`, `search-saturation.json`, `research-run.json` | No evidence/gap reports at this stage |
| [Research comparison](research.md#compare-searches) | Keep each input snapshot intact | JSON with one step per consecutive pair, optionally saved outside the runs with `--result-file` |
| Research review / full text | Reviewed decisions, frozen selection, phase manifests, `full-text-manifest.jsonl` and internal parse cache | Nonempty review/download queues; status separates acquisition from parsing |
| Research evidence | `validated-evidence-reviews.jsonl` and `research-evidence.json` | One `reports/report.md`; `--export-csv` adds `papers.csv` and `claim-coverage.csv` |
| Author bibliography | `author-discovery.json` with source/identity/date evidence | `report.md`; `--export-csv` adds `author-discovery.csv` |
| Library audit | `audit.json` | `report.md`; nonempty manual queue; `--export-csv` adds `audit.csv` |
| Library update / import / organize | Reviewed plan, staged pairs, provenance, backups and apply journal | Review and apply the plan; keep backups for rollback |

For `discover research --extend`, `follow_up` in the new run manifest records the parent hashes and counts of retained, added and removed candidates. The plan, graph and saturation record are also checked when reopening the run. Keep the original snapshot and review files unchanged.

New research runs record `output_version: 2`. Runs without it resume using their legacy report layout; frozen bytes and hashes are retained. In the new layout, the old research manifest and nearest-work matrix are combined into optional `papers.csv`; evidence map, claim status and the applicable bounded gap conclusion share `report.md`. Search provenance stays in `research-plan.json`. Re-running without CSV export clears only the named generated CSV views; resolved action queues disappear. Do not store hand-edited files under these generated names.

## Choosing output paths and resuming searches (Unreleased)

In the development build, give `--output` and `--result-file` separate paths. Keep reports away from input files, configuration, frozen paper lists and run records. This includes the PDF and Markdown referenced by `evidence validate`. Write `parse` reports outside the parser cache. Save `run status` results outside legacy runs and away from tracked inputs and outputs. A conflicting result path is rejected before even an error report is written.

For `discover candidates --run`, keep the same run directory, search options and output file. The CLI checks saved inputs and output hashes before reusing a completed step or continuing a partial one. If a file changed, `run status` marks the step `stale`. Repeating the search refreshes the results. Without `--run` the search can still reuse an existing output with matching search parameters. Pass `--fresh` to repeat every search.

## Optional Markdown policy

`acquire research` parses selected PDFs into a seven-day SHA-256 MinerU cache for internal evidence review. The cached Markdown is analysis state, not a delivery artifact. Ordinary fetch, manual fetch, and corpus workflows do not produce Markdown. Export only after the user explicitly requests a destination:

```powershell
python "$skill/scripts/arp.py" export-md `
  --pdf .\paper.pdf --output C:\Research\markdown
```
