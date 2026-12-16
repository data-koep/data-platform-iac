"""Adversarial- & Negativtests für Antigravity PreToolUse-Hooks (H1/H2) und secret_patterns.

Alle Secret-Fixtures werden dynamisch zur Laufzeit zusammengesetzt, damit auch externe
Scanner wie `gitleaks` ohne Ausnahmelisten (`.gitleaksignore`) sauber grün bleiben.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

import secret_patterns as sp

REPO_ROOT = Path(__file__).resolve().parent.parent
AGENTS_DIR = REPO_ROOT / ".agents"
H1_SCRIPT = REPO_ROOT / "scripts" / "hooks" / "guard_irreversible.py"
H2_SCRIPT = REPO_ROOT / "scripts" / "hooks" / "guard_secrets.py"


def _run_hook(script: Path, payload: dict[str, Any] | str) -> dict[str, Any]:
    raw_input = payload if isinstance(payload, str) else json.dumps(payload)
    proc = subprocess.run(
        [sys.executable, str(script)],
        input=raw_input,
        capture_output=True,
        text=True,
        check=True,
    )
    parsed: dict[str, Any] = json.loads(proc.stdout.strip())
    assert "decision" in parsed, f"Hook-Antwort ohne Pflichtfeld decision: {parsed}"
    return parsed


def _tool_payload(name: str, args: dict[str, Any]) -> dict[str, Any]:
    return {"toolCall": {"name": name, "args": args}}


# ---------------- .agents/hooks.json Vertrag ---------------- #


def test_hooks_json_references_existing_executable_scripts() -> None:
    hooks_file = AGENTS_DIR / "hooks.json"
    data = json.loads(hooks_file.read_text(encoding="utf-8"))
    assert "guard-irreversible" in data
    assert "guard-secrets" in data

    for hook_name, cfg in data.items():
        for entry in cfg.get("PreToolUse", []):
            for handler in entry.get("hooks", []):
                parts = handler["command"].split()
                script_rel = parts[-1]
                resolved = (AGENTS_DIR / script_rel).resolve()
                assert resolved.is_file(), (
                    f"Hook {hook_name} zeigt auf fehlendes Skript: {resolved}"
                )
                assert os.access(resolved, os.X_OK), f"Hook-Skript nicht ausführbar: {resolved}"


# ---------------- H1: guard_irreversible.py ---------------- #


@pytest.mark.parametrize(
    "cmd",
    [
        "git status",
        "uv run pytest -q",
        "docker compose ps",
        'git log --grep="DROP TABLE"',
        'rg "rm -rf /opt/stacks" scripts/',
        "ansible-playbook site.yml --check --diff",
        "scripts/run-playbook.sh all --check",
        "gh --version",
        "gh auth status",
        "gh issue list",
        "gh pr view 1",
        "gh auth login --help",
        "gh auth token --help",
        "gh pr merge --help",
        "codex login status",
        "codex review --base origin/main",
    ],
)
def test_h1_allows_safe_commands(cmd: str) -> None:
    res = _run_hook(H1_SCRIPT, _tool_payload("run_command", {"CommandLine": cmd}))
    assert res["decision"] == "allow"


@pytest.mark.parametrize(
    "cmd",
    [
        "docker compose down -v",
        "docker compose -f stacks/inkasso/compose.yml down --volumes",
        "docker volume rm inkasso_pgdata",
        "docker system prune -af",
        "git push --force origin main",
        "git push -f origin feature/x",
        "git reset --hard HEAD~1",
        "git reset --hard&>>reset.log",
        "rm -rf /opt/stacks/inkasso",
        "sudo rm -rf /var/lib/postgresql",
        "qm rollback 103 s01_fresh",
        "qm destroy 103 --purge",
        'psql -c "DROP TABLE inkasso.akten;"',
        'psql -c "TRUNCATE TABLE inkasso.zahlungen;"',
        "scripts/run-playbook.sh all",
        # Adversarial Wrapper / Bypass-Versuche
        'bash -c "docker compose down -v"',
        'ssh root@192.168.0.50 "qm destroy 103"',
        "echo $(rm -rf /opt/stacks)",
        "env FOO=1 sudo -u root git push --force-with-lease",
        # GitHub-CLI-Governance-Bypässe (Agent darf keine PR-Labels/Rulesets manipulieren)
        "gh pr edit 1 --add-label verified:critical",
        "gh pr merge 1 --squash",
        "gh pr review 1 --approve",
        "gh api repos/data-koep/data-platform-iac/issues/1/labels -f labels[]=verified:critical",
        "gh label create verified:critical --force",
        "gh repo edit --visibility private",
        "gh secret set DEMO",
        "gh auth login -h github.com",
        "gh pr edit 1 --add-label verified:critical --help",
        "gh pr edit 1 -b --help",
        "gh api repos/data-koep/data-platform-iac/issues/1/labels -- --help",
        "gh pr close 1 # see gh pr close --help",
        "gh api --help > /tmp/gh_help_out",
        "gh api --help &> /tmp/gh_help_out",
        "gh api --help&>/tmp/gh_help_out",
        "gh api --help &>> /tmp/gh_help_out",
        'bash -c "gh pr edit 1 --add-label verified:high"',
    ],
)
def test_h1_blocks_destructive_and_wrapped_commands(cmd: str) -> None:
    res = _run_hook(H1_SCRIPT, _tool_payload("run_command", {"CommandLine": cmd}))
    assert res["decision"] == "force_ask", f"Erwartet force_ask für: {cmd}, erhielt {res}"


@pytest.mark.parametrize(
    "bad_payload",
    [
        "",
        "{invalid json",
        "{}",
        json.dumps({"toolCall": {"name": "run_command", "args": {}}}),
    ],
)
def test_h1_fails_safe_on_malformed_payload(bad_payload: str) -> None:
    res = _run_hook(H1_SCRIPT, bad_payload)
    assert res["decision"] == "force_ask"


# ---------------- H2: guard_secrets.py ---------------- #


def test_h2_allows_non_sensitive_reads_and_placeholder_writes() -> None:
    read_ok = _run_hook(H2_SCRIPT, _tool_payload("read_file", {"Path": "AGENTS.md"}))
    assert read_ok["decision"] == "allow"

    env_example_ok = _run_hook(H2_SCRIPT, _tool_payload("read_file", {"Path": ".env.example"}))
    assert env_example_ok["decision"] == "allow"

    gh_help_ok = _run_hook(
        H2_SCRIPT, _tool_payload("run_command", {"CommandLine": "gh auth token --help"})
    )
    assert gh_help_ok["decision"] == "allow"

    placeholder_write = _run_hook(
        H2_SCRIPT,
        _tool_payload(
            "write_file",
            {
                "Path": "docs/example.md",
                "Content": 'api_key = "CHANGE_ME_LOCAL_PLACEHOLDER_123456"',
            },
        ),
    )
    assert placeholder_write["decision"] == "allow"


@pytest.mark.parametrize(
    "sensitive_path",
    [
        ".env",
        "stacks/inkasso/.env.prod",
        "/home/dko/.ssh/id_ed25519",
        "secrets/gcp-de-platform.json",
        "creds/my-service-account-key.json",
        "certs/tls.key",
        "/home/dko/.config/gh/hosts.yml",
        "/home/dko/.codex/auth.json",
    ],
)
def test_h2_forces_ask_on_sensitive_file_reads(sensitive_path: str) -> None:
    res = _run_hook(H2_SCRIPT, _tool_payload("read_file", {"Path": sensitive_path}))
    assert res["decision"] == "force_ask", f"Erwartet force_ask für {sensitive_path}"


@pytest.mark.parametrize(
    "cmd",
    [
        "cat .env",
        "cat .env&>out.log",
        "head -n 5 stacks/inkasso/.env",
        'bash -c "cat ~/.ssh/id_rsa"',
        "python3 -c \"print(open('.env').read())\"",
        "grep POSTGRES_PASSWORD .env",
        'ssh deploy@192.168.0.103 "cat /opt/stacks/inkasso/.env"',
        "wc -l < .env",
        "cat ~/.config/gh/hosts.yml",
        "python3 -c \"print(open('/home/dko/.config/gh/hosts.yml').read())\"",
        "cat ~/.codex/auth.json",
        "python3 -c \"print(open('/home/dko/.codex/auth.json').read())\"",
        "gh auth token",
        "gh auth token # --help",
        "gh auth token --help &> /tmp/gh_tok_out",
        'bash -c "gh auth token"',
    ],
)
def test_h2_forces_ask_on_shell_secret_read_bypasses(cmd: str) -> None:
    res = _run_hook(H2_SCRIPT, _tool_payload("run_command", {"CommandLine": cmd}))
    assert res["decision"] == "force_ask", f"Erwartet force_ask für: {cmd}"


def _synthetic_secrets() -> list[tuple[str, str]]:
    """Erzeugt synthetische Secret-Muster erst zur Laufzeit (kein Literal-Match für gitleaks)."""
    return [
        ("github_pat", "token = " + '"' + "ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2" + '"'),
        ("github_fg_pat", "tok=" + "github_pat_" + "AbCdEfGhIjKlMnOpQrStUvWxYz"),
        ("anthropic_key", "key=" + "sk-" + "ant-" + "api03-ZxYwVuTsRqPoNmLkJiHg"),
        ("gcp_api_key", "gcp=" + "AI" + "za" + "SyA1B2C3D4E5F6G7H8I9J0K1L2M3N4O5P6Q"),
        ("gcp_sa_json", '{"' + 'type": "service_' + 'account", "project_id": "demo"}'),
        ("private_key", "-----BEGIN " + "OPENSSH PRIVATE" + " KEY-----\nAAAA"),
        ("hardcoded_pw", 'password = "' + "Sup3rS3cretPr0dPassw0rd99!" + '"'),
    ]


@pytest.mark.parametrize(("label", "secret_content"), _synthetic_secrets())
def test_h2_denies_secret_writes_into_repo_files(label: str, secret_content: str) -> None:
    res = _run_hook(
        H2_SCRIPT,
        _tool_payload("write_file", {"Path": "scripts/demo.py", "Content": secret_content}),
    )
    assert res["decision"] == "deny", f"Secret-Muster '{label}' wurde nicht blockiert: {res}"

    hits = sp.scan_text_for_secrets(secret_content, filename="scripts/demo.py")
    assert hits, f"secret_patterns.py hat '{label}' nicht erkannt"


def test_h2_fails_safe_on_malformed_payload() -> None:
    res = _run_hook(H2_SCRIPT, "not-json")
    assert res["decision"] == "force_ask"


def test_h2_handles_multi_edit_file_payloads(tmp_path: Path) -> None:
    drawio_file = tmp_path / "arch.drawio"
    drawio_file.write_text("<mxGraphModel>\nold-1\nold-2\n</mxGraphModel>\n", encoding="utf-8")

    clean_multi = _run_hook(
        H2_SCRIPT,
        _tool_payload(
            "edit_file",
            {
                "Path": str(drawio_file),
                "Edits": [
                    {"Target": "old-1", "Replacement": "new-1"},
                    {"Target": "old-2", "Replacement": ""},
                ],
            },
        ),
    )
    assert clean_multi["decision"] == "allow"

    env_multi = _run_hook(
        H2_SCRIPT,
        _tool_payload(
            "edit_file",
            {
                "Path": "stacks/inkasso/.env",
                "Edits": [{"Target": "A=1", "Replacement": "A=2"}],
            },
        ),
    )
    assert env_multi["decision"] == "force_ask"

    demo_file = tmp_path / "demo.py"
    demo_file.write_text(
        "a = 1\n"
        "b = 2\n"
        'api_key = "test_dummy_key"\n'
        'client(password="dummy_pw_slot", mode="dev")\n'
        'latest_client = client(password="existing_hint_slot", host="db.example.com")\n',
        encoding="utf-8",
    )

    secret_val = "token = " + '"' + "ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2" + '"'
    # Chunk 1 enthält absichtlich einen Placeholder-Hint ohne Newline, darf Chunk 2 nicht maskieren.
    secret_in_second_chunk = _run_hook(
        H2_SCRIPT,
        _tool_payload(
            "edit_file",
            {
                "Path": str(demo_file),
                "Edits": [
                    {"Target": "a = 1", "Replacement": "# test_hint"},
                    {"Target": "b = 2", "Replacement": secret_val},
                ],
            },
        ),
    )
    assert secret_in_second_chunk["decision"] == "deny"

    mixed_top_and_edits = _run_hook(
        H2_SCRIPT,
        _tool_payload(
            "edit_file",
            {
                "Path": str(demo_file),
                "Replacement": "harmless = True",
                "Edits": [{"Target": "b = 2", "Replacement": secret_val}],
            },
        ),
    )
    assert mixed_top_and_edits["decision"] == "deny"

    # Secret in validem Feld neben kaputtem Zusatzfeld muss weiterhin hart `deny` liefern.
    secret_with_malformed_edits = _run_hook(
        H2_SCRIPT,
        _tool_payload(
            "edit_file",
            {
                "Path": str(demo_file),
                "Target": "a = 1",
                "Replacement": secret_val,
                "Edits": [],
            },
        ),
    )
    assert secret_with_malformed_edits["decision"] == "deny"

    # Teil-Replacement ohne Key/Quotes im Wert selbst muss über den Dateikontext erkannt werden.
    bare_val = "Sup3r" + "S3cretPr0dPassw0rd99!"
    partial_assignment_edit = _run_hook(
        H2_SCRIPT,
        {
            "cwd": str(tmp_path),
            "toolCall": {
                "name": "edit_file",
                "args": {
                    "Path": "demo.py",
                    "Edits": [{"Target": "test_dummy_key", "Replacement": bare_val}],
                },
            },
        },
    )
    assert partial_assignment_edit["decision"] == "deny"

    # Zweiter Edit auf derselben Zeile mit `test_`-Hint darf das Secret-Assignment nicht maskieren.
    same_line_masked_edit = _run_hook(
        H2_SCRIPT,
        _tool_payload(
            "edit_file",
            {
                "Path": str(demo_file),
                "Edits": [
                    {"Target": "dummy_pw_slot", "Replacement": bare_val},
                    {"Target": 'mode="dev"', "Replacement": 'mode="test_mode"'},
                ],
            },
        ),
    )
    assert same_line_masked_edit["decision"] == "deny"

    # Substrings wie `latest_` oder `example.com` außerhalb des Werts dürfen nicht maskieren.
    existing_hint_edit = _run_hook(
        H2_SCRIPT,
        _tool_payload(
            "edit_file",
            {
                "Path": str(demo_file),
                "Edits": [{"Target": "existing_hint_slot", "Replacement": bare_val}],
            },
        ),
    )
    assert existing_hint_edit["decision"] == "deny"

    # Übermäßige Match-/Ausgabe-Expansion (DoS gegen 5s-Hook-Timeout) fällt auf force_ask zurück.
    many_spaces_file = tmp_path / "spaces.py"
    many_spaces_file.write_text("x " * 1500 + "\n", encoding="utf-8")
    oversized_sim = _run_hook(
        H2_SCRIPT,
        _tool_payload(
            "edit_file",
            {
                "Path": str(many_spaces_file),
                "Edits": [{"Target": " ", "Replacement": "y" * 2048}],
            },
        ),
    )
    assert oversized_sim["decision"] == "force_ask"

    # Fehlt die Zieldatei (Kontext nicht prüfbar), fällt edit_file sicher auf force_ask zurück.
    missing_context_edit = _run_hook(
        H2_SCRIPT,
        _tool_payload(
            "edit_file",
            {
                "Path": str(tmp_path / "does_not_exist.py"),
                "Edits": [{"Target": "CHANGE_ME", "Replacement": bare_val}],
            },
        ),
    )
    assert missing_context_edit["decision"] == "force_ask"

    for bad_edits in (
        [],
        "not-a-list",
        [{"Target": "only-target"}],
        [{"Replacement": "missing-target"}],
        [{"Target": "a = 1", "Replacement": "ok"}, {"Target": "b = 2", "Replacement": 123}],
    ):
        bad_res = _run_hook(
            H2_SCRIPT,
            _tool_payload("edit_file", {"Path": str(demo_file), "Edits": bad_edits}),
        )
        assert bad_res["decision"] == "force_ask", f"Erwartet force_ask für Edits={bad_edits!r}"
