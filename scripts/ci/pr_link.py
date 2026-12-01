#!/usr/bin/env python3
"""Erzeugt einen vorbefüllten 1-Klick-GitHub-PR-Link ohne GitHub-Token (ADR 0001).

Ermittelt aktuellen Branch, geänderte Dateien und Risikoklasse aus `risk_gate.py`
und kodiert Titel + fertigen PR-Body direkt in die GitHub-Compare-URL.
"""

from __future__ import annotations

import argparse
import re
import subprocess
import sys
import urllib.parse
from collections.abc import Sequence

import risk_gate as rg

_GITHUB_REMOTE_RE = re.compile(
    r"(?:git@github\.com:|https://github\.com/)([^/\s]+/[^/\s.]+?)(?:\.git)?$"
)


def parse_github_repo(remote_url: str) -> str:
    match = _GITHUB_REMOTE_RE.search(remote_url.strip())
    if not match:
        raise ValueError(f"Konnte kein GitHub-Repo aus Remote-URL erkennen: {remote_url}")
    return match.group(1)


def build_pr_body(
    *,
    issue: str | None,
    mode: str,
    summary: str,
    risk_level: rg.RiskLevel,
    verification: str,
) -> str:
    issue_line = f"Closes #{issue}" if issue else "<!-- Closes #... -->"
    return (
        "## Zusammenfassung & Issue\n\n"
        f"- **Issue:** {issue_line}\n"
        f"- **Zusammenarbeits-Modus:** {mode}\n"
        f"- **Erwartete Risikoklasse:** `{risk_level}`\n"
        f"- **Kurzbeschreibung:** {summary}\n\n"
        "## Verification & Review Evidence\n\n"
        f"- **Real-Scope-Verification (`red`-to-`green`):** {verification}\n"
        "- **Cross-Model-Review:** Wird bei `HIGH`/`CRITICAL` automatisch als PR-Kommentar "
        "erstellt (oder per frischem Chat ergänzt).\n\n"
        "## Checkliste\n\n"
        "- [x] PR bleibt kompakt und entspricht den Non-Goals des Issues\n"
        "- [x] Keine unbegründeten `# noqa`, `# type: ignore` oder `@pytest.mark.skip`\n"
        "- [ ] Bei Issue-Abschluss: Eintrag in `docs/learning-log.md` und `docs/harness-log.csv`\n"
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


def _git_stdout(args: Sequence[str]) -> str:
    proc = subprocess.run(["git", *args], capture_output=True, text=True, check=True)
    return proc.stdout.strip()


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Erzeugt vorbefüllten 1-Klick-GitHub-PR-Link")
    parser.add_argument("--title", required=True, help="PR-Titel")
    parser.add_argument("--summary", required=True, help="Kurze 1-Satz-Beschreibung")
    parser.add_argument("--verification", required=True, help="Lokaler red-to-green Nachweis")
    parser.add_argument("--issue", default=None, help="Issue-Nummer (ohne #)")
    parser.add_argument(
        "--mode",
        default="KI-Entwurf nach Spec (IaC / CI / Boilerplate / Test-Gerüste)",
        help="Zusammenarbeits-Modus",
    )
    parser.add_argument("--base", default="main", help="Ziel-Branch (Standard: main)")
    args = parser.parse_args(argv)

    remote_url = _git_stdout(["remote", "get-url", "origin"])
    repo = parse_github_repo(remote_url)
    branch = _git_stdout(["rev-parse", "--abbrev-ref", "HEAD"])
    changed = [
        line.strip()
        for line in _git_stdout(["diff", "--name-only", f"origin/{args.base}...HEAD"]).splitlines()
        if line.strip()
    ]
    risk_level, _ = rg.classify_paths(changed)
    body = build_pr_body(
        issue=args.issue,
        mode=args.mode,
        summary=args.summary,
        risk_level=risk_level,
        verification=args.verification,
    )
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
