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

## Hosts, pacing, and pauses

A batch contacts up to four publisher hosts at the same time (`--parallel-hosts N`; `1` restores one paper at a time), and each host still gets one paper at a time. Requests to one host are spaced; www.usenix.org gets 10 s between requests, as its robots.txt asks. A host is paused for the rest of the run after HTTP 429, three consecutive transient failures, or an institution login failure. IEEE papers of one run share a single dedicated browser, so an institutional login is reused.

A timed-out IEEE PDF or citation request and an unexpected browser failure are retried once after five seconds; a paper delivered on that retry records it as `acquisition_retries` in its provenance. Login and access failures are never repeated automatically.

A command that runs longer than your agent's command timeout can run in its own process with `--background <job-dir>`; `arp job status` reports its progress and final result, with the result's status, error code, and message repeated at the top, and `arp job list` lists all jobs. Any command also writes its JSON result to a file with `--result-file <path>`.

### Development build (unreleased)

For a result file, use a separate name such as `out/result.json`. Keep it outside corpus and research run directories, separate from inputs, configuration, delivered artifacts, download ledgers and job files. Use the full `--background` option once. If `started` includes `metadata_written: false`, the process is running. Check its directory for progress, output and exit records. Starting it again can duplicate work.

The registry uses the DOI when available. Otherwise, distinct official URLs keep same-title papers separate. Known URL aliases and fragments share a lookup key. Opening an older registry adds missing URL keys automatically. Re-fetch any files overwritten by an earlier collision. If an existing delivery passes verification, its original layout is reused.

## A list of DOIs

`arp fetch --input-file <list.txt> --output <directory>` fetches one DOI or official URL per line (blank lines and `#` comments are skipped) into one directory, in one process: one IEEE browser and one institution login serve the whole list, with the same pacing and host pauses as a batch. `fetch-ledger.jsonl` gets one row per paper, and the result lists a `manual-fetch` command for every paper that needs the user's download. Rerunning the same command fetches only the papers not yet verified in that directory. `--layout flat` writes `<short title>--<id>.pdf`, `.bib`, and `.provenance.json` directly into the output directory instead of one folder per paper, for shorter paths.
