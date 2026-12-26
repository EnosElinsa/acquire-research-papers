# Acquisition

Acquisition starts from a DOI, an exact official URL, or a hash-verified frozen selection. The selected publisher adapter must keep every request inside its approved host boundary. A successful delivery requires:

- a valid official PDF;
- the publisher's raw BibTeX export, preserved verbatim;
- matching DOI, title, year, venue, and author scope;
- provenance and SHA-256 hashes tying the files to the same paper.

Crossref, OpenAlex, Semantic Scholar, repositories, and mirrors never satisfy final delivery.

## Failures stay visible

An inaccessible paper remains in the frozen selection and is written to `manual-download.csv`; a transient network or rate-limit failure goes to `retryable-downloads.csv`. One failure does not stop unrelated papers. A publisher without an adapter goes to the manual queue as `unsupported_adapter`. [Manual downloads](manual-downloads.md) explains how to work through the manual queue.

Use repeatable `--defer-host <exact-hostname>` options to defer a publisher for this run. Deferred records remain in the selection and enter the manual queue; verified prior deliveries remain delivered.

## Binding, reruns, and interruptions

The output directory is bound to one frozen selection before publisher contact. A rerun skips a delivered item only when every recorded path and hash still matches. For safety, an existing directory containing unbound PDFs, BibTeX files, or acquisition ledgers is rejected instead of being overwritten; use a clean delivery directory or a deliberate migration/import workflow.

The ledger is saved after every paper, so an interrupted run (Ctrl+C, a host timeout, a closed browser) resumes with the same command and output. Leftovers of the paper that was interrupted move to `.arp-interrupted/` instead of being deleted.

Batch acquisition, list downloads and manual reconciliation share `.arp-acquisition/.arp-run.lock` in the output directory. If another writer is active, wait for it to finish before retrying. The operating system releases the lock when the process exits. Leave the file in place.

A list download checks local delivery records before contacting a host. The PDF, BibTeX and provenance must belong to one delivery under the requested directory and match their recorded hashes. A verified local hit skips the host wait and remains usable during a pause. New network requests still observe the pause.

## Reuse papers in a new frozen selection {#reuse-delivery}

If the selection is unchanged, rerun the original command in its existing directory.

After a second review, keep the first delivery and its frozen selection together. Supply both options and choose a separate output directory. Neither delivery directory may contain the other.

```text
arp acquire corpus --selection review-2/selection-manifest.json --output delivery-2 --reuse-from delivery-1 --reuse-selection review-1/selection-manifest.json
```

The first run must have finished with `delivered` or `partial` status. Leave its files in place until the command finishes. The tool checks the old binding and ledger, matches retained papers by `selection_id` across changes in numbering, and verifies the file hashes, PDF identity, citation and provenance before contacting publishers. It copies the original bytes under the new filenames. Removed papers stay in the first delivery. New papers and previously unsuccessful items follow the normal acquisition rules, including `--defer-host`.

`reused_from_prior` counts all delivered papers copied from earlier selections in the current output, including copies kept on a rerun. Their ledger rows record `reused_from_selection_sha256`. The same options work with `arp acquire selection`. Add `--run tracking-2` there to track the source files and outputs. Keep tracking, background jobs and result reports outside the first delivery.

If the first run was interrupted, resume it first. If a retained PDF lacks a readable title or required DOI, or a file fails verification, check the original files or omit **both** reuse options to acquire normally. Once copied, verified files in the new directory can be used independently.

## Preview a batch offline {#preview-acquisition}

Add `--preview` to `acquire corpus` or `acquire selection` to check a new delivery or a rerun. The command reads the selection and checks any existing output without starting a browser, contacting a publisher, creating the output or changing its ledger.

```text
arp acquire corpus --preview --selection review-2/selection-manifest.json --output delivery-2 --reuse-from delivery-1 --reuse-selection review-1/selection-manifest.json
```

Read `counts` for the batch and `items` for each paper's reason and target paths. Each selected paper has one action.

| Action | What the next run would do |
| --- | --- |
| `keep` | Keep a delivery verified against the current ledger. |
| `adopt` | Record a verified local pair, for example after a manual download. |
| `copy` | Copy a verified pair from the previous delivery. |
| `acquire` | Queue the paper for acquisition. Host pauses or access restrictions can still prevent a download. |
| `wait` | Skip the request until the [saved retry time](#retry-after). |
| `defer` | Send the paper to the manual queue because of `--defer-host`. |
| `not_retried` | Retain an earlier access refusal. Use `--retry-manual` to reconsider it. |

`removed` lists papers left out of the new selection. They stay in the old directory. `quarantine: true` marks interrupted files that an actual run would move aside. If a binding, file or hash conflicts, resolve the error before continuing.

Optionally add `--library-plan staging/plan.json` to compare DOIs with an existing [library plan](library-and-authors.md#preview-library). The check covers the plan format and digest. `matched_papers` counts distinct matching DOIs and `matched_actions` counts their file operations. A match alone never triggers a copy or verifies a staged file. Check [which files the plan would change](library-and-authors.md#plan-impact) under `library_plan.impact`.

For a JSON report, use `--result-file reports/batch.json` outside the inspected directories. Omit `--run` during preview. To proceed, remove `--preview` and `--library-plan`. The command will check the files again. The preview reserves no paths.

## Hosts, pacing, and pauses

A batch contacts up to four publisher hosts at the same time (`--parallel-hosts N`; `1` restores one paper at a time), and each host still gets one paper at a time. Requests to one host are spaced; www.usenix.org gets 10 s between requests, as its robots.txt asks. A host is paused for the rest of the run after HTTP 429, three consecutive transient failures, or an institution login failure. IEEE papers of one run share a single dedicated browser, so an institutional login is reused.

A timed-out IEEE PDF or citation request and an unexpected browser failure are retried once after five seconds; a paper delivered on that retry records it as `acquisition_retries` in its provenance. Login and access failures are never repeated automatically.

A command that runs longer than your agent's command timeout can run in its own process with `--background <job-dir>`; `arp job status` reports its progress and final result, with the result's status, error code, and message repeated at the top, and `arp job list` lists all jobs. Any command also writes its JSON result to a file with `--result-file <path>`.

### Separate reports and verified downloads

For a result file, use a separate name such as `out/result.json`. Keep it outside corpus and research run directories, separate from inputs, configuration, delivered artifacts, download ledgers and job files. Use the full `--background` option once. If `started` includes `metadata_written: false`, the process is running. Check its directory for progress, output and exit records. Starting it again can duplicate work.

The registry uses the DOI when available. Otherwise, distinct official URLs keep same-title papers separate. Known URL aliases and fragments share a lookup key. Opening an older registry adds missing URL keys automatically. Re-fetch any files overwritten by an earlier collision. If an existing delivery passes verification, its original layout is reused.

## When to retry after HTTP 429 {#retry-after}

For `fetch --input-file` and `acquire corpus`, `selection` or `research`, a positive `Retry-After` delay or future HTTP date sets a deadline. The batch saves only hostnames and UTC times in `.arp-acquisition/retry-after.json` inside the delivery directory. Research runs use their `acquisition` subdirectory. Keep this file with the output. Separate outputs have independent schedules.

A rerun checks the deadlines at startup. A pause at doi.org covers DOI lookups across publishers. A direct publisher URL does not need that resolver. If both services have a deadline, the DOI must wait for the later one. Verified local files, copies from earlier deliveries and other available hosts can still proceed. `--retry-manual` reconsiders access refusals and respects active limits.

```text
arp acquire corpus --preview --selection review-2/selection-manifest.json --output delivery-2
```

Read `counts.wait` when present. Each waiting item gives `reason` = `retry_after` and `retry_at`. A batch reports `next_retry_at` for the earliest upcoming retry among its items. The ledger and `retryable-downloads.csv` retain per-paper times. For example, with `retry_at` set to `2027-01-01T09:10:00+00:00`, rerun the original command at or after 09:10 UTC. Check later deadlines separately.

The command exits without scheduling a new job. A 429 with no usable delay pauses the host for the remainder of the current batch only. If the saved schedule is unreadable, check or restore it before rerunning. Keep reports, jobs and tracked runs outside `.arp-acquisition`.

## Check a job's retry countdown {#job-retries}

```text
arp job status --job jobs/batch
arp job list
```

The summary recalculates `retry_in_seconds` at each check. `retry_due` means at least one recorded deadline has passed. For example, if two hosts ask you to wait until 09:10 and 09:20 UTC, a check at 09:12 shows `retry_due: true`, `next_retry_at` at 09:20 and 480 seconds remaining for the second host. Once all known times have passed, the countdown is zero and the last deadline remains visible.

Finished jobs use the saved result. Corpus and research summaries include `retry_deadlines` for the distinct times. Older results may only have the earliest one. While a list is running, `job status` can estimate the wait from recent progress. `job list` uses final results only. These are snapshots of that job. Check the current delivery with `--preview` before a rerun when other jobs may have changed it.

## A list of DOIs

`arp fetch --input-file <list.txt> --output <directory>` fetches one DOI or official URL per line (blank lines and `#` comments are skipped) into one directory, in one process: one IEEE browser and one institution login serve the whole list, with the same pacing and host pauses as a batch. `fetch-ledger.jsonl` gets one row per paper, and the result lists a `manual-fetch` command for every paper that needs the user's download. Rerunning the same command fetches only the papers not yet verified in that directory. `--layout flat` writes `<short title>--<id>.pdf`, `.bib`, and `.provenance.json` directly into the output directory instead of one folder per paper, for shorter paths.
