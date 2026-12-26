from pathlib import Path
import tomllib


ROOT = Path(__file__).resolve().parents[2]


def test_required_skill_and_package_files_exist() -> None:
    required = [
        "README.md",
        "README.zh-CN.md",
        "SECURITY.md",
        "skills/acquire-research-papers/SKILL.md",
        "skills/acquire-research-papers/agents/openai.yaml",
        "pyproject.toml",
        "src/acquire_research_papers/__init__.py",
        "src/acquire_research_papers/cli.py",
        "src/acquire_research_papers/acquisition/manual_handoff.py",
        "scripts/setup-ieee-institution.ps1",
        "scripts/setup-mineru-token.ps1",
        "scripts/setup-elsevier-api-key.ps1",
        "scripts/setup-discovery-api-keys.ps1",
        "scripts/read-elsevier-api-key.ps1",
        "scripts/read-discovery-api-key.ps1",
        "scripts/credential-status.ps1",
        "scripts/read-institution-profile.ps1",
    ]
    assert all((ROOT / relative).is_file() for relative in required)


def test_runtime_data_is_ignored() -> None:
    ignored = (ROOT / ".gitignore").read_text(encoding="utf-8")
    for pattern in (
        "/docs/",
        ".env",
        "*.clixml",
        "registry.sqlite*",
        "runs/",
        "downloads/",
    ):
        assert pattern in ignored


def test_public_repository_metadata_is_complete() -> None:
    configuration = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    project = configuration["project"]
    assert project["readme"] == "README.md"
    assert "Topic :: Scientific/Engineering" in project["classifiers"]
    assert project["urls"]["Repository"].endswith("/acquire-research-papers")
    from packaging.requirements import Requirement
    dependencies = {req.name: req.specifier for req in map(Requirement, project["dependencies"])}
    assert "7.1.0" not in dependencies["pypdf"] and "7.2.0" in dependencies["pypdf"]
    assert "3.0.4" not in dependencies["soupsieve"] and "4.0.0" in dependencies["soupsieve"]
    assert project["requires-python"] == ">=3.11.5"
    force_include = configuration["tool"]["hatch"]["build"]["targets"]["wheel"][
        "force-include"
    ]
    assert "scripts" not in force_include
    assert force_include["scripts/setup-ieee-profile-credential.ps1"] == (
        "acquire_research_papers/_scripts/setup-ieee-profile-credential.ps1"
    )
    assert force_include["schemas"] == "acquire_research_papers/_schemas"
    assert configuration["tool"]["hatch"]["build"]["exclude"] == [
        "/docs", "/docs-site", "/mkdocs.yml", "/mkdocs.zh.yml"]


def test_ci_covers_only_supported_browser_helper_with_minimal_permissions() -> None:
    workflow = (ROOT / ".github/workflows/test.yml").read_text(encoding="utf-8")
    assert "permissions:\n  contents: read" in workflow
    assert "tests/node/test-ieee-playwright.mjs" in workflow
    assert "test-sciencedirect-playwright" not in workflow


def test_sciencedirect_manual_handoff_contract_is_explicit() -> None:
    public_contract = "\n".join(
        (ROOT / relative).read_text(encoding="utf-8")
        for relative in (
            "skills/acquire-research-papers/SKILL.md",
            "skills/acquire-research-papers/references/source-policies.md",
            "README.md",
            "README.zh-CN.md",
            # The READMEs summarize; the documentation site holds the handoff steps.
            "docs-site/en/manual-downloads.md",
            "docs-site/zh/manual-downloads.md",
        )
    )
    for required in (
        "manual-fetch",
        "manual_publisher_download",
        "publisher's raw BibTeX",
        "正常 Chrome",
        "Cookie",
    ):
        assert required in public_contract
    for forbidden in (
        "setup-sciencedirect-secret.ps1",
        "sciencedirect-playwright.mjs",
    ):
        assert forbidden not in public_contract


def test_retired_sciencedirect_website_automation_is_not_distributed() -> None:
    obsolete = (
        "scripts/sciencedirect-playwright.mjs",
        "scripts/setup-sciencedirect-secret.ps1",
        "scripts/read-sciencedirect-credential.ps1",
        "src/acquire_research_papers/acquisition/adapters/sciencedirect_bridge.py",
        "tests/node/test-sciencedirect-playwright.mjs",
        "tests/unit/test_sciencedirect_bridge.py",
    )
    assert all(not (ROOT / relative).exists() for relative in obsolete)


def test_repository_contains_no_built_in_institution_identity() -> None:
    public_and_runtime_files = [
        ROOT / "README.md",
        ROOT / "README.zh-CN.md",
        ROOT / "SECURITY.md",
        ROOT / "skills/acquire-research-papers/SKILL.md",
        *(ROOT / "skills/acquire-research-papers/references").glob("*.md"),
        *(ROOT / "scripts").glob("*.ps1"),
        ROOT / "scripts" / "ieee-playwright.mjs",
    ]
    forbidden = (
        "Guangxi " + "University",
        "广西" + "大学",
        "idp." + "gxu.edu.cn",
        "ieee_" + "gxu",
        "South China Agricultural " + "University",
        "华南" + "农业大学",
        "scau." + "edu.cn",
    )
    offenders = {
        path.relative_to(ROOT).as_posix(): token
        for path in public_and_runtime_files
        for token in forbidden
        if token.casefold() in path.read_text(encoding="utf-8").casefold()
    }
    assert not offenders


def test_ieee_policy_covers_direct_pdf_frames_and_retryable_timeouts() -> None:
    policy = (ROOT / "skills/acquire-research-papers/references/source-policies.md").read_text(encoding="utf-8")

    for required in (
        "direct `.pdf` iframe",
        "exact `ieeexplore.ieee.org` hostname",
        "retryable",
        "query values",
    ):
        assert required in policy


def test_release_version_is_synchronized_at_0_17_1() -> None:
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    package_init = (ROOT / "src/acquire_research_papers/__init__.py").read_text(
        encoding="utf-8"
    )
    assert project["project"]["version"] == "0.17.1"
    assert '__version__ = "0.17.1"' in package_init


def test_skill_documents_evidence_review_before_selection_and_acquisition() -> None:
    skill = (ROOT / "skills/acquire-research-papers/SKILL.md").read_text(encoding="utf-8")
    corpus_reference = (ROOT / "skills/acquire-research-papers/references/corpus-mode.md").read_text(encoding="utf-8")
    public_readme = (ROOT / "README.md").read_text(encoding="utf-8")
    combined = "\n".join((skill, corpus_reference, public_readme))

    for required in (
        "evidence-packets.jsonl",
        "arp review corpus",
        "review-decisions.jsonl",
        "title and abstract",
        "keywords are optional",
        "full text is not required",
        "selection-manifest.json",
    ):
        assert required in combined
    assert "Discovery writes `candidates.jsonl`, `selected-papers.jsonl`" not in skill
    assert "Auto-accept only when" not in corpus_reference


def test_public_docs_explain_task_scoped_optional_first_use() -> None:
    skill = (ROOT / "skills/acquire-research-papers/SKILL.md").read_text(encoding="utf-8")
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    chinese = (ROOT / "README.zh-CN.md").read_text(encoding="utf-8")
    credentials = (ROOT / "skills/acquire-research-papers/references/credentials-and-cache.md").read_text(
        encoding="utf-8"
    )
    combined = "\n".join((skill, readme, chinese, credentials))

    for required in (
        "arp config status",
        "setup-discovery-api-keys.ps1",
        "--progress",
        "Semantic Scholar",
        "OpenAlex",
        "Elsevier",
        "MinerU",
        "IEEE",
        "optional and independent",
        "configure only",
    ):
        assert required in combined


def test_public_docs_define_safe_ieee_institution_adaptation() -> None:
    combined = "\n".join(
        (ROOT / relative).read_text(encoding="utf-8")
        for relative in (
            "skills/acquire-research-papers/SKILL.md",
            "README.md",
            "README.zh-CN.md",
            "skills/acquire-research-papers/references/credentials-and-cache.md",
        )
    )
    for required in (
        "visible browser",
        "sanitized stage and hostname",
        "institution profile first",
        "new generic page shape",
        "regression test",
    ):
        assert required in combined
