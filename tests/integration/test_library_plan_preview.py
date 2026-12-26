"""Project the same hash and recovery checks as apply and rollback, without writing."""
import json
from pathlib import Path

import pytest

from acquire_research_papers.cli import Application, run_cli
from acquire_research_papers.library import apply_plan, import_library, organize_library, plans
from acquire_research_papers.library.metadata import digest, write_json
from test_library_update_preview import paper


def snapshot(root):
    return {p: (p.stat().st_mtime_ns, p.read_bytes() if p.is_file() else None)
            for p in root.rglob("*")}


@pytest.fixture
def preview(tmp_path, capsys, monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("library previews do not initialize acquisition services")

    monkeypatch.setattr(Application, "default", forbidden)
    path = tmp_path / "plan.json"

    def invoke(*, rollback=False, expected=0):
        before = snapshot(tmp_path)
        args = ["library", "apply", "--preview"]
        args.extend(["--plan", str(path), "--rollback"] if rollback else [str(path)])
        assert run_cli(args) == expected
        assert before == snapshot(tmp_path)
        result = json.loads(capsys.readouterr().out)
        if expected:
            assert result["error_code"] == "invalid_input"
        else:
            plan = json.loads(path.read_bytes())
            assert result["status"] == "preview" and result["plan"] == str(path.resolve())
            assert result["mode"] == plan["mode"] and result["sha256"] == plan["sha256"]
            assert result["direction"] == ("rollback" if rollback else "apply")
            assert result["ready"] == (result["counts"]["conflict"] == 0)
            assert result["total"] == len(plan["actions"]) == sum(result["counts"].values())
            order = list(range(result["total"]))
            assert [r["index"] for r in result["items"]] == (order[::-1] if rollback else order)
            for row in result["items"]:
                for key in ("operation", "source", "target"):
                    assert row[key] == plan["actions"][row["index"]][key]
        return result

    return path, invoke


@pytest.mark.parametrize("move", [False, True])
def test_before_after_and_repeated_application_and_rollback(tmp_path, preview, move):
    path, invoke = preview
    root = tmp_path / "incoming"
    root.mkdir()
    paper(root, "example", "one")
    target = root if move else tmp_path / "library"
    if move:
        organize_library(root, output=path)
    else:
        import_library(root, target, output=path)
    report = invoke()
    assert report["counts"]["apply"] == 2
    assert all(r["changes"] == ["move" if move else "copy"] for r in report["items"])
    assert invoke(rollback=True)["counts"]["unchanged"] == 2
    assert not (target / ".arp-backups").exists()
    assert apply_plan(path)["status"] == "applied"
    assert invoke()["counts"]["unchanged"] == 2
    reverse = invoke(rollback=True)
    assert reverse["counts"]["rollback"] == 2
    changes = ["restore_source", "remove_target"] if move else ["remove_target"]
    assert all(r["changes"] == changes for r in reverse["items"])
    assert apply_plan(path, rollback=True)["status"] == "rolled_back"
    assert (root / "example.pdf").is_file() and (root / "example.bib").is_file()
    assert invoke(rollback=True)["counts"]["unchanged"] == 2
    assert invoke()["counts"]["apply"] == 2


def replacement(tmp_path, path):
    source, target = tmp_path / "staged" / "paper.bib", tmp_path / "library" / "paper.bib"
    for file, data in [(source, b"new"), (target, b"old")]:
        file.parent.mkdir()
        file.write_bytes(data)
    action = {"operation": "replace", "source": str(source), "target": str(target),
              "sha256": digest(source), "target_sha256": digest(target)}
    plan = plans.save_plan([action], source_root=source.parent, target_root=target.parent,
                           output=path, mode="update")
    return plan, source, target, target.parent / ".arp-backups" / plan["sha256"][:16]


def test_replacement_rollback_requires_backups_but_not_the_staged_file(tmp_path, preview):
    path, invoke = preview
    plan, source, target, backup = replacement(tmp_path, path)
    assert invoke()["items"][0]["changes"] == ["replace"]
    assert apply_plan(path)["status"] == "applied"
    source.unlink()
    row, = invoke(rollback=True)["items"]
    assert row["changes"] == ["remove_target", "restore_target"]
    assert apply_plan(path, rollback=True)["status"] == "rolled_back"
    assert target.read_bytes() == b"old"
    # The restored file outlived an interruption before the final journal checkpoint.
    write_json(backup / "journal.json", {"plan": plan["sha256"], "items": {"0": {"status": "applied"}}})
    row, = invoke(rollback=True)["items"]
    assert row["action"] == "rollback" and row["changes"] == []
    assert apply_plan(path, rollback=True)["status"] == "rolled_back"


@pytest.mark.parametrize("finished_copy", [False, True])
def test_interrupted_replacement_resumes_from_backups(tmp_path, preview, finished_copy):
    path, invoke = preview
    plan, source, target, backup = replacement(tmp_path, path)
    backup.mkdir(parents=True)
    (backup / "0.source").write_bytes(source.read_bytes())
    (backup / "0.target").write_bytes(target.read_bytes())
    source.unlink()
    if finished_copy:
        target.write_bytes(b"new")
    else:
        target.unlink()
    write_json(backup / "journal.json", {"plan": plan["sha256"], "items": {"0": {"status": "prepared"}}})
    row, = invoke()["items"]
    assert row["action"] == "resume"
    assert row["changes"] == ([] if finished_copy else ["replace"])
    changes = invoke(rollback=True)["items"][0]["changes"]
    assert changes == (["remove_target", "restore_target"] if finished_copy else ["restore_target"])
    assert apply_plan(path)["status"] == "applied"
    assert target.read_bytes() == b"new"


def test_interrupted_move_needs_only_source_removal_and_preserves_later_edits(tmp_path, preview):
    path, invoke = preview
    root = tmp_path / "library"
    root.mkdir()
    paper(root, "example", "one")
    plan = organize_library(root, output=path)
    source, target = (Path(plan["actions"][0][key]) for key in ("source", "target"))
    backup = root / ".arp-backups" / plan["sha256"][:16]
    backup.mkdir(parents=True)
    (backup / "0.source").write_bytes(source.read_bytes())
    target.write_bytes(source.read_bytes())
    write_json(backup / "journal.json", {"plan": plan["sha256"], "items": {"0": {"status": "prepared"}}})
    item, untouched = invoke()["items"]
    assert (item["action"], item["changes"]) == ("resume", ["remove_source"])
    assert untouched["action"] == "apply"
    assert invoke(rollback=True)["items"][-1]["changes"] == ["remove_target"]
    source.write_bytes(b"edited")
    assert invoke()["counts"]["conflict"] == invoke(rollback=True)["counts"]["conflict"] == 1
    assert apply_plan(path)["status"] == "failed"
    assert source.read_bytes() == b"edited"


@pytest.mark.parametrize("damage", ["backup", "output", "source"])
def test_rollback_conflict_blocks_every_change(tmp_path, preview, damage):
    path, invoke = preview
    root = tmp_path / "library"
    root.mkdir()
    paper(root, "original", "paper")
    plan = organize_library(root, output=path)
    backup = Path(apply_plan(path)["backup"])
    first = plan["actions"][0]
    damaged = {"backup": backup / "0.source", "output": Path(first["target"]),
               "source": Path(first["source"])}
    damaged[damage].write_bytes(b"edit")
    report = invoke(rollback=True)
    assert not report["ready"] and report["counts"]["conflict"] == 1
    assert report["items"][0]["action"] == "rollback"
    assert report["items"][1]["action"] == "conflict"
    actual = apply_plan(path, rollback=True)
    assert actual["status"] == "failed"
    assert actual["items"][0]["diagnostic"] == report["items"][1]["diagnostic"]
    assert all(Path(action["target"]).exists() for action in plan["actions"])


def test_preflight_finds_all_conflicts_before_any_copy(tmp_path, preview):
    path, invoke = preview
    source, target = tmp_path / "source", tmp_path / "library"
    source.mkdir()
    paper(source, "pair", "key")
    plan = import_library(source, target, output=path)
    target.mkdir()
    Path(plan["actions"][0]["source"]).unlink()
    Path(plan["actions"][1]["target"]).write_bytes(b"unrelated")
    report = invoke()
    assert report["counts"]["conflict"] == 2
    assert not report["ready"] and all(i["diagnostic"] for i in report["items"])
    assert not (target / ".arp-backups").exists()
    assert len(apply_plan(path)["items"]) == 2


@pytest.mark.parametrize("issue", ["digest", "owner", "items", "index", "status"])
def test_untrustworthy_plan_or_journal_is_rejected(tmp_path, preview, issue):
    path, invoke = preview
    plan, source, target, backup = replacement(tmp_path, path)
    journal = {"plan": plan["sha256"], "items": {}}
    if issue == "digest":
        write_json(path, {**plan, "actions": []})
    elif issue == "owner":
        journal["plan"] = "a" * 64
    elif issue == "items":
        journal["items"] = []
    elif issue == "index":
        journal["items"]["4"] = {"status": "prepared"}
    else:
        journal["items"]["0"] = {"status": "invalid"}
    write_json(backup / "journal.json", journal)
    invoke(expected=64)
    invoke(rollback=True, expected=64)


def test_preview_refuses_a_live_writer(tmp_path):
    path = tmp_path / "plan.json"
    _, _, target, _ = replacement(tmp_path, path)
    with plans._apply_lock(target.parent / ".arp-backups" / ".apply.lock"):
        with pytest.raises(ValueError, match="another apply"):
            apply_plan(path, preview=True)


def test_preview_detects_a_first_writer_during_inspection(tmp_path, monkeypatch):
    path = tmp_path / "plan.json"
    _, _, target, _ = replacement(tmp_path, path)
    check = plans._preflight

    def concurrently(*args):
        items = check(*args)
        with plans._apply_lock(target.parent / ".arp-backups" / ".apply.lock"):
            pass
        return items

    monkeypatch.setattr(plans, "_preflight", concurrently)
    with pytest.raises(ValueError, match="changed during preview"):
        apply_plan(path, preview=True)


def test_alias_conflict_does_not_leave_a_half_restored_replacement(tmp_path, preview):
    path, invoke = preview
    _, source, target, _ = replacement(tmp_path, path)
    assert apply_plan(path)["status"] == "applied"
    target.unlink()
    target.hardlink_to(source)
    report = invoke(rollback=True)
    assert not report["ready"] and report["counts"]["conflict"] == 1
    assert apply_plan(path, rollback=True)["status"] == "failed"
    assert target.samefile(source)


@pytest.mark.parametrize("blocker", ["library", "backup", "lock"])
def test_preview_rejects_an_unusable_work_directory(tmp_path, preview, blocker):
    path, invoke = preview
    _, _, target, backup = replacement(tmp_path, path)
    if blocker == "library":
        target.unlink()
        target.parent.rmdir()
        target.parent.write_bytes(b"file instead of directory")
    elif blocker == "backup":
        backup.parent.mkdir()
        backup.write_bytes(b"file instead of directory")
    else:
        (backup.parent / ".apply.lock").mkdir(parents=True)
    invoke(expected=64)
