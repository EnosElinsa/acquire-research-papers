"""Review is resumable before freeze and immutable afterward."""
import json

import pytest

from acquire_research_papers.artifacts import sha256_file
from acquire_research_papers.research import review
from acquire_research_papers.research.state import read_run_manifest, run_packets, write_json
from test_research_review import _decision, _run_two


def save(path, *records):
    path.write_bytes(b"".join(json.dumps(item).encode() + b"\n" for item in records))
    return path


def snapshot(root):
    return {path.relative_to(root): path.read_bytes() for path in root.rglob("*") if path.is_file()}


def load(root):
    manifest = read_run_manifest(root)
    return review.load_review_decisions(root, manifest, run_packets(root, manifest))


def test_load_from_discovery_through_pending_and_freeze(tmp_path):
    root, packets = _run_two(tmp_path)
    assert load(root) is None
    wf = review.ResearchReviewWorkflow()
    source = tmp_path / "inputs"
    wf.run(root, save(source))
    assert load(root) == {}
    first, second = _decision(packets[0], "include"), _decision(packets[1], "exclude")
    wf.run(root, save(source, first))
    assert load(root) == {first["candidate_id"]: first}
    wf.run(root, save(source, second))
    assert list(load(root).values()) == [first, second]


def test_rejecting_last_paper_preserves_pending_work(tmp_path):
    root, packets = _run_two(tmp_path)
    wf = review.ResearchReviewWorkflow()
    source = tmp_path / "inputs"
    wf.run(root, save(source, _decision(packets[0], "exclude")))
    before = snapshot(root)
    with pytest.raises(ValueError, match="at least one"):
        wf.run(root, save(source, _decision(packets[1], "exclude")))
    assert snapshot(root) == before


@pytest.mark.parametrize("name", ["reviewed-research.jsonl", "research-review.json",
                                  "selection/selection-manifest.json",
                                  "selection/selected-papers.jsonl"])
def test_reject_missing_frozen_files_even_if_decisions_are_supplied(tmp_path, name):
    root, packets = _run_two(tmp_path)
    wf = review.ResearchReviewWorkflow()
    source = save(tmp_path / "inputs", *(_decision(p, "include") for p in packets))
    wf.run(root, source)
    (root / name).unlink()
    before = snapshot(root)
    with pytest.raises(ValueError):
        wf.run(root, source)
    assert snapshot(root) == before
    with pytest.raises(ValueError):
        load(root)


@pytest.mark.parametrize(("key", "wrong"), [
    ("phase", "discovery"), ("candidate_snapshot_sha256", "0" * 64),
    ("reviewed", True), ("included", 2), ("excluded", 1), ("pending", 0),
    ("reviewed_file", "other.jsonl"), ("selection_manifest", "another.json"),
    ("status", "acquisition_required"),
])
def test_validate_legacy_partial_state_before_reusing_it(tmp_path, key, wrong):
    root, packets = _run_two(tmp_path)
    wf = review.ResearchReviewWorkflow()
    source = tmp_path / "inputs"
    first = wf.run(root, save(source, _decision(packets[0], "include")))
    manifest = json.loads(first.manifest_path.read_bytes())
    manifest.pop("brief_sha256", None)
    run = read_run_manifest(root)
    run.pop("review_sha256", None)
    write_json(root / "research-run.json", run)
    manifest[key] = wrong
    write_json(first.manifest_path, manifest)
    before = snapshot(root)
    with pytest.raises(ValueError):
        wf.run(root, save(source, _decision(packets[1], "exclude")))
    assert snapshot(root) == before
    with pytest.raises(ValueError):
        load(root)


@pytest.mark.parametrize("target", ["research-review.json", "selection-manifest.json",
                                    "research-run.json"])
def test_review_write_failure_keeps_previous_decisions_resumable(tmp_path, monkeypatch, target):
    root, packets = _run_two(tmp_path)
    wf = review.ResearchReviewWorkflow()
    source = tmp_path / "inputs"
    wf.run(root, save(source, _decision(packets[0], "include")))
    before = snapshot(root)
    import os
    original = os.replace

    def fail_once(src, dst):
        if dst.name == target:
            monkeypatch.setattr(os, "replace", original)
            raise OSError("storage unavailable")
        return original(src, dst)

    monkeypatch.setattr(os, "replace", fail_once)
    with pytest.raises(OSError, match="storage unavailable"):
        wf.run(root, save(source, _decision(packets[1], "exclude")))
    assert snapshot(root) == before
    assert wf.run(root, source).status == "acquisition_required"


def test_missing_frozen_selection_never_allows_a_different_selection(tmp_path):
    root, packets = _run_two(tmp_path)
    wf = review.ResearchReviewWorkflow()
    source = tmp_path / "inputs"
    wf.run(root, save(source, _decision(packets[0], "include"),
                      _decision(packets[1], "exclude")))
    (root / "selection/selection-manifest.json").unlink()
    before = snapshot(root)
    with pytest.raises(ValueError):
        wf.run(root, save(source, _decision(packets[0], "exclude"),
                          _decision(packets[1], "include")))
    assert snapshot(root) == before


def test_replay_of_frozen_review_never_writes_files(tmp_path, monkeypatch):
    root, packets = _run_two(tmp_path)
    wf = review.ResearchReviewWorkflow()
    source = save(tmp_path / "inputs", *(_decision(p, "include") for p in packets))
    frozen = wf.run(root, source)
    monkeypatch.setattr(review, "atomic_write_bytes", lambda *a: pytest.fail("unexpected write"))
    assert wf.run(root, source) == frozen


def test_selection_checked_against_review_before_acquisition(tmp_path):
    from acquire_research_papers.research.state import load_research_selection

    root, packets = _run_two(tmp_path)
    source = save(tmp_path / "inputs", *(_decision(p, "include") for p in packets))
    frozen = review.ResearchReviewWorkflow().run(root, source)
    run = read_run_manifest(root)
    data = json.loads(frozen.selection_manifest_path.read_bytes())
    path = frozen.selection_manifest_path.parent / "selected-papers.jsonl"
    records = [json.loads(row) for row in path.read_bytes().splitlines()]
    records[0]["title"] = "Other study"
    save(path, *records)
    data["selected_sha256"] = sha256_file(path)
    write_json(frozen.selection_manifest_path, data)
    with pytest.raises(ValueError):
        load_research_selection(root, run)
    with pytest.raises(ValueError):
        load(root)


@pytest.mark.parametrize("finished", [True, False])
def test_read_and_resume_legacy_review_without_new_pins(tmp_path, finished):
    root, packets = _run_two(tmp_path)
    wf = review.ResearchReviewWorkflow()
    source = tmp_path / "inputs"
    records = [_decision(p, "include") for p in packets]
    first = wf.run(root, save(source, *(records if finished else records[:1])))
    run = read_run_manifest(root)
    run.pop("review_sha256")
    run.pop("selection_sha256", None)
    manifest = json.loads(first.manifest_path.read_bytes())
    manifest.pop("brief_sha256")
    write_json(first.manifest_path, manifest)
    if finished:
        selection = json.loads(first.selection_manifest_path.read_bytes())
        selection["review_manifest_sha256"] = sha256_file(first.manifest_path)
        write_json(first.selection_manifest_path, selection)
        run["selection_manifest"] = "selection\\selection-manifest.json"
    write_json(root / "research-run.json", run)
    before = snapshot(root)
    assert len(load(root)) == (2 if finished else 1)
    assert wf.run(root, save(source, records[1])).included == 2
    if finished:
        assert snapshot(root) == before
    else:
        assert read_run_manifest(root)["review_sha256"] == sha256_file(first.manifest_path)


def test_brief_change_cannot_carry_partial_decisions_to_another_question(tmp_path):
    from acquire_research_papers.artifacts import sha256_bytes
    from acquire_research_papers.research.state import canonical_json

    root, packets = _run_two(tmp_path)
    source = tmp_path / "input"
    wf = review.ResearchReviewWorkflow()
    wf.run(root, save(source, _decision(packets[0], "include")))
    run = read_run_manifest(root)
    run["brief"]["research_question"] = "An unrelated question"
    run["brief_sha256"] = sha256_bytes(canonical_json(run["brief"]))
    write_json(root / "research-run.json", run)
    before = snapshot(root)
    with pytest.raises(ValueError, match="brief_sha256"):
        wf.run(root, save(source, _decision(packets[1], "include")))
    assert snapshot(root) == before


def test_review_decisions_cannot_replace_their_own_input(tmp_path):
    root, packets = _run_two(tmp_path)
    source = save(root / "pending-research-review.csv", *(_decision(p, "include") for p in packets))
    before = snapshot(root)
    with pytest.raises(ValueError, match="separate input"):
        review.ResearchReviewWorkflow().run(root, source)
    assert snapshot(root) == before


def test_partial_review_recovers_a_missing_pending_list(tmp_path):
    root, packets = _run_two(tmp_path)
    wf = review.ResearchReviewWorkflow()
    source = save(tmp_path / "inputs", _decision(packets[0], "include"))
    first = wf.run(root, source)
    before = snapshot(root)
    first.pending_path.unlink()
    assert wf.run(root, source) == first
    assert snapshot(root) == before
