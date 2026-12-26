import json

import pytest

from acquire_research_papers.discovery.contracts import CandidateMetadata
from acquire_research_papers.research.workflow import ResearchDiscoverer, ResearchWorkflow


def paper(key, year=2024, source="crossref"):
    return CandidateMetadata(
        key, f"Paper {key}", year, "Venue", 0.5, True, ("title",),
        official_url=f"https://example.org/papers/{key}", provenance={"source": source},
    )


def candidates(root):
    lines = (root / "research-candidates.jsonl").read_text(encoding="utf8").splitlines()
    return {item["key"]: item for item in (json.loads(line)["candidate"] for line in lines)}


@pytest.mark.parametrize("graph", [False, True], ids=["query", "references"])
def test_year_conflict_preserves_other_results_and_retries_only_affected_request(tmp_path, graph):
    brief = {"schema_version": 1, "mode": "research", "question_type": "related-work",
             "research_question": "Planning"}
    calls = []

    def supplement():
        calls.append("supplement")
        # The second source corrects the year on retry. The next row is valid on both calls.
        return [paper("shared", 2023 if len(calls) == 1 else 2024, "openalex"),
                paper("other", source="openalex")]

    def search(query, rows):
        return [paper("shared")] if query == "Planning" else supplement()

    def expand(seed, direction, limit):
        return supplement() if direction == "references" else []

    if graph:
        brief["seed_papers"] = ["10.1000/seed"]
    else:
        brief.update(queries=["routes"], analysis={"graph_seed_limit": 0})
    workflow = ResearchWorkflow(discoverer=ResearchDiscoverer(
        [search], graph_expanders=[expand] if graph else []))
    first, second, third = (tmp_path / name for name in ("first", "second", "third"))
    result = workflow.run(brief, first)
    records = candidates(first)
    assert set(records) == {"shared", "other"}
    assert records["shared"]["year"] == 2024
    assert records["shared"]["source_records"] == [{"source": "crossref"}]
    provenance = records["shared"]["provenance"]
    assert provenance["query_passes"] == ["direct"]
    assert "graph_paths" not in provenance
    data = json.loads((first / "citation-graph.json").read_text(encoding="utf8"))
    assert [edge["target_id"] for edge in data["edges"]] == (["other"] if graph else [])
    diagnostic, = data["diagnostics"]
    assert diagnostic["error"] == "CandidateConflict"
    assert diagnostic["direction"] == ("references" if graph else "search:brief-query")
    assert "shared" not in json.dumps(diagnostic)
    assert "provider_failures" in result.saturation_signals
    assert "stable_within_bounds" not in result.saturation_signals

    retry = workflow.run(brief, second, extend=first)
    assert retry.follow_up["attempted_requests"] == 1
    assert retry.follow_up["reused_requests"] == (3 if graph else 1)
    assert "provider_failures" not in retry.saturation_signals
    recovered = candidates(second)["shared"]
    assert recovered["source_records"] == [{"source": "crossref"}, {"source": "openalex"}]
    if graph:
        assert recovered["provenance"]["graph_paths"][0]["direction"] == "references"
    else:
        assert recovered["provenance"]["query_passes"] == ["direct", "brief-query"]
    replay = workflow.run(brief, third, extend=second)
    assert replay.follow_up["attempted_requests"] == 0
    assert calls == ["supplement", "supplement"]
