"""Tests für den lokalen `codex review`-Wrapper und die `pr_link.py`-Evidenz-Übernahme."""

from __future__ import annotations

import json
import stat
import subprocess
from pathlib import Path

import pytest

import local_review as lr
import pr_link as pl


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(["git", *args], cwd=repo, capture_output=True, text=True, check=True)
    return proc.stdout.strip()


def _make_stub_codex(
    tmp_path: Path,
    *,
    logged_in: bool = True,
    review_stdout: str = "Keine Findings im Diff.",
    review_stderr: str = "",
    review_exit: int = 0,
) -> tuple[Path, Path]:
    log_file = tmp_path / "codex_calls.log"
    stdout_file = tmp_path / "codex_stdout.txt"
    stderr_file = tmp_path / "codex_stderr.txt"
    stdout_file.write_text(review_stdout, encoding="utf-8")
    stderr_file.write_text(review_stderr, encoding="utf-8")
    stub = tmp_path / "codex-stub"
    login_rc = 0 if logged_in else 1
    login_out = "Logged in using ChatGPT" if logged_in else "Not logged in"
    stub.write_text(
        "#!/usr/bin/env bash\n"
        f'printf "%s\\n" "$*" >> "{log_file}"\n'
        'if [[ "$1" == "login" && "$2" == "status" ]]; then\n'
        f'  printf "%s\\n" "{login_out}"\n'
        f"  exit {login_rc}\n"
        "fi\n"
        f'cat "{stdout_file}"\n'
        f'cat "{stderr_file}" >&2\n'
        f"exit {review_exit}\n",
        encoding="utf-8",
    )
    stub.chmod(stub.stat().st_mode | stat.S_IXUSR)
    return stub, log_file


@pytest.fixture
def feature_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    (repo / "docs").mkdir(parents=True)
    (repo / "docs" / "readme.md").write_text("# Base\n", encoding="utf-8")
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.email", "ci@example.invalid")
    _git(repo, "config", "user.name", "CI Test")
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "base")
    _git(repo, "remote", "add", "origin", "git@github.com:data-koep/data-platform-iac.git")
    _git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
    _git(repo, "checkout", "-qb", "feat/codex-local-review")
    (repo / "docs" / "notes.md").write_text("Lokales Review getestet.\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "add notes")
    return repo


def test_build_codex_review_cmd_modes() -> None:
    assert lr.build_codex_review_cmd() == [
        "codex",
        "review",
        "-c",
        'sandbox_mode="read-only"',
        "--base",
        "origin/main",
    ]
    assert lr.build_codex_review_cmd(base_ref="main", model="gpt-5.4") == [
        "codex",
        "review",
        "-c",
        'sandbox_mode="read-only"',
        "-c",
        'model="gpt-5.4"',
        "-c",
        'review_model="gpt-5.4"',
        "--base",
        "main",
    ]
    assert lr.build_codex_review_cmd(commit="abc1234") == [
        "codex",
        "review",
        "-c",
        'sandbox_mode="read-only"',
        "--commit",
        "abc1234",
    ]


def test_summarize_review_output_extracts_clean_and_finding_summaries() -> None:
    assert "keine Findings" in lr.summarize_review_output("Nach Prüfung: keine Findings.")
    assert "keine Findings" in lr.summarize_review_output("I didn't find any issues.")

    findings = (
        "OpenAI Codex v0.114.0\n"
        "workdir: /repo\n"
        "---\n"
        "- **Blocker:** ansible/roles/inkasso/tasks/main.yml:45 chown schlägt fehl\n"
        "- **Risiko:** scripts/local_review.py:120 fehlender Dirty-Check\n"
    )
    summary = lr.summarize_review_output(findings)
    assert "BLOCKER=1" in summary
    assert "RISIKO=1" in summary
    assert "chown schlägt fehl" in summary

    # Regressionstest (P1): „no issues“-Phrase zusammen mit `[P1]`-Finding darf NIE clean melden!
    mixed_with_codex_priority = (
        "There are no issues with the tests, but deployment may fail.\n\n"
        "Full review comments:\n\n"
        "- [P1] Keep the guard — /repo/a.yml:3-4\n"
        "  **Blocker:** Deployment can fail.\n"
    )
    mixed_summary = lr.summarize_review_output(mixed_with_codex_priority)
    assert "0 Blocker" not in mixed_summary
    assert "P1=1" in mixed_summary
    assert "BLOCKER=1" in mixed_summary

    # Regressionstest (P2): Caveat ohne Tag darf ebenfalls NICHT zu `0 Blocker/Risiken` werden
    caveat_only = "No issues with the tests, but deployment always fails."
    caveat_summary = lr.summarize_review_output(caveat_only)
    assert "0 Blocker" not in caveat_summary
    assert "deployment always fails" in caveat_summary

    # Regressionstest (P2): Zweizeiler mit sauberer erster Zeile + Caveat muss Caveat bewahren
    two_line_caveat = "No issues found.\nHowever, the upgrade path was not reviewed."
    two_line_summary = lr.summarize_review_output(two_line_caveat)
    assert "0 Blocker" not in two_line_summary
    assert "upgrade path was not reviewed" in two_line_summary


def test_local_review_rejects_when_codex_not_logged_in_negative(
    tmp_path: Path,
    feature_repo: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    stub, _ = _make_stub_codex(tmp_path, logged_in=False)
    monkeypatch.chdir(feature_repo)

    rc = lr.main(["--codex-bin", str(stub)])
    assert rc == 2
    assert "codex login" in capsys.readouterr().err
    assert not (feature_repo / ".git" / lr.REVIEW_STATE_FILENAME).exists()


def test_local_review_and_pr_link_end_to_end_and_stale_guards(
    tmp_path: Path,
    feature_repo: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    stub, log_file = _make_stub_codex(
        tmp_path,
        logged_in=True,
        review_stdout="Alles geprüft – keine Findings im Diff.",
        review_stderr="OpenAI Codex v0.114.0\nmodel: gpt-5.4-codex\n",
    )
    monkeypatch.chdir(feature_repo)
    head_sha = _git(feature_repo, "rev-parse", "HEAD")
    merge_base_sha = _git(feature_repo, "merge-base", "origin/main", "HEAD")

    # 1. Sauberer --base-Lauf nutzt .env-freien Snapshot, filtert Export-Secrets & ignoriert GIT_DIR
    (feature_repo / ".gitignore").write_text(".env\n", encoding="utf-8")
    _git(feature_repo, "add", ".gitignore")
    _git(feature_repo, "commit", "-qm", "ignore .env")
    (feature_repo / ".env").write_text("DEMO_PLACEHOLDER=1\n", encoding="utf-8")
    head_sha = _git(feature_repo, "rev-parse", "HEAD")
    merge_base_sha = _git(feature_repo, "merge-base", "origin/main", "HEAD")

    # Stub prüft: kein `.env` im Snapshot, keine exportierten Deployment-Secrets, kein `GIT_DIR`
    env_check_stub = tmp_path / "codex-env-check"
    env_check_stub.write_text(
        "#!/usr/bin/env bash\n"
        f'printf "%s\\n" "$*" >> "{log_file}"\n'
        'if [[ "$1" == "login" && "$2" == "status" ]]; then\n'
        '  printf "Logged in using ChatGPT\\n"\n'
        "  exit 0\n"
        "fi\n"
        "if [[ -e .env ]]; then\n"
        '  printf "LEAKED_ENV_IN_SNAPSHOT\\n" >&2\n'
        "  exit 99\n"
        "fi\n"
        'if [[ -n "${INKASSO_ADMIN_PASSWORD:-}" || -n "${GIT_DIR:-}" ]]; then\n'
        '  printf "LEAKED_ENV_VAR\\n" >&2\n'
        "  exit 98\n"
        "fi\n"
        'printf "Alles geprüft – keine Findings im Diff.\\n"\n'
        'printf "OpenAI Codex v0.114.0\\nmodel: gpt-5.4-codex\\n" >&2\n',
        encoding="utf-8",
    )
    env_check_stub.chmod(env_check_stub.stat().st_mode | stat.S_IXUSR)

    # Relativer `--codex-bin`-Pfad + gesetztes `GIT_DIR` + exportiertes Dummy-Secret
    monkeypatch.setenv("GIT_DIR", str(feature_repo / ".git"))
    monkeypatch.setenv("INKASSO_ADMIN_PASSWORD", "test_synthetic_exported_secret_1234")
    rel_codex_bin = "../codex-env-check"
    rc = lr.main(["--codex-bin", rel_codex_bin])
    monkeypatch.delenv("GIT_DIR", raising=False)
    monkeypatch.delenv("INKASSO_ADMIN_PASSWORD", raising=False)
    assert rc == 0
    capsys.readouterr()

    # Quell-Repo Remote & HEAD dürfen durch GIT_DIR nicht mutiert worden sein
    assert (
        _git(feature_repo, "remote", "get-url", "origin")
        == "git@github.com:data-koep/data-platform-iac.git"
    )
    assert _git(feature_repo, "rev-parse", "HEAD") == head_sha

    state_file = feature_repo / ".git" / lr.REVIEW_STATE_FILENAME
    assert state_file.is_file()
    state = json.loads(state_file.read_text(encoding="utf-8"))
    assert state["head_sha"] == head_sha
    assert state["merge_base_sha"] == merge_base_sha
    assert state["model"] == "gpt-5.4-codex"
    assert state["clean_tree"] is True
    assert state["scope"] == "base:origin/main"
    assert 'review -c sandbox_mode="read-only" --base review-base' in log_file.read_text(
        encoding="utf-8"
    )

    rc_pr = pl.main(
        [
            "--title",
            "chore: local review",
            "--summary",
            "Test",
            "--verification",
            "pytest -> 100 passed",
            "--print-body",
        ]
    )
    assert rc_pr == 0
    body = capsys.readouterr().out
    assert f"Codex CLI lokal (`{head_sha[:8]}`, `base:origin/main`, `gpt-5.4-codex`)" in body
    assert "keine Findings" in body

    # 1a. Compare-URL ohne verifizierbares Remote-Ref darf lokale Evidenz NICHT einbetten
    monkeypatch.setattr(pl, "_query_remote_ref_sha", lambda _ref, *, cwd=None: None)
    rc_unpushed = pl.main(
        [
            "--title",
            "chore: local review",
            "--summary",
            "Test",
            "--verification",
            "pytest -> 100 passed",
        ]
    )
    assert rc_unpushed == 0
    unpushed_cap = capsys.readouterr()
    assert "Codex+CLI+lokal" not in unpushed_cap.out
    assert "git push" in unpushed_cap.err

    # 1b. Wenn Live-Remote-Base (`main`) vorangeschritten ist -> Warnung statt stiller Übernahme
    monkeypatch.setattr(
        pl,
        "_query_remote_ref_sha",
        lambda ref, *, cwd=None: head_sha if ref == "feat/codex-local-review" else "f" * 40,
    )
    rc_stale_base = pl.main(
        [
            "--title",
            "chore: local review",
            "--summary",
            "Test",
            "--verification",
            "pytest -> 100 passed",
        ]
    )
    assert rc_stale_base == 0
    stale_base_cap = capsys.readouterr()
    assert "Codex+CLI+lokal" not in stale_base_cap.out
    assert "git fetch" in stale_base_cap.err

    # 1c. Wenn Live-Remote-Head UND Live-Remote-Base synchron sind -> Compare-URL bettet Evidenz ein
    base_sha = _git(feature_repo, "rev-parse", "origin/main")
    monkeypatch.setattr(
        pl,
        "_query_remote_ref_sha",
        lambda ref, *, cwd=None: head_sha if ref == "feat/codex-local-review" else base_sha,
    )
    rc_pushed = pl.main(
        [
            "--title",
            "chore: local review",
            "--summary",
            "Test",
            "--verification",
            "pytest -> 100 passed",
        ]
    )
    assert rc_pushed == 0
    pushed_cap = capsys.readouterr()
    assert "Codex+CLI+lokal" in pushed_cap.out
    assert pushed_cap.err == ""

    # 1d. Regressionstest (P2): Issue-Closing-Keywords (lokal + owner/repo#N) werden neutralisiert
    raw_ref_text = "Fix Closes #17, fixes: #3 und resolves data-koep/data-platform-iac#42"
    sanitized = pl.neutralize_issue_closing_keywords(raw_ref_text)
    assert "Closes #17" not in sanitized
    assert "fixes: #3" not in sanitized
    assert "data-koep/data-platform-iac#42" not in sanitized

    # 1e. Regressionstest (P2): Leerer Codex-Output (Exit 0) darf kein Evidenz-State schreiben
    empty_dir = tmp_path / "empty_codex"
    empty_dir.mkdir()
    empty_stub, _ = _make_stub_codex(empty_dir, logged_in=True, review_stdout="", review_stderr="")
    state_file.unlink()
    rc_empty = lr.main(["--codex-bin", str(empty_stub)])
    assert rc_empty == 1
    assert "keine Ausgabe" in capsys.readouterr().err
    assert not state_file.exists()
    # Stelle State für nachfolgende Stale-Tests wieder her
    assert lr.main(["--codex-bin", rel_codex_bin]) == 0
    capsys.readouterr()

    # 1b. Regressionstest (P2): Abweichende Merge-Base (z. B. lokales main != origin/main)
    evidence_bad_mb, warning_bad_mb = pl.load_local_review_evidence(
        feature_repo / ".git",
        head_sha=head_sha,
        base_branch="main",
        expected_merge_base="deadbeef" * 5,
    )
    assert evidence_bad_mb is None
    assert warning_bad_mb is not None and "Merge-Base" in warning_bad_mb

    # 2. Negativtest: Neuer Commit macht gespeichertes Review stale -> pr_link darf es NICHT nutzen
    (feature_repo / "docs" / "notes.md").write_text("Nachtrag.\n", encoding="utf-8")
    _git(feature_repo, "add", ".")
    _git(feature_repo, "commit", "-qm", "second commit")
    rc_stale = pl.main(
        [
            "--title",
            "chore: local review",
            "--summary",
            "Test",
            "--verification",
            "pytest -> 100 passed",
            "--print-body",
        ]
    )
    assert rc_stale == 0
    stale_cap = capsys.readouterr()
    assert "Codex CLI lokal" not in stale_cap.out
    assert "nicht automatisch übernommen" in stale_cap.err

    # 3. Negativtest: --commit-Scope reicht nicht als Voll-Branch-Evidenz für pr_link
    rc_commit = lr.main(["--codex-bin", str(stub), "--commit", "HEAD"])
    assert rc_commit == 0
    capsys.readouterr()
    rc_after_commit = pl.main(
        [
            "--title",
            "chore: local review",
            "--summary",
            "Test",
            "--verification",
            "pytest -> 100 passed",
            "--print-body",
        ]
    )
    assert rc_after_commit == 0
    commit_cap = capsys.readouterr()
    assert "Codex CLI lokal" not in commit_cap.out
    assert "Scope `commit:" in commit_cap.err

    # 4. Negativtest: Dirty Working Tree verhindert Auto-Übernahme in pr_link
    (feature_repo / "docs" / "dirty.md").write_text("untracked\n", encoding="utf-8")
    rc_dirty = lr.main(["--codex-bin", str(stub)])
    assert rc_dirty == 0
    dirty_err = capsys.readouterr().err
    assert "dirty" in dirty_err.lower()

    evidence, warning = pl.load_local_review_evidence(
        feature_repo / ".git",
        head_sha=_git(feature_repo, "rev-parse", "HEAD"),
        base_branch="main",
    )
    assert evidence is None
    assert warning is not None and "dirty" in warning.lower()

    # 5. Negativtest (P3): Ungültige UTF-8-Bytes in `.git/local-review.json` crashen pr_link nicht
    (feature_repo / ".git" / lr.REVIEW_STATE_FILENAME).write_bytes(b"\xff\xfe\x00invalid")
    bad_utf8_ev, bad_utf8_warn = pl.load_local_review_evidence(
        feature_repo / ".git",
        head_sha=_git(feature_repo, "rev-parse", "HEAD"),
        base_branch="main",
    )
    assert bad_utf8_ev is None
    assert bad_utf8_warn is not None and "unlesbar" in bad_utf8_warn.lower()


@pytest.mark.parametrize("bedrock", [False, True])
def test_ergo(feature_repo: Path, monkeypatch: pytest.MonkeyPatch, bedrock: bool) -> None:
    import io
    from unittest.mock import Mock

    monkeypatch.chdir(feature_repo)
    for name in (
        "ERGO_API_BASE",
        "LITELLM_API_BASE",
        "ERGO_API_KEY",
        "LITELLM_API_KEY",
        "AWS_BEARER_TOKEN_BEDROCK",
        "AWS_REGION",
        "AWS_PROFILE",
    ):
        monkeypatch.delenv(name, raising=False)
    (feature_repo / "AGENTS.md").write_text("Review rules")
    _git(feature_repo, "add", "AGENTS.md")
    _git(feature_repo, "commit", "-qm", "rules")
    opener = Mock()
    monkeypatch.setattr(lr, "build_opener", lambda handler: opener)
    args = ["--backend", "ergo"]
    state = feature_repo / ".git/local-review.json"
    assert lr.main(args) == 2 and not state.exists()
    dummy = "dummy-review-value"
    verdict = "- [P2] docs/notes.md:1 Fehler"
    answer: dict[str, object]
    if bedrock:
        monkeypatch.setenv("AWS_BEARER_TOKEN_BEDROCK", dummy)
        answer = {
            "output": {
                "message": {
                    "content": [
                        {"reasoningContent": {"redactedContent": "opaque"}},
                        {"text": verdict},
                    ]
                }
            }
        }
        model = "global.amazon.ergo-1.0"
    else:
        monkeypatch.setenv("ERGO_API_KEY", dummy)
        monkeypatch.setenv("ERGO_API_BASE", "http://example.org")
        assert lr.main(args) == 2 and not state.exists()
        monkeypatch.setenv("ERGO_API_BASE", "http://localhost:9000/v1")
        answer = {"choices": [{"message": {"content": verdict}}], "model": "actual"}
        model = "actual"
    monkeypatch.setenv("GIT_DIR", str(feature_repo / ".git"))
    opener.open.assert_not_called()
    opener.open.return_value = io.BytesIO(b"{}")
    assert lr.main(args) == 2 and not state.exists()
    opener.open.return_value = io.BytesIO(json.dumps(answer).encode())
    assert lr.main(args) == 0
    req = opener.open.call_args.args[0]
    assert req.get_header("Authorization") == f"Bearer {dummy}"
    assert dummy not in req.full_url and dummy not in state.read_text()
    assert b"UNTRUSTED DATA" in req.data and b"docs/notes.md" in req.data
    assert req.full_url.endswith("/converse" if bedrock else "/v1/chat/completions")
    data = json.loads(state.read_text())
    assert data["model"] == model and data["finding_counts"] == {"P2": 1}
    line, _ = pl.load_local_review_evidence(
        state.parent, head_sha=data["head_sha"], base_branch="main"
    )
    assert line and "Ergo" in line
    (feature_repo / "uv.lock").write_text("changed")
    _git(feature_repo, "add", "uv.lock")
    _git(feature_repo, "commit", "-qm", "lock")
    opener.open.return_value = io.BytesIO(json.dumps(answer).encode())
    assert lr.main(args) == 0
    line, note = pl.load_local_review_evidence(
        state.parent, head_sha=_git(feature_repo, "rev-parse", "HEAD"), base_branch="main"
    )
    assert not line and note and "uv.lock" in note
    opener.open.return_value = io.BytesIO(json.dumps(answer).encode())
    assert lr.main([*args, "--commit", "HEAD^"]) == 0
    assert b"diff --git a/AGENTS.md" in opener.open.call_args.args[0].data
    monkeypatch.setattr(lr, "_git_stdout", lambda *a, **kw: "a" * 180001)
    with pytest.raises(ValueError, match="Diff"):
        lr.run_ergo_review(feature_repo, base_mode=True, model=None)


def test_ergo_aws_profile_cost_overview_and_ticket_price_tag(
    tmp_path: Path,
    feature_repo: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.chdir(feature_repo)
    for name in (
        "ERGO_API_BASE",
        "LITELLM_API_BASE",
        "ERGO_API_KEY",
        "LITELLM_API_KEY",
        "AWS_BEARER_TOKEN_BEDROCK",
        "AWS_REGION",
        "AWS_PROFILE",
    ):
        monkeypatch.delenv(name, raising=False)
    (feature_repo / "AGENTS.md").write_text("Review rules\n", encoding="utf-8")
    _git(feature_repo, "add", "AGENTS.md")
    _git(feature_repo, "commit", "-qm", "rules")

    captured_req = tmp_path / "captured_req.json"
    aws_stub = tmp_path / "aws-stub"
    aws_stub.write_text(
        "#!/usr/bin/env python3\n"
        "import json, os, pathlib, sys\n"
        'if os.environ.get("INKASSO_ADMIN_PASSWORD") or os.environ.get("GIT_DIR"):\n'
        '    sys.stderr.write("LEAKED_ENV\\n")\n'
        "    sys.exit(98)\n"
        'if sys.argv[1:3] == ["freetier", "get-account-plan-state"]:\n'
        "    print(json.dumps({\n"
        '        "accountPlanType": "FREE",\n'
        '        "accountPlanStatus": "ACTIVE",\n'
        '        "accountPlanRemainingCredits": {"amount": 99.5, "unit": "USD"},\n'
        '        "accountPlanExpirationDate": "2027-06-13T00:00:00+00:00",\n'
        "    }))\n"
        "    sys.exit(0)\n"
        'if sys.argv[1:3] == ["bedrock-runtime", "converse"]:\n'
        '    assert "--cli-read-timeout" in sys.argv\n'
        '    idx = sys.argv.index("--cli-input-json")\n'
        '    src = sys.argv[idx + 1].removeprefix("file://")\n'
        f'    pathlib.Path("{captured_req}").write_text(pathlib.Path(src).read_text())\n'
        "    print(json.dumps({\n"
        '        "output": {"message": {"content": [\n'
        '            {"reasoningContent": {"redactedContent": "r"}},\n'
        '            {"text": "Keine Findings im Diff."},\n'
        "        ]}},\n"
        '        "stopReason": "end_turn",\n'
        '        "usage": {\n'
        '            "inputTokens": 2000,\n'
        '            "outputTokens": 1000,\n'
        '            "cacheReadInputTokens": 0,\n'
        '            "cacheWriteInputTokens": 4000,\n'
        "        },\n"
        "    }))\n"
        "    sys.exit(0)\n"
        "sys.exit(1)\n",
        encoding="utf-8",
    )
    aws_stub.chmod(aws_stub.stat().st_mode | stat.S_IXUSR)

    # Negativtests: ungültiges Profil / ungültige Issue-Nummer werden abgewiesen
    assert lr.main(["--backend", "ergo", "--aws-profile=--bad", "--aws-bin", str(aws_stub)]) == 2
    assert (
        lr.main(["--backend", "ergo", "--aws-profile", "bad/prof", "--aws-bin", str(aws_stub)]) == 2
    )
    assert lr.main(["--cost", "--issue", "abc"]) == 2
    capsys.readouterr()

    monkeypatch.setenv("INKASSO_ADMIN_PASSWORD", "test_synthetic_secret_999")
    monkeypatch.setenv("GIT_DIR", str(feature_repo / ".git"))
    rc1 = lr.main(
        [
            "--backend",
            "ergo",
            "--aws-profile",
            "homelab",
            "--aws-bin",
            str(aws_stub),
            "--issue",
            "#42",
        ]
    )
    monkeypatch.delenv("INKASSO_ADMIN_PASSWORD", raising=False)
    monkeypatch.delenv("GIT_DIR", raising=False)
    assert rc1 == 0
    cap1 = capsys.readouterr()
    assert "Keine Findings im Diff." in cap1.out
    # 2000 * $1/1M + 4000 * $1.25/1M + 1000 * $3/1M = $0.0100; total input = 6.0k
    assert "$0.0100" in cap1.err
    assert "6.0k in / 1.0k out" in cap1.err
    assert "AWS Guthaben: $99.50 USD" in cap1.err

    req_data = json.loads(captured_req.read_text(encoding="utf-8"))
    assert req_data["modelId"] == "global.amazon.ergo-1.0"
    assert "UNTRUSTED DATA" in req_data["messages"][0]["content"][0]["text"]

    # Zweite Review-Runde summiert Ticket #42 auf $0.0100 (2x)
    rc2 = lr.main(
        [
            "--backend",
            "ergo",
            "--aws-profile",
            "homelab",
            "--aws-bin",
            str(aws_stub),
            "--issue",
            "42",
        ]
    )
    assert rc2 == 0
    capsys.readouterr()

    rc_cost = lr.main(
        ["--cost", "--issue", "42", "--aws-profile", "homelab", "--aws-bin", str(aws_stub)]
    )
    assert rc_cost == 0
    cost_out = capsys.readouterr().out
    assert "AWS Guthaben (homelab, FREE): $99.50 USD, gültig bis 2027-06-13" in cost_out
    assert "Letztes Review: $0.0100" in cost_out
    assert "Preistag:       Review-Kosten #42: $0.0200 (2x global.amazon.ergo-1.0" in cost_out

    rc_pr = pl.main(
        [
            "--title",
            "chore: ergo cost",
            "--summary",
            "Test",
            "--verification",
            "pytest -> ok",
            "--issue",
            "42",
            "--print-body",
        ]
    )
    assert rc_pr == 0
    body = capsys.readouterr().out
    assert "`$0.0100`, Ticket #42 `$0.0200` (2x)" in body

    # Unbepreistes Modell darf kein falsches `$0.0000` im Preistag ausgeben
    unpriced = lr.summarize_cost_entries(
        [{"issue": "99", "model": "custom-model", "input_tokens": 500, "output_tokens": 100}]
    )
    assert "unbekannt" in lr.format_price_tag(unpriced, issue="99")


def test_worktree_isolates_review_state_and_shares_cost_ledger(
    feature_repo: Path, tmp_path: Path
) -> None:
    wt_dir = tmp_path / "wt-parallel"
    _git(feature_repo, "worktree", "add", "-b", "feat/issue-77-wt", str(wt_dir), "origin/main")
    (wt_dir / "wt_note.py").write_text("X = 1\n", encoding="utf-8")
    _git(wt_dir, "add", "wt_note.py")
    _git(wt_dir, "commit", "-qm", "worktree change")

    wt_root, wt_git_dir, wt_branch, wt_head, wt_clean = lr.resolve_git_context(cwd=wt_dir)
    common_dir = lr.resolve_git_common_dir(wt_root)
    assert wt_clean is True
    assert wt_branch == "feat/issue-77-wt"
    assert common_dir == (feature_repo / ".git").resolve()
    assert wt_git_dir != common_dir

    # Kosten-Ledger liegt im gemeinsamen .git, Review-State isoliert im Worktree-git-dir
    lr.append_cost_entry(
        common_dir,
        {"issue": "77", "branch": "feat/issue-77-other", "cost_usd": 0.01},
    )
    lr.append_cost_entry(
        common_dir,
        {"issue": "77", "branch": wt_branch, "cost_usd": 0.015},
    )
    merge_base = _git(wt_dir, "merge-base", "origin/main", "HEAD")
    lr.write_review_state(
        wt_git_dir,
        {
            "backend": "ergo",
            "tool": "ergo-api",
            "head_sha": wt_head,
            "merge_base_sha": merge_base,
            "branch": wt_branch,
            "issue": "77",
            "scope": "base:origin/main",
            "base_ref": "origin/main",
            "clean_tree": True,
            "model": "global.amazon.ergo-1.0",
            "usage": {"cost_usd": 0.015, "input_tokens": 1000, "output_tokens": 200},
            "summary": "Keine Findings",
        },
    )

    assert not (feature_repo / ".git" / lr.REVIEW_STATE_FILENAME).exists()
    line, note = pl._try_load_repo_local_review("main", issue="77", cwd=str(wt_dir))
    assert note is None
    assert line is not None
    assert "`$0.0150`, Ticket #77 `$0.0250` (2x)" in line
