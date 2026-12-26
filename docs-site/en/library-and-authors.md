# Libraries and authors

The examples use `arp` as shorthand for `python <skill-directory>/scripts/arp.py`.

## Local PDF/BibTeX libraries

```text
arp library audit <library-directory> --output <audit-directory>
arp library update <library-directory> --output <staging-directory>
arp library import <incoming-directory> --destination <library-directory> --output <plan.json>
arp library organize <library-directory> --output <plan.json>
arp library apply --plan <plan.json>
arp library apply --plan <plan.json> --rollback
```

Library audits report identities, duplicates, missing/ambiguous pairs, citation placement, and the PDF's independently evidenced version. A current BibTeX record does not prove the PDF is current. Registry metadata stays discovery evidence.

Update stages official pairs; import/organize produce hash-bound plans; explicit apply checks hashes and keeps backups. Raw BibTeX bytes, BOM, encoding, and line endings are preserved. Optional `--metadata` inputs enable offline comparison; `update --verify-only` avoids acquisition. A bounded `--watch` observes user-downloaded ScienceDirect pairs and maintains one queue without automating a browser. See the [library reference](https://github.com/EnosElinsa/acquire-research-papers/blob/main/skills/acquire-research-papers/references/library-mode.md).

Audits distinguish journal issues from article numbers and compare page ranges across dash styles. If a local file changes during an update, review the flagged pair and regenerate the plan before applying it.

Keep the plan and `.arp-backups` together with the library. Apply checks all sources and destinations before changing files. Rollback checks the entire plan first and refuses to overwrite later edits or restore damaged backups. Resolve the reported conflict before retrying. On POSIX, new backup and restored copies use owner-only permissions. Review permissions before sharing the result.

## Estimate updates offline {#preview-library}

**Development build only.** Preview the library before deciding which files to stage. The first command uses only local files. The second also reads DOI-keyed evidence you supply.

```text
arp library update papers --preview
arp library update papers --preview --metadata evidence.json --result-file reports/updates.json
```

`summary.fetch_dois` counts distinct requests. `fetch_copies` counts affected local copies. For example, two missing PDFs for the same DOI need one request. Check `requests` for the per-DOI breakdown and `items` for the reasons. `review` means identity needs attention, including a missing or invalid DOI. `unknown` means version evidence is insufficient. `verified` requires current citation placement and a matching `pdf_sha256` from evidence labeled `publisher_metadata`. Use that label only for independently verified publisher evidence.

Preview writes no audit, staging files or plan. Keep explicit result files and job directories outside the library. To stage replacements, drop `--preview` and provide `--output staging`. Pass the same evidence for a comparable estimate. Ordinary updates and `--verify-only` can look up metadata online when `--metadata` is omitted. You can compare a saved `staging/plan.json` with a [frozen acquisition preview](acquisition.md#preview-acquisition) before applying it.

## Author bibliographies

```text
arp discover author --spec <author.json> --output <discovery-directory>
```

Author specs accept identity IDs, affiliation/coauthors, date range, homepage, and a local library. Public ORCID, DBLP, homepage, and database records retain identity uncertainty and source errors. Exact DOI deduplication, formal/early-access/preprint groups, issue dates primary to online dates, and explicit version relations remain auditable; coverage is never claimed absolutely complete. `--records` supplies offline source evidence. See the [author reference](https://github.com/EnosElinsa/acquire-research-papers/blob/main/skills/acquire-research-papers/references/author-mode.md).
