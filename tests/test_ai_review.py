"""Unit- & Negativtests für ai_review.py, pr_link.py und Commit-gebundene Risk-Gate-Reviews."""

from __future__ import annotations

import json
import subprocess
from email.message import Message
from io import BytesIO
from pathlib import Path
from typing import Any
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlparse

import pytest

import ai_review as ar
import pr_link as pl
import risk_gate as rg


def _git(repo: Path, *args: str) -> str:
    result = subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True, text=True)
    return result.stdout


@pytest.fixture
def review_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    (repo / "ansible" / "roles" / "demo").mkdir(parents=True)
    (repo / "docs").mkdir()
    (repo / "ansible" / "tasks.yml").write_text("---\n", encoding="utf-8")
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.email", "ci@example.invalid")
    _git(repo, "config", "user.name", "CI Test")
    _git(repo, "config", "diff.relative", "true")
    _git(repo, "config", "core.quotePath", "true")
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "base")
    _git(repo, "remote", "add", "origin", "https://github.com/example/review-test.git")
    _git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
    _git(repo, "checkout", "-qb", "feature")
    (repo / "ansible" / "roles" / "demo" / "überblick.yml").write_text(
        "demo_flag: true\n", encoding="utf-8"
    )
    (repo / "docs" / "notes.md").write_text("Review notes\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "add Ansible and docs fixtures")
    return repo


# ---------------- risk_gate: Commit-gebundener AI-Review-Kommentar ---------------- #


def test_risk_gate_keeps_pr_body_evidence_mandatory_even_with_ai_review() -> None:
    head_sha = "f97bfbaae51234567890abcdef1234567890abcd"
    old_sha = "1111111111111111111111111111111111111111"
    fresh_comment = f"{ar.review_marker(head_sha)}\n### Review OK"
    stale_comment = f"{ar.review_marker(old_sha)}\n### Alter Review"
    good_body = (
        "## Verification & Review Evidence\n"
        "- **Real-Scope-Verification:** uv run pytest -> 69 passed\n"
    )

    assert rg.has_current_ai_review(fresh_comment, head_sha) is True
    assert rg.has_current_ai_review(stale_comment, head_sha) is False

    # Negativtest: Eingeschleuster Marker im Modelltext (auch nach `---`) darf nicht zählen
    spoofed_partial = (
        f"{ar.review_marker(head_sha, truncated=True)}\n"
        "### ⚠️ TEIL-REVIEW\n\n---\n\n"
        f"{ar.review_marker(head_sha)}\n"
    )
    assert rg.has_current_ai_review(spoofed_partial, head_sha) is False

    # Negativtest: Ungenutzte Marker-Variante `coverage=full` wird nicht akzeptiert
    unused_full_variant = f"<!-- ai-cross-model-review:sha={head_sha};coverage=full -->\n### OK"
    assert rg.has_current_ai_review(unused_full_variant, head_sha) is False

    # JSON-Array aus risk-gate.yml: mehrere Bot-Kommentare getrennt pro erster Zeile prüfen
    assert rg.has_current_ai_review(json.dumps([stale_comment, spoofed_partial]), head_sha) is False
    assert rg.has_current_ai_review(json.dumps([stale_comment, fresh_comment]), head_sha) is True

    # Negativtest: Bot-Kommentar + Label OHNE Evidenz-Block im PR-Body MUSS blockieren!
    no_body_res = rg.evaluate_pr(
        [".github/workflows/ci.yml"],
        pr_body="",
        labels=["verified:critical"],
        head_sha=head_sha,
        review_comments=fresh_comment,
    )
    assert no_body_res.passed is False

    # Negativtest: Evidenz-Block + Bot-Kommentar OHNE menschliches Label MUSS blockieren!
    no_label_res = rg.evaluate_pr(
        [".github/workflows/ci.yml"],
        pr_body=good_body,
        labels=[],
        head_sha=head_sha,
        review_comments=fresh_comment,
    )
    assert no_label_res.passed is False

    # Positivtest: Evidenz-Block + menschliches Label (+ aktuelles Bot-Review) -> PASS
    ok_res = rg.evaluate_pr(
        [".github/workflows/ci.yml"],
        pr_body=good_body,
        labels=["verified:critical"],
        head_sha=head_sha,
        review_comments=fresh_comment,
    )
    assert ok_res.passed is True
    assert "Bot-AI-Review" in ok_res.reasons[0]


# ---------------- ai_review.py ---------------- #


def test_ai_review_skips_low_and_standard_without_api_call(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    out_file = tmp_path / "comment.md"
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)

    rc = ar.main(
        [
            "--base-ref",
            "main",
            "--head-sha",
            "abcdef123456",
            "--output-file",
            str(out_file),
            "--files",
            "docs/learning-log.md",
        ]
    )
    assert rc == 0
    assert not out_file.exists()


def test_ai_review_writes_setup_hint_when_api_key_missing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    out_file = tmp_path / "comment.md"
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)

    rc = ar.main(
        [
            "--base-ref",
            "main",
            "--head-sha",
            "abcdef123456",
            "--output-file",
            str(out_file),
            "--files",
            ".github/workflows/ci.yml",
        ]
    )
    assert rc == 0
    content = out_file.read_text(encoding="utf-8")
    assert "GEMINI_API_KEY" in content
    assert "verified:critical" in content
    # Setup-Hinweis darf NICHT den Commit-gebundenen SHA-Marker tragen!
    assert not rg.has_current_ai_review(content, "abcdef123456")


def test_ai_review_generates_commit_bound_comment_with_mocked_gemini(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    out_file = tmp_path / "comment.md"
    head_sha = "abcdef1234567890"
    monkeypatch.setenv("GEMINI_API_KEY", "test_dummy_key_not_a_secret")
    monkeypatch.setenv("GEMINI_REVIEW_MODEL", "gemini-4-hydrogen")
    monkeypatch.setattr(ar, "collect_filtered_diff", lambda _base: ("+print('ok')", False))

    captured: dict[str, Any] = {}

    def fake_call(*, api_key: str, model: str, user_prompt: str, timeout_s: int = 90) -> str:
        captured["model"] = model
        captured["prompt"] = user_prompt
        return "## Standards\nOK\n\n## Spec & Scope\nOK\n\n## Verdict\nCritical/High Findings: 0"

    monkeypatch.setattr(ar, "call_gemini_api", fake_call)

    rc = ar.main(
        [
            "--base-ref",
            "main",
            "--head-sha",
            head_sha,
            "--pr-title",
            "feat: test pr",
            "--output-file",
            str(out_file),
            "--files",
            "dbt/models/fct_akten.sql",
        ]
    )
    assert rc == 0
    assert captured["model"] == "gemini-4-hydrogen"
    assert "UNTRUSTED DATA" in captured["prompt"]
    body = out_file.read_text(encoding="utf-8")
    assert rg.has_current_ai_review(body, head_sha)
    assert "verified:high" in body


@pytest.mark.parametrize(
    "diff_chars, should_abort", [(179_999, False), (180_000, False), (180_001, True)]
)
def test_ai_review_cli_honors_diff_limit(
    review_repo: Path,
    monkeypatch: pytest.MonkeyPatch,
    diff_chars: int,
    should_abort: bool,
) -> None:
    large_file = review_repo / "scripts" / "ci" / "large_fixture.py"
    large_file.parent.mkdir(parents=True)
    fixture_path = large_file.relative_to(review_repo).as_posix()
    _git(review_repo, "config", "core.abbrev", "12")
    large_file.write_text("#\n", encoding="utf-8")
    _git(review_repo, "add", fixture_path)
    diff_args = ["-c", "core.quotepath=false", "diff", "--unified=3"]
    initial_diff = _git(review_repo, *diff_args, "--cached", "main")
    large_file.write_text("#" + "x" * (diff_chars - len(initial_diff)) + "\n", encoding="utf-8")
    _git(review_repo, "add", fixture_path)
    _git(review_repo, "commit", "-qm", "set the boundary fixture diff size")
    assert len(_git(review_repo, *diff_args, "main...HEAD")) == diff_chars

    head_sha = _git(review_repo, "rev-parse", "HEAD").strip()
    out_file = review_repo / "review_comment.md"
    monkeypatch.chdir(review_repo)
    monkeypatch.setenv("GEMINI_API_KEY", "test_dummy_key_not_a_secret")
    monkeypatch.setenv("GEMINI_REVIEW_MODEL", "gemini-4-hydrogen")
    calls: list[str] = []

    def fake_call(*, api_key: str, model: str, user_prompt: str, timeout_s: int = 35) -> str:
        calls.append(user_prompt)
        if should_abort:
            return "## Verdict\nCritical / High Findings: 0\nAlles vollständig abgedeckt."
        return "## Verdict\nCritical/High Findings: 1\n- HIGH: Check the fixture."

    monkeypatch.setattr(ar, "call_gemini_api", fake_call)

    rc = ar.main(
        [
            "--base-ref",
            "main",
            "--head-sha",
            head_sha,
            "--pr-title",
            "feat: large critical pr",
            "--output-file",
            str(out_file),
        ]
    )
    assert rc == 0
    body = out_file.read_text(encoding="utf-8")
    if not should_abort:
        assert len(calls) == 1
        assert "HIGH: Check the fixture." in body
        assert rg.has_current_ai_review(body, head_sha)
        return

    assert "Alles vollständig abgedeckt." not in body
    assert "Critical / High Findings: 0" not in body
    assert calls == []
    assert "TEIL-REVIEW ABGEBROCHEN" in body
    assert "coverage=partial" in body
    assert "Critical/High Findings: UNVOLLSTÄNDIG" in body
    assert "Critical/High Findings: 0" not in body
    # Negativtest: Abgebrochenes Teil-Review darf vom Risk Gate nicht als vollständig zählen
    assert rg.has_current_ai_review(body, head_sha) is False


def test_ai_review_retries_on_503_and_falls_back_to_next_model(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[str] = []
    sleeps: list[float] = []

    def flaky_call(*, api_key: str, model: str, user_prompt: str, timeout_s: int = 90) -> str:
        calls.append(model)
        if model == "gemini-4-hydrogen":
            raise HTTPError(
                url="https://generativelanguage.googleapis.com/v1beta/models/gemini-4-hydrogen",
                code=503,
                msg="Service Unavailable",
                hdrs=Message(),
                fp=BytesIO(b'{"error":{"message":"high demand"}}'),
            )
        return "## Standards\nOK"

    monkeypatch.setattr(ar, "call_gemini_api", flaky_call)
    used_model, text = ar.call_gemini_with_fallback(
        api_key="test_dummy_key",
        models=["gemini-4-hydrogen", "gemini-3.8-flash"],
        user_prompt="prompt",
        retry_delays=(1.0, 2.0),
        sleep_fn=sleeps.append,
    )
    assert used_model == "gemini-3.8-flash"
    assert text == "## Standards\nOK"
    assert calls == [
        "gemini-4-hydrogen",
        "gemini-4-hydrogen",
        "gemini-4-hydrogen",
        "gemini-3.8-flash",
    ]
    assert sleeps == [1.0, 2.0]


def test_ai_review_skips_immediately_on_429_without_sleeping(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[str] = []
    sleeps: list[float] = []

    def quota_call(*, api_key: str, model: str, user_prompt: str, timeout_s: int = 35) -> str:
        calls.append(model)
        if model == "gemini-4-argon":
            raise HTTPError(
                url="https://generativelanguage.googleapis.com/v1beta/models/gemini-4-argon",
                code=429,
                msg="Too Many Requests",
                hdrs=Message(),
                fp=BytesIO(b'{"error":{"message":"quota exceeded"}}'),
            )
        return "## Standards\nOK"

    monkeypatch.setattr(ar, "call_gemini_api", quota_call)
    used_model, _ = ar.call_gemini_with_fallback(
        api_key="test_dummy_key",
        models=["gemini-4-argon", "gemini-3.6-flash"],
        user_prompt="prompt",
        retry_delays=(2.0,),
        sleep_fn=sleeps.append,
    )
    assert used_model == "gemini-3.6-flash"
    assert calls == ["gemini-4-argon", "gemini-3.6-flash"]
    assert sleeps == []


def test_extract_gemini_text_valid_and_invalid() -> None:
    valid = {"candidates": [{"content": {"parts": [{"text": "Teil 1"}, {"text": "Teil 2"}]}}]}
    assert ar.extract_gemini_text(valid) == "Teil 1\n\nTeil 2"

    with pytest.raises(ValueError, match="candidates"):
        ar.extract_gemini_text({})

    with pytest.raises(ValueError, match="parts"):
        ar.extract_gemini_text({"candidates": [{"content": {"parts": []}}]})


# ---------------- pr_link.py ---------------- #


def test_pr_link_parses_remotes_and_builds_prefilled_url() -> None:
    assert (
        pl.parse_github_repo("git@github.com:data-koep/data-platform-iac.git")
        == "data-koep/data-platform-iac"
    )
    assert (
        pl.parse_github_repo("https://github.com/data-koep/data-platform-iac.git")
        == "data-koep/data-platform-iac"
    )
    assert (
        pl.parse_github_repo("https://github.com/data-koep/data.platform.v2.git")
        == "data-koep/data.platform.v2"
    )
    with pytest.raises(ValueError, match="GitHub-Repo"):
        pl.parse_github_repo("https://example.com/local/repo")

    body = pl.build_pr_body(
        issue="1",
        mode="KI-Entwurf",
        summary="Workflow-Split & AI-Reviewer",
        risk_level="CRITICAL",
        verification="uv run pytest -> 85 passed",
    )
    url = pl.build_compare_url(
        repo="data-koep/data-platform-iac",
        base_branch="main",
        head_branch="feat/automate-ci-and-pr-review",
        title="ci: split workflows and add AI reviewer",
        body=body,
    )
    parsed = urlparse(url)
    params = parse_qs(parsed.query)
    assert (
        parsed.path == "/data-koep/data-platform-iac/compare/main...feat/automate-ci-and-pr-review"
    )
    assert params["expand"] == ["1"]
    assert "Refs #1" in params["body"][0]
    assert "Closes #1" not in params["body"][0]
    assert "uv run pytest -> 85 passed" in params["body"][0]
    assert "- [ ] Bei Issue-Abschluss:" in params["body"][0]

    closes_body = pl.build_pr_body(
        issue="1",
        mode="KI-Entwurf",
        summary="Reiner Doku-PR",
        risk_level="LOW",
        verification="pytest ok",
        closes=True,
    )
    assert "Closes #1" in closes_body


def test_pr_link_cli_rejects_closes_on_vm103_deploy_paths_negative(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    def fake_git(args: list[str], *, cwd: str | None = None) -> str:
        if args[:2] == ["remote", "get-url"]:
            return "git@github.com:data-koep/data-platform-iac.git"
        if args[:2] == ["rev-parse", "--abbrev-ref"]:
            return "feat/issue-3-inkasso-pg-schema"
        raise AssertionError(f"Unerwarteter git-Aufruf: {args}")

    monkeypatch.setattr(pl, "_git_stdout", fake_git)

    # Negativtest 1: Kein --files-Bypass-Flag im CLI erlaubt
    with pytest.raises(SystemExit) as bypass_exc:
        pl.main(
            [
                "--title",
                "t",
                "--summary",
                "s",
                "--verification",
                "v",
                "--issue",
                "3",
                "--closes",
                "--files",
            ]
        )
    assert bypass_exc.value.code == 2
    capsys.readouterr()

    # Negativtest 2: --closes bei ansible/ oder stacks/ MUSS vom CLI abgelehnt werden
    monkeypatch.setattr(
        pl,
        "git_changed_files",
        lambda _base, *, cwd=None: ["ansible/roles/inkasso/tasks/main.yml"],
    )
    with pytest.raises(SystemExit) as exc_info:
        pl.main(
            [
                "--title",
                "feat(inkasso): deploy",
                "--summary",
                "VM 103 Rolle",
                "--verification",
                "pytest ok",
                "--issue",
                "3",
                "--closes",
            ]
        )
    assert exc_info.value.code == 2
    assert "--closes" in capsys.readouterr().err

    # Positivtest: --closes bei reiner Doku-Änderung ist zulässig
    monkeypatch.setattr(
        pl,
        "git_changed_files",
        lambda _base, *, cwd=None: ["docs/learning-log.md"],
    )
    rc = pl.main(
        [
            "--title",
            "docs: update",
            "--summary",
            "Reine Doku",
            "--verification",
            "pytest ok",
            "--issue",
            "3",
            "--closes",
        ]
    )
    assert rc == 0
    out_url = capsys.readouterr().out.strip()
    assert "Closes #3" in parse_qs(urlparse(out_url).query)["body"][0]


def test_git_changed_files_and_diff_handle_renames_umlauts_and_diff_relative(
    review_repo: Path,
) -> None:
    _git(review_repo, "mv", "ansible/tasks.yml", "docs/tasks.yml")
    _git(review_repo, "commit", "-qm", "move Ansible file")

    docs_cwd = str(review_repo / "docs")
    changed = pl.git_changed_files("main", cwd=docs_cwd)
    deploy_hits = pl.find_vm103_deploy_paths(changed)
    assert "ansible/tasks.yml" in deploy_hits
    assert "ansible/roles/demo/überblick.yml" in deploy_hits

    # Risk Gate stuft den Umlaut-Ansible-Pfad korrekt als HIGH ein (nicht STANDARD)
    risk_level, _ = rg.classify_paths(rg.git_changed_files("main", cwd=docs_cwd))
    assert risk_level == "HIGH"

    # AI-Reviewer-Diff enthält die Umlaut-Datei vollständig auch bei Aufruf aus Unterordner
    diff_text, truncated = ar.collect_filtered_diff("main", cwd=docs_cwd)
    assert truncated is False
    assert "ansible/roles/demo/überblick.yml" in diff_text
    assert "demo_flag: true" in diff_text


def test_pr_link_cli_rejects_closes_from_subdirectory(
    review_repo: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.chdir(review_repo / "docs")
    with pytest.raises(SystemExit) as exc_info:
        pl.main(
            [
                "--title",
                "Demo",
                "--summary",
                "Ansible",
                "--verification",
                "pytest",
                "--issue",
                "19",
                "--closes",
            ]
        )
    assert exc_info.value.code == 2
    captured = capsys.readouterr()
    assert "ansible/roles/demo/überblick.yml" in captured.err
    assert captured.out == ""


def test_risk_gate_cli_classifies_ansible_path_with_umlaut(
    review_repo: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.chdir(review_repo)
    monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)
    body = review_repo / "evidence.md"
    body.write_text(
        "## Verification & Review Evidence\n\n- Git fixture validated locally.\n", encoding="utf-8"
    )

    rc = rg.main(["--pr-body-file", str(body), "--labels", "verified:high"])

    assert rc == 0
    summary = capsys.readouterr().out
    assert "Risk Gate: `HIGH`" in summary
    assert "ansible/roles/demo/überblick.yml" in summary


def test_ai_review_cli_includes_umlaut_diff_and_retains_concrete_finding(
    review_repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(review_repo)
    monkeypatch.setenv("GEMINI_API_KEY", "test_dummy_key_not_a_secret")
    monkeypatch.setenv("GEMINI_REVIEW_MODEL", "gemini-4-hydrogen")
    finding = "HIGH: Validate demo_flag before applying this role."

    def fake_call(*, api_key: str, model: str, user_prompt: str, timeout_s: int = 35) -> str:
        assert "ansible/roles/demo/überblick.yml" in user_prompt
        assert "+demo_flag: true" in user_prompt
        return f"## Verdict\nCritical/High Findings: 1\n- {finding}"

    monkeypatch.setattr(ar, "call_gemini_api", fake_call)
    head_sha = _git(review_repo, "rev-parse", "HEAD").strip()
    out_file = review_repo / "review.md"

    rc = ar.main(["--base-ref", "main", "--head-sha", head_sha, "--output-file", str(out_file)])

    assert rc == 0
    assert out_file.is_file(), "The HIGH-risk Ansible change must generate an automatic review."
    body = out_file.read_text(encoding="utf-8")
    assert finding in body
    assert rg.has_current_ai_review(body, head_sha)


@pytest.mark.parametrize(
    ("rel_path", "marker_line"),
    [
        ("uv.lock*", "glob_marker: true\n"),
        ("ansible/roles/demo/line\rbreak.yml", "cr_marker: true\n"),
    ],
)
def test_git_paths_with_globs_and_carriage_returns_stay_literal_in_diff(
    review_repo: Path, rel_path: str, marker_line: str
) -> None:
    (review_repo / "uv.lock").write_text("LOCKFILE_EXCLUDED_TOKEN\n", encoding="utf-8")
    target = review_repo / rel_path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(marker_line, encoding="utf-8")
    _git(review_repo, "add", ".")
    _git(review_repo, "commit", "-qm", "add special filename and lockfile")

    changed = rg.git_changed_files("main", cwd=str(review_repo))
    assert rel_path in changed

    diff_text, truncated = ar.collect_filtered_diff("main", cwd=str(review_repo))
    assert truncated is False
    assert marker_line.strip() in diff_text
    assert "LOCKFILE_EXCLUDED_TOKEN" not in diff_text


def test_learning_log_auto_checkbox_and_risk_gate_status_note() -> None:
    assert pl.learning_logs_updated(["docs/learning-log.md", "docs/harness-log.csv"]) is True
    assert pl.learning_logs_updated(["docs/learning-log.md"]) is False

    checked_body = pl.build_pr_body(
        issue="2",
        mode="Pair",
        summary="Test",
        risk_level="LOW",
        verification="pytest ok",
        learning_logged=True,
    )
    assert "- [x] Bei Issue-Abschluss:" in checked_body

    # Risk Gate zeigt Status-Hinweis, blockiert aber nicht bei fehlendem Log
    res_missing = rg.evaluate_pr(["docs/adr/0001-x.md"], "Closes #2", [])
    assert res_missing.passed is True
    assert res_missing.learning_log_note is not None
    assert "noch nicht ergänzt" in res_missing.learning_log_note

    res_present = rg.evaluate_pr(["docs/learning-log.md", "docs/harness-log.csv"], "Closes #2", [])
    assert res_present.passed is True
    assert res_present.learning_log_note is not None
    assert "aktualisiert" in res_present.learning_log_note

    # Eigenständige Harness-/CI-Änderung ohne Closes #n erzeugt ebenfalls einen Hinweis
    res_harness = rg.evaluate_pr(["scripts/ci/risk_gate.py"], "Refs #3", [])
    assert res_harness.learning_log_note is not None
    assert "Harness-/CI-Änderung" in res_harness.learning_log_note
    assert "noch nicht ergänzt" in res_harness.learning_log_note

    # Reine Doku-/Teil-PRs ohne Closes #n und ohne Harness-Pfade bleiben still
    res_partial = rg.evaluate_pr(["docs/adr/0001-x.md"], "Refs #3", [])
    assert res_partial.learning_log_note is None
