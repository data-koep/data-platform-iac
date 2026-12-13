#!/usr/bin/env python3
"""Erzeugt einen vorbefüllten 1-Klick-GitHub-PR-Link ohne GitHub-Token (ADR 0001).

Ermittelt aktuellen Branch, geänderte Dateien und Risikoklasse aus `risk_gate.py`
und kodiert Titel + fertigen PR-Body direkt in die GitHub-Compare-URL.
"""

from __future__ import annotations

import argparse
import json
import math
import re
import subprocess
import sys
import urllib.parse
from collections.abc import Sequence
from pathlib import Path

import risk_gate as rg

_GITHUB_REMOTE_RE = re.compile(
    r"(?:git@github\.com:|https://github\.com/)([^/\s]+/[^/\s]+?)(?:\.git)?$"
)


_LEARNING_LOG_FILES: frozenset[str] = frozenset({"docs/learning-log.md", "docs/harness-log.csv"})
_LOCAL_REVIEW_STATE_FILE = "local-review.json"
_REVIEW_COST_LEDGER_FILE = "review-costs.jsonl"
_CLOSING_DIRECTIVE_RE = re.compile(
    r"(?i)\b(close[sd]?|fix(?:e[sd])?|resolve[sd]?)(:?\s+)"
    r"(?:[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)?#(\d+)\b"
)
_VM103_DEPLOY_PREFIXES: tuple[str, ...] = ("ansible/", "stacks/", "dbt/", "dagu/")
_VM103_DEPLOY_BASENAME_RES: tuple[re.Pattern[str], ...] = (
    re.compile(r"(?:^|.*-)compose.*\.ya?ml$", re.IGNORECASE),
    re.compile(r"^dockerfile(?:\..+)?$", re.IGNORECASE),
)


def find_vm103_deploy_paths(changed_files: Sequence[str]) -> list[str]:
    """Ermittelt VM-103-Deploy-Pfade, die laut ADR 0001 nicht per Merge schließen dürfen."""
    hits: list[str] = []
    for raw in changed_files:
        norm = rg.normalize_path(raw)
        if not norm:
            continue
        base = norm.rsplit("/", 1)[-1]
        if any(norm.startswith(pref) for pref in _VM103_DEPLOY_PREFIXES) or any(
            pat.search(base) for pat in _VM103_DEPLOY_BASENAME_RES
        ):
            hits.append(norm)
    return sorted(set(hits))


def parse_github_repo(remote_url: str) -> str:
    match = _GITHUB_REMOTE_RE.search(remote_url.strip())
    if not match:
        raise ValueError(f"Konnte kein GitHub-Repo aus Remote-URL erkennen: {remote_url}")
    return match.group(1)


def learning_logs_updated(changed_files: Sequence[str]) -> bool:
    """Prüft deterministisch, ob sowohl learning-log.md als auch harness-log.csv im Diff liegen."""
    normalized = {rg.normalize_path(p) for p in changed_files}
    return _LEARNING_LOG_FILES.issubset(normalized)


def neutralize_issue_closing_keywords(text: str) -> str:
    """Verhindert, dass importierter Review-Text auf GitHub versehentlich Issues schließt."""
    return _CLOSING_DIRECTIVE_RE.sub(r"\1\2Nr. \3", text)


def _query_remote_ref_sha(ref_name: str, *, cwd: str | None = None) -> str | None:
    """Fragt den aktuellen Commit-SHA einer Branch-Ref live von `origin` ab."""
    proc = subprocess.run(
        ["git", "ls-remote", "--heads", "origin", ref_name],
        cwd=cwd,
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        return None
    expected_ref = f"refs/heads/{ref_name}"
    for line in proc.stdout.splitlines():
        parts = line.split("\t", 1)
        if len(parts) == 2 and parts[1].strip() == expected_ref:
            return parts[0].strip()
    return None


def _nonneg_float(val: object) -> float | None:
    if isinstance(val, (int, float)) and not isinstance(val, bool) and math.isfinite(val):
        return float(val) if val >= 0 else None
    return None


def _format_usd_compact(amount: float) -> str:
    return f"${amount:.2f}" if amount >= 1.0 else f"${amount:.4f}"


def _format_review_cost_part(
    git_dir: Path, data: dict[str, object], *, issue: str | None = None
) -> str:
    usage = data.get("usage")
    if not isinstance(usage, dict):
        return ""
    cost = _nonneg_float(usage.get("cost_usd"))
    if cost is None:
        return ""
    part = f", `{_format_usd_compact(cost)}`"

    effective_issue = (issue or "").strip().lstrip("#") or str(data.get("issue") or "").strip()
    branch = str(data.get("branch") or "").strip()
    ledger = git_dir / _REVIEW_COST_LEDGER_FILE
    if not ledger.is_file():
        return part
    try:
        lines = ledger.read_text(encoding="utf-8").splitlines()
    except OSError, UnicodeDecodeError:
        return part
    issue_total = 0.0
    issue_count = 0
    branch_total = 0.0
    branch_count = 0
    for line in lines:
        try:
            item = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(item, dict):
            continue
        item_cost = _nonneg_float(item.get("cost_usd"))
        if item_cost is None:
            continue
        if effective_issue and str(item.get("issue") or "").strip() == effective_issue:
            issue_total += item_cost
            issue_count += 1
        if branch and str(item.get("branch") or "") == branch:
            branch_total += item_cost
            branch_count += 1
    if issue_count > 1:
        part += f", Ticket #{effective_issue} `{_format_usd_compact(issue_total)}` ({issue_count}x)"
    elif branch_count > 1:
        label = f"Ticket #{effective_issue}" if effective_issue else "Branch"
        part += f", {label} `{_format_usd_compact(branch_total)}` ({branch_count}x)"
    return part


def load_local_review_evidence(
    git_dir: Path,
    *,
    head_sha: str,
    base_branch: str,
    expected_merge_base: str | None = None,
    issue: str | None = None,
) -> tuple[str | None, str | None]:
    """Lädt ein aktuelles, sauberes lokales Review aus `.git/local-review.json`."""
    state_path = git_dir / _LOCAL_REVIEW_STATE_FILE
    if not state_path.is_file():
        return None, None

    try:
        data = json.loads(state_path.read_text(encoding="utf-8"))
    except OSError, UnicodeDecodeError, json.JSONDecodeError:
        return None, f"Hinweis: `{state_path}` ist unlesbar und wird ignoriert."

    if not isinstance(data, dict):
        return None, f"Hinweis: `{state_path}` hat unerwartetes Format und wird ignoriert."

    recorded_sha = str(data.get("head_sha", "")).strip().lower()
    current_sha = head_sha.strip().lower()
    if not recorded_sha or recorded_sha != current_sha:
        return (
            None,
            f"Hinweis: Lokales Review stammt von Commit `{recorded_sha[:8] or '?'}` "
            f"(aktuell: `{current_sha[:8]}`) – nicht automatisch übernommen.",
        )

    if data.get("excluded_files"):
        return None, "Hinweis: Ergo-Teilreview ohne geänderte uv.lock wird ignoriert."
    if data.get("clean_tree") is not True:
        return (
            None,
            "Hinweis: Lokales Review lief auf dirty Arbeitskopie – nicht automatisch übernommen.",
        )

    scope = str(data.get("scope", "")).strip()
    base_ref = str(data.get("base_ref") or "").strip()
    allowed_bases = {base_branch, f"origin/{base_branch}"}
    if not scope.startswith("base:") or base_ref not in allowed_bases:
        return (
            None,
            f"Hinweis: Lokales Review hatte Scope `{scope or '?'}` statt Basis `{base_branch}` "
            "– nicht automatisch übernommen.",
        )

    recorded_mb = str(data.get("merge_base_sha") or "").strip().lower()
    if expected_merge_base and (
        not recorded_mb or recorded_mb != expected_merge_base.strip().lower()
    ):
        return (
            None,
            f"Hinweis: Lokales Review hatte Merge-Base `{recorded_mb[:8] or '?'}` "
            f"statt `origin/{base_branch}` (`{expected_merge_base[:8]}`) "
            "– nicht automatisch übernommen.",
        )

    summary = neutralize_issue_closing_keywords(str(data.get("summary", "")).strip())
    if not summary:
        return None, "Hinweis: Lokales Review enthält keine Zusammenfassung – ignoriert."

    model = neutralize_issue_closing_keywords(str(data.get("model") or "").strip())
    model_part = f", `{model}`" if model else ""
    cost_part = _format_review_cost_part(git_dir, data, issue=issue)
    label = (
        "Ergo-1.0"
        if data.get("backend") == "ergo" or data.get("tool") == "ergo-api"
        else "Codex CLI"
    )
    return f"{label} lokal (`{current_sha[:8]}`, `{scope}`{model_part}{cost_part}): {summary}", None


def load_gate_evidence(
    git_dir: Path, *, head_sha: str, base_branch: str, expected_merge_base: str
) -> tuple[str | None, str | None]:
    try:
        data = json.loads((git_dir / "gate-evidence.json").read_text())
        if (
            not isinstance(data, dict)
            or data["passed"] is not True
            or data["clean_tree"] is not True
            or data["head_sha"] != head_sha
            or not expected_merge_base
            or data["merge_base_sha"] != expected_merge_base
            or not isinstance(data["steps"], list)
            or data["steps"][:3] != ["ruff", "mypy", "pytest"]
            or not isinstance(data["metrics"], dict)
            or type(data["diff_lines"]) is not int
            or data["diff_lines"] < 0
            or type(data["duration_s"]) not in (int, float)
            or not math.isfinite(data["duration_s"])
            or data["duration_s"] < 0
        ):
            raise ValueError
        steps = " | ".join(data["steps"])
        metrics = ", ".join(f"{k}={v}" for k, v in data["metrics"].items())
        line = (
            f"Gate lokal (`{head_sha[:8]}`, {data['duration_s']:.1f}s, "
            f"{data['diff_lines']} LOC): {steps}"
        )
        if metrics:
            line += f" | metrics: {metrics}"
        return neutralize_issue_closing_keywords(" ".join(line.splitlines())), None
    except FileNotFoundError:
        return None, None
    except OSError, ValueError, TypeError, KeyError, OverflowError:
        return None, f"Hinweis: Ungültige oder veraltete Gate-Evidenz für {base_branch}."


def _try_load_repo_local_review(
    base_branch: str,
    *,
    head_branch: str | None = None,
    require_remote_head_sync: bool = False,
    gate: bool = False,
    issue: str | None = None,
    cwd: str | None = None,
) -> tuple[str | None, str | None]:
    """Liest `.git/local-review.json` des aktuellen Repos ohne bestehende Git-Mocks zu brechen."""
    try:
        raw_git_dir = subprocess.run(
            ["git", "rev-parse", "--git-dir"],
            cwd=cwd,
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()
        head_sha = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=cwd,
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()
        base_tracking_sha = subprocess.run(
            ["git", "rev-parse", f"origin/{base_branch}"],
            cwd=cwd,
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()
        merge_base = subprocess.run(
            ["git", "merge-base", f"origin/{base_branch}", "HEAD"],
            cwd=cwd,
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()
    except OSError, subprocess.CalledProcessError:
        return None, None

    base_dir = Path(cwd) if cwd else Path.cwd()
    git_dir = Path(raw_git_dir)
    if not git_dir.is_absolute():
        git_dir = (base_dir / git_dir).resolve()

    if not (git_dir / ("gate-evidence.json" if gate else _LOCAL_REVIEW_STATE_FILE)).is_file():
        return None, None

    if require_remote_head_sync and head_branch:
        live_head = _query_remote_ref_sha(head_branch, cwd=cwd)
        live_base = _query_remote_ref_sha(base_branch, cwd=cwd)
        if live_head != head_sha:
            return (
                None,
                f"Hinweis: Lokaler HEAD (`{head_sha[:8]}`) stimmt nicht mit Remote "
                f"`origin/{head_branch}` (`{(live_head or 'nicht gepusht')[:8]}`) überein – "
                "lokales Review erst nach `git push` automatisch in Compare-URL übernehmen.",
            )
        if live_base != base_tracking_sha:
            return (
                None,
                f"Hinweis: Lokales `origin/{base_branch}` (`{base_tracking_sha[:8]}`) weicht "
                f"vom Live-Remote (`{(live_base or 'unbekannt')[:8]}`) ab – bitte `git fetch` "
                "ausführen und Review gegen aktuellen Basis-Stand prüfen.",
            )

    if gate:
        return load_gate_evidence(
            git_dir,
            head_sha=head_sha,
            base_branch=base_branch,
            expected_merge_base=merge_base,
        )
    return load_local_review_evidence(
        git_dir,
        head_sha=head_sha,
        base_branch=base_branch,
        expected_merge_base=merge_base,
        issue=issue,
    )


def build_pr_body(
    *,
    issue: str | None,
    mode: str,
    summary: str,
    risk_level: rg.RiskLevel,
    verification: str,
    gate_evidence: str | None = None,
    learning_logged: bool = False,
    closes: bool = False,
    cross_model_review: str | None = None,
) -> str:
    if issue:
        issue_keyword = "Closes" if closes else "Refs"
        issue_line = f"{issue_keyword} #{issue}"
    else:
        issue_line = "<!-- Refs #... -->"
    log_box = (
        "- [x] Bei Issue-Abschluss: Eintrag in `docs/learning-log.md` und `docs/harness-log.csv` "
        "(im Diff enthalten)\n"
        if learning_logged
        else "- [ ] Bei Issue-Abschluss: Eintrag in `docs/learning-log.md` und "
        "`docs/harness-log.csv` (noch nicht im Diff)\n"
    )
    review_line = (
        neutralize_issue_closing_keywords(cross_model_review.strip())
        if cross_model_review and cross_model_review.strip()
        else "Wird bei `HIGH`/`CRITICAL` automatisch als PR-Kommentar "
        "erstellt (oder per lokalem `scripts/local_review.py` / frischem Chat ergänzt)."
    )
    evidence = (
        f"- **Real-Scope-Verification (`red`-to-`green`):** {verification}\n"
        if verification
        else ""
    )
    if gate_evidence:
        evidence += f"- **Gate-Evidenz (maschinell):** {gate_evidence}\n"
    return (
        "## Zusammenfassung & Issue\n\n"
        f"- **Issue:** {issue_line}\n"
        f"- **Zusammenarbeits-Modus:** {mode}\n"
        f"- **Erwartete Risikoklasse:** `{risk_level}`\n"
        f"- **Kurzbeschreibung:** {summary}\n\n"
        "## Verification & Review Evidence\n\n"
        f"{evidence}"
        f"- **Cross-Model-Review:** {review_line}\n\n"
        "## Checkliste\n\n"
        "- [x] PR bleibt kompakt und entspricht den Non-Goals des Issues\n"
        "- [x] Keine unbegründeten `# noqa`, `# type: ignore` oder `@pytest.mark.skip`\n"
        f"{log_box}"
    )


def build_compare_url(
    *,
    repo: str,
    base_branch: str,
    head_branch: str,
    title: str,
    body: str,
) -> str:
    query = urllib.parse.urlencode({"expand": "1", "title": title, "body": body})
    return f"https://github.com/{repo}/compare/{base_branch}...{head_branch}?{query}"


def _git_stdout(args: Sequence[str], *, cwd: str | None = None) -> str:
    proc = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, check=True)
    return proc.stdout.strip()


def git_changed_files(base_ref: str, *, cwd: str | None = None) -> list[str]:
    """Delegiert an die zentrale NUL-getrennte Git-Pfaderfassung aus risk_gate."""
    return rg.git_changed_files(base_ref, cwd=cwd)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Erzeugt vorbefüllten 1-Klick-GitHub-PR-Link")
    parser.add_argument("--title", required=True, help="PR-Titel")
    parser.add_argument("--summary", required=True, help="Kurze 1-Satz-Beschreibung")
    parser.add_argument("--verification", default="", help="Lokaler red-to-green Nachweis")
    parser.add_argument("--issue", default=None, help="Issue-Nummer (ohne #)")
    parser.add_argument(
        "--closes",
        action="store_true",
        help="Schreibt 'Closes #<issue>' statt Standard 'Refs #<issue>' (nur ohne VM-103-Deploy)",
    )
    parser.add_argument(
        "--mode",
        default="KI-Entwurf nach Spec (IaC / CI / Boilerplate / Test-Gerüste)",
        help="Zusammenarbeits-Modus",
    )
    parser.add_argument("--base", default="main", help="Ziel-Branch (Standard: main)")
    parser.add_argument(
        "--review-summary",
        default=None,
        help="Expliziter Cross-Model-Review-Nachweis (überschreibt `.git/local-review.json`)",
    )
    parser.add_argument(
        "--print-body",
        action="store_true",
        help="Gibt statt der Compare-URL den fertigen Markdown-PR-Body direkt auf stdout aus",
    )
    args = parser.parse_args(argv)

    remote_url = _git_stdout(["remote", "get-url", "origin"])
    repo = parse_github_repo(remote_url)
    branch = _git_stdout(["rev-parse", "--abbrev-ref", "HEAD"])
    changed = git_changed_files(f"origin/{args.base}")
    if args.closes:
        deploy_hits = find_vm103_deploy_paths(changed)
        if deploy_hits:
            preview = ", ".join(deploy_hits[:5])
            parser.error(
                "`--closes` ist bei VM-103-Deploy-Pfaden unzulässig (ADR 0001: 2-stufiges "
                f"red-to-green, stattdessen Standard `Refs #` nutzen): {preview}"
            )
    risk_level, _ = rg.classify_paths(changed)
    cross_model_review = args.review_summary
    if cross_model_review is None:
        cross_model_review, stale_note = _try_load_repo_local_review(
            args.base,
            head_branch=branch,
            require_remote_head_sync=not args.print_body,
            issue=args.issue,
        )
        if stale_note:
            sys.stderr.write(stale_note + "\n")
    gate_line, note = _try_load_repo_local_review(
        args.base, head_branch=branch, require_remote_head_sync=not args.print_body, gate=True
    )
    if note:
        sys.stderr.write(note + "\n")
    if not args.verification.strip() and find_vm103_deploy_paths(changed):
        parser.error("Bei Deploy-Pfaden ist --verification mit Pre-Merge-Nachweis erforderlich")
    if not args.verification.strip() and not gate_line:
        parser.error("--verification oder gültige Gate-Evidenz erforderlich")
    body = build_pr_body(
        gate_evidence=gate_line,
        issue=args.issue,
        mode=args.mode,
        summary=args.summary,
        risk_level=risk_level,
        verification=args.verification,
        learning_logged=learning_logs_updated(changed),
        closes=args.closes,
        cross_model_review=cross_model_review,
    )
    if args.print_body:
        sys.stdout.write(body)
        return 0
    url = build_compare_url(
        repo=repo,
        base_branch=args.base,
        head_branch=branch,
        title=args.title,
        body=body,
    )
    sys.stdout.write(url + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
