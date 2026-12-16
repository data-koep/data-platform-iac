#!/usr/bin/env python3
"""Antigravity PreToolUse Hook H2: Guard für sensible Dateien (.env, ~/.ssh/*, GCP-Keys) & Secrets.

Vertrag:
- `decision` ist Pflichtfeld (Workspace-Hooks laufen bei leerem/ungültigem Output Fail-Open).
- Unauffällige Aufrufe -> `{"decision": "allow"}` (Exit 0).
- Zugriff auf `.env`, `~/.ssh/*` oder Cloud-Keyfiles -> `force_ask`.
- Schreiben erkannter Secrets in Repo-Dateien -> `deny`.
- Parser-/Payload-Fehler -> Fail-Safe `force_ask` (Exit 0).
"""

from __future__ import annotations

import json
import posixpath
import re
import shlex
import stat
import sys
from pathlib import Path
from typing import Any

_THIS_DIR = Path(__file__).resolve().parent
if str(_THIS_DIR) not in sys.path:
    sys.path.insert(0, str(_THIS_DIR))

import secret_patterns as sp  # noqa: E402 -- lokaler Hook-Import aus scripts/hooks

_SSH_PATH_RE = re.compile(r"(?:^|/)\.ssh(?:/|$)", re.IGNORECASE)
_GH_CONFIG_PATH_RE = re.compile(r"(?:^|/)\.config/gh(?:/|$)", re.IGNORECASE)
_CODEX_CONFIG_PATH_RE = re.compile(r"(?:^|/)\.codex(?:/|$)", re.IGNORECASE)
_INLINE_PATH_CANDIDATE_RE = re.compile(
    r"""(?:^|[\s'"(=<:,])([~./A-Za-z0-9_-]*(?:\.env(?:\.[A-Za-z0-9_-]+)?|\.ssh/[A-Za-z0-9_.-]+|\.config/gh/[A-Za-z0-9_.-]+|\.codex/[A-Za-z0-9_.-]+|service[-_]?account[^/\s'"]*\.json))"""
)
_EXTRA_PLACEHOLDER_HINTS = (
    "test_",
    "# secret-fixture",
    "# noqa: secret",
)
_SCANNER_TEST_EXEMPT_SUFFIXES = ("tests/test_agent_hooks.py",)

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

_READ_OR_SCRIPT_CMDS = frozenset(
    {
        "cat",
        "head",
        "tail",
        "less",
        "more",
        "bat",
        "nl",
        "tac",
        "rev",
        "grep",
        "egrep",
        "fgrep",
        "rg",
        "awk",
        "gawk",
        "mawk",
        "sed",
        "base64",
        "xxd",
        "hexdump",
        "od",
        "strings",
        "cut",
        "sort",
        "uniq",
        "tee",
        "cp",
        "scp",
        "rsync",
        "curl",
        "wget",
        "tr",
        "fold",
        "fmt",
        "source",
        ".",
        "python",
        "python3",
        "perl",
        "node",
        "ruby",
    }
)
_GREP_CMDS = frozenset({"grep", "egrep", "fgrep", "rg"})
_GREP_VAL_OPTS = frozenset(
    {"-e", "-f", "-m", "-A", "-B", "-C", "--file", "--regexp", "--max-count"}
)
_SCRIPT_CMDS = frozenset({"python", "python3", "perl", "node", "ruby"})


def _emit(payload: dict[str, Any]) -> None:
    sys.stdout.write(json.dumps(payload, ensure_ascii=False) + "\n")


def _fail_safe(detail: str) -> None:
    _emit(
        {
            "decision": "force_ask",
            "reason": f"Guard-Parser-Fehler ({detail}): manuelle Prüfung erforderlich.",
        }
    )


def _norm_path(path_str: str) -> str:
    return path_str.strip().strip("'\"").replace("\\", "/")


def _sensitive_path_reason(path_str: str) -> str | None:
    norm = _norm_path(path_str)
    if not norm:
        return None
    if sp.is_env_filename(norm):
        return f"Sensibler Zugriff auf .env-Datei (`{norm}`)"
    if _SSH_PATH_RE.search(norm):
        return f"Sensibler Zugriff auf SSH-Verzeichnis (`{norm}`)"
    if _GH_CONFIG_PATH_RE.search(norm):
        return f"Sensibler Zugriff auf GitHub-CLI-Konfiguration (`{norm}`)"
    if _CODEX_CONFIG_PATH_RE.search(norm):
        return f"Sensibler Zugriff auf Codex-CLI-Konfiguration (`{norm}`)"
    if sp.is_sensitive_keyfile(norm):
        return f"Sensibler Zugriff auf Schlüssel-/Credential-Datei (`{norm}`)"
    return None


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
                if ch == "&" and (prev == ">" or nxt == ">"):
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


def _scan_inline_sensitive_paths(text: str) -> str | None:
    for m in _INLINE_PATH_CANDIDATE_RE.finditer(text):
        cand = m.group(1).rstrip("'\"),;:")
        reason = _sensitive_path_reason(cand)
        if reason:
            return reason
    return None


def _inspect_run_command(command: str, depth: int = 0) -> str | None:
    if depth > 6:
        return None

    for segment in _split_shell_segments(command):
        for m in re.finditer(r"<\s*([^\s;&|]+)", segment):
            reason = _sensitive_path_reason(m.group(1))
            if reason:
                return reason

        tokens = _strip_wrappers(_tokenize(segment))
        if not tokens:
            continue

        cmd0 = posixpath.basename(tokens[0])

        if cmd0 == "ssh":
            remote = _extract_ssh_remote_cmd(tokens)
            if remote:
                hit = _inspect_run_command(remote, depth + 1)
                if hit:
                    return hit
            continue

        if cmd0 in {"sh", "bash", "zsh", "dash", "ksh"}:
            inner = _extract_shell_c_cmd(tokens)
            if inner:
                hit = _inspect_run_command(inner, depth + 1)
                if hit:
                    return hit

        if cmd0 == "gh":
            if not any(ch in segment for ch in "#<>$`") and tokens[1:] == [
                "auth",
                "token",
                "--help",
            ]:
                continue
            non_flag = [t for t in tokens[1:] if not t.startswith("-")]
            if len(non_flag) >= 2 and non_flag[0] == "auth" and non_flag[1] == "token":
                return "Auslesen des GitHub-CLI-Tokens (`gh auth token`)"
            continue

        if cmd0 in _GREP_CMDS:
            i = 1
            pattern_seen = False
            while i < len(tokens):
                tok = tokens[i]
                if tok == "--":
                    i += 1
                    break
                if tok in {"-e", "--regexp"}:
                    pattern_seen = True
                    i += 2
                    continue
                if tok in {"-f", "--file"}:
                    if i + 1 < len(tokens):
                        hit = _sensitive_path_reason(tokens[i + 1])
                        if hit:
                            return hit
                    pattern_seen = True
                    i += 2
                    continue
                if tok in _GREP_VAL_OPTS:
                    i += 2
                    continue
                if tok.startswith("-"):
                    i += 1
                    continue
                if not pattern_seen:
                    pattern_seen = True
                    i += 1
                    continue
                hit = _sensitive_path_reason(tok)
                if hit:
                    return hit
                i += 1
            while i < len(tokens):
                if not pattern_seen:
                    pattern_seen = True
                else:
                    hit = _sensitive_path_reason(tokens[i])
                    if hit:
                        return hit
                i += 1
            continue

        if cmd0 in _SCRIPT_CMDS:
            for tok in tokens[1:]:
                hit = _sensitive_path_reason(tok) or _scan_inline_sensitive_paths(tok)
                if hit:
                    return hit
            continue

        if cmd0 in _READ_OR_SCRIPT_CMDS:
            for tok in tokens[1:]:
                if tok.startswith("-"):
                    continue
                cand = tok.removeprefix("@")
                hit = _sensitive_path_reason(cand)
                if hit:
                    return hit

    return None


def _is_exempt_scanner_test_file(path_str: str) -> bool:
    norm = _norm_path(path_str)
    return any(norm == sfx or norm.endswith("/" + sfx) for sfx in _SCANNER_TEST_EXEMPT_SUFFIXES)


def _scan_write_content(text: str, path_str: str) -> list[str]:
    if _is_exempt_scanner_test_file(path_str):
        return []
    filtered_lines: list[str] = []
    for line in text.splitlines():
        low = line.lower()
        if any(hint in low for hint in _EXTRA_PLACEHOLDER_HINTS):
            filtered_lines.append("")
        else:
            filtered_lines.append(line)
    return sp.scan_text_for_secrets("\n".join(filtered_lines), filename=_norm_path(path_str))


_WRITE_CONTENT_KEYS = ("Content", "CodeContent", "content")
_EDIT_REPLACEMENT_KEYS = ("Replacement", "ReplacementContent", "replacement")
_EDIT_TARGET_KEYS = ("Target", "TargetContent", "target", "old_string")
_EDIT_CHUNKS_KEYS = ("Edits", "edits", "ReplacementChunks", "replacementChunks")
_MAX_CONTEXT_FILE_BYTES = 2_000_000
_MAX_SIMULATED_MATCHES = 1_000
_MAX_SIMULATED_BYTES = 2_000_000
_ALL_PLACEHOLDER_HINTS = (*_EXTRA_PLACEHOLDER_HINTS, *sp.PLACEHOLDER_HINTS)


def _extract_path_arg(args: dict[str, Any]) -> str | None:
    for key in ("Path", "AbsolutePath", "TargetFile", "path", "file_path"):
        val = args.get(key)
        if isinstance(val, str) and val.strip():
            return val
    return None


def _extract_string_fields(
    mapping: dict[str, Any], keys: tuple[str, ...]
) -> tuple[bool, list[str]]:
    ok = True
    found: list[str] = []
    for key in keys:
        if key not in mapping or mapping[key] is None:
            continue
        val = mapping[key]
        if isinstance(val, str):
            found.append(val)
        else:
            ok = False
    return ok, found


def _extract_write_payload(
    tool_name: str, args: dict[str, Any]
) -> tuple[list[str], list[tuple[str, str]], bool]:
    if tool_name == "write_file":
        ok, write_texts = _extract_string_fields(args, _WRITE_CONTENT_KEYS)
        return write_texts, [], (not ok or not write_texts)

    texts: list[str] = []
    pairs: list[tuple[str, str]] = []
    r_ok, top_repls = _extract_string_fields(args, _EDIT_REPLACEMENT_KEYS)
    t_ok, top_targets = _extract_string_fields(args, _EDIT_TARGET_KEYS)
    malformed = not r_ok or not t_ok
    texts.extend(top_repls)
    if top_repls:
        if not top_targets or any(not t for t in top_targets):
            malformed = True
        else:
            for t in top_targets:
                for r in top_repls:
                    pairs.append((t, r))
    elif top_targets:
        malformed = True

    for chunk_key in _EDIT_CHUNKS_KEYS:
        if chunk_key not in args or args[chunk_key] is None:
            continue
        raw_chunks = args[chunk_key]
        if not isinstance(raw_chunks, list) or not raw_chunks:
            malformed = True
            continue
        for item in raw_chunks:
            if not isinstance(item, dict):
                malformed = True
                continue
            ir_ok, item_repls = _extract_string_fields(item, _EDIT_REPLACEMENT_KEYS)
            it_ok, item_targets = _extract_string_fields(item, _EDIT_TARGET_KEYS)
            texts.extend(item_repls)
            if (
                not ir_ok
                or not it_ok
                or not item_repls
                or not item_targets
                or any(not t for t in item_targets)
            ):
                malformed = True
                continue
            for t in item_targets:
                for r in item_repls:
                    pairs.append((t, r))

    if not texts:
        malformed = True
    return texts, pairs, malformed


def _resolve_target_file(target: str, data: dict[str, Any]) -> Path:
    raw = Path(_norm_path(target)).expanduser()
    if raw.is_absolute():
        return raw
    cwd = data.get("cwd")
    if isinstance(cwd, str) and cwd.strip():
        return Path(cwd) / raw
    wps = data.get("workspacePaths")
    if isinstance(wps, list) and wps and isinstance(wps[0], str) and wps[0].strip():
        return Path(wps[0]) / raw
    return Path.cwd() / raw


def _introduces_placeholder_hint(orig_slice: str, repl: str) -> bool:
    orig_low = orig_slice.lower()
    repl_low = repl.lower()
    return any(h in repl_low and h not in orig_low for h in _ALL_PLACEHOLDER_HINTS)


def _simulate_edit_changed_lines(
    resolved_file: Path, pairs: list[tuple[str, str]]
) -> tuple[str | None, str | None]:
    """Liefert `(changed_lines_text, symlink_sensitive_reason)`; `(None, None)` bei Fehler/Limit."""
    try:
        real_path = resolved_file.resolve(strict=True)
        sens = _sensitive_path_reason(str(real_path))
        if sens:
            return None, sens
        st = real_path.stat()
        if not stat.S_ISREG(st.st_mode) or st.st_size > _MAX_CONTEXT_FILE_BYTES:
            return None, None
        norm_orig = real_path.read_text(encoding="utf-8", errors="replace").replace("\r\n", "\n")
    except OSError:
        return None, None

    spans: list[tuple[int, int, str]] = []
    single_blocks: list[str] = []
    single_bytes = 0
    for raw_t, raw_r in pairs:
        t = raw_t.replace("\r\n", "\n")
        r = raw_r.replace("\r\n", "\n")
        if not t:
            continue
        start = 0
        while True:
            idx = norm_orig.find(t, start)
            if idx == -1:
                break
            end = idx + len(t)
            spans.append((idx, end, r))
            if len(spans) > _MAX_SIMULATED_MATCHES:
                return None, None
            line_start = norm_orig.rfind("\n", 0, idx) + 1
            line_end = norm_orig.find("\n", end)
            if line_end == -1:
                line_end = len(norm_orig)
            proj_block = (line_end - line_start) - (end - idx) + len(r)
            single_bytes += proj_block
            if single_bytes > _MAX_SIMULATED_BYTES:
                return None, None
            single_blocks.append(norm_orig[line_start:idx] + r + norm_orig[end:line_end])
            start = end

    if not spans:
        return "", None

    spans.sort(key=lambda s: (s[0], s[1]))
    non_overlapping: list[tuple[int, int, str]] = []
    cursor = 0
    combined_delta = 0
    has_new_hint = False
    for s_start, s_end, repl in spans:
        if s_start < cursor:
            continue
        non_overlapping.append((s_start, s_end, repl))
        combined_delta += len(repl) - (s_end - s_start)
        if _introduces_placeholder_hint(norm_orig[s_start:s_end], repl):
            has_new_hint = True
        cursor = s_end

    if len(norm_orig) + combined_delta > _MAX_SIMULATED_BYTES:
        return None, None

    candidates: list[str] = list(single_blocks)
    parts: list[str] = []
    cursor = 0
    for s_start, s_end, repl in non_overlapping:
        parts.append(norm_orig[cursor:s_start])
        parts.append(repl)
        cursor = s_end
    parts.append(norm_orig[cursor:])
    candidates.append("".join(parts))

    if has_new_hint:
        unmasked: list[str] = []
        cursor = 0
        for s_start, s_end, repl in non_overlapping:
            if _introduces_placeholder_hint(norm_orig[s_start:s_end], repl):
                continue
            unmasked.append(norm_orig[cursor:s_start])
            unmasked.append(repl)
            cursor = s_end
        unmasked.append(norm_orig[cursor:])
        unmasked_str = "".join(unmasked)
        if len(unmasked_str) > _MAX_SIMULATED_BYTES:
            return None, None
        candidates.append(unmasked_str)

    orig_lines = set(norm_orig.splitlines())
    seen_changed: set[str] = set()
    changed: list[str] = []
    for cand in candidates:
        for line in cand.splitlines():
            if line not in orig_lines and line not in seen_changed:
                seen_changed.add(line)
                changed.append(line)
    return "\n".join(changed), None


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

        if tool_name in {"read_file", "view_file"}:
            target = _extract_path_arg(args)
            if target is None:
                _fail_safe(f"Dateipfad fehlt in {tool_name}-Argumenten")
                return
            reason = _sensitive_path_reason(target)
            if reason:
                _emit(
                    {
                        "decision": "force_ask",
                        "reason": f"H2 Secret-Guard: {reason}. Bitte ausdrücklich bestätigen.",
                    }
                )
                return
            _emit({"decision": "allow"})
            return

        if tool_name == "run_command":
            cmd = args.get("CommandLine")
            if cmd is None:
                cmd = args.get("command")
            if not isinstance(cmd, str) or not cmd.strip():
                _fail_safe("CommandLine fehlt in run_command-Argumenten")
                return
            reason = _inspect_run_command(cmd)
            if reason:
                _emit(
                    {
                        "decision": "force_ask",
                        "reason": f"H2 Secret-Guard: {reason}. Bitte ausdrücklich bestätigen.",
                    }
                )
                return
            _emit({"decision": "allow"})
            return

        if tool_name in {"write_file", "edit_file"}:
            target = _extract_path_arg(args)
            if target is None:
                _fail_safe(f"Dateipfad fehlt in {tool_name}-Argumenten")
                return

            texts, edit_pairs, malformed = _extract_write_payload(tool_name, args)

            sens_reason = _sensitive_path_reason(target)
            if sens_reason:
                _emit(
                    {
                        "decision": "force_ask",
                        "reason": (
                            f"H2 Secret-Guard: Schreibzugriff ({sens_reason}). "
                            "Bitte ausdrücklich bestätigen."
                        ),
                    }
                )
                return

            hits: list[str] = []
            for chunk in texts:
                hits.extend(_scan_write_content(chunk, target))

            context_missing = False
            if tool_name == "edit_file" and not _is_exempt_scanner_test_file(target):
                resolved_target = _resolve_target_file(target, data)
                changed_text, symlink_sens = _simulate_edit_changed_lines(
                    resolved_target, edit_pairs
                )
                if symlink_sens:
                    _emit(
                        {
                            "decision": "force_ask",
                            "reason": (
                                f"H2 Secret-Guard: Schreibzugriff ({symlink_sens}). "
                                "Bitte ausdrücklich bestätigen."
                            ),
                        }
                    )
                    return
                if changed_text is None:
                    context_missing = True
                elif changed_text:
                    hits.extend(_scan_write_content(changed_text, target))

            if hits:
                _emit(
                    {
                        "decision": "deny",
                        "reason": (
                            "H2 Secret-Guard: Secret-Muster in Repo-Datei blockiert "
                            f"({', '.join(hits[:5])}). "
                            "Secrets gehören ausschließlich in .env / Secret Manager."
                        ),
                    }
                )
                return

            if malformed:
                _fail_safe(f"Inhaltsfeld fehlt oder ungültig in {tool_name}-Argumenten")
                return

            if context_missing:
                _emit(
                    {
                        "decision": "force_ask",
                        "reason": (
                            f"H2 Secret-Guard: Zieldatei (`{target}`) für Kontextprüfung "
                            "nicht lesbar – bitte bestätigen."
                        ),
                    }
                )
                return

            _emit({"decision": "allow"})
            return

        _emit({"decision": "allow"})
    except Exception as exc:  # noqa: BLE001 -- Fail-Safe-Guard fängt jeden Laufzeitfehler ab
        _fail_safe(f"{type(exc).__name__}: {exc}")


if __name__ == "__main__":
    main()
