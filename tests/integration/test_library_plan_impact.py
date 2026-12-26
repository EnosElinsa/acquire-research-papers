"""Offline comparison of actual library operations with both frozen layouts."""
from pathlib import Path

import pytest

from acquire_research_papers.acquisition.corpus import CorpusAcquisitionWorkflow
from acquire_research_papers.artifacts import sha256_file
from acquire_research_papers.library import apply_plan, import_library, organize_library
from acquire_research_papers.library.plans import save_plan
from test_acquisition_preview import preview as preview
from test_incremental_acquisition import deliver, freeze, ledger, reuse


def acquire(selection, directory):
    CorpusAcquisitionWorkflow(acquirer=deliver).run(selection.manifest_path, directory)
    return ledger(directory)


def test_organize_would_invalidate_old_files_including_removed_papers(tmp_path, preview):
    old = freeze(tmp_path / "before", "removed", "retained")
    current = freeze(tmp_path / "after", "retained")
    prior, plan_file = tmp_path / "old", tmp_path / "plan.json"
    rows = acquire(old, prior)
    plan = organize_library(prior, output=plan_file)
    assert len(plan["actions"]) == 6
    result = preview("selection", current, *reuse(old, prior), "--library-plan", str(plan_file))
    assert result["counts"]["copy"] == 1
    summary = result["library_plan"]
    assert summary["matched_papers"] == 1 and summary["matched_actions"] == 3
    impact = summary["impact"]
    assert impact["affected_papers"] == 2 and impact["affected_actions"] == 6
    assert impact["invalidated_files"] == 6 and impact["conflicts"] == 0
    assert {entry["key"] for entry in impact["details"]} == {"removed", "retained"}
    for i, entry in enumerate(impact["details"]):
        assert entry["action_index"] == i and entry["scope"] == "prior"
        assert entry["operation"] == "move" and entry["reason"] == "move_source"
        assert prior / entry["path"] == Path(plan["actions"][i]["source"])
    assert not (prior / ".arp-backups").exists()
    assert apply_plan(plan_file)["status"] == "applied"
    assert all(not Path(row[k]).exists() for row in rows for k in ("pdf", "bibtex", "provenance"))
    assert apply_plan(plan_file, rollback=True)["status"] == "rolled_back"
    assert all(Path(row[k]).is_file() for row in rows for k in ("pdf", "bibtex", "provenance"))


def test_matching_doi_and_copy_sources_do_not_change_verified_files(tmp_path, preview):
    selection = freeze(tmp_path / "selection", "shared")
    output, plan_file = tmp_path / "new", tmp_path / "import.json"
    acquire(selection, output)
    import_library(output, tmp_path / "other", output=plan_file)
    result = preview("corpus", selection, "--library-plan", str(plan_file))
    assert result["items"][0]["action"] == "keep"
    summary = result["library_plan"]
    assert summary["matched_papers"] == 1 and summary["matched_actions"] == 3
    assert summary["impact"] == {
        "affected_actions": 0, "affected_papers": 0, "invalidated_files": 0,
        "conflicts": 0, "details": [],
    }


def test_import_would_prevent_binding_an_unrelated_selection(tmp_path, preview):
    old, current = freeze(tmp_path / "before", "old"), freeze(tmp_path / "after", "other")
    prior, output, plan_file = tmp_path / "old", tmp_path / "new", tmp_path / "import.json"
    acquire(old, prior)
    plan = import_library(prior, output, output=plan_file)
    assert len(plan["actions"]) == 3
    result = preview("selection", current, *reuse(old, prior), "--library-plan", str(plan_file))
    assert not output.exists() and result["counts"]["acquire"] == 1
    assert result["library_plan"]["matched_actions"] == 0
    impact = result["library_plan"]["impact"]
    assert impact["affected_actions"] == impact["conflicts"] == 3
    assert impact["affected_papers"] == impact["invalidated_files"] == 0
    assert impact["details"] == []
    assert impact["directory_conflicts"] == [
        {"action_index": i, "operation": "copy", "reason": "unbound_output",
         "path": Path(action["target"]).relative_to(output).as_posix()}
        for i, action in enumerate(plan["actions"])
    ]
    assert apply_plan(plan_file)["status"] == "applied"
    with pytest.raises(ValueError, match="unbound managed artifacts"):
        acquire(current, output)
    assert apply_plan(plan_file, rollback=True)["status"] == "rolled_back"
    acquire(current, output)
    bound = preview("corpus", current, "--library-plan", str(plan_file))
    assert bound["library_plan"]["impact"]["conflicts"] == 0


def test_move_into_new_subfolder_counts_one_action_and_excludes_non_paper_files(tmp_path, preview):
    current = freeze(tmp_path / "selection", "ready")
    prior, plan_file = tmp_path / "old", tmp_path / "plan.json"
    row, = acquire(current, prior)
    actions = [
        {"operation": "move", "source": row[kind], "target": str(tmp_path / "new" / relative),
         "sha256": row[kind + "_sha256"]}
        for kind, relative in (("pdf", "nested/other.PDF"), ("bibtex", "nested/notes.txt"))
    ]
    save_plan(actions, source_root=prior, target_root=tmp_path, output=plan_file, mode="organize")
    result = preview("corpus", current, *reuse(current, prior), "--library-plan", str(plan_file))
    impact = result["library_plan"]["impact"]
    assert impact["affected_actions"] == impact["invalidated_files"] == 2
    assert impact["affected_papers"] == impact["conflicts"] == 1
    assert impact["directory_conflicts"] == [
        {"action_index": 0, "operation": "move", "path": "nested/other.PDF",
         "reason": "unbound_output"}]


@pytest.mark.parametrize("change,reason", [
    ("same", None), ("different", "replace_target"), ("stale", "hash_conflict"),
])
def test_replacement_compares_both_hashes_without_relying_on_doi(tmp_path, preview, change, reason):
    selection = freeze(tmp_path / "selection", "ready")
    output, plan_file = tmp_path / "new", tmp_path / "update.json"
    row, = acquire(selection, output)
    staging = tmp_path / "staged"
    staging.mkdir()
    source = staging / "evidence.json"
    target = Path(row["provenance"])
    source.write_bytes(target.read_bytes() if change == "same" else b'{"version": 2}')
    action = {
        "operation": "replace", "source": str(source), "target": str(target),
        "target_sha256": "f" * 64 if change == "stale" else row["provenance_sha256"],
        "sha256": sha256_file(source),
    }
    save_plan([action], source_root=staging, target_root=output, output=plan_file, mode="update")
    result = preview("corpus", selection, "--library-plan", str(plan_file))
    summary = result["library_plan"]
    assert summary["matched_actions"] == 0
    impact = summary["impact"]
    assert impact["affected_actions"] == int(change != "same")
    assert impact["invalidated_files"] == int(change == "different")
    assert impact["conflicts"] == int(change == "stale")
    if reason:
        detail, = impact["details"]
        assert detail["scope"] == "output" and detail["reason"] == reason
        assert detail["artifact"] == "provenance" and detail["selection_id"] == row["selection_id"]


@pytest.mark.parametrize("occupied", [False, True])
def test_copy_into_frozen_path_is_a_conflict_even_without_matching_doi(tmp_path, preview, occupied):
    selection = freeze(tmp_path / "selection", "ready")
    output, plan_file = tmp_path / "new", tmp_path / "import.json"
    if occupied:
        acquire(selection, output)
    source = tmp_path / "incoming.pdf"
    source.write_bytes(b"different paper")
    target = output / selection.records[0].relative_pdf
    save_plan([{"operation": "copy", "doi": "10.1000/other", "source": str(source),
                "target": str(target), "sha256": sha256_file(source)}],
              source_root=tmp_path, target_root=output, output=plan_file, mode="import")
    result = preview("corpus", selection, "--library-plan", str(plan_file))
    assert result["items"][0]["action"] == ("keep" if occupied else "acquire")
    impact = result["library_plan"]["impact"]
    assert impact["conflicts"] == 1 and impact["invalidated_files"] == 0
    assert impact["details"][0]["reason"] == ("occupied_target" if occupied else "reserved_target")
    assert output.exists() == occupied


def test_one_move_can_affect_both_deliveries_without_double_counting(tmp_path, preview):
    selection = freeze(tmp_path / "selection", "ready")
    prior, plan_file = tmp_path / "old", tmp_path / "organize.json"
    row, = acquire(selection, prior)
    target = tmp_path / "new" / selection.records[0].relative_bibtex
    save_plan([{"operation": "move", "source": row["bibtex"], "target": str(target),
                "sha256": row["bibtex_sha256"]}],
              source_root=tmp_path, target_root=tmp_path, output=plan_file, mode="organize")
    result = preview("corpus", selection, *reuse(selection, prior), "--library-plan", str(plan_file))
    impact = result["library_plan"]["impact"]
    assert impact["affected_papers"] == impact["affected_actions"] == 1
    assert impact["invalidated_files"] == impact["conflicts"] == 1
    assert [(d["scope"], d["reason"]) for d in impact["details"]] == [
        ("prior", "move_source"), ("output", "reserved_target")]


@pytest.mark.parametrize("changed", ["missing", "bytes", "plan"])
def test_removed_papers_only_verify_the_files_a_move_would_change(tmp_path, preview, changed):
    old, current = freeze(tmp_path / "before", "removed"), freeze(tmp_path / "after")
    prior, plan_file = tmp_path / "old", tmp_path / "plan.json"
    row, = acquire(old, prior)
    pdf = Path(row["pdf"])
    if changed == "missing":
        pdf.unlink()
    elif changed == "bytes":
        pdf.write_bytes(b"changed")
    # An unrelated missing artifact should not block the preview.
    Path(row["bibtex"]).unlink()
    save_plan([{"operation": "move", "source": row["pdf"], "target": str(prior / "renamed.pdf"),
                "sha256": "0" * 64 if changed == "plan" else row["pdf_sha256"]}],
              source_root=prior, target_root=prior, output=plan_file, mode="organize")
    result = preview("corpus", current, *reuse(old, prior), "--library-plan", str(plan_file))
    impact = result["library_plan"]["impact"]
    assert impact["invalidated_files"] == 0 and impact["conflicts"] == 1
    detail, = impact["details"]
    assert detail["reason"] == "hash_conflict" and detail["artifact"] == "pdf"


def test_preview_includes_uncheckpointed_pair_but_does_not_adopt_it(tmp_path, preview):
    current = freeze(tmp_path / "after", "ready")
    output, plan_file = tmp_path / "new", tmp_path / "plan.json"

    def interrupted(record, directory):
        deliver(record, directory)
        raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        CorpusAcquisitionWorkflow(acquirer=interrupted).run(current.manifest_path, output)
    organize_library(output, output=plan_file)
    result = preview("selection", current, "--library-plan", str(plan_file))
    assert result["counts"]["adopt"] == 1
    impact = result["library_plan"]["impact"]
    assert impact["invalidated_files"] == 3 and impact["conflicts"] == 0
    assert all(d["scope"] == "output" for d in impact["details"])


def test_partial_prior_delivery_has_reserved_paths_but_no_verified_move_source(tmp_path, preview):
    current = freeze(tmp_path / "before", "missing")
    prior, plan_file = tmp_path / "old", tmp_path / "plan.json"
    CorpusAcquisitionWorkflow(acquirer=deliver).run(
        current.manifest_path, prior, deferred_hosts=["publisher.example"])
    record, = current.records
    save_plan([{"operation": "move", "source": str(prior / record.relative_pdf),
                "target": str(prior / record.relative_bibtex), "sha256": "0" * 64}],
              source_root=prior, target_root=prior, output=plan_file, mode="organize")
    result = preview("corpus", current, *reuse(current, prior), "--library-plan", str(plan_file))
    impact = result["library_plan"]["impact"]
    assert impact["invalidated_files"] == 0 and impact["conflicts"] == 1
    detail, = impact["details"]
    assert detail["scope"] == "prior" and detail["reason"] == "reserved_target"
    assert detail["artifact"] == "bibtex"
