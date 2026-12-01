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
import re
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
