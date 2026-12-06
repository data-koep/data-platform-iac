#!/usr/bin/env python3
"""Deterministisches Pfad-basiertes Risk Gate für Pull Requests (ADR 0001).

Klassifiziert geänderte Dateien objektiv in LOW / STANDARD / HIGH / CRITICAL
und erzwingt bei HIGH / CRITICAL:
1. Menschlich gesetztes GitHub-Label (`verified:high` bzw. `verified:critical`).
2. Nachweis-Evidenz: ENTWEDER ausgefüllter Abschnitt `## Verification & Review Evidence`
   im PR-Body ODER ein aktueller, Commit-gebundener Cross-Model-Review-Kommentar
   (`<!-- ai-cross-model-review:sha=<HEAD_SHA> -->`).
"""

from __future__ import annotations

import argparse
import json
import os
import posixpath
import re
import subprocess
import sys
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

RiskLevel = Literal["LOW", "STANDARD", "HIGH", "CRITICAL"]

_RISK_ORDER: dict[RiskLevel, int] = {
    "LOW": 0,
    "STANDARD": 1,
    "HIGH": 2,
    "CRITICAL": 3,
}

_CRITICAL_EXACT: frozenset[str] = frozenset(
    {
        "AGENTS.md",
        ".github/CODEOWNERS",
        "scripts/run-playbook.sh",
        "tests/test_agent_hooks.py",
        "tests/test_repo_policies.py",
        "tests/test_ai_review.py",
        "tests/test_run_playbook.py",
    }
)
_CRITICAL_PREFIXES: tuple[str, ...] = (
    ".github/workflows/",
    "scripts/hooks/",
    "scripts/ci/",
    ".agents/",
    "ansible/playbooks/00-proxmox",
)

_HIGH_EXACT: frozenset[str] = frozenset(
    {
        "pyproject.toml",
        "uv.lock",
    }
)
_HIGH_PREFIXES: tuple[str, ...] = (
    "dbt/",
    "ansible/",
    "dagu/",
)
_HIGH_BASENAME_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"(?:^|.*-)compose.*\.ya?ml$", re.IGNORECASE),
    re.compile(r"^dockerfile(?:\..+)?$", re.IGNORECASE),
)

_LOW_EXACT: frozenset[str] = frozenset(
    {
        ".gitignore",
        ".yamllint.yml",
        ".github/PULL_REQUEST_TEMPLATE.md",
    }
)
_LOW_PREFIXES: tuple[str, ...] = (
    "docs/",
    ".github/ISSUE_TEMPLATE/",
)

_EVIDENCE_HEADING_RE = re.compile(r"(?im)^##\s+Verification\s*&\s*Review\s+Evidence\s*$")
_NEXT_H2_RE = re.compile(r"(?m)^##\s+")
_HTML_COMMENT_RE = re.compile(r"<!--.*?-->", re.DOTALL)
_UNCHECKED_BOX_RE = re.compile(r"^\s*[-*]\s*\[\s\]\s*.*$")
_AI_REVIEW_MARKER_RE = re.compile(r"<!--\s*ai-cross-model-review:sha=([0-9a-f]{7,64})\s*-->")
_CLOSES_ISSUE_RE = re.compile(r"(?i)\b(?:closes|fixes|resolves)\s+#\d+\b")
_LEARNING_LOG_FILES: frozenset[str] = frozenset({"docs/learning-log.md", "docs/harness-log.csv"})
_HARNESS_EXACT: frozenset[str] = frozenset(
    {
        "AGENTS.md",
        ".github/CODEOWNERS",
        "scripts/run-playbook.sh",
    }
)
_HARNESS_PREFIXES: tuple[str, ...] = (
    ".github/workflows/",
    "scripts/hooks/",
    "scripts/ci/",
    ".agents/",
)
_PLACEHOLDER_VALUES: frozenset[str] = frozenset(
    {
        "tbd",
        "todo",
        "n/a",
        "na",
        "none",
        "-",
        "...",
        "placeholder",
    }
)
_MIN_EVIDENCE_CHARS = 15


@dataclass(frozen=True)
class GateResult:
    risk_level: RiskLevel
    passed: bool
    required_label: str | None
    reasons: tuple[str, ...]
    matched_paths: dict[RiskLevel, tuple[str, ...]]
    learning_log_note: str | None = None


def normalize_path(raw_path: str) -> str:
    norm = raw_path.strip().replace("\\", "/")
    while norm.startswith("./"):
        norm = norm[2:]
    return norm


def classify_path(raw_path: str) -> RiskLevel:
    """Ordnet einen Repo-relativen Pfad deterministisch einer Risikoklasse zu."""
    path = normalize_path(raw_path)
    base = posixpath.basename(path)

    if path in _CRITICAL_EXACT or any(path.startswith(pref) for pref in _CRITICAL_PREFIXES):
        return "CRITICAL"

    if (
        path in _HIGH_EXACT
        or any(path.startswith(pref) for pref in _HIGH_PREFIXES)
        or path.lower().endswith(".sql")
        or any(pat.search(base) for pat in _HIGH_BASENAME_PATTERNS)
    ):
        return "HIGH"

    if (
        path in _LOW_EXACT
        or any(path.startswith(pref) for pref in _LOW_PREFIXES)
        or path.lower().endswith(".md")
    ):
        return "LOW"

    return "STANDARD"


def classify_paths(
    paths: Sequence[str],
) -> tuple[RiskLevel, dict[RiskLevel, tuple[str, ...]]]:
    """Ermittelt die höchste Risikoklasse über alle geänderten Pfade."""
    buckets: dict[RiskLevel, list[str]] = {
        "LOW": [],
        "STANDARD": [],
        "HIGH": [],
        "CRITICAL": [],
    }
    highest: RiskLevel = "LOW"
    for raw in paths:
        norm = normalize_path(raw)
        if not norm:
            continue
        lvl = classify_path(norm)
        buckets[lvl].append(norm)
        if _RISK_ORDER[lvl] > _RISK_ORDER[highest]:
            highest = lvl
    frozen = {lvl: tuple(sorted(set(items))) for lvl, items in buckets.items()}
    return highest, frozen


def extract_evidence_section(pr_body: str) -> str:
    """Extrahiert den Inhalt unter `## Verification & Review Evidence` ohne HTML-Kommentare."""
    match = _EVIDENCE_HEADING_RE.search(pr_body)
    if not match:
        return ""
    rest = pr_body[match.end() :]
    next_h2 = _NEXT_H2_RE.search(rest)
    section = rest[: next_h2.start()] if next_h2 else rest
    return _HTML_COMMENT_RE.sub("", section)


def has_filled_evidence(pr_body: str) -> bool:
    """Prüft, ob der Evidenz-Abschnitt substantiellen Inhalt statt leerer Platzhalter enthält."""
    section = extract_evidence_section(pr_body)
    if not section.strip():
        return False

    meaningful_lines: list[str] = []
    for raw_line in section.splitlines():
        line = raw_line.strip()
        if not line or _UNCHECKED_BOX_RE.match(line):
            continue
        cleaned = re.sub(r"^[-*]\s*(?:\[[xX]\]\s*)?", "", line).strip()
        if ":" in cleaned:
            _, after_colon = cleaned.split(":", 1)
            candidate = after_colon.strip().strip("`*_")
        else:
            candidate = cleaned.strip("`*_")
        if not candidate or candidate.lower() in _PLACEHOLDER_VALUES:
            continue
        meaningful_lines.append(candidate)

    total_chars = sum(len(line) for line in meaningful_lines)
    return bool(meaningful_lines) and total_chars >= _MIN_EVIDENCE_CHARS


def _iter_comment_bodies(comments: str | Sequence[str]) -> list[str]:
    """Zerlegt Bot-Kommentare robust (JSON-Liste aus CI oder einzelner Kommentar-String)."""
    if not isinstance(comments, str):
        return [str(item) for item in comments if str(item).strip()]
    stripped = comments.strip()
    if not stripped:
        return []
    if stripped.startswith("["):
        try:
            parsed = json.loads(stripped)
            if isinstance(parsed, list) and all(isinstance(x, str) for x in parsed):
                return [item for item in parsed if item.strip()]
        except json.JSONDecodeError:
            pass
    return [comments]


def has_current_ai_review(comments_text: str | Sequence[str], head_sha: str) -> bool:
    """Prüft ausschließlich die erste nicht-leere Zeile jedes Bot-Kommentars auf den SHA-Marker."""
    clean_sha = head_sha.strip().lower()
    if len(clean_sha) < 7:
        return False
    for comment in _iter_comment_bodies(comments_text):
        first_line = next((line.strip() for line in comment.splitlines() if line.strip()), "")
        match = _AI_REVIEW_MARKER_RE.fullmatch(first_line)
        if not match:
            continue
        reviewed_sha = match.group(1).lower()
        if clean_sha == reviewed_sha or clean_sha.startswith(reviewed_sha):
            return True
    return False


def _is_harness_path(normalized_path: str) -> bool:
    return normalized_path in _HARNESS_EXACT or normalized_path.startswith(_HARNESS_PREFIXES)


def learning_log_status(changed_paths: Sequence[str], pr_body: str) -> str | None:
    """Erzeugt eine nicht-blockierende Status-Zeile zum Learning-/Harness-Log-Stand."""
    normalized = {normalize_path(p) for p in changed_paths if p.strip()}
    has_both = _LEARNING_LOG_FILES.issubset(normalized)
    if has_both:
        return (
            "Learning- & Harness-Log im PR aktualisiert "
            "(`docs/learning-log.md` + `docs/harness-log.csv`)."
        )
    body_without_comments = _HTML_COMMENT_RE.sub("", pr_body)
    is_issue_close = bool(_CLOSES_ISSUE_RE.search(body_without_comments))
    is_harness_change = any(_is_harness_path(p) for p in normalized)
    if is_issue_close or is_harness_change:
        missing = sorted(_LEARNING_LOG_FILES - normalized)
        missing_str = ", ".join(f"`{p}`" for p in missing)
        reason = "Issue-Abschluss" if is_issue_close else "Harness-/CI-Änderung"
        return (
            f"Hinweis ({reason}): {missing_str} noch nicht ergänzt (optional, nicht blockierend)."
        )
    return None


def evaluate_pr(
    changed_paths: Sequence[str],
    pr_body: str,
    labels: Iterable[str],
    *,
    head_sha: str = "",
    review_comments: str | Sequence[str] = "",
) -> GateResult:
    """Bewertet einen PR deterministisch anhand von Pfaden, PR-Evidenz/Review und Labels."""
    risk_level, matched = classify_paths(changed_paths)
    label_set = {lbl.strip().lower() for lbl in labels if lbl.strip()}
    log_note = learning_log_status(changed_paths, pr_body)

    if risk_level in {"LOW", "STANDARD"}:
        return GateResult(
            risk_level=risk_level,
            passed=True,
            required_label=None,
            reasons=(f"Risikoklasse {risk_level}: deterministische CI-Checks genügen.",),
            matched_paths=matched,
            learning_log_note=log_note,
        )

    reasons: list[str] = []
    if risk_level == "CRITICAL":
        required_label = "verified:critical"
        has_label = "verified:critical" in label_set
    else:
        required_label = "verified:high"
        has_label = bool(label_set & {"verified:high", "verified:critical"})

    if not has_label:
        reasons.append(
            f"Fehlendes menschliches Freigabe-Label `{required_label}` "
            "(nach Prüfung des Reviews auf GitHub mit 1 Klick setzen)."
        )

    body_evidence_ok = has_filled_evidence(pr_body)
    if not body_evidence_ok:
        reasons.append(
            "Abschnitt `## Verification & Review Evidence` im PR-Body fehlt oder enthält "
            "noch keine konkrete Nachweis-Evidenz (`red`-to-`green` / Real-Scope-Output)."
        )

    ai_review_current = has_current_ai_review(review_comments, head_sha)
    if not reasons:
        review_note = (
            " + aktuelles Bot-AI-Review für diesen Commit vorhanden" if ai_review_current else ""
        )
        reasons.append(
            f"Risikoklasse {risk_level}: Label `{required_label}` und Evidenz-Block vorhanden"
            f"{review_note}."
        )

    return GateResult(
        risk_level=risk_level,
        passed=has_label and body_evidence_ok,
        required_label=required_label,
        reasons=tuple(reasons),
        matched_paths=matched,
        learning_log_note=log_note,
    )


def git_changed_files(base_ref: str, *, cwd: str | None = None) -> list[str]:
    """Liefert alle geänderten Repo-Pfade unverändert (--no-renames, --no-relative, NUL-Bytes)."""
    proc = subprocess.run(
        [
            "git",
            "diff",
            "--no-renames",
            "--no-relative",
            "--name-only",
            "-z",
            f"{base_ref}...HEAD",
        ],
        cwd=cwd,
        capture_output=True,
        check=True,
    )
    return [os.fsdecode(path) for path in proc.stdout.split(b"\0") if path]


def format_summary(result: GateResult) -> str:
    status = "PASS" if result.passed else "FAIL"
    lines = [
        f"### Risk Gate: `{result.risk_level}` — **{status}**",
        "",
    ]
    for lvl in ("CRITICAL", "HIGH", "STANDARD", "LOW"):
        typed_lvl: RiskLevel = lvl
        items = result.matched_paths[typed_lvl]
        if items:
            preview = ", ".join(f"`{p}`" for p in items[:10])
            suffix = f" (+{len(items) - 10} weitere)" if len(items) > 10 else ""
            lines.append(f"- **{lvl} ({len(items)}):** {preview}{suffix}")
    lines.append("")
    for reason in result.reasons:
        lines.append(f"- {reason}")
    if result.learning_log_note:
        lines.append(f"- **Learning-Log:** {result.learning_log_note}")
    return "\n".join(lines) + "\n"


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Pfadbasiertes PR Risk Gate (ADR 0001)")
    parser.add_argument(
        "--base-ref",
        default="origin/main",
        help="Git-Referenz für den Diff (Standard: origin/main)",
    )
    parser.add_argument(
        "--files",
        nargs="*",
        default=None,
        help="Explizite Liste geänderter Pfade (überschreibt git diff)",
    )
    parser.add_argument(
        "--pr-body-file",
        type=Path,
        default=None,
        help="Pfad zu Datei mit dem PR-Body (Fallback: Env PR_BODY)",
    )
    parser.add_argument(
        "--review-comments-file",
        type=Path,
        default=None,
        help="Optionaler Pfad zu Datei mit bestehenden PR-Kommentaren",
    )
    parser.add_argument(
        "--head-sha",
        default=None,
        help="Aktueller PR-Head-Commit-SHA (Fallback: Env HEAD_SHA)",
    )
    parser.add_argument(
        "--labels",
        default=None,
        help="Komma-getrennte PR-Labels (Fallback: Env PR_LABELS)",
    )
    args = parser.parse_args(argv)

    changed = list(args.files) if args.files is not None else git_changed_files(args.base_ref)
    if args.pr_body_file is not None:
        pr_body = args.pr_body_file.read_text(encoding="utf-8")
    else:
        pr_body = os.environ.get("PR_BODY", "")

    if args.review_comments_file is not None and args.review_comments_file.is_file():
        review_comments = args.review_comments_file.read_text(encoding="utf-8")
    else:
        review_comments = os.environ.get("PR_COMMENTS", "")

    head_sha = args.head_sha if args.head_sha is not None else os.environ.get("HEAD_SHA", "")
    raw_labels = args.labels if args.labels is not None else os.environ.get("PR_LABELS", "")
    labels = [lbl.strip() for lbl in raw_labels.split(",") if lbl.strip()]

    result = evaluate_pr(
        changed,
        pr_body,
        labels,
        head_sha=head_sha,
        review_comments=review_comments,
    )
    summary = format_summary(result)
    sys.stdout.write(summary)

    step_summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if step_summary:
        with Path(step_summary).open("a", encoding="utf-8") as fh:
            fh.write(summary)

    return 0 if result.passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
