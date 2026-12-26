"""fetch --input-file, IEEE automatic retry, the flat layout, and --result-file."""
from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path

import pytest

from acquire_research_papers.acquisition.adapters.ieee import (
    IeeeBridgeError,
    IeeeTransientError,
    IeeeXploreAdapter,
)
from acquire_research_papers.acquisition.base import AccessRequired
from acquire_research_papers.acquisition.fetch_list import (
    LEDGER_FILE,
    FetchListWorkflow,
    input_host,
    read_input_list,
)
from acquire_research_papers.acquisition.adapters.ieee import IeeeBridgeResult
from acquire_research_papers.cli import Application, run_cli
from acquire_research_papers.delivery import DeliveryResult, GenericDelivery
from acquire_research_papers.http import NetworkTransient

PDF = b"%PDF-1.7\n1 0 obj\n<<>>\nendobj\n%%EOF\n"


def test_the_list_file_skips_comments_blank_lines_and_repeats(tmp_path: Path) -> None:
    listing = tmp_path / "dois.txt"
    listing.write_text("\ufeff# surveys\n10.1109/TRO.2024.1\n\nhttps://doi.org/10.1109/tro.2024.1\n"
                       "  https://ieeexplore.ieee.org/document/2/  \n", encoding="utf-8")
    assert read_input_list(listing) == ["10.1109/TRO.2024.1",
                                        "https://ieeexplore.ieee.org/document/2/"]
    (tmp_path / "empty.txt").write_text("# nothing\n", encoding="utf-8")
    with pytest.raises(ValueError, match="no DOI"):
        read_input_list(tmp_path / "empty.txt")


def test_list_preserves_case_sensitive_url_identifiers(tmp_path):
    listing = tmp_path / "links.txt"
    listing.write_text("https://openreview.net/forum?id=Ab\nhttps://OPENREVIEW.NET/forum?id=Ab\n"
                       "https://openreview.net/forum?id=ab\n", encoding="utf-8")
    assert read_input_list(listing) == ["https://openreview.net/forum?id=Ab",
                                        "https://openreview.net/forum?id=ab"]


def test_list_deduplicates_publisher_aliases_without_changing_first_input(tmp_path):
    listing = tmp_path / "links.txt"
    suffix = "2020/hash/" + "a" * 32 + "-Abstract.html"
    inputs = [
        "http://ieeexplore.ieee.org/document/2",
        "https://IEEEXPLORE.IEEE.ORG/document/2/#abstract",
        f"https://papers.nips.cc/paper/{suffix}",
        f"https://proceedings.neurips.cc/paper_files/paper/{suffix}",
        "https://usenix.org/conference/paper?key=A",
        "https://www.usenix.org/conference/paper?key=A#details",
        "https://www.usenix.org/conference/paper?key=a",
    ]
    listing.write_text("\n".join(inputs))
    assert read_input_list(listing) == inputs[::2]


def test_bad_url_and_missing_delivery_do_not_abort_later_papers(tmp_path):
    def fetch(value, output):
        if value.endswith("lost"):
            return DeliveryResult(output / "lost.pdf", output / "lost.bib", output / "lost.json")
        raise AccessRequired("manual")

    result = FetchListWorkflow(fetch=fetch).run(
        ["https://[bad", "10.1109/lost", "10.1109/ok"], tmp_path)
    assert [item["state"] for item in result["items"]] == [
        "contract_error", "contract_error", "manual_required"]
    assert len((tmp_path / LEDGER_FILE).read_text().splitlines()) == 3


def test_inputs_are_grouped_by_their_publisher_host_offline() -> None:
    assert input_host("10.1109/TRO.2024.1") == "ieeexplore.ieee.org"
    assert input_host("https://doi.org/10.1109/x") == "ieeexplore.ieee.org"
    assert input_host("https://ieeexplore.ieee.org/document/1") == "ieeexplore.ieee.org"


def test_every_paper_gets_one_ledger_row_and_failures_do_not_stop_the_list(tmp_path):
    def fetch(value: str, output: Path) -> DeliveryResult:
        if value.endswith("refused"):
            raise AccessRequired("institution refused this paper")
        if value.endswith("flaky"):
            raise NetworkTransient("timed out")
        folder = output / value.rsplit("/", 1)[-1]
        folder.mkdir(parents=True)
        for name, data in (("paper.pdf", PDF), ("citation.bib", b"@article{k,}"),
                           ("provenance.json", b"{}")):
            (folder / name).write_bytes(data)
        return DeliveryResult(folder / "paper.pdf", folder / "citation.bib",
                              folder / "provenance.json")

    events: list[dict] = []
    result = FetchListWorkflow(fetch=fetch, progress=events.append, sleeper=lambda s: None).run(
        ["10.1109/one", "10.1109/refused", "10.1109/flaky"], tmp_path / "out")

    rows = [json.loads(line) for line in
            (tmp_path / "out" / LEDGER_FILE).read_text(encoding="utf-8").splitlines()]
    assert [row["state"] for row in rows] == ["delivered", "manual_required", "retryable"]
    assert rows[0]["pdf_sha256"] and rows[1]["error_code"] == "access_required"
    assert (result["status"], result["delivered"], result["total"]) == ("partial", 1, 3)
    assert result["next_actions"][0]["command"].startswith(
        "arp manual-fetch --input 10.1109/refused --output ")
    assert result["next_actions"][-1]["action"] == "rerun"
    assert [event["event"] for event in events] == ["paper_started", "paper_finished"] * 3


def test_an_institution_login_failure_pauses_the_host_for_the_rest_of_the_list(tmp_path):
    calls = []

    def fetch(value: str, output: Path) -> DeliveryResult:
        calls.append(value)
        raise IeeeBridgeError("carsi-login", "login did not complete")

    result = FetchListWorkflow(fetch=fetch, sleeper=lambda s: None).run(
        ["10.1109/a", "10.1109/b"], tmp_path / "out")

    assert calls == ["10.1109/a"]  # credentials are not resubmitted paper by paper
    assert [item["error_code"] for item in result["items"]] == ["access_required"] * 2


def test_immediate_stop_preserves_previous_ledger(tmp_path):
    def fetch(value, output):
        raise KeyboardInterrupt

    ledger = tmp_path / LEDGER_FILE
    ledger.write_bytes(b'{"index": 1}\n')
    result = FetchListWorkflow(fetch=fetch).run(["10.1109/a"], tmp_path)
    assert result["interrupted"] and ledger.read_bytes() == b'{"index": 1}\n'


def test_a_stop_keeps_finished_rows_and_reports_where_the_list_stopped(tmp_path):
    def fetch(value: str, output: Path) -> DeliveryResult:
        raise KeyboardInterrupt

    result = FetchListWorkflow(fetch=fetch, sleeper=lambda s: None).run(
        ["10.1109/a", "10.1109/b"], tmp_path / "out")

    assert result["interrupted"] and result["not_attempted"] == 2
    assert result["next_actions"] == [{"action": "rerun", "reason": "interrupted",
                                       "message": result["next_actions"][0]["message"]}]


def test_paused_hosts_still_reuse_verified_deliveries_without_sleeping(tmp_path):
    from acquire_research_papers.artifacts import sha256_file
    from acquire_research_papers.http import RateLimited

    cached = {"pdf": tmp_path / "paper.pdf", "bibtex": tmp_path / "paper.bib",
              "provenance": tmp_path / "provenance.json"}
    for path in cached.values():
        path.write_bytes(b"test")
    requests = []

    def fetch(value, root):
        requests.append(value)
        raise RateLimited(429, "https://ieeexplore.ieee.org")

    workflow = FetchListWorkflow(
        fetch=fetch, cached=lambda value, root: cached if value.endswith("verified") else None,
        min_host_interval_seconds=10, sleeper=lambda _: pytest.fail("cache hit should not wait"))
    result = workflow.run(["10.1109/verified", "10.1109/limited", "10.1109/also-verified",
                           "10.1109/other"], tmp_path)
    assert requests == ["10.1109/limited"]
    assert result["delivered"] == result["retryable"] == 2
    rows = [json.loads(row) for row in (tmp_path / LEDGER_FILE).read_text().splitlines()]
    assert rows[2]["provenance_sha256"] == sha256_file(cached["provenance"])
    assert rows[3]["error_code"] == "host_paused"


def test_list_application_checks_registry_even_for_a_rate_limited_host(tmp_path, verified_pair):
    from acquire_research_papers.acquisition.base import SourceAdapter
    from acquire_research_papers.http import RateLimited

    requests = []

    class Publisher(SourceAdapter):
        name = "publisher"
        production_hosts = frozenset({"publisher.example"})

        def resolve(self, value):
            requests.append(value)
            if value.endswith("/busy"):
                raise RateLimited(429, value)
            return verified_pair.document

        def acquire(self, document):
            return verified_pair

    app = Application.for_test(app_root=tmp_path / "app", repository_root=tmp_path / "repo",
                               adapter=Publisher())
    output = tmp_path / "out"
    cached = verified_pair.document.metadata.landing_url
    paper = app.fetch(cached, output)
    busy = "https://publisher.example/busy"
    listing = tmp_path / "list.txt"
    listing.write_text(f"{busy}\n{cached}\nhttps://publisher.example/next\n", encoding="utf-8")
    result = app.fetch_list(listing, output)
    assert requests == [cached, busy]
    assert [row["error_code"] for row in result["items"]] == ["rate_limited", "", "host_paused"]
    assert result["items"][1]["pdf"] == str(paper.pdf)


def test_a_delivery_with_missing_provenance_is_not_verified(tmp_path):
    pdf, bib = tmp_path / "paper.pdf", tmp_path / "paper.bib"
    pdf.write_bytes(PDF)
    bib.write_bytes(b"@article{k,}")
    result = FetchListWorkflow(fetch=lambda *_: DeliveryResult(
        pdf, bib, tmp_path / "missing.json")).run(["10.1109/1"], tmp_path)
    assert result["contract_error"] == 1


def test_stop_while_notifying_returns_the_committed_ledger(tmp_path):
    def fetch(value, root):
        raise AccessRequired("manual")

    def progress(event):
        if event["event"] == "paper_finished":
            raise KeyboardInterrupt

    result = FetchListWorkflow(fetch=fetch, progress=progress).run(
        ["10.1109/a", "10.1109/b"], tmp_path)
    assert result["interrupted"] and result["not_attempted"] == 1
    assert json.loads((tmp_path / LEDGER_FILE).read_text())["input"] == "10.1109/a"


@pytest.mark.parametrize(("stop_at", "replaced"), [(1, True), (1, False), (2, True), (2, False)])
def test_interrupt_at_checkpoint_counts_only_persisted_rows(tmp_path, monkeypatch, stop_at, replaced):
    from acquire_research_papers.acquisition import fetch_list

    ledger = tmp_path / LEDGER_FILE
    previous = b'{"index": 1, "input": "old"}\n'
    if not replaced:
        ledger.write_bytes(previous)
    original = fetch_list.atomic_write_bytes

    def interrupt(path, data):
        if data.count(b"\n") == stop_at:
            if replaced:
                original(path, data)
            raise KeyboardInterrupt
        original(path, data)

    def fetch(value, root):
        raise AccessRequired("manual")

    monkeypatch.setattr(fetch_list, "atomic_write_bytes", interrupt)
    inputs = ["10.1109/a", "10.1109/b", "10.1109/c"]
    result = FetchListWorkflow(fetch=fetch).run(inputs, tmp_path)
    finished = stop_at if replaced else stop_at - 1
    assert result["interrupted"] and result["not_attempted"] == len(inputs) - finished
    assert result["manual_required"] == finished
    assert [row["input"] for row in result["items"]] == inputs[:finished]
    if finished:
        rows = [json.loads(line) for line in ledger.read_bytes().splitlines()]
        assert [row["input"] for row in rows] == inputs[:finished]
    else:
        assert ledger.read_bytes() == previous


def test_manual_fetch_action_quotes_a_url_with_multiple_query_values(tmp_path):
    def fetch(value, root):
        raise AccessRequired("manual")

    url = "https://openreview.net/forum?id=Ab&referrer=group"
    result = FetchListWorkflow(fetch=fetch).run([url], tmp_path / "my papers")
    command = result["next_actions"][0]["command"]
    assert f"--input '{url}'" in command
    assert command.endswith(f"--output '{tmp_path / 'my papers'}'")


def test_fetch_input_file_runs_the_list_through_the_cli(tmp_path: Path, capsys) -> None:
    listing = tmp_path / "list.txt"
    listing.write_text("A title is not a reference\n", encoding="utf-8")
    application = Application.for_test(app_root=tmp_path / "app",
                                       repository_root=tmp_path / "repository")

    code = run_cli(["fetch", "--input-file", str(listing), "--output", str(tmp_path / "out")],
                   application=application)

    result = json.loads(capsys.readouterr().out)
    assert code == 0
    assert (result["status"], result["contract_error"], result["total"]) == ("partial", 1, 1)
    assert Path(result["fetch_ledger"]).is_file()


def test_input_and_input_file_are_exclusive(tmp_path: Path, capsys) -> None:
    with pytest.raises(SystemExit):
        run_cli(["fetch", "--input", "x", "--input-file", "y", "--output", str(tmp_path)])


class Bridge:
    def __init__(self, failures: list[Exception]) -> None:
        self.failures = failures
        self.calls = 0

    def retrieve(self, reference: str) -> IeeeBridgeResult:
        self.calls += 1
        if self.failures:
            raise self.failures.pop(0)
        return IeeeBridgeResult(
            title="Verified Paper", authors=("Ada Lovelace",), year=2026, venue="Test Venue",
            doi="10.1109/test.1", landing_url="https://ieeexplore.ieee.org/document/1",
            pdf_url="https://ieeexplore.ieee.org/stamp/1", bibtex_url=(
                "https://ieeexplore.ieee.org/xpl/downloadCitations"),
            pdf_bytes=PDF, bibtex="@article{k,title={Verified Paper},author={Lovelace, Ada},"
                                  "year={2026},journal={Test Venue},doi={10.1109/test.1}}")


@pytest.mark.parametrize("failure, code", [
    (IeeeTransientError("pdf-request-timeout", "PDF request timed out"), "network_transient"),
    (IeeeBridgeError("automation", "IEEE automation failed (TimeoutError)"), "automation_error"),
])
def test_ieee_retries_a_timed_out_step_once_and_records_it(tmp_path, failure, code) -> None:
    bridge = Bridge([failure])
    delays: list[float] = []
    adapter = IeeeXploreAdapter(bridge, sleeper=delays.append)

    document = adapter.resolve("https://ieeexplore.ieee.org/document/1")
    pair = adapter.acquire(document)
    result = GenericDelivery(tmp_path / "out").deliver(pair=pair, paper_id="paper-1")

    assert bridge.calls == 2 and delays == [5.0]
    provenance = json.loads(result.provenance.read_text(encoding="utf-8"))
    assert provenance["acquisition_retries"] == [
        {"attempt": 1, "error_code": code, "phase": failure.phase}]


def test_ieee_does_not_repeat_a_login_failure_or_retry_twice() -> None:
    login = Bridge([IeeeBridgeError("carsi-login", "login did not complete")])
    with pytest.raises(IeeeBridgeError):
        IeeeXploreAdapter(login, sleeper=lambda s: None).resolve(
            "https://ieeexplore.ieee.org/document/1")
    assert login.calls == 1
    twice = Bridge([IeeeTransientError("pdf-request-timeout", "a"),
                    IeeeTransientError("pdf-request-timeout", "b")])
    with pytest.raises(NetworkTransient):
        IeeeXploreAdapter(twice, sleeper=lambda s: None).resolve(
            "https://ieeexplore.ieee.org/document/1")
    assert twice.calls == 2


def test_the_flat_layout_puts_short_named_files_directly_in_the_output(tmp_path, verified_pair):
    long_title = replace(verified_pair.document.metadata, title="A " + "Very Long Title " * 10)
    pair = replace(verified_pair, document=replace(verified_pair.document, metadata=long_title))
    # The publisher's BibTeX must still name the same title for the pair to verify.
    pair = replace(pair, bibtex_text=pair.bibtex_text.replace(
        "Verified Paper", long_title.title.strip()))

    result = GenericDelivery(tmp_path / "out", layout="flat").deliver(
        pair=pair, paper_id="0123456789abcdef")

    assert {path.parent for path in (result.pdf, result.bibtex, result.provenance)} == {
        (tmp_path / "out").resolve()}
    # The title part is cut at 40 characters.
    assert result.pdf.name == "A_Very_Long_Title_Very_Long_Title_Very_L--0123456789ab.pdf"
    assert result.bibtex.name.endswith("--0123456789ab.bib")
    assert result.provenance.name.endswith("--0123456789ab.provenance.json")


def test_result_file_receives_the_printed_result(tmp_path: Path, capsys) -> None:
    application = Application.for_test(app_root=tmp_path / "app",
                                       repository_root=tmp_path / "repository")
    target = tmp_path / "results" / "fetch.json"

    code = run_cli(["fetch", "--input", "A title", "--output", str(tmp_path / "out"),
                    "--result-file", str(target)], application=application)

    printed = capsys.readouterr().out
    assert code == 64
    assert json.loads(target.read_text(encoding="utf-8")) == json.loads(printed)
    assert json.loads(printed)["error_code"] == "invalid_input"


def test_resolver_urls_deduplicate_decoded_doi_paths_and_ignore_tracking(tmp_path):
    path = tmp_path / "list.txt"
    path.write_text(
        "doi:10.1109/X(1)\nhttps://WWW.DOI.ORG/10.1109%2Fx%281%29?ref=abc#section\n"
        "https://dx.doi.org/10.1109/x(1)\n10.1109/x(1)\n10.1109/x%281%29\n"
    )
    assert read_input_list(path) == ["doi:10.1109/X(1)", "10.1109/x%281%29"]
