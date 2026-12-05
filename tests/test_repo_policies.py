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
