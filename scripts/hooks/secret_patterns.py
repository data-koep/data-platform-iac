#!/usr/bin/env python3
"""Deterministische Secret- & Sensible-Dateien-Erkennung (reine Stdlib, SSoT für Hooks)."""

from __future__ import annotations

import posixpath
import re

SECRET_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("openrouter_key", re.compile(r"\bsk-or-v1-[A-Za-z0-9]{16,}\b")),
    ("openai_or_anthropic_key", re.compile(r"\bsk-(?:ant|proj|live)-[A-Za-z0-9_-]{16,}\b")),
    ("private_key_header", re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH |DSA )?PRIVATE KEY-----")),
    ("github_pat", re.compile(r"\b(?:ghp|gho|ghu|ghs)_[A-Za-z0-9]{20,}\b")),
    ("github_fine_grained_pat", re.compile(r"\bgithub_pat_[A-Za-z0-9_]{22,}\b")),
    ("gcp_api_key", re.compile(r"\bAIza[0-9A-Za-z_-]{35}\b")),
    ("gcp_service_account_key", re.compile(r'"type"\s*:\s*"service_account"')),
    (
        "hardcoded_secret_assignment",
        re.compile(
            r"""(?i)\b(?:api_key|secret_key|password|access_token|private_key)\s*[:=]\s*["']([^\s"']{16,})["']"""
        ),
    ),
]

PLACEHOLDER_HINTS = (
    "change_me",
    "example",
    "dummy",
    "placeholder",
    "test_password",
    "test_token",
    "fake_",
    "not_a_secret",
    "xxxxxxxx",
)

_SENSITIVE_KEYFILE_RE = re.compile(
    r"(?:^|/)(?:.*service[-_]?account.*\.json|gcp-[^/]+\.json|.*credentials.*\.json|[^/]+\.(?:pem|key))$",
    re.IGNORECASE,
)


def is_env_filename(norm_path: str) -> bool:
    name = posixpath.basename(norm_path).lower()
    return name == ".env" or (name.startswith(".env.") and name != ".env.example")


def is_sensitive_keyfile(norm_path: str) -> bool:
    low = norm_path.lower()
    if low.endswith(".example"):
        return False
    return bool(_SENSITIVE_KEYFILE_RE.search(norm_path))


def scan_text_for_secrets(text: str, filename: str = "") -> list[str]:
    """Scannt Text zeilenweise gegen bekannte Secret-Muster (inkl. Platzhalter-Filter)."""
    findings: list[str] = []
    for line_no, line in enumerate(text.splitlines(), start=1):
        low = line.lower()
        if any(hint in low for hint in PLACEHOLDER_HINTS):
            continue
        for rule_name, pattern in SECRET_PATTERNS:
            if pattern.search(line):
                loc = f"{filename}:{line_no}" if filename else f"line {line_no}"
                findings.append(f"{rule_name} ({loc})")
    return findings
