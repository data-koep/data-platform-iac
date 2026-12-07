"""Deterministische Policy-as-Code- & Negativtests (ADR 0001).

Prüft automatisch:
1. Keine toten relativen Doku-Links in AGENTS.md und docs/ (gegen Stale Instruction Debt).
2. Keine stillen Anti-Bypass-Marker (# noqa / # type: ignore ohne Code+Grund, pytest.skip).
3. Korrektes Verhalten und Negativtests für scripts/ci/risk_gate.py.
4. Container-Hardening-Policy für alle *compose*.yml Dateien (inkl. Negativtests).
5. GitHub-Actions-Supply-Chain-Hygiene (40-Hex-Commit-SHA-Pinning, explizite permissions).
6. Konsistentes Schema in docs/harness-log.csv und CODEOWNERS.
"""

from __future__ import annotations

import csv
import io
import os
import re
import shutil
import stat
import subprocess
import tokenize
from pathlib import Path
from typing import Any

import yaml

import risk_gate as rg

REPO_ROOT = Path(__file__).resolve().parent.parent

_MD_LINK_RE = re.compile(r"!?\[[^\]]*\]\(([^)]+)\)")
_SHA_PIN_RE = re.compile(r"^[^@\s]+@[0-9a-f]{40}$")
_NOQA_BARE_OR_UNJUSTIFIED_RE = re.compile(r"#\s*noqa(?![:\s]+[A-Z0-9,\s]+--\s+\S)")
_TYPE_IGNORE_UNJUSTIFIED_RE = re.compile(r"#\s*type:\s*ignore(?!\[[^\]]+\]\s*--\s+\S)")
_PYTEST_SKIP_RE = re.compile(r"(?:@pytest\.mark\.skip\b|pytest\.skip\s*\()")

_EXPECTED_HARNESS_COLUMNS = [
    "date",
    "issue",
    "pr",
    "risk_level",
    "category",
    "mode",
    "model",
    "harness_sha",
    "gate_catches",
    "human_interventions",
    "outcome",
    "note",
]


# ---------------- 1. Doku-Link-Integrität (Stale Docs Guard) ---------------- #


def find_broken_relative_links(md_path: Path, markdown_text: str) -> list[str]:
    """Findet kaputte relative Dateilinks in einer Markdown-Datei."""
    broken: list[str] = []
    for match in _MD_LINK_RE.finditer(markdown_text):
        raw_target = match.group(1).strip().strip("<>")
        if not raw_target or raw_target.startswith(
            ("http://", "https://", "mailto:", "#", "file://")
        ):
            continue
        target_no_anchor = raw_target.split("#", 1)[0].strip()
        if not target_no_anchor:
            continue
        resolved = (md_path.parent / target_no_anchor).resolve()
        if not resolved.exists():
            broken.append(f"{md_path.relative_to(REPO_ROOT)} -> {raw_target}")
    return broken


def test_docs_and_agents_have_no_broken_relative_links() -> None:
    targets = [REPO_ROOT / "AGENTS.md", *sorted((REPO_ROOT / "docs").rglob("*.md"))]
    broken: list[str] = []
    for path in targets:
        broken.extend(find_broken_relative_links(path, path.read_text(encoding="utf-8")))
    assert not broken, "Kaputte relative Doku-Links gefunden:\n" + "\n".join(broken)


def test_broken_link_detector_catches_stale_pointer_negative() -> None:
    fake_md = "Lies [alte Doku](./docs/does-not-exist-ever.md) für Details."
    hits = find_broken_relative_links(REPO_ROOT / "AGENTS.md", fake_md)
    assert len(hits) == 1
    assert "does-not-exist-ever.md" in hits[0]


# ---------------- 2. Anti-Bypass-Policy (gegen Reward Hacking) ---------------- #


def find_bypass_violations(rel_path: str, source_text: str) -> list[str]:
    """Erkennt unbegründete Linter-/Type-Bypässe in echten Kommentaren oder Test-Skips."""
    violations: list[str] = []
    tokens = list(tokenize.generate_tokens(io.StringIO(source_text).readline))
    for tok in tokens:
        if tok.type == tokenize.COMMENT:
            line_no = tok.start[0]
            if _NOQA_BARE_OR_UNJUSTIFIED_RE.search(tok.string):
                violations.append(
                    f"{rel_path}:{line_no}: `# noqa` braucht expliziten Code + `-- Begründung`"
                )
            if _TYPE_IGNORE_UNJUSTIFIED_RE.search(tok.string):
                violations.append(
                    f"{rel_path}:{line_no}: `# type: ignore` braucht `[code] -- Begründung`"
                )

    if rel_path.startswith("tests/"):
        # Nur echte Code-Zeilen (keine String-Literale) auf pytest.skip prüfen
        code_only = "".join(
            tok.string
            if tok.type not in {tokenize.STRING, tokenize.COMMENT}
            else "\n" * tok.string.count("\n")
            for tok in tokens
        )
        for line_no, line in enumerate(code_only.splitlines(), start=1):
            if _PYTEST_SKIP_RE.search(line):
                violations.append(
                    f"{rel_path}:{line_no}: Stummgeschalteter Test (`skip`) nicht erlaubt"
                )
    return violations


def test_repo_python_files_have_no_unjustified_bypasses() -> None:
    py_paths = [
        *sorted((REPO_ROOT / "scripts").rglob("*.py")),
        REPO_ROOT / "scripts" / "hooks" / "pre-commit",
        *sorted((REPO_ROOT / "tests").rglob("*.py")),
    ]
    violations: list[str] = []
    for path in py_paths:
        rel = path.relative_to(REPO_ROOT).as_posix()
        violations.extend(find_bypass_violations(rel, path.read_text(encoding="utf-8")))
    assert not violations, "Unzulässige Gate-Bypässe gefunden:\n" + "\n".join(violations)


def test_bypass_detector_catches_bad_markers_negative() -> None:
    bad_noqa = "import os  # noqa\n"
    bad_noqa_no_reason = "import os  # noqa: F401\n"
    good_noqa = "import os  # noqa: E402 -- sys.path davor angepasst\n"
    string_literal_noqa = 'HINT = "# noqa: secret"\n'
    bad_type = "x: int = 'a'  # type: ignore\n"
    bad_skip = "@pytest.mark.skip(reason='later')\ndef test_x(): pass\n"

    assert find_bypass_violations("scripts/a.py", bad_noqa)
    assert find_bypass_violations("scripts/a.py", bad_noqa_no_reason)
    assert not find_bypass_violations("scripts/a.py", good_noqa)
    assert not find_bypass_violations("scripts/a.py", string_literal_noqa)
    assert find_bypass_violations("scripts/a.py", bad_type)
    assert find_bypass_violations("tests/test_x.py", bad_skip)


# ---------------- 3. Risk Gate (Positive & Negative Tests) ---------------- #


def test_risk_gate_path_classification() -> None:
    assert rg.classify_path("docs/learning-log.md") == "LOW"
    assert rg.classify_path("scripts/helper.py") == "STANDARD"
    assert rg.classify_path("dbt/models/gold/fct_forderungen.sql") == "HIGH"
    assert rg.classify_path("stacks/inkasso/docker-compose.yml") == "HIGH"
    assert rg.classify_path("ansible/roles/dagu/tasks/main.yml") == "HIGH"
    assert rg.classify_path("pyproject.toml") == "HIGH"
    assert rg.classify_path("AGENTS.md") == "CRITICAL"
    assert rg.classify_path(".github/workflows/ci.yml") == "CRITICAL"
    assert rg.classify_path("scripts/hooks/guard_secrets.py") == "CRITICAL"
    assert rg.classify_path("ansible/playbooks/00-proxmox-vm103.yml") == "CRITICAL"
    assert rg.classify_path("tests/test_repo_policies.py") == "CRITICAL"

    highest, _ = rg.classify_paths(["docs/learning-log.md", "AGENTS.md"])
    assert highest == "CRITICAL"


def test_risk_gate_enforces_labels_and_evidence_negative_and_positive() -> None:
    empty_pr = (
        "## Zusammenfassung\nKurztext\n"
        "## Verification & Review Evidence\n- Cross-Model-Review: TBD\n"
    )
    good_pr = (
        "## Verification & Review Evidence\n"
        "- **Cross-Model-Review:** Claude Opus frischer Chat (code-review Skill), 0 Critical/High\n"
        "- **Real-Scope-Verification:** uv run pytest -> 25 passed; ansible --check -> changed=0\n"
    )

    # LOW / STANDARD passieren ohne Labels
    assert rg.evaluate_pr(["docs/learning-log.md"], "", []).passed is True
    assert rg.evaluate_pr(["scripts/util.py"], "", []).passed is True

    # HIGH ohne Label oder ohne Evidenz MUSS blocken (Negativtests)
    res_high_no_label = rg.evaluate_pr(["dbt/models/m.sql"], good_pr, [])
    assert res_high_no_label.passed is False
    assert res_high_no_label.required_label == "verified:high"

    res_high_empty_evidence = rg.evaluate_pr(["dbt/models/m.sql"], empty_pr, ["verified:high"])
    assert res_high_empty_evidence.passed is False

    # HIGH mit Label + Evidenz passiert
    assert rg.evaluate_pr(["dbt/models/m.sql"], good_pr, ["verified:high"]).passed is True

    # CRITICAL darf NICHT durch verified:high freigegeben werden (Negativtest)
    res_crit_wrong_label = rg.evaluate_pr([".github/workflows/ci.yml"], good_pr, ["verified:high"])
    assert res_crit_wrong_label.passed is False
    assert res_crit_wrong_label.required_label == "verified:critical"

    # CRITICAL mit verified:critical + Evidenz passiert
    assert (
        rg.evaluate_pr([".github/workflows/ci.yml"], good_pr, ["verified:critical"]).passed is True
    )


# ---------------- 4. Container-Hardening Policy-as-Code ---------------- #


def check_compose_hardening(compose_data: dict[str, Any], rel_path: str) -> list[str]:
    """Prüft alle Services in einer Docker-Compose-Datei auf ADR-0001-Härtung."""
    errors: list[str] = []
    services = compose_data.get("services")
    if not isinstance(services, dict):
        return errors

    for svc_name, svc in services.items():
        if not isinstance(svc, dict):
            continue
        prefix = f"{rel_path} [{svc_name}]"

        image = str(svc.get("image", ""))
        if not image or image.endswith(":latest") or (":" not in image and "@" not in image):
            errors.append(f"{prefix}: Image muss fest gepinnt sein (kein :latest): `{image}`")

        if svc.get("read_only") is not True:
            errors.append(f"{prefix}: `read_only: true` fehlt")

        cap_drop = svc.get("cap_drop") or []
        if "ALL" not in [str(c).upper() for c in cap_drop]:
            errors.append(f"{prefix}: `cap_drop: [ALL]` fehlt")

        sec_opts = [str(o) for o in (svc.get("security_opt") or [])]
        if "no-new-privileges:true" not in sec_opts:
            errors.append(f"{prefix}: `security_opt: [no-new-privileges:true]` fehlt")

        user = str(svc.get("user", "")).strip()
        if not user or user in {"0", "0:0", "root", "root:root"}:
            errors.append(f"{prefix}: Non-Root `user` fehlt oder ist root (`{user}`)")

        deploy_mem = (
            svc.get("deploy", {}).get("resources", {}).get("limits", {}).get("memory")
            if isinstance(svc.get("deploy"), dict)
            else None
        )
        if not svc.get("mem_limit") and not deploy_mem:
            errors.append(f"{prefix}: Speicherlimit (`mem_limit` oder deploy limit) fehlt")

        for raw_port in svc.get("ports") or []:
            port_str = str(raw_port)
            if port_str.startswith("0.0.0.0:") or port_str.count(":") < 2:
                errors.append(
                    f"{prefix}: Offenes Port-Binding verboten "
                    f"(nur 127.0.0.1/Tailscale): `{port_str}`"
                )

    return errors


def test_all_repo_compose_files_meet_hardening_policy() -> None:
    compose_files = [
        *sorted(REPO_ROOT.rglob("*compose*.yml")),
        *sorted(REPO_ROOT.rglob("*compose*.yaml")),
    ]
    errors: list[str] = []
    for path in compose_files:
        if ".venv" in path.parts:
            continue
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        errors.extend(check_compose_hardening(data, path.relative_to(REPO_ROOT).as_posix()))
    assert not errors, "Container-Hardening-Verstöße:\n" + "\n".join(errors)


def test_compose_hardening_catches_insecure_service_negative() -> None:
    insecure: dict[str, Any] = {
        "services": {
            "bad-db": {
                "image": "postgres:latest",
                "user": "0:0",
                "ports": ["0.0.0.0:5432:5432"],
            }
        }
    }
    errors = check_compose_hardening(insecure, "stacks/bad/compose.yml")
    assert len(errors) >= 6

    hardened: dict[str, Any] = {
        "services": {
            "good-db": {
                "image": "postgres:18.3-alpine@sha256:" + "a" * 64,
                "user": "1000:1000",
                "read_only": True,
                "cap_drop": ["ALL"],
                "security_opt": ["no-new-privileges:true"],
                "mem_limit": "2g",
                "ports": ["127.0.0.1:5432:5432"],
            }
        }
    }
    assert check_compose_hardening(hardened, "stacks/good/compose.yml") == []


# ---------------- 5. CI Supply-Chain & Governance Hygiene ---------------- #


def test_github_workflows_pin_actions_to_full_commit_sha() -> None:
    wf_dir = REPO_ROOT / ".github" / "workflows"
    wf_files = [*sorted(wf_dir.glob("*.yml")), *sorted(wf_dir.glob("*.yaml"))]
    assert wf_files, "Mindestens ein GitHub-Actions-Workflow erwartet"

    for wf in wf_files:
        data = yaml.safe_load(wf.read_text(encoding="utf-8"))
        assert isinstance(data, dict)
        assert "permissions" in data, f"{wf.name}: Top-Level `permissions` muss gesetzt sein"

        jobs = data.get("jobs", {})
        for job_name, job_cfg in jobs.items():
            for step in job_cfg.get("steps", []):
                uses = step.get("uses")
                if not uses or str(uses).startswith("./"):
                    continue
                assert _SHA_PIN_RE.match(str(uses)), (
                    f"{wf.name} [{job_name}]: Action nicht auf 40-Hex-SHA gepinnt: `{uses}`"
                )


def test_harness_log_csv_schema_and_codeowners_valid() -> None:
    csv_path = REPO_ROOT / "docs" / "harness-log.csv"
    with csv_path.open("r", encoding="utf-8", newline="") as fh:
        rows = list(csv.reader(fh))
    assert rows, "docs/harness-log.csv darf nicht leer sein"
    assert rows[0] == _EXPECTED_HARNESS_COLUMNS
    for idx, row in enumerate(rows[1:], start=2):
        assert len(row) == len(_EXPECTED_HARNESS_COLUMNS), (
            f"docs/harness-log.csv Zeile {idx}: falsche Spaltenzahl"
        )

    codeowners = (REPO_ROOT / ".github" / "CODEOWNERS").read_text(encoding="utf-8")
    assert "@data-koep" in codeowners


# ---------------- 6. Ansible Anti-Drift, Day-0 Isolation & Wrapper ---------------- #


def find_missing_managed_headers(templates_root: Path) -> list[str]:
    """Prueft, ob alle Nicht-JSON-Templates `# MANAGED BY ANSIBLE` enthalten."""
    missing: list[str] = []
    if not templates_root.exists():
        return missing
    for tpl in sorted(templates_root.rglob("*.j2")):
        if tpl.name.endswith(".json.j2"):
            continue
        text = tpl.read_text(encoding="utf-8")
        if "# MANAGED BY ANSIBLE" not in text:
            missing.append(tpl.as_posix())
    return missing


def test_ansible_templates_carry_managed_header_and_negative(tmp_path: Path) -> None:
    missing = find_missing_managed_headers(REPO_ROOT / "ansible" / "roles")
    assert not missing, "Templates ohne `# MANAGED BY ANSIBLE`:\n" + "\n".join(missing)

    # Negativtest: fehlender Header muss erkannt werden
    bad_tpl = tmp_path / "bad.conf.j2"
    bad_tpl.write_text("PermitRootLogin no\n", encoding="utf-8")
    assert find_missing_managed_headers(tmp_path) == [bad_tpl.as_posix()]


def test_day0_playbook_is_isolated_and_non_destructive() -> None:
    site_path = REPO_ROOT / "ansible" / "site.yml"
    day0_path = REPO_ROOT / "ansible" / "playbooks" / "00-proxmox-vm103.yml"

    site_data = yaml.safe_load(site_path.read_text(encoding="utf-8"))
    assert isinstance(site_data, list)
    for play in site_data:
        assert isinstance(play, dict)
        assert play.get("hosts") != "proxmox", "site.yml darf niemals auf Proxmox laufen"
        assert "00-proxmox" not in str(play)

    day0_text = day0_path.read_text(encoding="utf-8")
    assert "destroy" not in day0_text.lower(), "Day-0-Playbook darf niemals VMs/Disks loeschen"
    assert "delsnapshot" not in day0_text.lower(), "Day-0-Playbook darf keine Snapshots loeschen"
    assert rg.classify_path("ansible/playbooks/00-proxmox-vm103.yml") == "CRITICAL"


def _init_temp_wrapper_repo(tmp_path: Path, stub_exit_code: int = 0) -> tuple[Path, Path, Path]:
    """Erzeugt ein minimales Git-Repo mit Kopie von scripts/run-playbook.sh und Stub-Ansible."""
    repo = tmp_path / "repo"
    (repo / "scripts").mkdir(parents=True)
    (repo / "ansible" / "playbooks").mkdir(parents=True)
    wrapper = repo / "scripts" / "run-playbook.sh"
    shutil.copy2(REPO_ROOT / "scripts" / "run-playbook.sh", wrapper)
    wrapper.chmod(wrapper.stat().st_mode | stat.S_IXUSR)

    (repo / "ansible" / "ansible.cfg").write_text("[defaults]\n", encoding="utf-8")
    (repo / "ansible" / "site.yml").write_text(
        "---\n- hosts: localhost\n  tasks: []\n", encoding="utf-8"
    )
    (repo / "ansible" / "playbooks" / "proxmox-snapshot.yml").write_text(
        "---\n- hosts: localhost\n  tasks: []\n", encoding="utf-8"
    )

    origin = tmp_path / "origin.git"
    origin.mkdir()
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main"], cwd=origin, check=True)

    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.email", "ci@example.invalid"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.name", "CI Test"], cwd=repo, check=True)
    subprocess.run(["git", "remote", "add", "origin", str(origin)], cwd=repo, check=True)
    subprocess.run(["git", "add", "."], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=repo, check=True)
    subprocess.run(["git", "push", "-q", "-u", "origin", "main"], cwd=repo, check=True)

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    log_file = tmp_path / "ansible_calls.log"
    stub = bin_dir / "ansible-playbook"
    stub.write_text(
        f'#!/usr/bin/env bash\nprintf "%s\\n" "$*" >> "{log_file}"\nexit {stub_exit_code}\n',
        encoding="utf-8",
    )
    stub.chmod(0o755)
    return repo, wrapper, log_file


def test_run_playbook_wrapper_blocks_dirty_git_status_negative(tmp_path: Path) -> None:
    repo, wrapper, log_file = _init_temp_wrapper_repo(tmp_path)
    env = {**os.environ, "PATH": f"{tmp_path / 'bin'}:{os.environ.get('PATH', '')}"}

    # Fall 1: Modifizierte tracked Datei
    (repo / "ansible" / "site.yml").write_text("---\n# drift\n", encoding="utf-8")
    res_mod = subprocess.run(
        [str(wrapper), "site.yml", "--check", "--diff"],
        cwd=repo,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert res_mod.returncode != 0
    assert "dirty git status" in res_mod.stderr.lower()
    assert not log_file.exists(), "Ansible darf bei dirty git status niemals starten"

    # Fall 2: Untracked Datei
    subprocess.run(["git", "checkout", "--", "ansible/site.yml"], cwd=repo, check=True)
    (repo / "untracked.txt").write_text("drift\n", encoding="utf-8")
    res_untracked = subprocess.run(
        [str(wrapper), "site.yml", "--check", "--diff"],
        cwd=repo,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert res_untracked.returncode != 0
    assert "dirty git status" in res_untracked.stderr.lower()
    assert not log_file.exists()


def test_run_playbook_wrapper_enforces_preflight_check_before_apply(tmp_path: Path) -> None:
    repo, wrapper, log_file = _init_temp_wrapper_repo(tmp_path)
    env = {**os.environ, "PATH": f"{tmp_path / 'bin'}:{os.environ.get('PATH', '')}"}

    # Dry-Run: genau 1 Aufruf
    res_dry = subprocess.run(
        [str(wrapper), "site.yml", "--check", "--diff"],
        cwd=repo,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert res_dry.returncode == 0, res_dry.stderr
    calls_dry = log_file.read_text(encoding="utf-8").splitlines()
    assert calls_dry == ["site.yml --check --diff"]

    # Apply-Modus: zwingend zuerst --check --diff, danach --diff
    log_file.unlink()
    res_apply = subprocess.run(
        [str(wrapper), "site.yml"],
        cwd=repo,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert res_apply.returncode == 0, res_apply.stderr
    calls_apply = log_file.read_text(encoding="utf-8").splitlines()
    assert len(calls_apply) == 3
    assert calls_apply[0] == "site.yml --check --diff"
    assert calls_apply[1].startswith(
        "playbooks/proxmox-snapshot.yml -e proxmox_snapshot_name=pre_deploy_"
    )
    assert calls_apply[2] == "site.yml --diff"


def test_run_playbook_wrapper_aborts_apply_when_preflight_fails_negative(tmp_path: Path) -> None:
    repo, wrapper, log_file = _init_temp_wrapper_repo(tmp_path, stub_exit_code=4)
    env = {**os.environ, "PATH": f"{tmp_path / 'bin'}:{os.environ.get('PATH', '')}"}

    res = subprocess.run(
        [str(wrapper), "site.yml"],
        cwd=repo,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert res.returncode == 4
    calls = log_file.read_text(encoding="utf-8").splitlines()
    assert calls == ["site.yml --check --diff"], (
        "Apply darf nach fehlgeschlagenem Pre-Flight nicht laufen"
    )


# ---------------- 7. Ansible Check-Mode- & Idempotenz-Policies ---------------- #

_SIMPLE_JINJA_VAR_RE = re.compile(r"^\{\{\s*([A-Za-z_][A-Za-z0-9_]*)\s*\}\}$")
_SERVICE_MODULES = frozenset(
    {
        "ansible.builtin.systemd_service",
        "ansible.builtin.systemd",
        "ansible.builtin.service",
        "systemd_service",
        "systemd",
        "service",
    }
)
_COMMAND_MODULES = frozenset(
    {"ansible.builtin.command", "ansible.builtin.shell", "command", "shell"}
)
_FILE_OWNER_MODULES = frozenset(
    {
        "ansible.builtin.file",
        "ansible.builtin.copy",
        "ansible.builtin.template",
        "file",
        "copy",
        "template",
    }
)
_USER_GROUP_MODULES = frozenset({"ansible.builtin.user", "ansible.builtin.group", "user", "group"})


def _iter_ansible_tasks(raw: Any) -> list[dict[str, Any]]:
    tasks: list[dict[str, Any]] = []
    if not isinstance(raw, list):
        return tasks
    for item in raw:
        if not isinstance(item, dict):
            continue
        tasks.append(item)
        for nested_key in ("block", "rescue", "always"):
            if isinstance(item.get(nested_key), list):
                tasks.extend(_iter_ansible_tasks(item[nested_key]))
    return tasks


_STANDALONE_NOT_CHECK_MODE_RE = re.compile(
    r"(?i)^\s*(?:not\s+\(?\s*ansible_check_mode(?:\s*\|\s*bool)?\s*\)?|"
    r"ansible_check_mode(?:\s*\|\s*bool)?\s*(?:==|is)\s*false)\s*$"
)
_HANDLER_STAT_OR_CHECK_MODE_RE = re.compile(
    r"(?i)^\s*not\s+\(?\s*ansible_check_mode(?:\s*\|\s*bool)?\s*\)?\s+or\s+"
    r"\(?\s*[A-Za-z_][A-Za-z0-9_]*\.stat\.exists(?:\s*\|\s*default\s*\(\s*false\s*\))?\s*\)?\s*$"
)


def _when_excludes_check_mode(task: dict[str, Any], *, allow_stat_exists_or: bool = False) -> bool:
    """Prüft, dass die gesamte `when`-Bedingung (oder ein Listeneintrag) Check-Mode ausschließt."""
    when = task.get("when")
    entries: list[str]
    if isinstance(when, str):
        entries = [when]
    elif isinstance(when, list):
        entries = [str(cond) for cond in when]
    else:
        return False

    for entry in entries:
        if _STANDALONE_NOT_CHECK_MODE_RE.match(entry):
            return True
        if allow_stat_exists_or and _HANDLER_STAT_OR_CHECK_MODE_RE.match(entry):
            return True
    return False


def _resolve_simple_var(value: Any, defaults: dict[str, Any]) -> Any:
    if isinstance(value, str):
        match = _SIMPLE_JINJA_VAR_RE.match(value.strip())
        if match and match.group(1) in defaults:
            return defaults[match.group(1)]
    return value


_PINNED_DIGEST_RE = re.compile(r"^(?:sha256:[0-9a-f]{64}|sha512:[0-9a-f]{128})$", re.IGNORECASE)
_INLINE_JINJA_VAR_RE = re.compile(r"\{\{\s*([A-Za-z_][A-Za-z0-9_]*)\s*\}\}")


def _iter_yaml_files(root: Path, *, recursive: bool = False) -> list[Path]:
    if not root.is_dir():
        return []
    glob_fn = root.rglob if recursive else root.glob
    files = [*glob_fn("*.yml"), *glob_fn("*.yaml")]
    return sorted(set(files))


def _load_role_defaults(role_dir: Path) -> dict[str, Any]:
    for name in ("main.yml", "main.yaml"):
        defaults_path = role_dir / "defaults" / name
        if defaults_path.is_file():
            loaded = yaml.safe_load(defaults_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                return loaded
    return {}


def _resolve_inline_vars(text: str, defaults: dict[str, Any]) -> str:
    def _replace(match: re.Match[str]) -> str:
        key = match.group(1)
        if key in defaults and defaults[key] is not None:
            return str(defaults[key]).strip()
        return match.group(0)

    return _INLINE_JINJA_VAR_RE.sub(_replace, text).strip()


def find_unguarded_ansible_handlers(roles_root: Path) -> list[str]:
    """Prüft, dass Service-Restart- und Command-Handler im Check-Mode abgesichert sind."""
    violations: list[str] = []
    if not roles_root.is_dir():
        return violations
    for role_dir in sorted(p for p in roles_root.iterdir() if p.is_dir()):
        for handler_file in _iter_yaml_files(role_dir / "handlers"):
            data = yaml.safe_load(handler_file.read_text(encoding="utf-8"))
            for task in _iter_ansible_tasks(data):
                name = str(task.get("name", "<unnamed>"))
                is_service_or_cmd = False
                needs_guard = False
                for mod in _COMMAND_MODULES:
                    if mod in task:
                        is_service_or_cmd = True
                        needs_guard = True
                for mod in _SERVICE_MODULES:
                    if mod in task:
                        is_service_or_cmd = True
                        mod_args = task.get(mod)
                        if isinstance(mod_args, dict) and str(mod_args.get("state", "")) in {
                            "started",
                            "restarted",
                        }:
                            needs_guard = True
                if not is_service_or_cmd:
                    continue
                if task.get("check_mode") is False:
                    violations.append(
                        f"{handler_file.as_posix()} [{name}]: "
                        "Handler darf `check_mode: false` nicht erzwingen"
                    )
                    continue
                if needs_guard and not _when_excludes_check_mode(task, allow_stat_exists_or=True):
                    violations.append(
                        f"{handler_file.as_posix()} [{name}]: "
                        "Handler braucht `not ansible_check_mode`-Guard"
                    )
    return violations


def find_symbolic_self_created_owners(roles_root: Path) -> list[str]:
    """Verhindert Check-Mode-`chown failed` durch symbolische Rollen-User statt UID/GID."""
    violations: list[str] = []
    if not roles_root.is_dir():
        return violations
    for role_dir in sorted(p for p in roles_root.iterdir() if p.is_dir()):
        defaults = _load_role_defaults(role_dir)
        task_files = _iter_yaml_files(role_dir / "tasks")
        all_tasks: list[tuple[Path, dict[str, Any]]] = []
        created_names: set[str] = set()

        for tf in task_files:
            loaded = yaml.safe_load(tf.read_text(encoding="utf-8"))
            for task in _iter_ansible_tasks(loaded):
                all_tasks.append((tf, task))
                for mod in _USER_GROUP_MODULES:
                    mod_args = task.get(mod)
                    if not isinstance(mod_args, dict):
                        continue
                    if str(mod_args.get("state", "present")) == "absent":
                        continue
                    # Gruppenzuweisung an vorbestehenden User (z. B. `target_user` -> `docker`)
                    if (
                        mod in {"ansible.builtin.user", "user"}
                        and mod_args.get("append") is True
                        and "uid" not in mod_args
                        and mod_args.get("system") is not True
                    ):
                        continue
                    raw_name = mod_args.get("name")
                    if raw_name is None:
                        continue
                    for cand in (raw_name, _resolve_simple_var(raw_name, defaults)):
                        cand_str = str(cand).strip()
                        if cand_str and not cand_str.isdigit():
                            created_names.add(cand_str)

        if not created_names:
            continue

        for tf, task in all_tasks:
            if _when_excludes_check_mode(task):
                continue
            name = str(task.get("name", "<unnamed>"))
            for mod in _FILE_OWNER_MODULES:
                mod_args = task.get(mod)
                if not isinstance(mod_args, dict):
                    continue
                for attr in ("owner", "group"):
                    raw_val = mod_args.get(attr)
                    if raw_val is None:
                        continue
                    resolved = _resolve_simple_var(raw_val, defaults)
                    if isinstance(resolved, int) or str(resolved).strip().isdigit():
                        continue
                    if (
                        str(raw_val).strip() in created_names
                        or str(resolved).strip() in created_names
                    ):
                        violations.append(
                            f"{tf.as_posix()} [{name}]: `{attr}: {raw_val}` referenziert "
                            "symbolischen Rollen-User/Group statt numerischer UID/GID"
                        )
    return violations


def find_unpinned_get_url_tasks(ansible_root: Path) -> list[str]:
    """Prüft, dass jeder `get_url`-Task einen gepinnten SHA256/SHA512-Digest trägt."""
    violations: list[str] = []
    if not ansible_root.is_dir():
        return violations
    yaml_files: list[Path] = []
    for entry_pb in ("site.yml", "site.yaml"):
        candidate = ansible_root / entry_pb
        if candidate.is_file():
            yaml_files.append(candidate)
    for sub in ("roles", "playbooks"):
        yaml_files.extend(_iter_yaml_files(ansible_root / sub, recursive=True))

    roles_root = ansible_root / "roles"
    for path in yaml_files:
        defaults: dict[str, Any] = {}
        try:
            rel_to_roles = path.relative_to(roles_root)
            if rel_to_roles.parts:
                defaults = _load_role_defaults(roles_root / rel_to_roles.parts[0])
        except ValueError:
            pass

        loaded = yaml.safe_load(path.read_text(encoding="utf-8"))
        tasks_to_check: list[dict[str, Any]] = []
        if isinstance(loaded, list):
            play_sections = ("pre_tasks", "tasks", "post_tasks", "handlers")
            for entry in loaded:
                if isinstance(entry, dict) and any(section in entry for section in play_sections):
                    for section in play_sections:
                        tasks_to_check.extend(_iter_ansible_tasks(entry.get(section)))
                else:
                    tasks_to_check.extend(_iter_ansible_tasks([entry]))
        for task in tasks_to_check:
            for mod in ("ansible.builtin.get_url", "get_url"):
                mod_args = task.get(mod)
                if not isinstance(mod_args, dict):
                    continue
                raw_checksum = mod_args.get("checksum")
                resolved_checksum = (
                    _resolve_inline_vars(raw_checksum, defaults)
                    if isinstance(raw_checksum, str)
                    else ""
                )
                if not _PINNED_DIGEST_RE.match(resolved_checksum):
                    task_name = str(task.get("name", "<unnamed>"))
                    violations.append(
                        f"{path.as_posix()} [{task_name}]: "
                        f"`get_url` ohne gepinnten SHA256/512-Digest (`{raw_checksum}`)"
                    )
    return violations


def test_ansible_handlers_have_check_mode_guards_and_negative(tmp_path: Path) -> None:
    violations = find_unguarded_ansible_handlers(REPO_ROOT / "ansible" / "roles")
    assert not violations, "Ungeguardete Ansible-Handler gefunden:\n" + "\n".join(violations)

    bad_handler = tmp_path / "demo" / "handlers" / "main.yml"
    bad_handler.parent.mkdir(parents=True)
    bad_handler.write_text(
        "---\n"
        "- name: Restart demo missing guard\n"
        "  ansible.builtin.systemd_service:\n"
        "    name: demo\n"
        "    state: restarted\n"
        "- name: Restart demo inverted guard\n"
        "  ansible.builtin.systemd_service:\n"
        "    name: demo\n"
        "    state: restarted\n"
        "  when: ansible_check_mode\n"
        "- name: Restart demo bypassed by or flag\n"
        "  ansible.builtin.systemd_service:\n"
        "    name: demo\n"
        "    state: restarted\n"
        "  when: not ansible_check_mode or force_restart\n"
        "- name: Restart demo forces real execution in check mode\n"
        "  ansible.builtin.systemd_service:\n"
        "    name: demo\n"
        "    state: restarted\n"
        "  when: not ansible_check_mode or (demo_bin.stat.exists | default(false))\n"
        "  check_mode: false\n"
        "- name: Reload ssh forces real execution in check mode\n"
        "  ansible.builtin.systemd_service:\n"
        "    name: ssh\n"
        "    state: reloaded\n"
        "  check_mode: false\n",
        encoding="utf-8",
    )
    assert len(find_unguarded_ansible_handlers(tmp_path)) == 5


def test_ansible_roles_use_numeric_uid_for_self_created_users_and_negative(tmp_path: Path) -> None:
    violations = find_symbolic_self_created_owners(REPO_ROOT / "ansible" / "roles")
    assert not violations, "Symbolische Rollen-Owner gefunden:\n" + "\n".join(violations)

    role = tmp_path / "bad_role"
    (role / "defaults").mkdir(parents=True)
    (role / "tasks").mkdir(parents=True)
    (role / "defaults" / "main.yml").write_text(
        "demo_user: demo-svc\ndemo_uid: 70\n", encoding="utf-8"
    )
    (role / "tasks" / "main.yml").write_text(
        "---\n"
        "- name: Create user\n"
        "  ansible.builtin.user:\n"
        '    name: "{{ demo_user }}"\n'
        '    uid: "{{ demo_uid }}"\n'
        "- name: Create dir with symbolic owner (bf16508 regression)\n"
        "  ansible.builtin.file:\n"
        "    path: /srv/data/demo\n"
        "    state: directory\n"
        '    owner: "{{ demo_user }}"\n'
        '    group: "{{ demo_uid }}"\n'
        "- name: Inverted check-mode guard must still fail\n"
        "  ansible.builtin.file:\n"
        "    path: /srv/data/demo2\n"
        "    state: directory\n"
        '    owner: "{{ demo_user }}"\n'
        '    group: "{{ demo_uid }}"\n'
        "  when: ansible_check_mode\n"
        "- name: Or-bypassed check-mode guard must still fail\n"
        "  ansible.builtin.file:\n"
        "    path: /srv/data/demo3\n"
        "    state: directory\n"
        '    owner: "{{ demo_user }}"\n'
        '    group: "{{ demo_uid }}"\n'
        "  when: not ansible_check_mode or force_chown\n",
        encoding="utf-8",
    )
    hits = find_symbolic_self_created_owners(tmp_path)
    assert len(hits) == 3
    assert all("owner" in hit for hit in hits)


def test_ansible_get_url_tasks_pin_checksum_and_negative(tmp_path: Path) -> None:
    violations = find_unpinned_get_url_tasks(REPO_ROOT / "ansible")
    assert not violations, "`get_url` ohne Checksum gefunden:\n" + "\n".join(violations)

    bad_tasks = tmp_path / "roles" / "demo" / "tasks" / "main.yml"
    bad_tasks.parent.mkdir(parents=True)
    bad_tasks.write_text(
        "---\n"
        "- name: Unpinned download\n"
        "  ansible.builtin.get_url:\n"
        "    url: https://example.invalid/key.gpg\n"
        "    dest: /etc/apt/keyrings/demo.gpg\n"
        "- name: Bare null checksum download\n"
        "  ansible.builtin.get_url:\n"
        "    url: https://example.invalid/key2.gpg\n"
        "    dest: /etc/apt/keyrings/demo2.gpg\n"
        "    checksum:\n"
        "- name: Unpinned checksum URL download\n"
        "  ansible.builtin.get_url:\n"
        "    url: https://example.invalid/key3.gpg\n"
        "    dest: /etc/apt/keyrings/demo3.gpg\n"
        "    checksum: sha256:https://example.invalid/SHA256SUMS\n"
        "- name: Overlong sha256 digest\n"
        "  ansible.builtin.get_url:\n"
        "    url: https://example.invalid/key4.gpg\n"
        "    dest: /etc/apt/keyrings/demo4.gpg\n"
        f"    checksum: sha256:{'a' * 65}\n"
        "- name: Truncated sha512 digest\n"
        "  ansible.builtin.get_url:\n"
        "    url: https://example.invalid/key5.gpg\n"
        "    dest: /etc/apt/keyrings/demo5.gpg\n"
        f"    checksum: sha512:{'b' * 64}\n",
        encoding="utf-8",
    )
    (tmp_path / "site.yml").write_text(
        "---\n"
        "- name: Entry playbook with unpinned pre_task\n"
        "  hosts: localhost\n"
        "  pre_tasks:\n"
        "    - name: Unpinned site.yml download\n"
        "      ansible.builtin.get_url:\n"
        "        url: https://example.invalid/site.gpg\n"
        "        dest: /etc/apt/keyrings/site.gpg\n",
        encoding="utf-8",
    )
    bad_post_play = tmp_path / "playbooks" / "post_only.yaml"
    bad_post_play.parent.mkdir(parents=True)
    bad_post_play.write_text(
        "---\n"
        "- name: Post-tasks-only play\n"
        "  hosts: localhost\n"
        "  post_tasks:\n"
        "    - name: Unpinned post_task download\n"
        "      ansible.builtin.get_url:\n"
        "        url: https://example.invalid/post.gpg\n"
        "        dest: /etc/apt/keyrings/post.gpg\n",
        encoding="utf-8",
    )
    assert len(find_unpinned_get_url_tasks(tmp_path)) == 7


def test_stage_two_quality_gate_is_mandatory() -> None:
    workflow = yaml.safe_load((REPO_ROOT / ".github/workflows/ci.yml").read_text())
    job = workflow["jobs"]["postgres-integration"]

    def enforced(steps: list[dict[str, Any]]) -> bool:
        return any(
            "python -m pytest -q stacks/analytics" in str(step.get("run", "")).splitlines()
            and not step.get("continue-on-error")
            and "if" not in step
            for step in steps
        )

    assert enforced(job["steps"])
    assert not enforced([{"run": "python -m pytest -q stacks/analytics || true"}])
    assert not enforced(
        [{"run": "python -m pytest -q stacks/analytics", "continue-on-error": True}]
    )
