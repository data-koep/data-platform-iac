#!/usr/bin/env python3
"""Antigravity PreToolUse Hook H1: Guard gegen irreversible / destruktive Shell-Kommandos.

Vertrag:
- `decision` ist Pflichtfeld (Workspace-Hooks laufen bei leerem/ungültigem Output Fail-Open).
- Unauffällige Kommandos -> `{"decision": "allow"}` (Exit 0).
- Destruktive / irreversible Kommandos -> `{"decision": "force_ask", "reason": "..."}` (Exit 0).
- Parser-/Payload-Fehler -> Fail-Safe `force_ask` (Exit 0).
"""

from __future__ import annotations

import json
import posixpath
import re
import shlex
import sys
from typing import Any

_SAFE_SEARCH_CMDS = frozenset({"grep", "egrep", "fgrep", "rg", "ag", "ack", "man"})

_SSH_VALUE_OPTS = frozenset(
    {
        "-B",
        "-b",
        "-c",
        "-D",
        "-E",
        "-e",
        "-F",
        "-I",
        "-i",
        "-J",
        "-L",
        "-l",
        "-m",
        "-O",
        "-o",
        "-p",
        "-Q",
        "-R",
        "-S",
        "-W",
        "-w",
    }
)
_SUDO_VALUE_OPTS = frozenset({"-u", "-g", "-C", "-h", "-p", "-r", "-t", "-T", "-U", "-D", "-R"})
_ENV_VALUE_OPTS = frozenset({"-u", "-C", "-S"})

_ENV_ASSIGN_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=.*$")
_SQL_DESTRUCTIVE_RE = re.compile(
    r"(?i)\b(?:DROP\s+(?:DATABASE|SCHEMA|TABLE)\b|TRUNCATE\s+(?:TABLE\s+)?[A-Za-z_\"`][A-Za-z0-9_.\"`]*)"
)
_CRITICAL_RM_PREFIXES = (
    "/opt/stacks",
    "/srv/data",
    "/var/lib/docker",
    "/var/lib/postgresql",
    "/data",
)
_PLAYBOOK_SAFE_FLAGS = frozenset(
    {
        "--check",
        "-C",
        "--syntax-check",
        "--limit",
        "-l",
        "--list-tasks",
        "--list-tags",
        "--list-hosts",
    }
)
_CMD_SUB_RE = re.compile(r"\$\(([^()]+)\)|`([^`]+)`")


def _emit(payload: dict[str, Any]) -> None:
    sys.stdout.write(json.dumps(payload, ensure_ascii=False) + "\n")


def _fail_safe(detail: str) -> None:
    _emit(
        {
            "decision": "force_ask",
            "reason": f"Guard-Parser-Fehler ({detail}): manuelle Prüfung erforderlich.",
        }
    )


def _split_shell_segments(command: str) -> list[str]:
    segments: list[str] = []
    buf: list[str] = []
    in_single = False
    in_double = False
    escaped = False
    i = 0
    n = len(command)

    while i < n:
        ch = command[i]
        if escaped:
            buf.append(ch)
            escaped = False
            i += 1
            continue
        if ch == "\\" and not in_single:
            buf.append(ch)
            escaped = True
            i += 1
            continue
        if ch == "'" and not in_double:
            in_single = not in_single
            buf.append(ch)
            i += 1
            continue
        if ch == '"' and not in_single:
            in_double = not in_double
            buf.append(ch)
            i += 1
            continue

        if not in_single and not in_double:
            if ch in ";\n":
                seg = "".join(buf).strip()
                if seg:
                    segments.append(seg)
                buf = []
                i += 1
                continue
            if ch in "&|":
                prev = buf[-1] if buf else ""
                nxt = command[i + 1] if i + 1 < n else ""
                if ch == "&" and nxt == ">":
                    op = "&>>" if (i + 2 < n and command[i + 2] == ">") else "&>"
                    buf.append(f" {op} ")
                    i += len(op)
                    continue
                if ch == "&" and prev == ">":
                    buf.append(ch)
                    i += 1
                    continue
                seg = "".join(buf).strip()
                if seg:
                    segments.append(seg)
                buf = []
                i += 2 if (i + 1 < n and command[i + 1] == ch) else 1
                continue

        buf.append(ch)
        i += 1

    tail = "".join(buf).strip()
    if tail:
        segments.append(tail)
    return segments


def _tokenize(segment: str) -> list[str]:
    try:
        return shlex.split(segment, posix=True)
    except ValueError:
        return segment.split()


def _strip_wrappers(tokens: list[str]) -> list[str]:
    idx = 0
    n = len(tokens)
    while idx < n:
        tok = tokens[idx]
        if _ENV_ASSIGN_RE.match(tok):
            idx += 1
            continue
        base = posixpath.basename(tok)
        if base in {"command", "nohup", "time", "exec"}:
            idx += 1
            continue
        if base == "sudo":
            idx += 1
            while idx < n and tokens[idx].startswith("-"):
                opt = tokens[idx]
                idx += 1
                if opt == "--":
                    break
                if opt in _SUDO_VALUE_OPTS and idx < n:
                    idx += 1
            continue
        if base == "env":
            idx += 1
            while idx < n and (tokens[idx].startswith("-") or _ENV_ASSIGN_RE.match(tokens[idx])):
                opt = tokens[idx]
                idx += 1
                if opt == "--":
                    break
                if opt in _ENV_VALUE_OPTS and idx < n:
                    idx += 1
            continue
        break
    return tokens[idx:]


def _extract_ssh_remote_cmd(tokens: list[str]) -> str | None:
    i = 1
    n = len(tokens)
    while i < n:
        tok = tokens[i]
        if tok == "--":
            i += 1
            break
        if tok.startswith("-") and len(tok) >= 2:
            i += 2 if tok in _SSH_VALUE_OPTS else 1
            continue
        i += 1
        break
    if i < n:
        return " ".join(tokens[i:]).strip() or None
    return None


def _extract_shell_c_cmd(tokens: list[str]) -> str | None:
    for i in range(1, len(tokens)):
        tok = tokens[i]
        if tok == "--":
            break
        if (
            tok.startswith("-")
            and not tok.startswith("--")
            and "c" in tok[1:]
            and i + 1 < len(tokens)
        ):
            return tokens[i + 1]
    return None


def _is_critical_rm_target(arg: str) -> bool:
    cleaned = arg.strip().strip("'\"")
    if not cleaned:
        return False
    norm = posixpath.normpath(cleaned)
    if norm == "/":
        return True
    return any(norm == pref or norm.startswith(pref + "/") for pref in _CRITICAL_RM_PREFIXES)


def _check_docker(tokens: list[str], cmd0: str) -> str | None:
    args = tokens[1:]
    if cmd0 == "docker-compose":
        sub_tokens = args
        is_compose = True
    else:
        i = 0
        while i < len(args) and args[i].startswith("-"):
            opt = args[i]
            i += 1
            if opt in {"-H", "--host", "--context", "--config", "-l", "--log-level"} and i < len(
                args
            ):
                i += 1
        if i >= len(args):
            return None
        sub = args[i]
        rest = args[i + 1 :]
        if sub == "compose":
            is_compose = True
            sub_tokens = rest
        elif sub == "volume" and rest and rest[0] in {"rm", "remove", "prune"}:
            return f"Destruktiver Docker-Volume-Befehl (`docker volume {rest[0]}`)"
        elif sub == "system" and rest and rest[0] == "prune":
            return "Destruktiver Docker-Bereinigungsbefehl (`docker system prune`)"
        else:
            return None

    if is_compose:
        j = 0
        compose_val_opts = {
            "-f",
            "--file",
            "-p",
            "--project-name",
            "--project-directory",
            "--env-file",
            "--profile",
        }
        while j < len(sub_tokens) and sub_tokens[j].startswith("-"):
            opt = sub_tokens[j]
            j += 1
            if opt in compose_val_opts and j < len(sub_tokens):
                j += 1
        if j < len(sub_tokens) and sub_tokens[j] == "down":
            for a in sub_tokens[j + 1 :]:
                if a == "--volumes" or (
                    a.startswith("-") and not a.startswith("--") and "v" in a[1:]
                ):
                    return "Irreversibler Volume-Verlust (`docker compose down -v/--volumes`)"
    return None


def _check_git(tokens: list[str]) -> str | None:
    i = 1
    git_val_opts = {"-C", "-c", "--git-dir", "--work-tree", "--namespace"}
    while i < len(tokens) and tokens[i].startswith("-"):
        opt = tokens[i]
        i += 1
        if opt in git_val_opts and i < len(tokens):
            i += 1
    if i >= len(tokens):
        return None
    sub = tokens[i]
    rest = tokens[i + 1 :]
    if sub == "push":
        for a in rest:
            if a == "--force" or a.startswith("--force-"):
                return f"Irreversibler History-Rewrite (`git push {a}`)"
            if a.startswith("-") and not a.startswith("--") and "f" in a[1:]:
                return f"Irreversibler History-Rewrite (`git push {a}`)"
    if sub == "reset" and "--hard" in rest:
        return "Irreversibler Arbeitskopie-Reset (`git reset --hard`)"
    return None


def _check_rm(tokens: list[str]) -> str | None:
    has_recursive = False
    has_force = False
    targets: list[str] = []
    after_dd = False
    for tok in tokens[1:]:
        if not after_dd and tok == "--":
            after_dd = True
            continue
        if not after_dd and tok.startswith("-"):
            if tok == "--recursive":
                has_recursive = True
            elif tok == "--force":
                has_force = True
            elif not tok.startswith("--"):
                flags = tok[1:]
                if "r" in flags or "R" in flags:
                    has_recursive = True
                if "f" in flags:
                    has_force = True
        else:
            targets.append(tok)

    if has_recursive and has_force:
        for t in targets:
            if _is_critical_rm_target(t):
                return f"Destruktives rekursives Löschen eines kritischen Pfads (`rm -rf {t}`)"
    return None


_GH_BLOCKED_TOP_CMDS = frozenset({"api", "label", "secret", "variable", "ruleset"})
_GH_BLOCKED_SUBCMDS: dict[str, frozenset[str]] = {
    "pr": frozenset({"edit", "merge", "review", "close", "reopen", "ready"}),
    "issue": frozenset({"edit", "delete", "close", "reopen"}),
    "repo": frozenset({"edit", "delete", "archive", "rename", "deploy-key"}),
    "auth": frozenset({"login", "refresh", "setup-git", "token"}),
}


def _check_gh(tokens: list[str], segment: str = "") -> str | None:
    """Schützt GitHub-Governance (PR-Labels, Merges, Rulesets, Secrets) vor stillem Agent-Bypass."""
    rest = tokens[1:]
    # Nur exaktes `gh <cmd> [<subcmd>] --help` ohne Kommentare/Redirects/Expansionen erlauben
    # (`-h` bleibt gesperrt, da es bei `gh auth` für `--hostname` steht).
    if (
        not any(ch in segment for ch in "#<>$`")
        and len(rest) in {2, 3}
        and rest[-1] == "--help"
        and all(re.fullmatch(r"[a-z][a-z-]*", t) for t in rest[:-1])
    ):
        return None
    pos_args: list[str] = []
    i = 1
    while i < len(tokens):
        tok = tokens[i]
        if tok == "--":
            pos_args.extend(tokens[i + 1 :])
            break
        if tok in {"-R", "--repo"} and i + 1 < len(tokens):
            i += 2
            continue
        if tok.startswith("-"):
            i += 1
            continue
        pos_args.append(tok)
        i += 1

    if not pos_args:
        return None
    top = pos_args[0]
    if top in _GH_BLOCKED_TOP_CMDS:
        return f"GitHub-CLI-Governance-/API-Aktion (`gh {top}`)"
    sub = pos_args[1] if len(pos_args) > 1 else ""
    blocked_subs = _GH_BLOCKED_SUBCMDS.get(top)
    if blocked_subs and sub in blocked_subs:
        return f"GitHub-CLI-Governance-Aktion (`gh {top} {sub}`)"
    return None


def _check_run_playbook(tokens: list[str]) -> str | None:
    pb_idx: int | None = None
    for idx, tok in enumerate(tokens):
        if posixpath.basename(tok) == "run-playbook.sh":
            pb_idx = idx
            break
    if pb_idx is None:
        return None
    pb_args = tokens[pb_idx + 1 :]
    if not pb_args or pb_args[0] != "all":
        return None
    for a in pb_args[1:]:
        if a in _PLAYBOOK_SAFE_FLAGS or a.startswith("--limit="):
            return None
    return "Voll-Rollout ohne Dry-Run/Limit (`scripts/run-playbook.sh all`)"


def _inspect_command(command: str, depth: int = 0) -> str | None:
    if depth > 6:
        return None

    for segment in _split_shell_segments(command):
        tokens = _strip_wrappers(_tokenize(segment))
        if not tokens:
            continue

        cmd0 = posixpath.basename(tokens[0])

        if cmd0 in _SAFE_SEARCH_CMDS:
            continue
        if (
            cmd0 == "git"
            and len(tokens) > 1
            and tokens[1] in {"grep", "log", "show", "diff", "status"}
        ):
            continue

        for m in _CMD_SUB_RE.finditer(segment):
            inner_sub = m.group(1) or m.group(2)
            if inner_sub:
                hit = _inspect_command(inner_sub, depth + 1)
                if hit:
                    return hit

        if cmd0 == "ssh":
            remote = _extract_ssh_remote_cmd(tokens)
            if remote:
                hit = _inspect_command(remote, depth + 1)
                if hit:
                    return hit
            continue

        if cmd0 in {"sh", "bash", "zsh", "dash", "ksh"}:
            inner = _extract_shell_c_cmd(tokens)
            if inner:
                hit = _inspect_command(inner, depth + 1)
                if hit:
                    return hit
            hit = _check_run_playbook(tokens)
            if hit:
                return hit

        if cmd0 in {"docker", "docker-compose"}:
            hit = _check_docker(tokens, cmd0)
            if hit:
                return hit
            for idx, tok in enumerate(tokens):
                if tok in {"sh", "bash", "dash"} and idx + 2 < len(tokens):
                    inner = _extract_shell_c_cmd(tokens[idx:])
                    if inner:
                        sub_hit = _inspect_command(inner, depth + 1)
                        if sub_hit:
                            return sub_hit

        if cmd0 == "qm" and len(tokens) > 1 and tokens[1] in {"rollback", "destroy"}:
            return f"Irreversible Proxmox-VM-Aktion (`qm {tokens[1]}`)"

        if cmd0 == "git":
            hit = _check_git(tokens)
            if hit:
                return hit

        if cmd0 == "gh":
            hit = _check_gh(tokens, segment)
            if hit:
                return hit

        if cmd0 == "rm":
            hit = _check_rm(tokens)
            if hit:
                return hit

        hit = _check_run_playbook(tokens)
        if hit:
            return hit

        is_git_commit = cmd0 == "git" and len(tokens) > 1 and tokens[1] == "commit"
        if not is_git_commit and _SQL_DESTRUCTIVE_RE.search(segment):
            return "Destruktive SQL-Operation (`DROP DATABASE/SCHEMA/TABLE` oder `TRUNCATE`)"

    return None


def main() -> None:
    try:
        raw = sys.stdin.read()
        if not raw.strip():
            _fail_safe("leerer stdin-Payload")
            return
        data = json.loads(raw)
        if not isinstance(data, dict):
            _fail_safe("JSON-Root ist kein Objekt")
            return
        tool_call = data.get("toolCall")
        if not isinstance(tool_call, dict):
            _fail_safe("toolCall fehlt oder ist kein Objekt")
            return
        tool_name = tool_call.get("name")
        args = tool_call.get("args")
        if not isinstance(tool_name, str) or not isinstance(args, dict):
            _fail_safe("toolCall.name oder toolCall.args ungültig")
            return

        if tool_name != "run_command":
            _emit({"decision": "allow"})
            return

        cmd = args.get("CommandLine")
        if cmd is None:
            cmd = args.get("command")
        if not isinstance(cmd, str) or not cmd.strip():
            _fail_safe("CommandLine fehlt in run_command-Argumenten")
            return

        reason = _inspect_command(cmd)
        if reason:
            _emit(
                {
                    "decision": "force_ask",
                    "reason": f"H1 Irreversible-Guard: {reason}. Bitte ausdrücklich bestätigen.",
                }
            )
            return

        _emit({"decision": "allow"})
    except Exception as exc:  # noqa: BLE001 -- Fail-Safe-Guard fängt jeden Laufzeitfehler ab
        _fail_safe(f"{type(exc).__name__}: {exc}")


if __name__ == "__main__":
    main()
