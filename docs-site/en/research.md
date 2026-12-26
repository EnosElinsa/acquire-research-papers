# Literature research

A defensible literature investigation needs more than one keyword query. The [quick start](quick-start.md#prepare-a-literature-research-run) shows a complete brief and the four commands.

## Four search passes

The intended skill workflow uses four complementary passes:

1. **Direct terminology:** the research question, close synonyms, abbreviations, and older terms.
2. **Mechanism decomposition:** separate and recombine the scenario, mechanism, decisions, objectives, and constraints.
3. **Citation expansion:** inspect backward references, forward citations, Related Work, and graph-nearest papers from strong seeds.
4. **Falsification:** actively search for earlier, equivalent, or counterexample work that could invalidate the proposed gap.

`discover research` turns the brief into keyword searches that contain only the brief's own terms: the question with its scenario and mechanism, all dimensions together, the mechanism and scenario alone, and the problem without the proposed mechanism (falsification). Each entry of the brief's `queries` and `synonyms` adds a search. Citation expansion runs through the citation graph rather than as a keyword search. `analysis.max_candidates` limits the candidates kept. `scope.venues` accepts venue names, ISSNs, and preset names such as `T-RO`. `scope.publication_types: [review]`, `scope.doi_prefixes`, and `scope.title_terms` filter as `discover candidates` does.

`analysis.rows_per_query` limits what each source returns for a query. Local filtering and deduplication can leave fewer candidates. Crossref and Semantic Scholar use a year range, while OpenAlex can select individual years. Only Crossref applies DOI prefixes remotely. Journal filtering depends on the source and the available ISSNs or names. The CLI checks the scope again for keyword results and citation neighbors. For a specific ISSN, the known journal title can substitute only when the record has no ISSN.

Title and abstract are enough to nominate and triage candidates. A claim that a paper directly supports, contradicts, or already solves a research question requires a full-text read with a section or page and a short excerpt. Gap conclusions must be bounded to the searched scope and name the closest counterexamples.

## The staged pipeline

Research mode is an explicit, resumable pipeline rather than an unattended one-command systematic review:

- `discover research` searches Crossref plus configured Semantic Scholar/OpenAlex sources, deduplicates by DOI, and executes bounded backward, forward, and related-paper expansion. Each optional provider can fail independently, leaving a sanitized diagnostic rather than erasing other results. It writes `research-plan.json`, `research-candidates.jsonl`, `citation-graph.json`, `search-saturation.json`, and `research-run.json`, and returns `status: review_required`.
- `review research` requires one explicit agent include/exclude decision for every hash-bound candidate, then freezes only the closest papers selected for full-text checking. Its normalized decisions and review manifest are hash-bound into the selection.
- `acquire research` reuses the official publisher workflow, preserves manual and retry queues, and parses verified PDFs through the content-addressed MinerU cache. Separate acquisition/parsing pending counts keep mixed failures visible; the top-level status identifies the earliest unfinished gate.
- `evidence research` verifies paper IDs, PDF and Markdown hashes, claim IDs, read scope, locations, and excerpts before filling the evidence map, closest-work matrix, claim coverage, and bounded gap report. `--export-csv` adds `papers.csv` and `claim-coverage.csv`.

Title and abstract still only nominate candidates. Direct support and contradiction require a full-text excerpt with a section or page. Papers blocked by publisher access or MinerU remain pending in the same frozen run; they are never silently removed or replaced.

## Search saturation

`search-saturation.json` says whether the search was still finding new papers when it stopped. `discover research` prints its `saturation_signals` and `next_actions`, and the evidence report repeats them in a "Search saturation" section.

| Part of the record | What it holds |
| --- | --- |
| `query_passes` | Each query pass's in-scope results and how many of them were new |
| `citation_frontier` | The same for each citation-graph step (seed and direction), plus the seeds that `analysis.graph_seed_limit` left unexpanded |
| `coverage` | The year spread (recent means the last three scope years), papers cited at least 100 times, and how many candidates have an abstract |
| `boundary_papers` | Candidates found by a single search route or without an abstract |

Act on the signals before review:

| Signal | Meaning | What to do |
| --- | --- | --- |
| `search_still_growing` | The last query pass still added at least three papers and 30% of its results | Broaden the brief with synonyms, older terms, or venues |
| `citation_frontier_growing` | The last citation-graph step still added that many new papers | Raise `analysis.graph_seed_limit` or `analysis.graph_neighbors_per_direction` |
| `seeds_not_expanded` | Candidate seeds were skipped by the seed limit | Raise `analysis.graph_seed_limit` |
| `candidate_limit_reached` | The candidate list hit its maximum; lower-ranked papers were cut | Review the ranking or narrow the brief |
| `provider_failures` | A request failed, returned invalid data or had conflicting records | Check the diagnostics and extend the run to retry. Valid rows can remain available |
| `no_recent_work` / `no_earlier_work` | No candidate falls in the last three scope years, or every candidate does | Add current or older terminology and venues |
| `no_candidates` | No paper matched | Check the scope, terms and provider diagnostics before review |
| `graph_unavailable` | No provider was available for the requested seeds | Check the citation provider configuration |
| `stable_within_bounds` | None of the growth or limit signals fired | Proceed to review |

`stable_within_bounds` only describes the observed growth within these queries and limits. It cannot establish recall or rule out other work.

## Extend a search

Copy the brief to `wider.yaml` and add synonyms, older terminology or seeds. Keep `research_question` and `question_type` unchanged.

```text
arp discover research --brief wider.yaml --extend run-1 --output run-2
arp review research --run run-2 --decisions run-2-decisions.jsonl
```

Omit `--output` to create a snapshot under `run-1/follow-ups/<id>/`. Use the directory containing the returned `run_manifest` for review, acquisition and evidence. Write new decisions for **every** candidate in the new snapshot. The original files stay intact.

An extension rechecks the old candidates against the new scope, merges the results, reranks the papers and applies `analysis.max_candidates`. Read `follow_up` for the number retained, added, filtered out or removed by the limit (`dropped_by_limit`). A high-ranked new paper can displace an older one. A narrower query alone does not remove previous matches. Start a fresh run without `--extend` to replace the search or refresh all sources.

The CLI reuses successful requests with matching provider, scope, terms or graph direction and depth. It retries failed requests and repeats searches after empty or truncated snapshots. Older runs without verified request history can supply candidates only. Growth signals carry over when the scope is unchanged and the corresponding steps yield no new measurements. Step counts describe this extension.

The CLI repeats built-in requests when extending a pre-0.19 snapshot that may have cached malformed responses. An explicit empty list is a valid response. Conflicting records are skipped while other results from the request are kept. Save `--result-file` outside the input and output runs and separately from the brief, decisions and evidence files, including on errors.

Keep the PDF, parsed Markdown and review files available. Evidence import checks both files on disk and requires one full-text entry per selected paper. Later imports also verify the evidence manifest and previously validated reviews. If a parse has expired, run `acquire research` again and review any changed text before importing evidence.

## Compare searches {#compare-searches}

Give at least two consecutive snapshots of the same question, oldest first. Use the actual directories returned by `--extend`.

```text
arp compare research --run run-1 --run run-2 --run run-3 --result-file changes.json
```

By default, comparison reads only local discovery files. The optional result file must be outside all input directories. The command prints JSON. Each entry in `steps` describes one transition, so a paper that leaves in round two and returns in round three appears in both transitions.

- Read `counts` first. `added` and `removed` count candidate IDs entering or leaving the saved ranking. A removal can reflect `outside_scope` or `dropped_by_limit`. A newly assigned DOI can change an ID. If a previous record falls outside the new scope and fresh metadata brings back the same DOI, `follow_up` counts a filtered record and an addition. Comparison counts one retained ID.
- For retained papers, inspect `changed` for one-based `before_rank` and `after_rank`, changed metadata fields, added or removed sources, keyword queries and graph paths. Counts for these changes overlap. A move from rank 5 to 2 with a new query counts once in `reranked` and once in `routes_changed`.
- Compare `signals_before` and `signals_after` to check limits and provider failures. A missing verified record gives `null`. Pass names or route IDs without verified query text set `limited_route_detail`.

New extensions bind the parent's brief, candidates and available discovery file hashes. A 0.18.0 extension reports `lineage: brief_and_candidates_only`. Identical briefs and candidates from different runs cannot be distinguished with these older links. Check the order yourself in that case. Comparison never carries review decisions forward.

### Which queries keep finding papers?

Read `query_trends.queries` in the same comparison. For each exact query, compare `rounds_with_new` with `measured_rounds`. For example, 2 out of 3 means the query added a paper in two measured rounds. Inspect `rounds` for search depth, failures and reused requests. Run numbers start at 1 in command order.

Discovery saves `query_activity` in `search-saturation.json`. Within a round, `new` credits the first query that introduced a paper, before ranking and truncation. The sum across rounds can count a paper twice if it leaves and returns. A genuine empty response counts as zero. Only `complete` and `partial` rounds contribute to the totals. Treat partial results with caution. A `failed`, `reused` or `unavailable` round gives no evidence of saturation. If `measured_rounds` is zero, there is no measurement. Older snapshots without these records appear in `unmeasured_runs`.

### Which new papers made the selection?

Add `--include-review` to verify each snapshot's local decisions and count the outcomes. The comparison omits reviewer names and reasons.

```text
arp compare research --run run-1 --run run-2 --include-review --result-file impact.json
```

- Start with `review_trends.runs`. Each run is `unreviewed`, `partial` or `frozen`. Check `included`, `excluded` and `pending`. Only a frozen selection has a `selected` count. It says nothing about download success.
- Open a query's `rounds[].review`. If `new` is 5, `ranked` is 3 and `selected` is 1, two papers fell below the ranking cutoff and one of the three retained papers entered the final selection. Each new paper counts for the first query that found it. Papers found only through citations count toward run totals only.
- A query's `selected` total sums only its `frozen_rounds` with usable measurements and saved `ranked_new_ids`. It is `null` when none qualify. Failed, unavailable or fully reused searches have `review: null`. Older runs without paper-to-query links appear in `unattributed_runs`. Query order, scope and ranking limits affect these numbers. They cannot establish recall or explain what caused a selection change.
- When both adjacent selections are frozen, `steps[].selection_changes` counts retained, added and removed IDs. If `added` is 3 and `added_from_new_candidates` is 1, two additions were already candidates in the previous round. The entire field is `null` if either selection is unfinished.

Keep input decisions in a separate file. A resumed review verifies the saved decisions, brief and candidate snapshot against available hashes. Repeating a frozen review with identical decisions leaves it unchanged. If a frozen file is missing or inconsistent, restore the complete snapshot or review a new run. The CLI attempts to restore the previous review on a write error. Keep backups for power loss or persistent storage failures.

### Did the search find more relevant papers? {#evaluate-searches}

Use a fixed set of independent judgments for the same `question_type` and exact `research_question`. Include relevant papers missed by every run. Building a list from only the papers you selected can inflate both scores. Keep the UTF-8 file `labels.json` separate from your runs and output. This synthetic example uses four labels.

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

Use one bare DOI per entry or copy the 24-character lowercase `candidate_id` from a saved packet, including for papers without a DOI. Duplicate identities are rejected even across the two formats. The report records `labels_sha256` so that you can check which file was used.

Read `evaluation.runs` for each saved ranking, after the candidate limit. If the ranking contains one known relevant paper, one known irrelevant paper and two unjudged papers, the example gives these results.

| Metric | How it is calculated | Example |
| --- | --- | --- |
| `judged_fraction` | Judged candidates / all candidates | 2/4 |
| `precision` | Relevant / judged candidates | 1/2 |
| `recall` | Relevant candidates / all relevant labels | 1/3 |
| `missed` | Relevant labels absent from this ranking | 2 |

A zero denominator gives `null`. Check `unjudged` and `missing_abstract_rate` alongside the scores. `sources` groups the merged papers by recorded provenance. One paper can occur in several groups. Unknown provenance uses `source: null`. These groups reflect the saved records, including inherited metadata. They cannot measure a provider's standalone performance.

- In `steps[].evaluation`, compare `relevant_added` and `relevant_removed`. A returning paper increases the former. Only its first appearance in the supplied snapshots counts toward `relevant_first_seen`. Check `scope_changed`, depth, ranking limits and source failures before drawing conclusions. The denominator stays fixed across scope changes.
- `evaluation.relevant_seen` counts distinct relevant papers across all supplied rankings. `never_seen` counts the remaining relevant labels. In `query_trends.queries[].rounds[].evaluation`, only first hits that survived ranking count. Missing attribution, failed searches and fully reused queries yield `null`. Whole rankings can still be evaluated.
- Add `--include-review` to evaluate `selection` once frozen. `review_comparison` measures disagreement only where both an explicit decision and a label exist. Without this option the command never reads reviews.

The [three synthetic regression topics](https://github.com/EnosElinsa/acquire-research-papers/blob/main/tests/integration/test_research_quality_cases.py) cover displacement at a fixed cutoff, recovery after a retry, and the effects of changing `max_candidates`. The forest mapping example tracks tied scores and duplicate DOIs. An empty ranking with known relevant labels has zero recall and undefined precision. These scores apply only to the supplied judgments. A broader literature recall claim requires independent evidence.

The CLI retains valid entries from a malformed search or citation response and retries the affected request on extension. Empty or truncated snapshots cannot suppress a retry. If you suspect an older run silently recorded an error as success, start a new search without `--extend`.

### Compare search providers {#provider-results}

Run the [comparison with independent labels](#evaluate-searches). Each entry in `evaluation.runs[].providers` describes one provider and search route (`keyword` or `graph`). `returned` counts distinct in-scope candidates the provider found in this round, before the ranking cutoff. `ranked` counts the ones retained in the merged ranking. The difference is `dropped_by_limit`.

Compare `evaluation` with `ranked_evaluation` to see whether a relevant hit was lost at the cutoff. Both use the full set of relevant labels for recall. For example, if a provider found three of four labeled relevant papers and two survived ranking, recall changes from 0.75 to 0.50.

A paper can count once for each provider that found it. Do not add these rows together. Inherited metadata alone gives no credit. Check `attempted`, `reused` and `failed` before comparing providers. `partial` scores cover usable hits only. Fully reused or failed requests without usable hits have no measured score. An older snapshot without provider activity reports `providers: null`. Citation routes can share seeds and depend on earlier keyword results.

## Reference

The [skill's research reference](https://github.com/EnosElinsa/acquire-research-papers/blob/main/skills/acquire-research-papers/references/research-mode.md) holds the complete agent-facing contract, including the review and evidence record schemas.
