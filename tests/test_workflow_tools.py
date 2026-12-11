import io
import json
import os
import subprocess
from pathlib import Path
from unittest.mock import Mock

import fetch_issue
import pytest

import pr_link
import risk_gate


def test_gate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    gate = Path("scripts/gate.sh").resolve()
    repo = tmp_path / "repo"
    repo.mkdir()
    monkeypatch.chdir(repo)

    def git(*args: str) -> None:
        subprocess.run(["git", *args], check=True)

    git("init", "-q", "-b", "main")
    git(
        "-c",
        "user.name=test",
        "-c",
        "user.email=test@example.invalid",
        "commit",
        "-qm",
        "init",
        "--allow-empty",
    )
    git("remote", "add", "origin", "git@github.com:org/repo.git")
    git("update-ref", "refs/remotes/origin/main", "HEAD")
    stub = tmp_path / "uv"
    stub.write_text("#!/bin/sh\nexit 0\n")
    stub.chmod(0o700)
    monkeypatch.setenv("PATH", f"{tmp_path}:{os.environ['PATH']}")
    metrics = tmp_path / "metrics.json"
    metrics.write_text('{"score":0.9,"note":"Closes #11"}')
    cmd = [str(gate), "--metrics-file", str(metrics)]
    passed = subprocess.run(cmd, capture_output=True, text=True, check=True)
    assert passed.stdout.startswith("✓ ruff | mypy | pytest") and passed.stdout.count("\n") == 1
    assert not passed.stderr
    state = Path(".git/gate-evidence.json")
    data = json.loads(state.read_text())
    assert data["clean_tree"] and data["metrics"]["score"] == 0.9
    args = ["--print-body", "--title", "test", "--summary", "scope"]
    assert pr_link.main(args) == 0
    body = capsys.readouterr().out
    assert "Gate-Evidenz" in body and "score=0.9" in body and "Closes #11" not in body
    assert risk_gate.has_filled_evidence(body)
    with monkeypatch.context() as patch:
        patch.setattr(pr_link, "git_changed_files", lambda *a: ["ansible/site.yml"])
        with pytest.raises(SystemExit):
            pr_link.main(args)
    for field in ("clean_tree", "passed", "head_sha", "merge_base_sha", "steps", "metrics"):
        state.write_text(json.dumps({**data, field: False}))
        with pytest.raises(SystemExit):
            pr_link.main(args)
    state.write_text("{")
    with pytest.raises(SystemExit):
        pr_link.main(args)
    assert pr_link.main([*args, "--verification", "manual"]) == 0
    state.write_text(json.dumps(data))
    stub.write_text("#!/bin/sh\nseq 60\nexit 3\n")
    failed = subprocess.run(cmd, capture_output=True, text=True)
    assert failed.returncode == 3 and not failed.stdout and not state.exists()
    header, *tail = failed.stderr.splitlines()
    assert "ruff" in header and tail == list(map(str, range(21, 61)))
    log = Path(header.split("Log: ")[1])
    assert len(log.read_text().splitlines()) == 60
    log.unlink()


def test_fetch_issue(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.setattr("sys.argv", ["fetch_issue.py", "11"])
    issue = {
        "title": "Spike",
        "body": "A\nB",
        "state": "open",
        "labels": [{"name": "inbox"}],
        "html_url": "url",
    }
    request = Mock()
    monkeypatch.setattr(fetch_issue, "urlopen", request)
    cases: list[dict[str, object]] = [{"pull_request": {}}, {"body": "  "}, {"body": None}, {}]
    for changes in cases:
        request.return_value = io.BytesIO(json.dumps({**issue, **changes}).encode())
        assert fetch_issue.main() == int(bool(changes))
    assert "A\nB" in capsys.readouterr().out
    request.side_effect = OSError
    assert fetch_issue.main() == 1


@pytest.mark.parametrize("flag", ["--analytics", "--full"])
def test_optional_gate(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, flag: str) -> None:
    gate = Path("scripts/gate.sh").resolve()
    monkeypatch.chdir(tmp_path)
    for name in ("uv", "shellcheck", "git", "ansible-lint"):
        script = tmp_path / name
        script.write_text("#!/bin/sh\necho .\n")
        script.chmod(0o700)
    tools = tmp_path / "bin"
    tools.mkdir()
    lint = tools / "sqlfluff"
    lint.write_text('#!/bin/sh\ntest -d "$INKASSO_ANALYTICS_ROOT"\n')
    lint.chmod(0o700)
    monkeypatch.setenv("PATH", f"{tmp_path}:{os.environ['PATH']}")
    monkeypatch.setenv("ANALYTICS_VENV", str(tmp_path))
    monkeypatch.delenv("INKASSO_ANALYTICS_ROOT", raising=False)
    monkeypatch.setenv("PG_TEST_DB", "inkasso")
    monkeypatch.setenv("PG_TEST_PORT", "0")
    result = subprocess.run([str(gate), flag], capture_output=True, text=True)
    if flag == "--analytics":
        assert result.returncode and "inkasso_test" in result.stderr
        monkeypatch.setenv("PG_TEST_DB", "inkasso_test")
        assert subprocess.run([str(gate), flag], capture_output=True).returncode
        assert not Path("gate-evidence.json").exists()
    else:
        assert result.returncode == 0 and "sqlfluff" in result.stdout


def test_shared_pg(monkeypatch: pytest.MonkeyPatch) -> None:
    from unittest.mock import MagicMock

    import gate
    import test_inkasso_pg_integration as pg

    connection = MagicMock()
    monkeypatch.setattr(pg, "_connect", lambda *a: connection)
    connection.__enter__.return_value.execute.return_value.fetchall.return_value = [("inkasso",)]
    with pytest.raises(SystemExit, match="isoliert"):
        gate.check_instance()
