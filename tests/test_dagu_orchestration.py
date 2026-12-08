"""Deterministische Policy-as-Code-, Negativ- und Check-Mode-Tests fuer Dagu (Issue #4).

Prueft alle Sicherheits- und Architektur-Invarianten aus ADR 0001 fuer die Dagu-Orchestrierung:
1. Argumentfreie Sudoers-Allowlist (keine Wildcards, kein docker, kein ALL, visudo -cf).
2. Service-User `dagu` (UID/GID 975, nicht in Gruppe `docker`, numerische Ownership).
3. Gehaertete `systemd`-Unit (`ProtectSystem=strict`, `NoNewPrivileges=false` ohne SUID-Blocker).
4. Bind-Adresse (`127.0.0.1`, kein `0.0.0.0`/`::`) und `config.yaml`-Haertung.
5. SHA256-Pinning des Dagu-v2.28.1-Release-Archivs in `get_url`.
6. Dagu-DAG-YAML-Policy (`dagu/inkasso-daily.yaml`: Fail-Fast, `depends`, gueltiger Cron).
7. Wrapper-Skript-Policy (`inkasso-run-tick`, `inkasso-run-dq`) inkl. `bash -n` und `shellcheck`.
8. Lokaler Ansible-`--check --diff`-Smoke-Test (Fresh-Install und Upgrade-Pfad).
"""

from __future__ import annotations

import grp
import hashlib
import json
import os
import pwd
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

import jinja2
import yaml

import secret_patterns as sp

REPO_ROOT = Path(__file__).resolve().parent.parent
DAGU_ROLE_DIR = REPO_ROOT / "ansible" / "roles" / "dagu"
DAGS_DIR = REPO_ROOT / "dagu"

EXPECTED_DAGU_VERSION = "2.28.1"
EXPECTED_DAGU_SHA256 = "f7139a4144a5f5c1691f1490096480fca8abc0cf8b45827ac04ab8935a7365de"
EXPECTED_DAGU_BINARY_SHA256 = "b8524bf3e428d87f265da9303038d4de3b3ad544223e905cf49025d4a5b2ddbc"

ALLOWED_SUDOERS_COMMANDS = frozenset(
    {
        '/usr/local/sbin/inkasso-run-tick ""',
        '/usr/local/sbin/inkasso-run-dq ""',
    }
)
ALLOWED_DAG_STEP_COMMANDS = frozenset(
    {
        "sudo -n /usr/local/sbin/inkasso-run-tick",
        "sudo -n /usr/local/sbin/inkasso-run-dq",
    }
)
_SUDOERS_RULE_RE = re.compile(
    r"^(?P<user>\S+)\s+(?P<host>[^=\s]+)=\((?P<runas>[^)]+)\)\s+NOPASSWD:\s*(?P<cmds>.+)$"
)
_FORBIDDEN_SUID_BLOCKERS = frozenset(
    {
        "RestrictSUIDSGID",
        "MemoryDenyWriteExecute",
        "PrivateDevices",
        "ProtectKernelTunables",
        "ProtectKernelModules",
        "ProtectControlGroups",
        "LockPersonality",
    }
)
_FORBIDDEN_RW_ROOTS = frozenset(
    {"/", "/etc", "/opt", "/usr", "/bin", "/sbin", "/var", "/run", "/home", "/root"}
)
_FORBIDDEN_BIND_HOSTS = frozenset(
    {"0.0.0.0", "::", "[::]", "*", ""}  # noqa: S104 -- Blocklist-Check gegen Wildcard-Binds
)
_SHELL_METACHAR_RE = re.compile(r"[;&|`$><\n\r]")
_DOCKER_WORD_RE = re.compile(r"\bdocker\b", re.IGNORECASE)
_SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}$")
_PINNED_SHA256_RE = re.compile(r"^sha256:[0-9a-f]{64}$")
_JINJA_EXPR_RE = re.compile(r"\{\{.*?\}\}")
_SIMPLE_VAR_RE = re.compile(r"^\{\{\s*([A-Za-z_][A-Za-z0-9_]*)\s*\}\}$")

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
_USER_MODULES = frozenset({"ansible.builtin.user", "user"})
_GROUP_MODULES = frozenset({"ansible.builtin.group", "group"})
_GET_URL_MODULES = frozenset({"ansible.builtin.get_url", "get_url"})


# ---------------- Gemeinsame Hilfsfunktionen ---------------- #


def _visudo_bin() -> str:
    found = shutil.which("visudo")
    if found:
        return found
    fallback = Path("/usr/sbin/visudo")
    assert fallback.is_file(), "visudo nicht gefunden (/usr/sbin/visudo oder PATH)"
    return str(fallback)


def _ansible_playbook_bin() -> str:
    candidates = [
        Path(sys.executable).parent / "ansible-playbook",
        REPO_ROOT / ".venv" / "bin" / "ansible-playbook",
    ]
    for candidate in candidates:
        if candidate.is_file():
            return str(candidate)
    found = shutil.which("ansible-playbook")
    assert found is not None, "ansible-playbook nicht im PATH / .venv gefunden"
    return found


def _verified_local_user_and_group() -> tuple[str, str]:
    uid = os.getuid()
    gid = os.getgid()
    pw_name = pwd.getpwuid(uid).pw_name
    try:
        grp_name = grp.getgrgid(gid).gr_name
    except KeyError:
        grp_name = str(gid)
    return pw_name, grp_name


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


def _load_role_defaults(role_dir: Path) -> dict[str, Any]:
    defaults_path = role_dir / "defaults" / "main.yml"
    if not defaults_path.is_file():
        return {}
    loaded = yaml.safe_load(defaults_path.read_text(encoding="utf-8"))
    return loaded if isinstance(loaded, dict) else {}


def _load_role_tasks(role_dir: Path) -> list[tuple[Path, dict[str, Any]]]:
    tasks_dir = role_dir / "tasks"
    if not tasks_dir.is_dir():
        return []
    result: list[tuple[Path, dict[str, Any]]] = []
    for tf in sorted([*tasks_dir.glob("*.yml"), *tasks_dir.glob("*.yaml")]):
        loaded = yaml.safe_load(tf.read_text(encoding="utf-8"))
        for task in _iter_ansible_tasks(loaded):
            result.append((tf, task))
    return result


def _jinja_env() -> jinja2.Environment:
    env = jinja2.Environment(
        undefined=jinja2.StrictUndefined,
        autoescape=False,  # noqa: S701 -- Rendern von System-/Shell-/YAML-Konfigs, kein HTML
        keep_trailing_newline=True,
    )
    env.filters["bool"] = lambda v: (
        str(v).strip().lower() in {"1", "true", "yes", "on"} if isinstance(v, str) else bool(v)
    )
    return env


def _resolve_role_context(
    role_dir: Path,
    extra_vars: dict[str, Any] | None = None,
) -> dict[str, Any]:
    ctx: dict[str, Any] = {"playbook_dir": str(REPO_ROOT / "ansible")}
    group_vars = REPO_ROOT / "ansible" / "inventory" / "group_vars" / "all.yml"
    if group_vars.is_file():
        gv_data = yaml.safe_load(group_vars.read_text(encoding="utf-8"))
        if isinstance(gv_data, dict):
            ctx.update(gv_data)
    ctx.update(_load_role_defaults(role_dir))
    if extra_vars:
        ctx.update(extra_vars)

    env = _jinja_env()
    for _ in range(6):
        changed = False
        for key, val in list(ctx.items()):
            if isinstance(val, str) and _JINJA_EXPR_RE.search(val):
                try:
                    rendered = env.from_string(val).render(ctx)
                except jinja2.UndefinedError:
                    continue
                if rendered != val:
                    ctx[key] = rendered
                    changed = True
        if not changed:
            break
    return ctx


def _render_role_template(
    role_dir: Path,
    template_name: str,
    extra_vars: dict[str, Any] | None = None,
) -> str:
    tpl_path = role_dir / "templates" / template_name
    assert tpl_path.is_file(), f"Template fehlt: {tpl_path}"
    ctx = _resolve_role_context(role_dir, extra_vars=extra_vars)
    env = _jinja_env()
    return env.from_string(tpl_path.read_text(encoding="utf-8")).render(ctx)


def _resolve_value(raw: Any, defaults: dict[str, Any]) -> Any:
    if isinstance(raw, str):
        match = _SIMPLE_VAR_RE.match(raw.strip())
        if match and match.group(1) in defaults:
            return defaults[match.group(1)]
        if _JINJA_EXPR_RE.search(raw):
            try:
                return _jinja_env().from_string(raw).render(defaults)
            except jinja2.UndefinedError:
                return raw
    return raw


# ---------------- 1. Sudoers-Policy ---------------- #


def check_sudoers_policy(sudoers_text: str, rel_path: str = "dagu-inkasso.sudoers") -> list[str]:
    """Prueft Sudoers-Allowlist auf strikte Argumentfreiheit, RunAs=root und kein docker/ALL/*."""
    errors: list[str] = []
    if "# MANAGED BY ANSIBLE" not in sudoers_text:
        errors.append(f"{rel_path}: `# MANAGED BY ANSIBLE` Marker fehlt")

    rule_lines: list[tuple[int, str]] = []
    for line_no, raw_line in enumerate(sudoers_text.splitlines(), start=1):
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if "*" in line:
            errors.append(f"{rel_path}:{line_no}: Wildcard `*` in Sudoers verboten: `{line}`")
        if _DOCKER_WORD_RE.search(line):
            errors.append(f"{rel_path}:{line_no}: Direkter `docker`-Aufruf in Sudoers verboten")
        if "requiretty" in line:
            errors.append(
                f"{rel_path}:{line_no}: `requiretty`/`!requiretty` nicht verwenden (visudo-rs)"
            )
        if line.startswith("Defaults"):
            if not line.startswith("Defaults:dagu "):
                errors.append(
                    f"{rel_path}:{line_no}: Defaults muss auf `Defaults:dagu` eingeschraenkt sein"
                )
            continue
        rule_lines.append((line_no, line))

    if not rule_lines:
        errors.append(f"{rel_path}: Keine Sudoers-Regelzeile fuer `dagu` vorhanden")
        return errors

    for line_no, line in rule_lines:
        match = _SUDOERS_RULE_RE.match(line)
        if not match:
            errors.append(f"{rel_path}:{line_no}: Ungueltiges/unsicheres Regelformat: `{line}`")
            continue
        if match.group("user") != "dagu":
            errors.append(
                f"{rel_path}:{line_no}: Nur User `dagu` erlaubt (`{match.group('user')}`)"
            )
        runas = match.group("runas").strip()
        if runas not in {"root", "root:root"}:
            errors.append(f"{rel_path}:{line_no}: RunAs muss `(root)` sein, gefunden `({runas})`")
        raw_cmds = [cmd.strip() for cmd in match.group("cmds").split(",")]
        for cmd in raw_cmds:
            if not cmd:
                errors.append(f"{rel_path}:{line_no}: Leerer Befehlseintrag in Kommaliste")
                continue
            if cmd.upper() == "ALL":
                errors.append(f"{rel_path}:{line_no}: `NOPASSWD: ALL` verboten")
                continue
            if cmd not in ALLOWED_SUDOERS_COMMANDS:
                errors.append(
                    f"{rel_path}:{line_no}: Befehl nicht auf argumentfreier Allowlist: `{cmd}`"
                )
    return errors


def validate_sudoers_with_visudo(
    sudoers_text: str, tmp_path: Path
) -> subprocess.CompletedProcess[str]:
    """Validiert gerenderten Sudoers-Inhalt direkt mit `visudo -cf`."""
    sudoers_file = tmp_path / "dagu-inkasso"
    sudoers_file.write_text(sudoers_text, encoding="utf-8")
    return subprocess.run(
        [_visudo_bin(), "-cf", str(sudoers_file)],
        capture_output=True,
        text=True,
        check=False,
    )


# ---------------- 2. dagu-User-Policy ---------------- #


def check_dagu_user_not_in_docker(role_dir: Path) -> list[str]:
    """Prueft, dass System-User `dagu` (975:975) ohne `docker`-Gruppe angelegt wird."""
    errors: list[str] = []
    defaults = _load_role_defaults(role_dir)
    resolved_ctx = _resolve_role_context(role_dir)

    if defaults.get("dagu_user") != "dagu":
        errors.append(f"defaults: `dagu_user` muss `dagu` sein ({defaults.get('dagu_user')!r})")
    if defaults.get("dagu_group") != "dagu":
        errors.append(f"defaults: `dagu_group` muss `dagu` sein ({defaults.get('dagu_group')!r})")
    if defaults.get("dagu_uid") != 975:
        errors.append(f"defaults: `dagu_uid` muss `975` sein ({defaults.get('dagu_uid')!r})")
    if defaults.get("dagu_gid") != 975:
        errors.append(f"defaults: `dagu_gid` muss `975` sein ({defaults.get('dagu_gid')!r})")

    tasks = _load_role_tasks(role_dir)
    found_group = False
    found_user = False

    for tf, task in tasks:
        task_name = str(task.get("name", "<unnamed>"))
        for mod in _GROUP_MODULES:
            args = task.get(mod)
            if not isinstance(args, dict):
                continue
            grp_name = str(_resolve_value(args.get("name"), resolved_ctx)).strip()
            if grp_name == "dagu":
                found_group = True
                if args.get("system") is not True:
                    errors.append(f"{tf.name} [{task_name}]: Gruppe `dagu` braucht `system: true`")
                gid_val = str(_resolve_value(args.get("gid"), resolved_ctx)).strip()
                if gid_val != "975":
                    errors.append(
                        f"{tf.name} [{task_name}]: Gruppe `dagu` braucht `gid: 975` (`{gid_val}`)"
                    )

        for mod in _USER_MODULES:
            args = task.get(mod)
            if not isinstance(args, dict):
                continue
            usr_name = str(_resolve_value(args.get("name"), resolved_ctx)).strip()
            if usr_name != "dagu":
                continue
            if "groups" in args and args["groups"] not in (None, "", []):
                raw_groups = args["groups"]
                group_list = (
                    [g.strip() for g in raw_groups.split(",")]
                    if isinstance(raw_groups, str)
                    else [str(g).strip() for g in raw_groups]
                    if isinstance(raw_groups, list)
                    else [str(raw_groups)]
                )
                if "docker" in group_list:
                    errors.append(
                        f"{tf.name} [{task_name}]: User `dagu` darf NIEMALS in Gruppe `docker`"
                    )
                else:
                    errors.append(
                        f"{tf.name} [{task_name}]: User `dagu` darf keine Zusatz-`groups` erhalten"
                    )
            if args.get("append") is True:
                continue
            found_user = True
            if args.get("groups") != [] or args.get("append") is not False:
                errors.append(
                    f"{tf.name} [{task_name}]: User `dagu` muss bestehende Zusatzgruppen "
                    "explizit entfernen (`groups: []` und `append: false`)"
                )
            raw_notify = task.get("notify")
            notify_list = (
                [raw_notify]
                if isinstance(raw_notify, str)
                else [str(n) for n in raw_notify]
                if isinstance(raw_notify, list)
                else []
            )
            if "Restart dagu" not in notify_list:
                errors.append(
                    f"{tf.name} [{task_name}]: User-Aenderung muss `Restart dagu` notifizieren"
                )
            if args.get("system") is not True:
                errors.append(f"{tf.name} [{task_name}]: User `dagu` braucht `system: true`")
            uid_val = str(_resolve_value(args.get("uid"), resolved_ctx)).strip()
            if uid_val != "975":
                errors.append(
                    f"{tf.name} [{task_name}]: User `dagu` braucht `uid: 975` (`{uid_val}`)"
                )
            if args.get("shell") != "/usr/sbin/nologin":
                errors.append(
                    f"{tf.name} [{task_name}]: User `dagu` braucht `shell: /usr/sbin/nologin`"
                )
            if args.get("create_home") is not False:
                errors.append(f"{tf.name} [{task_name}]: User `dagu` braucht `create_home: false`")

        for mod in _FILE_OWNER_MODULES:
            args = task.get(mod)
            if not isinstance(args, dict):
                continue
            for attr in ("owner", "group"):
                raw_owner = args.get(attr)
                if raw_owner is None:
                    continue
                resolved_owner = _resolve_value(raw_owner, resolved_ctx)
                if str(raw_owner).strip() in {"dagu", "{{ dagu_user }}", "{{ dagu_group }}"}:
                    errors.append(
                        f"{tf.name} [{task_name}]: `{attr}: {raw_owner}` nutzt symbolischen "
                        "User/Group statt numerischer UID/GID"
                    )
                elif str(resolved_owner).strip() == "dagu":
                    errors.append(
                        f"{tf.name} [{task_name}]: `{attr}` loest zu symbolischem `dagu` auf"
                    )

    if not found_group:
        errors.append("tasks: Systemgruppe `dagu` (975) wird nicht angelegt")
    if not found_user:
        errors.append("tasks: System-User `dagu` (975) wird nicht angelegt")
    return errors


# ---------------- 3. systemd-Unit-Hardening-Policy ---------------- #


def _parse_systemd_directives(unit_text: str) -> dict[str, list[str]]:
    directives: dict[str, list[str]] = {}
    for raw_line in unit_text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith(("#", ";", "[")) or "=" not in line:
            continue
        key, val = line.split("=", 1)
        directives.setdefault(key.strip(), []).append(val.strip())
    return directives


def check_systemd_unit_hardening(
    unit_text: str,
    rel_path: str = "dagu.service",
    *,
    allowed_rw_prefixes: tuple[str, ...] = (
        "/var/lib/dagu",
        "/var/log/dagu",
        "/var/lib/inkasso-locks",
    ),
) -> list[str]:
    """Prueft systemd-Hardening inkl. `NoNewPrivileges=false` ohne SUID-blockierende Direktiven."""
    errors: list[str] = []
    if "# MANAGED BY ANSIBLE" not in unit_text:
        errors.append(f"{rel_path}: `# MANAGED BY ANSIBLE` Marker fehlt")

    directives = _parse_systemd_directives(unit_text)

    users = directives.get("User", [])
    if users != ["dagu"]:
        errors.append(f"{rel_path}: `User=dagu` erforderlich (gefunden: {users!r})")
    groups = directives.get("Group", [])
    if groups != ["dagu"]:
        errors.append(f"{rel_path}: `Group=dagu` erforderlich (gefunden: {groups!r})")

    if directives.get("ProtectSystem") != ["strict"]:
        errors.append(f"{rel_path}: `ProtectSystem=strict` erforderlich")
    if [v.lower() for v in directives.get("PrivateTmp", [])] != ["true"]:
        errors.append(f"{rel_path}: `PrivateTmp=true` erforderlich")
    if [v.lower() for v in directives.get("ProtectHome", [])] != ["true"]:
        errors.append(f"{rel_path}: `ProtectHome=true` erforderlich")

    rw_entries = directives.get("ReadWritePaths", [])
    rw_paths = [p for entry in rw_entries for p in entry.split() if p]
    if not rw_paths:
        errors.append(f"{rel_path}: `ReadWritePaths=` fuer State/Logs erforderlich")
    for rw_path in rw_paths:
        norm = rw_path.rstrip("/") or "/"
        if norm in _FORBIDDEN_RW_ROOTS or not any(
            norm == prefix or norm.startswith(prefix.rstrip("/") + "/")
            for prefix in allowed_rw_prefixes
        ):
            errors.append(
                f"{rel_path}: Unzulaessiger `ReadWritePaths`-Eintrag `{rw_path}` "
                f"(nur {allowed_rw_prefixes} erlaubt)"
            )

    nnp_vals = [v.lower() for v in directives.get("NoNewPrivileges", [])]
    if nnp_vals != ["false"]:
        errors.append(
            f"{rel_path}: `NoNewPrivileges=false` muss explizit gesetzt sein, damit setuid-`sudo` "
            f"nicht vom Kernel blockiert wird (gefunden: {nnp_vals!r})"
        )

    if "SystemCallFilter" in directives:
        errors.append(f"{rel_path}: `SystemCallFilter=` impliziert NoNewPrivileges/bricht sudo")
    for key in sorted(_FORBIDDEN_SUID_BLOCKERS):
        vals = [v.lower() for v in directives.get(key, [])]
        if any(v != "false" for v in vals):
            errors.append(
                f"{rel_path}: `{key}` blockiert setuid-`sudo` (impliziert PR_SET_NO_NEW_PRIVS)"
            )

    exec_starts = directives.get("ExecStart", [])
    if not exec_starts:
        errors.append(f"{rel_path}: `ExecStart=` fehlt")
    for cmd in exec_starts:
        if any(bad in cmd for bad in ("0.0.0.0", "::")):  # noqa: S104 -- Bind-Verbot pruefen
            errors.append(f"{rel_path}: `ExecStart` darf nicht auf 0.0.0.0 oder :: binden")

    return errors


# ---------------- 4. Bind-Address- & Config-Hardening-Policy ---------------- #


def check_dagu_config_hardening(
    config_text: str,
    *,
    defaults: dict[str, Any] | None = None,
    unit_text: str | None = None,
    rel_path: str = "config.yaml",
) -> list[str]:
    """Prueft Loopback-Bind-Adresse und Dagu-Hardening-Flags in Config, Defaults und Unit."""
    errors: list[str] = []
    if "# MANAGED BY ANSIBLE" not in config_text:
        errors.append(f"{rel_path}: `# MANAGED BY ANSIBLE` Marker fehlt")

    if defaults is not None:
        raw_bind = str(defaults.get("dagu_bind_host", "")).strip()
        if raw_bind in _FORBIDDEN_BIND_HOSTS or raw_bind != "127.0.0.1":
            errors.append(f"defaults: `dagu_bind_host` muss `127.0.0.1` sein ({raw_bind!r})")
        raw_port = defaults.get("dagu_bind_port")
        if (
            isinstance(raw_port, bool)
            or not isinstance(raw_port, int)
            or not (1024 <= raw_port <= 65535)
        ):
            errors.append(f"defaults: `dagu_bind_port` ungueltig ({raw_port!r})")

    if unit_text is not None and any(
        bad in unit_text
        for bad in ("0.0.0.0", "::")  # noqa: S104 -- Bind-Verbot pruefen
    ):
        errors.append("dagu.service: Verbotene Wildcard-Bind-Adresse (0.0.0.0 / ::) gefunden")

    if any(
        bad in config_text
        for bad in ("0.0.0.0", "::")  # noqa: S104 -- Bind-Verbot pruefen
    ):
        errors.append(f"{rel_path}: Verbotene Wildcard-Bind-Adresse (0.0.0.0 / ::) gefunden")

    try:
        data = yaml.safe_load(config_text)
    except yaml.YAMLError as exc:
        errors.append(f"{rel_path}: Ungueltiges YAML: {exc}")
        return errors

    if not isinstance(data, dict):
        errors.append(f"{rel_path}: Root-Objekt muss ein Mapping sein")
        return errors

    host = str(data.get("host", "")).strip()
    if host in _FORBIDDEN_BIND_HOSTS or host != "127.0.0.1":
        errors.append(f"{rel_path}: `host` muss `127.0.0.1` sein (gefunden: {host!r})")

    port = data.get("port")
    if isinstance(port, bool) or not isinstance(port, int) or not (1024 <= port <= 65535):
        errors.append(f"{rel_path}: `port` muss in 1024..65535 liegen (gefunden: {port!r})")

    auth = data.get("auth")
    if not isinstance(auth, dict) or auth.get("mode") != "basic":
        errors.append(
            f"{rel_path}: `auth.mode: basic` erforderlich (kein unauthentifizierter Tailnet-Start)"
        )
    else:
        basic = auth.get("basic")
        if not isinstance(basic, dict):
            errors.append(f"{rel_path}: `auth.basic`-Block fehlt")
        else:
            if not str(basic.get("username", "")).strip():
                errors.append(f"{rel_path}: `auth.basic.username` darf nicht leer sein")
            if not str(basic.get("password_file", "")).strip():
                errors.append(f"{rel_path}: `auth.basic.password_file` (0400-Secret) fehlt")
            if str(basic.get("password", "")).strip():
                errors.append(
                    f"{rel_path}: Inline-`auth.basic.password` verboten (`password_file` nutzen)"
                )

    perms = data.get("permissions")
    if not isinstance(perms, dict) or perms.get("write_dags") is not False:
        errors.append(f"{rel_path}: `permissions.write_dags: false` erforderlich")

    terminal = data.get("terminal")
    if not isinstance(terminal, dict) or terminal.get("enabled") is not False:
        errors.append(f"{rel_path}: `terminal.enabled: false` erforderlich")

    coordinator = data.get("coordinator")
    if not isinstance(coordinator, dict) or coordinator.get("enabled") is not False:
        errors.append(f"{rel_path}: `coordinator.enabled: false` erforderlich")

    if data.get("check_updates") is not False:
        errors.append(f"{rel_path}: `check_updates: false` erforderlich")
    if data.get("allow_web_upgrade") is not False:
        errors.append(f"{rel_path}: `allow_web_upgrade: false` erforderlich")

    queues = data.get("queues")
    if not isinstance(queues, dict) or queues.get("enabled") is not True:
        errors.append(f"{rel_path}: `queues.enabled: true` erforderlich")
    else:
        q_cfg = queues.get("config")
        inkasso_q = [
            entry
            for entry in (q_cfg if isinstance(q_cfg, list) else [])
            if isinstance(entry, dict) and entry.get("name") == "inkasso"
        ]
        if not inkasso_q or inkasso_q[0].get("max_concurrency") != 1:
            errors.append(f"{rel_path}: Queue `inkasso` mit `max_concurrency: 1` erforderlich")

    paths = data.get("paths")
    if not isinstance(paths, dict):
        errors.append(f"{rel_path}: `paths`-Block fehlt")
    else:
        dags_dir = str(paths.get("dags_dir", "")).strip().rstrip("/")
        data_dir = str(paths.get("data_dir", "")).strip().rstrip("/")
        wiki_dir = str(paths.get("wiki_dir", "")).strip().rstrip("/")
        suspend_dir = str(paths.get("suspend_flags_dir", "")).strip().rstrip("/")
        if not wiki_dir:
            errors.append(
                f"{rel_path}: `paths.wiki_dir` muss explizit unter schreibbarem State liegen "
                "(sonst schlaegt Dagu unter ProtectSystem=strict in dags_dir/wiki fehl)"
            )
        elif dags_dir and (wiki_dir == dags_dir or wiki_dir.startswith(dags_dir + "/")):
            errors.append(
                f"{rel_path}: `paths.wiki_dir` (`{wiki_dir}`) darf nicht in Read-Only "
                f"`dags_dir` (`{dags_dir}`) liegen"
            )
        elif not wiki_dir.startswith("/var/lib/dagu/"):
            errors.append(
                f"{rel_path}: `paths.wiki_dir` (`{wiki_dir}`) muss unter `/var/lib/dagu/` liegen"
            )
        if suspend_dir and data_dir and not suspend_dir.startswith(data_dir + "/"):
            errors.append(
                f"{rel_path}: `paths.suspend_flags_dir` (`{suspend_dir}`) muss unter "
                f"`paths.data_dir` (`{data_dir}`) liegen"
            )

    return errors


# ---------------- 5. SHA256-Pinning-Policy ---------------- #


def check_dagu_sha256_pinning(role_dir: Path) -> list[str]:
    """Prueft 64-Hex-SHA256-Pinning in `defaults/main.yml` und `get_url`-Tasks."""
    errors: list[str] = []
    defaults = _load_role_defaults(role_dir)
    ctx = _resolve_role_context(role_dir)

    raw_sha = str(defaults.get("dagu_archive_sha256", "")).strip()
    if not _SHA256_HEX_RE.match(raw_sha):
        errors.append(
            f"defaults: `dagu_archive_sha256` muss 64 lowercase-Hex-Zeichen haben ({raw_sha!r})"
        )
    raw_bin_sha = str(defaults.get("dagu_binary_sha256", "")).strip()
    if not _SHA256_HEX_RE.match(raw_bin_sha):
        errors.append(
            f"defaults: `dagu_binary_sha256` muss 64 lowercase-Hex-Zeichen haben ({raw_bin_sha!r})"
        )

    get_url_count = 0
    has_binary_stat_sha256 = False
    for tf, task in _load_role_tasks(role_dir):
        task_name = str(task.get("name", "<unnamed>"))
        for stat_mod in ("ansible.builtin.stat", "stat"):
            stat_args = task.get(stat_mod)
            if isinstance(stat_args, dict) and stat_args.get("checksum_algorithm") == "sha256":
                has_binary_stat_sha256 = True
        for mod in _GET_URL_MODULES:
            args = task.get(mod)
            if not isinstance(args, dict):
                continue
            get_url_count += 1
            raw_checksum = args.get("checksum")
            resolved_checksum = (
                str(_resolve_value(raw_checksum, ctx)).strip()
                if isinstance(raw_checksum, str)
                else ""
            )
            if not _PINNED_SHA256_RE.match(resolved_checksum):
                errors.append(
                    f"{tf.name} [{task_name}]: `get_url` ohne gepinnten `sha256:<64hex>`-Digest "
                    f"({raw_checksum!r})"
                )

    if get_url_count == 0:
        errors.append("tasks: Kein `get_url`-Task fuer gepinnten Dagu-Download gefunden")
    if not has_binary_stat_sha256:
        errors.append(
            "tasks: Installiertes Binary muss per `stat` (`checksum_algorithm: sha256`) "
            "gegen `dagu_binary_sha256` verifiziert werden"
        )
    return errors


def check_tailscale_https_serve_policy(role_dir: Path) -> list[str]:
    """Prueft, dass die Rolle einen Tailnet-only HTTPS-Proxy via `tailscale serve` verwaltet."""
    errors: list[str] = []
    defaults = _load_role_defaults(role_dir)
    ctx = _resolve_role_context(role_dir)
    if defaults.get("dagu_tailscale_serve_enabled") is not True:
        errors.append("defaults: `dagu_tailscale_serve_enabled: true` erforderlich (Issue #4)")
    https_port = defaults.get("dagu_tailscale_serve_https_port")
    if isinstance(https_port, bool) or not isinstance(https_port, int) or https_port <= 0:
        errors.append(f"defaults: `dagu_tailscale_serve_https_port` ungueltig ({https_port!r})")

    found_serve_cmd = False
    serve_before_service_start = False
    seen_service_start = False
    found_flush_before_probe = False
    found_auth_ready_probe = False
    found_unauth_401_probe = False
    for tf, task in _load_role_tasks(role_dir):
        task_name = str(task.get("name", "<unnamed>"))
        for svc_mod in ("ansible.builtin.systemd_service", "ansible.builtin.systemd"):
            svc_args = task.get(svc_mod)
            if (
                isinstance(svc_args, dict)
                and svc_args.get("name") == "dagu"
                and svc_args.get("state") == "started"
            ):
                seen_service_start = True
        if (
            task.get("ansible.builtin.meta") == "flush_handlers"
            or task.get("meta") == "flush_handlers"
        ) and seen_service_start:
            found_flush_before_probe = True
        for uri_mod in ("ansible.builtin.uri", "uri"):
            uri_args = task.get(uri_mod)
            if not isinstance(uri_args, dict):
                continue
            url = str(uri_args.get("url", ""))
            if (
                "/api/v1/dags" in url
                and uri_args.get("status_code") == 200
                and uri_args.get("force_basic_auth") is True
                and found_flush_before_probe
            ):
                found_auth_ready_probe = True
            if "/api/v1/dags" in url and uri_args.get("status_code") == 401:
                found_unauth_401_probe = True
        for mod in ("ansible.builtin.command", "command", "ansible.builtin.shell", "shell"):
            args = task.get(mod)
            if not isinstance(args, dict):
                continue
            argv = args.get("argv")
            if not isinstance(argv, list):
                continue
            tokens = [str(_resolve_value(tok, ctx)).strip() for tok in argv]
            ts_idx: int | None = None
            if tokens and Path(tokens[0]).name == "tailscale":
                ts_idx = 0
            elif (
                len(tokens) >= 3 and tokens[0] == "timeout" and Path(tokens[2]).name == "tailscale"
            ):
                ts_idx = 2
            ts_tokens = tokens[ts_idx:] if ts_idx is not None else []
            is_tailscale = bool(ts_tokens)
            if is_tailscale and len(ts_tokens) >= 2 and ts_tokens[1] == "funnel":
                errors.append(
                    f"{tf.name} [{task_name}]: `tailscale funnel` verboten "
                    "(`tailscale serve --bg` setzt Tailnet-only und loescht Funnel direkt)"
                )
            if (
                is_tailscale
                and len(ts_tokens) >= 3
                and ts_tokens[1] == "serve"
                and "--bg" in ts_tokens
                and any(tok.startswith("--https=") for tok in ts_tokens)
            ):
                found_serve_cmd = True
                if not seen_service_start:
                    serve_before_service_start = True
                if ts_idx != 2 or tokens[0] != "timeout":
                    errors.append(
                        f"{tf.name} [{task_name}]: `tailscale serve --bg` braucht `timeout`-Guard"
                    )
    if not found_serve_cmd:
        errors.append(
            "tasks: `tailscale serve --bg --https=...` fuer Tailnet-only HTTPS fehlt (Issue #4)"
        )
    if not serve_before_service_start:
        errors.append(
            "tasks: Tailscale-Serve/Funnel-Bereinigung muss VOR dem Start von `dagu.service` laufen"
        )
    if not found_auth_ready_probe:
        errors.append(
            "tasks: Authentifizierte Dagu-Readiness-Probe (`uri` 200 auf `/api/v1/dags` nach "
            "`flush_handlers`) fehlt"
        )
    if not found_unauth_401_probe:
        errors.append("tasks: Unauthentifizierte Dagu-API-Probe (`uri` 401) fehlt")
    return errors


# ---------------- 6. DAG-YAML-Policy ---------------- #


def _is_valid_cron_field(field: str, min_val: int, max_val: int) -> bool:
    if not field:
        return False
    for part in field.split(","):
        if not part:
            return False
        base, sep, step_str = part.partition("/")
        if sep and (not step_str.isdigit() or int(step_str) < 1):
            return False
        if base == "*":
            continue
        if "-" in base:
            start_s, dash_sep, end_s = base.partition("-")
            if not dash_sep or not start_s.isdigit() or not end_s.isdigit():
                return False
            start_i, end_i = int(start_s), int(end_s)
            if not (min_val <= start_i <= end_i <= max_val):
                return False
        elif base.isdigit():
            val = int(base)
            if not (min_val <= val <= max_val):
                return False
        else:
            return False
    return True


def is_valid_five_field_cron(expr: str) -> bool:
    """Validiert eine 5-Feld-Cron-Expression (Minute Stunde Tag Monat Wochentag)."""
    fields = expr.strip().split()
    if len(fields) != 5:
        return False
    bounds = ((0, 59), (0, 23), (1, 31), (1, 12), (0, 7))
    return all(_is_valid_cron_field(f, lo, hi) for f, (lo, hi) in zip(fields, bounds, strict=True))


def check_dagu_dag_policy(dag_text: str, rel_path: str) -> list[str]:
    """Prueft Dagu-DAG-YAML auf `# MANAGED BY ANSIBLE`, Cron, Allowlist, `depends`, Fail-Fast."""
    errors: list[str] = []
    if "# MANAGED BY ANSIBLE" not in dag_text:
        errors.append(f"{rel_path}: `# MANAGED BY ANSIBLE` Marker fehlt")

    if "drift" in rel_path.lower():
        errors.append(f"{rel_path}: Drift-Check-DAG ist laut ADR 0001 verboten")

    errors.extend(sp.scan_text_for_secrets(dag_text, filename=rel_path))

    try:
        data = yaml.safe_load(dag_text)
    except yaml.YAMLError as exc:
        errors.append(f"{rel_path}: Ungueltiges YAML: {exc}")
        return errors

    if not isinstance(data, dict):
        errors.append(f"{rel_path}: Root-Objekt muss ein Mapping sein")
        return errors

    name = str(data.get("name", "")).strip()
    desc = str(data.get("description", "")).strip()
    if not name:
        errors.append(f"{rel_path}: `name` fehlt")
    if "drift" in name.lower() or "drift" in desc.lower():
        errors.append(f"{rel_path}: Drift-Check-DAG verboten (`{name}`)")

    if "continue_on" in data:
        errors.append(f"{rel_path}: Top-Level `continue_on` verboten (Fail-Fast erforderlich)")

    if "schedule" in data:
        schedule = str(data.get("schedule", "")).strip()
        if not is_valid_five_field_cron(schedule):
            errors.append(f"{rel_path}: Ungueltige 5-Feld-Cron-Expression: `{schedule}`")
    elif "smoke" not in name.lower():
        errors.append(f"{rel_path}: Nicht-Smoke-DAG braucht eine 5-Feld-Cron-`schedule`")

    if data.get("queue") != "inkasso":
        errors.append(f"{rel_path}: `queue: inkasso` erforderlich ({data.get('queue')!r})")
    if data.get("overlap_policy") != "skip":
        errors.append(
            f"{rel_path}: `overlap_policy: skip` erforderlich ({data.get('overlap_policy')!r})"
        )

    steps = data.get("steps")
    if not isinstance(steps, list) or not steps:
        errors.append(f"{rel_path}: Mindestens ein Step erforderlich")
        return errors

    step_map: dict[str, dict[str, Any]] = {}
    for idx, step in enumerate(steps):
        if not isinstance(step, dict):
            errors.append(f"{rel_path}: Step #{idx + 1} muss ein Mapping sein")
            continue
        step_name = str(step.get("name", f"step-{idx + 1}")).strip()
        step_map[step_name] = step

        if "continue_on" in step:
            errors.append(f"{rel_path} [{step_name}]: `continue_on` verboten (Fail-Fast)")

        raw_cmd = step.get("command")
        if not isinstance(raw_cmd, str) or not raw_cmd.strip():
            errors.append(f"{rel_path} [{step_name}]: `command` fehlt")
            continue
        cmd = raw_cmd.strip()
        if _SHELL_METACHAR_RE.search(cmd):
            errors.append(
                f"{rel_path} [{step_name}]: Shell-Metazeichen/Chaining in `command` verboten"
            )
        if _DOCKER_WORD_RE.search(cmd):
            errors.append(f"{rel_path} [{step_name}]: Direkter `docker`-Aufruf im DAG verboten")
        if cmd not in ALLOWED_DAG_STEP_COMMANDS:
            errors.append(f"{rel_path} [{step_name}]: Nicht-allowlistetes Kommando `{cmd}`")

    if "smoke" in name.lower():
        if "schedule" in data:
            errors.append(f"{rel_path}: Read-Only-Smoke-DAG soll manuell (ohne `schedule`) bleiben")
        if set(step_map.keys()) != {"inkasso-dq"}:
            errors.append(
                f"{rel_path}: Smoke-DAG darf ausschliesslich `inkasso-dq` (read-only) enthalten"
            )
    elif set(step_map) != {"inkasso-tick"} or step_map["inkasso-tick"].get("command") != (
        "sudo -n /usr/local/sbin/inkasso-run-tick"
    ):
        errors.append(f"{rel_path}: Tagesabschluss muss vollständig im Tick-Wrapper laufen")

    return errors


# ---------------- 7. Wrapper-Skript-Policy & ShellCheck ---------------- #


def check_wrapper_script_policy(script_text: str, script_name: str) -> list[str]:
    """Prueft gerenderte Wrapper-Skripte auf Haertung, Argumentablehnung und Invarianten."""
    errors: list[str] = []
    lines = script_text.splitlines()
    if not lines or not lines[0].startswith("#!/usr/bin/env bash"):
        errors.append(f"{script_name}: Shebang `#!/usr/bin/env bash` fehlt")
    if "# MANAGED BY ANSIBLE" not in script_text:
        errors.append(f"{script_name}: `# MANAGED BY ANSIBLE` Marker fehlt")
    if "set -euo pipefail" not in script_text:
        errors.append(f"{script_name}: `set -euo pipefail` fehlt")
    if "$# -ne 0" not in script_text and "$# != 0" not in script_text:
        errors.append(f"{script_name}: Argument-Abweisung (`$# -ne 0`) fehlt")
    if ".env.pg" in script_text or ".env.sim" in script_text:
        errors.append(f"{script_name}: Wrapper darf weder `.env.pg` noch `.env.sim` direkt laden")

    dc_match = re.search(r'(?m)^export\s+DOCKER_CONFIG="([^"]+)"\s*$', script_text)
    if not dc_match:
        errors.append(
            f'{script_name}: Root-only `export DOCKER_CONFIG="..."` erforderlich '
            "(Schutz vor unprivilegierter Plugin-Injektion)"
        )
    else:
        dc_path = dc_match.group(1).rstrip("/") or "/"
        forbidden_dc_prefixes = (
            "/tmp",  # noqa: S108 -- Blocklist gegen unprivilegiert beschreibbares /tmp
            "/var/tmp",  # noqa: S108 -- Blocklist gegen unprivilegiert beschreibbares /var/tmp
            "/var/lib/dagu",
            "/var/log/dagu",
            "/root",
        )
        if any(dc_path == p or dc_path.startswith(p + "/") for p in forbidden_dc_prefixes):
            errors.append(
                f"{script_name}: `DOCKER_CONFIG` (`{dc_path}`) darf nicht in `/tmp` oder "
                "`dagu`-beschreibbaren Verzeichnissen liegen"
            )

    for flag in ("--read-only", "no-new-privileges:true", ".env.ro"):
        if flag not in script_text:
            errors.append(f"{script_name}: Container-Haertungsflag `{flag}` fehlt")
    if "--cap-drop ALL" not in script_text and "--cap-drop=ALL" not in script_text:
        errors.append(f"{script_name}: Container-Haertungsflag `--cap-drop ALL` fehlt")

    if not re.search(r'(?m)^cd\s+"[^"]+"\s*$', script_text):
        errors.append(
            f"{script_name}: Explizites `cd` in vertrauenswuerdiges Stack-Verzeichnis fehlt"
        )

    normalized = " ".join(script_text.replace("\\\n", " ").split())
    if "tick" in script_name:
        if "flock" not in script_text:
            errors.append(f"{script_name}: `flock`-Concurrency-Lock fehlt")
        if "[0-9]{4}-[0-9]{2}-[0-9]{2}" not in script_text:
            errors.append(f"{script_name}: Strikte Stichtag-Formatpruefung fehlt")
        if "inkasso-sim" not in normalized or not re.search(r"\btick\s+--stichtag\b", normalized):
            errors.append(f"{script_name}: `inkasso-sim tick --stichtag` Aufruf fehlt")
        if "--project-directory" not in normalized:
            errors.append(
                f"{script_name}: `docker compose --project-directory` fehlt (CWD-Isolation)"
            )
        if "--env-file /dev/null" not in normalized:
            errors.append(
                f"{script_name}: `docker compose --env-file /dev/null` fehlt "
                "(verhindert implizites Laden von Caller-.env)"
            )

    if "dq" in script_name and (
        "dq_check.py" not in normalized or not re.search(r"dq_check\.py\s+--db\b", normalized)
    ):
        errors.append(f"{script_name}: `dq_check.py --db` Aufruf fehlt")

    return errors


def validate_shell_script_syntax_and_lint(script_text: str, script_path: Path) -> None:
    """Fuehrt `bash -n` (immer) und `shellcheck` (wenn installiert / Pflicht in CI) aus."""
    script_path.write_text(script_text, encoding="utf-8")
    bash_res = subprocess.run(
        ["bash", "-n", str(script_path)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert bash_res.returncode == 0, (
        f"bash -n fehlgeschlagen ({script_path.name}):\n{bash_res.stderr}"
    )

    shellcheck_bin = shutil.which("shellcheck")
    if os.environ.get("CI") == "true" or os.environ.get("GITHUB_ACTIONS") == "true":
        assert shellcheck_bin is not None, "shellcheck muss in CI verfuegbar sein"
    if shellcheck_bin is not None:
        sc_res = subprocess.run(
            [shellcheck_bin, str(script_path)],
            capture_output=True,
            text=True,
            check=False,
        )
        assert sc_res.returncode == 0, (
            f"shellcheck fehlgeschlagen ({script_path.name}):\n{sc_res.stdout}\n{sc_res.stderr}"
        )


# ---------------- Unit- & Negativtests (laufen ohne `ansible/roles/dagu`) ---------------- #


def test_sudoers_policy_positive_and_negative(tmp_path: Path) -> None:
    good = (
        "# MANAGED BY ANSIBLE\n"
        "Defaults:dagu env_reset, "
        'secure_path="/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"\n'
        'dagu ALL=(root) NOPASSWD: /usr/local/sbin/inkasso-run-tick "", '
        '/usr/local/sbin/inkasso-run-dq ""\n'
    )
    assert check_sudoers_policy(good) == []
    visudo_ok = validate_sudoers_with_visudo(good, tmp_path)
    assert visudo_ok.returncode == 0, visudo_ok.stderr

    bad_cases = [
        'dagu ALL=(root) NOPASSWD: /usr/local/sbin/inkasso-run-tick ""\n',
        '# MANAGED BY ANSIBLE\ndagu ALL=(root) NOPASSWD: /usr/local/sbin/inkasso-run-* ""\n',
        "# MANAGED BY ANSIBLE\ndagu ALL=(root) NOPASSWD: /usr/local/sbin/inkasso-run-tick\n",
        "# MANAGED BY ANSIBLE\ndagu ALL=(root) NOPASSWD: /usr/local/sbin/inkasso-run-tick --bad\n",
        '# MANAGED BY ANSIBLE\ndagu ALL=(root) NOPASSWD: /usr/bin/docker ""\n',
        "# MANAGED BY ANSIBLE\ndagu ALL=(root) NOPASSWD: ALL\n",
        '# MANAGED BY ANSIBLE\ndagu ALL=(ALL) NOPASSWD: /usr/local/sbin/inkasso-run-tick ""\n',
        '# MANAGED BY ANSIBLE\ndagu ALL=(ALL:ALL) NOPASSWD: /usr/local/sbin/inkasso-run-tick ""\n',
        '# MANAGED BY ANSIBLE\ndagu ALL=(root) NOPASSWD: /usr/local/sbin/unknown-cmd ""\n',
        (
            "# MANAGED BY ANSIBLE\nDefaults !requiretty\n"
            'dagu ALL=(root) NOPASSWD: /usr/local/sbin/inkasso-run-tick ""\n'
        ),
    ]
    for case in bad_cases:
        assert check_sudoers_policy(case), f"Negativfall nicht erkannt: {case!r}"

    bad_syntax = "# MANAGED BY ANSIBLE\ndagu ALL=(root NOPASSWD: /usr/local/sbin/inkasso-run-tick\n"
    assert validate_sudoers_with_visudo(bad_syntax, tmp_path).returncode != 0


def _write_synthetic_dagu_role(
    role_dir: Path,
    *,
    extra_user_groups: str | None = None,
    clear_groups: bool = True,
    notify_user_restart: bool = True,
    symbolic_owner: bool = False,
    sha256: str = EXPECTED_DAGU_SHA256,
    binary_sha256: str = EXPECTED_DAGU_BINARY_SHA256,
    include_binary_stat: bool = True,
    get_url_checksum: str = "sha256:{{ dagu_archive_sha256 }}",
) -> None:
    (role_dir / "defaults").mkdir(parents=True, exist_ok=True)
    (role_dir / "tasks").mkdir(parents=True, exist_ok=True)
    (role_dir / "defaults" / "main.yml").write_text(
        "---\ndagu_user: dagu\ndagu_group: dagu\ndagu_uid: 975\ndagu_gid: 975\n"
        f'dagu_version: "{EXPECTED_DAGU_VERSION}"\n'
        f'dagu_archive_sha256: "{sha256}"\n'
        f'dagu_binary_sha256: "{binary_sha256}"\n'
        'dagu_bind_host: "127.0.0.1"\ndagu_bind_port: 8080\n',
        encoding="utf-8",
    )
    owner_expr = '"{{ dagu_user }}"' if symbolic_owner else '"{{ dagu_uid }}"'
    if extra_user_groups:
        groups_block = f"    groups: {extra_user_groups}\n"
    elif clear_groups:
        groups_block = "    groups: []\n    append: false\n"
    else:
        groups_block = ""
    notify_block = "  notify: Restart dagu\n" if notify_user_restart else ""
    checksum_line = f'    checksum: "{get_url_checksum}"\n' if get_url_checksum else ""
    stat_block = (
        "- name: Stat dagu binary\n"
        "  ansible.builtin.stat:\n"
        "    path: /usr/local/bin/dagu\n"
        "    checksum_algorithm: sha256\n"
        "    get_checksum: true\n"
        if include_binary_stat
        else ""
    )
    (role_dir / "tasks" / "main.yml").write_text(
        "---\n"
        "- name: Create dagu group\n"
        "  ansible.builtin.group:\n"
        '    name: "{{ dagu_group }}"\n'
        '    gid: "{{ dagu_gid }}"\n'
        "    system: true\n"
        "- name: Create dagu user\n"
        "  ansible.builtin.user:\n"
        '    name: "{{ dagu_user }}"\n'
        '    uid: "{{ dagu_uid }}"\n'
        '    group: "{{ dagu_group }}"\n'
        "    system: true\n"
        "    shell: /usr/sbin/nologin\n"
        "    create_home: false\n"
        f"{groups_block}"
        f"{notify_block}"
        "- name: State dir\n"
        "  ansible.builtin.file:\n"
        "    path: /var/lib/dagu\n"
        "    state: directory\n"
        f"    owner: {owner_expr}\n"
        '    group: "{{ dagu_gid }}"\n'
        f"{stat_block}"
        "- name: Download dagu\n"
        "  ansible.builtin.get_url:\n"
        "    url: https://example.invalid/dagu.tar.gz\n"
        "    dest: /var/cache/dagu/dagu.tar.gz\n"
        f"{checksum_line}",
        encoding="utf-8",
    )


def test_service_user_policy_positive_and_negative(tmp_path: Path) -> None:
    good_role = tmp_path / "good_role"
    _write_synthetic_dagu_role(good_role)
    assert check_dagu_user_not_in_docker(good_role) == []

    bad_docker = tmp_path / "bad_docker"
    _write_synthetic_dagu_role(bad_docker, extra_user_groups="docker")
    hits_docker = check_dagu_user_not_in_docker(bad_docker)
    assert any("docker" in h for h in hits_docker)

    bad_no_clear = tmp_path / "bad_no_clear"
    _write_synthetic_dagu_role(bad_no_clear, clear_groups=False)
    assert check_dagu_user_not_in_docker(bad_no_clear)

    bad_no_notify = tmp_path / "bad_no_notify"
    _write_synthetic_dagu_role(bad_no_notify, notify_user_restart=False)
    assert check_dagu_user_not_in_docker(bad_no_notify)

    bad_owner = tmp_path / "bad_owner"
    _write_synthetic_dagu_role(bad_owner, symbolic_owner=True)
    hits_owner = check_dagu_user_not_in_docker(bad_owner)
    assert any("numerischer UID/GID" in h for h in hits_owner)


def test_systemd_unit_hardening_positive_and_negative() -> None:
    good_unit = (
        "# MANAGED BY ANSIBLE\n"
        "[Unit]\nDescription=Dagu\n"
        "[Service]\n"
        "User=dagu\nGroup=dagu\n"
        "ExecStart=/usr/local/bin/dagu start-all --config /etc/dagu/config.yaml\n"
        "ProtectSystem=strict\n"
        "PrivateTmp=true\n"
        "ProtectHome=true\n"
        "ReadWritePaths=/var/lib/dagu /var/log/dagu\n"
        "NoNewPrivileges=false\n"
    )
    assert check_systemd_unit_hardening(good_unit) == []

    bad_variants = [
        good_unit.replace("# MANAGED BY ANSIBLE\n", ""),
        good_unit.replace("User=dagu", "User=root"),
        good_unit.replace("ProtectSystem=strict", "ProtectSystem=full"),
        good_unit.replace("PrivateTmp=true\n", ""),
        good_unit.replace("ProtectHome=true\n", ""),
        good_unit.replace("ReadWritePaths=/var/lib/dagu /var/log/dagu", "ReadWritePaths=/etc"),
        good_unit.replace("ReadWritePaths=/var/lib/dagu /var/log/dagu\n", ""),
        good_unit.replace("NoNewPrivileges=false", "NoNewPrivileges=true"),
        good_unit.replace("NoNewPrivileges=false\n", ""),
        good_unit + "RestrictSUIDSGID=true\n",
        good_unit + "SystemCallFilter=@system-service\n",
        good_unit + "MemoryDenyWriteExecute=true\n",
        good_unit + "PrivateDevices=true\n",
        good_unit + "ProtectKernelTunables=true\n",
        good_unit + "ProtectKernelModules=true\n",
        good_unit + "ProtectControlGroups=true\n",
        good_unit + "LockPersonality=true\n",
    ]
    for bad in bad_variants:
        assert check_systemd_unit_hardening(bad), f"Unsichere Unit nicht erkannt:\n{bad}"


def test_config_hardening_positive_and_negative() -> None:
    good_cfg = (
        "# MANAGED BY ANSIBLE\n"
        'host: "127.0.0.1"\n'
        "port: 8080\n"
        "check_updates: false\n"
        "allow_web_upgrade: false\n"
        "auth:\n  mode: basic\n  basic:\n    username: dagu_admin\n"
        "    password_file: /etc/dagu/auth.password\n"
        "permissions:\n  write_dags: false\n  run_dags: true\n"
        "terminal:\n  enabled: false\n"
        "coordinator:\n  enabled: false\n"
        "queues:\n  enabled: true\n  config:\n    - name: inkasso\n      max_concurrency: 1\n"
        "paths:\n  dags_dir: /etc/dagu/dags\n  data_dir: /var/lib/dagu/data\n"
        "  suspend_flags_dir: /var/lib/dagu/data/suspend\n  wiki_dir: /var/lib/dagu/wiki\n"
    )
    assert (
        check_dagu_config_hardening(
            good_cfg,
            defaults={"dagu_bind_host": "127.0.0.1", "dagu_bind_port": 8080},
            unit_text="ExecStart=/usr/local/bin/dagu start-all",
        )
        == []
    )

    bad_cfgs = [
        good_cfg.replace("# MANAGED BY ANSIBLE\n", ""),
        good_cfg.replace('"127.0.0.1"', '"0.0.0.0"'),
        good_cfg.replace('"127.0.0.1"', '"::"'),
        good_cfg.replace('"127.0.0.1"', '""'),
        good_cfg.replace("mode: basic", "mode: none"),
        good_cfg.replace("password_file: /etc/dagu/auth.password", "password: inline-secret"),
        good_cfg.replace("write_dags: false", "write_dags: true"),
        good_cfg.replace("terminal:\n  enabled: false", "terminal:\n  enabled: true"),
        good_cfg.replace("coordinator:\n  enabled: false", "coordinator:\n  enabled: true"),
        good_cfg.replace("check_updates: false", "check_updates: true"),
        good_cfg.replace("allow_web_upgrade: false", "allow_web_upgrade: true"),
        good_cfg.replace("max_concurrency: 1", "max_concurrency: 2"),
        good_cfg.replace("  wiki_dir: /var/lib/dagu/wiki\n", ""),
        good_cfg.replace("/var/lib/dagu/wiki", "/etc/dagu/dags/wiki"),
    ]
    for bad in bad_cfgs:
        assert check_dagu_config_hardening(bad), f"Unsichere Config nicht erkannt:\n{bad}"

    assert check_dagu_config_hardening(
        good_cfg,
        defaults={
            "dagu_bind_host": "0.0.0.0",  # noqa: S104 -- Negativtest fuer Wildcard-Bind
            "dagu_bind_port": 8080,
        },
    )
    assert check_dagu_config_hardening(
        good_cfg,
        unit_text="ExecStart=/usr/local/bin/dagu start-all --host 0.0.0.0",  # noqa: S104 -- Negativtest fuer Wildcard-Bind
    )


def test_sha256_pinning_policy_positive_and_negative(tmp_path: Path) -> None:
    good_role = tmp_path / "good_sha"
    _write_synthetic_dagu_role(good_role)
    assert check_dagu_sha256_pinning(good_role) == []

    bad_short = tmp_path / "bad_short"
    _write_synthetic_dagu_role(bad_short, sha256="deadbeef")
    assert check_dagu_sha256_pinning(bad_short)

    bad_url_checksum = tmp_path / "bad_url_cs"
    _write_synthetic_dagu_role(
        bad_url_checksum, get_url_checksum="sha256:https://example.invalid/SHA256SUMS"
    )
    assert check_dagu_sha256_pinning(bad_url_checksum)

    bad_missing = tmp_path / "bad_missing"
    _write_synthetic_dagu_role(bad_missing, get_url_checksum="")
    assert check_dagu_sha256_pinning(bad_missing)


def test_dag_policy_positive_and_negative() -> None:
    good_dag = (
        "# MANAGED BY ANSIBLE\n"
        "name: inkasso-daily\n"
        "description: Taeglicher Tick + DQ\n"
        'schedule: "15 3 * * *"\n'
        "queue: inkasso\n"
        "overlap_policy: skip\n"
        "steps:\n"
        "  - name: inkasso-tick\n"
        "    command: sudo -n /usr/local/sbin/inkasso-run-tick\n"
    )
    assert check_dagu_dag_policy(good_dag, "dagu/inkasso-daily.yaml") == []

    secret_key = "api_" + "key"
    secret_val = "sk-" + "proj-" + "0123456789abcdef0123"
    bad_dags = [
        (good_dag.replace("# MANAGED BY ANSIBLE\n", ""), "dagu/inkasso-daily.yaml"),
        (good_dag, "dagu/drift-check.yaml"),
        (good_dag.replace("name: inkasso-daily", "name: vm103-drift-check"), "dagu/x.yaml"),
        (
            good_dag.replace("sudo -n /usr/local/sbin/inkasso-run-tick", "docker run alpine"),
            "dagu/x.yaml",
        ),
        (
            good_dag.replace(
                "sudo -n /usr/local/sbin/inkasso-run-tick",
                "sudo -n /usr/local/sbin/inkasso-run-tick && id",
            ),
            "dagu/x.yaml",
        ),
        (
            good_dag.replace(
                "sudo -n /usr/local/sbin/inkasso-run-tick",
                "sudo -n /usr/local/sbin/inkasso-run-tick --force",
            ),
            "dagu/x.yaml",
        ),
        (
            good_dag
            + "  - name: inkasso-dq\n    command: sudo -n /usr/local/sbin/inkasso-run-dq\n",
            "dagu/x.yaml",
        ),
        (good_dag + "    continue_on:\n      failure: true\n", "dagu/x.yaml"),
        (good_dag.replace('"15 3 * * *"', '"15 3 * *"'), "dagu/x.yaml"),
        (good_dag.replace('"15 3 * * *"', '"99 3 * * *"'), "dagu/x.yaml"),
        (good_dag + f'env:\n  - {secret_key}: "{secret_val}"\n', "dagu/x.yaml"),
    ]
    for bad_text, rel in bad_dags:
        assert check_dagu_dag_policy(bad_text, rel), f"Fehlerhafter DAG nicht erkannt ({rel})"


def test_wrapper_script_policy_positive_and_negative(tmp_path: Path) -> None:
    good_tick = (
        "#!/usr/bin/env bash\n"
        "# MANAGED BY ANSIBLE\n"
        "set -euo pipefail\n"
        'if [[ $# -ne 0 ]]; then echo "no args" >&2; exit 2; fi\n'
        'export DOCKER_CONFIG="/etc/dagu/docker-config"\n'
        'cd "/opt/stacks/inkasso"\n'
        'LOCK_FILE="/var/lib/inkasso-locks/inkasso-run-tick.lock"\n'
        'exec 9>"${LOCK_FILE}"\n'
        "flock -n 9 || exit 3\n"
        "stichtag=$(docker run --rm --user 1000:1000 --read-only --cap-drop ALL "
        "--security-opt no-new-privileges:true --env-file /opt/stacks/inkasso/.env.ro "
        "homelab-inkasso-sim:0.1.0 -c 'pass')\n"
        '[[ "${stichtag}" =~ ^[0-9]{4}-[0-9]{2}-[0-9]{2}$ ]] || exit 1\n'
        "docker compose --project-directory /opt/stacks/inkasso --env-file /dev/null "
        "-f /opt/stacks/inkasso/compose.yml --profile sim run --rm --no-deps "
        'inkasso-sim tick --stichtag "${stichtag}"\n'
    )
    good_dq = (
        "#!/usr/bin/env bash\n"
        "# MANAGED BY ANSIBLE\n"
        "set -euo pipefail\n"
        'if [[ $# -ne 0 ]]; then echo "no args" >&2; exit 2; fi\n'
        'export DOCKER_CONFIG="/etc/dagu/docker-config"\n'
        'cd "/opt/stacks/inkasso"\n'
        "exec docker run --rm --user 1000:1000 --read-only --cap-drop ALL "
        "--security-opt no-new-privileges:true --env-file /opt/stacks/inkasso/.env.ro "
        "homelab-inkasso-sim:0.1.0 /app/dq_check.py --db --host inkasso-pg --port 5432\n"
    )
    assert check_wrapper_script_policy(good_tick, "inkasso-run-tick") == []
    assert check_wrapper_script_policy(good_dq, "inkasso-run-dq") == []
    validate_shell_script_syntax_and_lint(good_tick, tmp_path / "inkasso-run-tick")
    validate_shell_script_syntax_and_lint(good_dq, tmp_path / "inkasso-run-dq")

    bad_wrappers = [
        (good_tick.replace("# MANAGED BY ANSIBLE\n", ""), "inkasso-run-tick"),
        (good_tick.replace("set -euo pipefail\n", ""), "inkasso-run-tick"),
        (good_tick.replace("if [[ $# -ne 0 ]]", "if false"), "inkasso-run-tick"),
        (good_tick.replace('cd "/opt/stacks/inkasso"\n', ""), "inkasso-run-tick"),
        (good_tick.replace("--env-file /dev/null ", ""), "inkasso-run-tick"),
        (good_tick.replace("--project-directory /opt/stacks/inkasso ", ""), "inkasso-run-tick"),
        (
            good_tick.replace(
                "/etc/dagu/docker-config",
                "/tmp/.docker",  # noqa: S108 -- Negativtest gegen /tmp-DOCKER_CONFIG
            ),
            "inkasso-run-tick",
        ),
        (
            good_tick.replace('export DOCKER_CONFIG="/etc/dagu/docker-config"\n', ""),
            "inkasso-run-tick",
        ),
        (good_tick.replace("flock -n 9 || exit 3\n", ""), "inkasso-run-tick"),
        (
            good_dq.replace(
                "/etc/dagu/docker-config",
                "/tmp/.docker",  # noqa: S108 -- Negativtest gegen /tmp-DOCKER_CONFIG
            ),
            "inkasso-run-dq",
        ),
        (good_dq.replace("--read-only ", ""), "inkasso-run-dq"),
        (good_dq.replace("--cap-drop ALL ", ""), "inkasso-run-dq"),
        (good_dq.replace("no-new-privileges:true ", ""), "inkasso-run-dq"),
        (good_dq.replace(".env.ro", ".env.pg"), "inkasso-run-dq"),
    ]
    for bad_text, name in bad_wrappers:
        assert check_wrapper_script_policy(bad_text, name), (
            f"Unsicherer Wrapper nicht erkannt ({name})"
        )


def test_repo_dag_files_meet_policy() -> None:
    dag_files = sorted([*DAGS_DIR.glob("*.yaml"), *DAGS_DIR.glob("*.yml")])
    dag_names = {p.name for p in dag_files}
    assert "inkasso-daily.yaml" in dag_names, "Geplanter Tages-DAG `inkasso-daily.yaml` fehlt"
    assert "inkasso-dq-smoke.yaml" in dag_names, (
        "Standalone Read-Only-Smoke-DAG `inkasso-dq-smoke.yaml` fehlt (Issue #4)"
    )
    errors: list[str] = []
    for path in dag_files:
        rel = path.relative_to(REPO_ROOT).as_posix()
        errors.extend(check_dagu_dag_policy(path.read_text(encoding="utf-8"), rel))
    assert not errors, "Dagu-DAG-Policy-Verstoesse:\n" + "\n".join(errors)


# ---------------- 8. Rollen-Integrationstests (`ansible/roles/dagu`) ---------------- #


def test_ansible_role_sudoers_policy_and_visudo(tmp_path: Path) -> None:
    rendered = _render_role_template(DAGU_ROLE_DIR, "dagu-inkasso.sudoers.j2")
    errors = check_sudoers_policy(rendered, "ansible/roles/dagu/templates/dagu-inkasso.sudoers.j2")
    assert not errors, "Sudoers-Policy-Verstoesse:\n" + "\n".join(errors)
    for required_cmd in ALLOWED_SUDOERS_COMMANDS:
        assert required_cmd in rendered, f"Allowlist-Befehl fehlt in Sudoers: {required_cmd}"

    visudo_res = validate_sudoers_with_visudo(rendered, tmp_path)
    assert visudo_res.returncode == 0, f"visudo -cf fehlgeschlagen:\n{visudo_res.stderr}"


def test_ansible_role_service_user_not_in_docker() -> None:
    errors = check_dagu_user_not_in_docker(DAGU_ROLE_DIR)
    assert not errors, "dagu-User-Policy-Verstoesse:\n" + "\n".join(errors)


def check_tick_lock_writable_under_protect_system(
    unit_text: str,
    tick_script_text: str,
    *,
    dagu_rw_prefixes: tuple[str, ...] = ("/var/lib/dagu", "/var/log/dagu"),
) -> list[str]:
    """Prueft, dass der Wrapper-Lock-Pfad unter `ProtectSystem=strict` beschreibbar ist."""
    errors: list[str] = []
    directives = _parse_systemd_directives(unit_text)
    rw_paths = [
        p.rstrip("/") or "/"
        for entry in directives.get("ReadWritePaths", [])
        for p in entry.split()
        if p
    ]
    match = re.search(r'(?m)^LOCK_FILE="([^"]+)"\s*$', tick_script_text)
    if not match:
        errors.append('inkasso-run-tick: `LOCK_FILE="..."` Deklaration fehlt')
        return errors
    lock_file = Path(match.group(1))
    lock_parent = lock_file.parent.as_posix().rstrip("/") or "/"
    if not any(lock_parent == rw or lock_parent.startswith(rw + "/") for rw in rw_paths):
        errors.append(
            f"Lock-Pfad `{lock_file}` liegt nicht in `ReadWritePaths` ({rw_paths}) "
            "und scheitert unter `ProtectSystem=strict` mit Read-only file system"
        )
    if any(lock_parent == pref or lock_parent.startswith(pref + "/") for pref in dagu_rw_prefixes):
        errors.append(
            f"Root-Lock-Pfad `{lock_file}` darf nicht im `dagu`-beschreibbaren Verzeichnis "
            f"{dagu_rw_prefixes} liegen"
        )
    return errors


def test_ansible_role_systemd_unit_hardening() -> None:
    rendered = _render_role_template(DAGU_ROLE_DIR, "dagu.service.j2")
    errors = check_systemd_unit_hardening(rendered, "ansible/roles/dagu/templates/dagu.service.j2")
    assert not errors, "systemd-Hardening-Verstoesse:\n" + "\n".join(errors)


def test_tick_lock_writable_under_protect_system_positive_and_negative() -> None:
    unit_rendered = _render_role_template(DAGU_ROLE_DIR, "dagu.service.j2")
    tick_rendered = _render_role_template(DAGU_ROLE_DIR, "inkasso-run-tick.sh.j2")
    errors = check_tick_lock_writable_under_protect_system(unit_rendered, tick_rendered)
    assert not errors, "Lock-/ProtectSystem-Konflikt:\n" + "\n".join(errors)

    # Negativtest 1: /run/lock nicht in ReadWritePaths
    bad_readonly_unit = "ReadWritePaths=/var/lib/dagu /var/log/dagu\n"
    bad_readonly_tick = 'LOCK_FILE="/run/lock/inkasso-run-tick.lock"\n'
    assert check_tick_lock_writable_under_protect_system(bad_readonly_unit, bad_readonly_tick)

    # Negativtest 2: Root-Lock im dagu-User-beschreibbaren Verzeichnis
    bad_dagu_owned_tick = 'LOCK_FILE="/var/lib/dagu/inkasso-run-tick.lock"\n'
    assert check_tick_lock_writable_under_protect_system(bad_readonly_unit, bad_dagu_owned_tick)


def test_ansible_role_bind_address_and_config_hardening() -> None:
    defaults = _load_role_defaults(DAGU_ROLE_DIR)
    cfg_rendered = _render_role_template(DAGU_ROLE_DIR, "config.yaml.j2")
    unit_rendered = _render_role_template(DAGU_ROLE_DIR, "dagu.service.j2")
    errors = check_dagu_config_hardening(
        cfg_rendered,
        defaults=defaults,
        unit_text=unit_rendered,
        rel_path="ansible/roles/dagu/templates/config.yaml.j2",
    )
    assert not errors, "Config/Bind-Hardening-Verstoesse:\n" + "\n".join(errors)


def test_ansible_role_sha256_pinning() -> None:
    defaults = _load_role_defaults(DAGU_ROLE_DIR)
    assert defaults.get("dagu_version") == EXPECTED_DAGU_VERSION
    assert defaults.get("dagu_archive_sha256") == EXPECTED_DAGU_SHA256
    assert defaults.get("dagu_binary_sha256") == EXPECTED_DAGU_BINARY_SHA256
    errors = check_dagu_sha256_pinning(DAGU_ROLE_DIR)
    assert not errors, "SHA256-Pinning-Verstoesse:\n" + "\n".join(errors)


def test_ansible_role_tailscale_https_serve_policy(tmp_path: Path) -> None:
    errors = check_tailscale_https_serve_policy(DAGU_ROLE_DIR)
    assert not errors, "Tailscale-HTTPS-Serve-Verstoesse:\n" + "\n".join(errors)

    # Negativtest: fehlender tailscale serve Task oder unerlaubtes tailscale funnel
    bad_role = tmp_path / "bad_ts"
    _write_synthetic_dagu_role(bad_role)
    assert check_tailscale_https_serve_policy(bad_role)


def test_ansible_role_wrapper_scripts_and_shellcheck(tmp_path: Path) -> None:
    for tpl_name, script_name in (
        ("inkasso-run-tick.sh.j2", "inkasso-run-tick"),
        ("inkasso-run-dq.sh.j2", "inkasso-run-dq"),
        ("inkasso-run-analytics.sh.j2", "inkasso-run-analytics"),
    ):
        rendered = _render_role_template(DAGU_ROLE_DIR, tpl_name)
        errors = check_wrapper_script_policy(rendered, script_name)
        assert not errors, f"Wrapper-Policy-Verstoesse ({tpl_name}):\n" + "\n".join(errors)
        validate_shell_script_syntax_and_lint(rendered, tmp_path / script_name)

    # Laufzeit-Isolationstest: Wrapper aus Caller-CWD mit vergifteter `.env` starten
    stack_dir = tmp_path / "trusted_stack"
    stack_dir.mkdir()
    for name in ("inkasso-run-dq", "inkasso-run-analytics"):
        observer = tmp_path / name
        observer.write_text('#!/bin/sh\ntest "${FAIL_OBSERVATION:-0}" = 0\n')
        observer.chmod(0o755)

    lock_dir = tmp_path / "locks"
    lock_dir.mkdir()
    caller_cwd = tmp_path / "dagu_writable_cwd"
    caller_cwd.mkdir()
    (caller_cwd / ".env").write_text("POISONED_VAR=attacker\n", encoding="utf-8")

    docker_log = tmp_path / "docker_calls.log"
    stub_bin = tmp_path / "stub_bin"
    stub_bin.mkdir()
    docker_stub = stub_bin / "docker"
    docker_stub.write_text(
        "#!/usr/bin/env bash\n"
        f'printf "PWD=%s ARGS=%s\\n" "$PWD" "$*" >> "{docker_log}"\n'
        'if [[ "$1" == "run" ]]; then\n'
        '  echo "2026-01-02"\n'
        "  exit 0\n"
        "fi\n"
        "exit 0\n",
        encoding="utf-8",
    )
    docker_stub.chmod(0o755)

    tick_rendered = _render_role_template(
        DAGU_ROLE_DIR,
        "inkasso-run-tick.sh.j2",
        extra_vars={
            "dagu_wrapper_dir": str(tmp_path),
            "dagu_inkasso_stack_dir": str(stack_dir),
            "dagu_tick_lock_file": str(lock_dir / "tick.lock"),
            "dagu_docker_config_dir": str(tmp_path / "docker_cfg"),
        },
    )
    tick_script = tmp_path / "run-tick-live"
    tick_script.write_text(tick_rendered, encoding="utf-8")
    tick_script.chmod(0o755)

    run_res = subprocess.run(
        [str(tick_script)],
        cwd=caller_cwd,
        env={**os.environ, "PATH": f"{stub_bin}:{os.environ.get('PATH', '')}"},
        capture_output=True,
        text=True,
        check=False,
    )
    assert run_res.returncode == 0, run_res.stdout + run_res.stderr
    calls = [
        line
        for line in docker_log.read_text(encoding="utf-8").splitlines()
        if line.startswith("PWD=")
    ]
    assert len(calls) == 2
    assert calls[0].startswith(f"PWD={stack_dir} ARGS=run ")
    assert calls[1].startswith(f"PWD={stack_dir} ARGS=compose ")
    assert f"--project-directory {stack_dir}" in calls[1]
    assert "--env-file /dev/null" in calls[1]


def _run_role_check_mode(
    tmp_path: Path, *, precreate_upgrade_files: bool
) -> subprocess.CompletedProcess[str]:
    assert (DAGU_ROLE_DIR / "tasks" / "main.yml").is_file(), (
        f"Dagu-Rolle fehlt unter {DAGU_ROLE_DIR}"
    )
    local_user, local_group = _verified_local_user_and_group()
    root_dir = tmp_path / ("upgrade" if precreate_upgrade_files else "fresh")
    config_dir = root_dir / "etc_dagu"
    dags_dir = config_dir / "dags"
    state_dir = root_dir / "var_lib_dagu"
    log_dir = root_dir / "var_log_dagu"
    cache_dir = root_dir / "var_cache_dagu"
    lock_dir = root_dir / "var_lib_inkasso_locks"
    systemd_dir = root_dir / "etc_systemd_system"
    sudoers_dir = root_dir / "etc_sudoers_d"
    wrapper_dir = root_dir / "usr_local_sbin"
    bin_dir = root_dir / "usr_local_bin"

    for pre_dir in (systemd_dir, sudoers_dir, wrapper_dir, bin_dir):
        pre_dir.mkdir(parents=True, exist_ok=True)

    if precreate_upgrade_files:
        for d in (config_dir, dags_dir, state_dir, log_dir, cache_dir, lock_dir):
            d.mkdir(parents=True, exist_ok=True)
        (config_dir / "config.yaml").write_text("# old config\n", encoding="utf-8")
        (systemd_dir / "dagu.service").write_text("# old unit\n", encoding="utf-8")
        (sudoers_dir / "dagu-inkasso").write_text("# old sudoers\n", encoding="utf-8")
        (wrapper_dir / "inkasso-run-tick").write_text("#!/usr/bin/env bash\n", encoding="utf-8")
        (wrapper_dir / "inkasso-run-dq").write_text("#!/usr/bin/env bash\n", encoding="utf-8")

    playbook = tmp_path / f"check_dagu_{'upgrade' if precreate_upgrade_files else 'fresh'}.yml"
    playbook.write_text(
        "---\n"
        "- name: Lokaler Check-Mode-Smoke-Test fuer dagu-Rolle\n"
        "  hosts: localhost\n"
        "  connection: local\n"
        "  gather_facts: false\n"
        "  become: false\n"
        "  roles:\n"
        "    - role: dagu\n",
        encoding="utf-8",
    )

    extra_vars: dict[str, Any] = {
        "dagu_bin_path": str(bin_dir / "dagu"),
        "dagu_cache_dir": str(cache_dir),
        "dagu_config_dir": str(config_dir),
        "dagu_dags_dir": str(dags_dir),
        "dagu_state_dir": str(state_dir),
        "dagu_data_dir": str(state_dir / "data"),
        "dagu_log_dir": str(log_dir),
        "dagu_systemd_unit_path": str(systemd_dir / "dagu.service"),
        "dagu_sudoers_path": str(sudoers_dir / "dagu-inkasso"),
        "dagu_wrapper_dir": str(wrapper_dir),
        "dagu_lock_dir": str(lock_dir),
        "dagu_dags_src": str(DAGS_DIR),
        "dagu_visudo_cmd": f"{_visudo_bin()} -cf %s",
        "dagu_manage_user": False,
        "dagu_manage_service": False,
        "dagu_tailscale_serve_enabled": False,
        "dagu_root_owner": local_user,
        "dagu_root_group": local_group,
        "dagu_uid": os.getuid(),
        "dagu_gid": os.getgid(),
        "stacks_root": str(root_dir / "opt_stacks"),
        "docker_network": "de-platform",
    }

    ansible_home = tmp_path / "ansible_home"
    ansible_tmp = tmp_path / "ansible_tmp"
    ansible_home.mkdir(exist_ok=True)
    ansible_tmp.mkdir(exist_ok=True)
    env = {
        **os.environ,
        "ANSIBLE_HOME": str(ansible_home),
        "ANSIBLE_LOCAL_TEMP": str(ansible_tmp),
        "ANSIBLE_REMOTE_TEMP": str(ansible_tmp),
        "ANSIBLE_LOCALHOST_WARNING": "False",
        "ANSIBLE_INVENTORY_UNPARSED_WARNING": "False",
        "ANSIBLE_ROLES_PATH": str(REPO_ROOT / "ansible" / "roles"),
        "DAGU_BASIC_AUTH_PASSWORD": "test_dagu_basic_auth_check_1234",
    }
    return subprocess.run(
        [
            _ansible_playbook_bin(),
            str(playbook),
            "--check",
            "--diff",
            "-e",
            json.dumps(extra_vars),
        ],
        cwd=REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )


def test_ansible_role_check_mode_fresh_install(tmp_path: Path) -> None:
    res = _run_role_check_mode(tmp_path, precreate_upgrade_files=False)
    assert res.returncode == 0, f"Fresh --check fehlgeschlagen:\n{res.stdout}\n{res.stderr}"
    assert "failed=0" in res.stdout
    assert "unreachable=0" in res.stdout


def test_ansible_role_check_mode_upgrade_path(tmp_path: Path) -> None:
    res = _run_role_check_mode(tmp_path, precreate_upgrade_files=True)
    assert res.returncode == 0, f"Upgrade --check fehlgeschlagen:\n{res.stdout}\n{res.stderr}"
    assert "failed=0" in res.stdout
    assert "unreachable=0" in res.stdout
    assert "chown failed" not in res.stdout.lower()


def test_ansible_role_check_mode_reports_binary_drift_and_stale_dags(tmp_path: Path) -> None:
    """Prueft Konvergenz: falscher Binary-Digest & verwaiste managed DAGs melden `changed`."""
    local_user, local_group = _verified_local_user_and_group()
    root_dir = tmp_path / "converged"
    config_dir = root_dir / "etc_dagu"
    dags_dir = config_dir / "dags"
    state_dir = root_dir / "var_lib_dagu"
    log_dir = root_dir / "var_log_dagu"
    cache_dir = root_dir / "var_cache_dagu"
    lock_dir = root_dir / "var_lib_inkasso_locks"
    systemd_dir = root_dir / "etc_systemd_system"
    sudoers_dir = root_dir / "etc_sudoers_d"
    wrapper_dir = root_dir / "usr_local_sbin"
    bin_dir = root_dir / "usr_local_bin"
    for pre_dir in (systemd_dir, sudoers_dir, wrapper_dir, bin_dir):
        pre_dir.mkdir(parents=True, exist_ok=True)

    # Stub-Binary mit bekanntem Hash anlegen (simuliert bereits installiertes Binary)
    fake_bin = bin_dir / "dagu"
    fake_bin.write_bytes(b"#!/bin/sh\necho v2.28.1\n")
    fake_bin.chmod(0o755)

    good_bin_sha = hashlib.sha256(fake_bin.read_bytes()).hexdigest()
    playbook = tmp_path / "apply_and_check_dagu.yml"
    playbook.write_text(
        "---\n"
        "- name: Lokaler Apply+Check Konvergenz-Test fuer dagu-Rolle\n"
        "  hosts: localhost\n"
        "  connection: local\n"
        "  gather_facts: false\n"
        "  become: false\n"
        "  roles:\n"
        "    - role: dagu\n",
        encoding="utf-8",
    )
    base_extra: dict[str, Any] = {
        "dagu_bin_path": str(fake_bin),
        "dagu_binary_sha256": good_bin_sha,
        "dagu_cache_dir": str(cache_dir),
        "dagu_config_dir": str(config_dir),
        "dagu_dags_dir": str(dags_dir),
        "dagu_state_dir": str(state_dir),
        "dagu_data_dir": str(state_dir / "data"),
        "dagu_log_dir": str(log_dir),
        "dagu_systemd_unit_path": str(systemd_dir / "dagu.service"),
        "dagu_sudoers_path": str(sudoers_dir / "dagu-inkasso"),
        "dagu_wrapper_dir": str(wrapper_dir),
        "dagu_lock_dir": str(lock_dir),
        "dagu_dags_src": str(DAGS_DIR),
        "dagu_visudo_cmd": f"{_visudo_bin()} -cf %s",
        "dagu_manage_user": False,
        "dagu_manage_service": False,
        "dagu_tailscale_serve_enabled": False,
        "dagu_root_owner": local_user,
        "dagu_root_group": local_group,
        "dagu_uid": os.getuid(),
        "dagu_gid": os.getgid(),
        "stacks_root": str(root_dir / "opt_stacks"),
        "docker_network": "de-platform",
    }
    ansible_home = tmp_path / "ansible_home"
    ansible_tmp = tmp_path / "ansible_tmp"
    ansible_home.mkdir(exist_ok=True)
    ansible_tmp.mkdir(exist_ok=True)
    env = {
        **os.environ,
        "ANSIBLE_HOME": str(ansible_home),
        "ANSIBLE_LOCAL_TEMP": str(ansible_tmp),
        "ANSIBLE_REMOTE_TEMP": str(ansible_tmp),
        "ANSIBLE_LOCALHOST_WARNING": "False",
        "ANSIBLE_INVENTORY_UNPARSED_WARNING": "False",
        "ANSIBLE_ROLES_PATH": str(REPO_ROOT / "ansible" / "roles"),
        "DAGU_BASIC_AUTH_PASSWORD": "test_dagu_basic_auth_check_1234",
    }

    # 1. Lokales Apply in tmp_path -> konvergierter Sollzustand
    apply_res = subprocess.run(
        [_ansible_playbook_bin(), str(playbook), "-e", json.dumps(base_extra)],
        cwd=REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert apply_res.returncode == 0, (
        f"Lokales Apply fehlgeschlagen:\n{apply_res.stdout}\n{apply_res.stderr}"
    )
    auth_pw_file = config_dir / "auth.password"
    assert auth_pw_file.is_file(), "0400 Basic-Auth-Passwortdatei wurde nicht angelegt"
    assert (auth_pw_file.stat().st_mode & 0o777) == 0o400, (
        f"auth.password braucht Modus 0400, gefunden {oct(auth_pw_file.stat().st_mode & 0o777)}"
    )

    # 1b. Fehlendes, leeres (Spaces) oder Beispiel-Passwort muss fail-fast abbrechen
    env_no_pw = {k: v for k, v in env.items() if k != "DAGU_BASIC_AUTH_PASSWORD"}
    for bad_pw_label, bad_env in (
        ("missing", env_no_pw),
        ("blank_spaces", {**env_no_pw, "DAGU_BASIC_AUTH_PASSWORD": " " * 16}),
        (
            "example_value",
            {**env_no_pw, "DAGU_BASIC_AUTH_PASSWORD": "change_me_dagu_basic_auth_password"},
        ),
    ):
        bad_pw_res = subprocess.run(
            [_ansible_playbook_bin(), str(playbook), "--check", "-e", json.dumps(base_extra)],
            cwd=REPO_ROOT,
            env=bad_env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert bad_pw_res.returncode != 0, (
            f"Unsicheres DAGU_BASIC_AUTH_PASSWORD ({bad_pw_label}) haette scheitern muessen"
        )

    # 2. Check-Mode bei exakt passendem Binary-Digest -> changed=0
    clean_check = subprocess.run(
        [_ansible_playbook_bin(), str(playbook), "--check", "--diff", "-e", json.dumps(base_extra)],
        cwd=REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert clean_check.returncode == 0, clean_check.stdout + clean_check.stderr
    assert "changed=0" in clean_check.stdout, clean_check.stdout

    # 3. Binary-Drift (gleiche Version, falscher Digest) -> Check-Mode MUSS changed=1 melden
    fake_bin.write_bytes(b"#!/bin/sh\necho v2.28.1 # tampered\n")
    drift_check = subprocess.run(
        [_ansible_playbook_bin(), str(playbook), "--check", "--diff", "-e", json.dumps(base_extra)],
        cwd=REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert drift_check.returncode == 0, drift_check.stdout + drift_check.stderr
    assert "changed=1" in drift_check.stdout, (
        f"Binary-Drift wurde im Check-Mode nicht als changed=1 gemeldet:\n{drift_check.stdout}"
    )

    # 4. Stale managed DAG vs. fremde Datei: nur managed DAG wird bereinigt
    fake_bin.write_bytes(b"#!/bin/sh\necho v2.28.1\n")
    stale_dag = dags_dir / "retired-job.yaml"
    stale_dag.write_text("# MANAGED BY ANSIBLE\nname: retired-job\n", encoding="utf-8")
    manual_file = dags_dir / "unmanaged-note.yaml"
    manual_file.write_text("# manual local note\nname: manual\n", encoding="utf-8")
    prune_apply = subprocess.run(
        [_ansible_playbook_bin(), str(playbook), "-e", json.dumps(base_extra)],
        cwd=REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert prune_apply.returncode == 0, prune_apply.stdout + prune_apply.stderr
    assert not stale_dag.exists(), "Verwaister # MANAGED BY ANSIBLE DAG wurde nicht entfernt"
    assert manual_file.exists(), "Unbeteiligte nicht-verwaltete Datei darf nicht geloescht werden"

    # 4b. Fehlendes Controller-DAG-Quellverzeichnis darf bestehende DAGs NICHT loeschen
    missing_src_extra = {**base_extra, "dagu_dags_src": str(root_dir / "nonexistent_dags_src")}
    missing_src_res = subprocess.run(
        [_ansible_playbook_bin(), str(playbook), "-e", json.dumps(missing_src_extra)],
        cwd=REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert missing_src_res.returncode != 0, "Fehlendes dagu_dags_src haette abbrechen muessen"
    assert (dags_dir / "inkasso-daily.yaml").is_file(), (
        "Bestehende verwaltete DAGs duerfen bei fehlendem dagu_dags_src nicht geloescht werden"
    )

    # 5. Binary-Permission-Drift bei identischem Digest (0644 statt 0755)
    fake_bin.chmod(0o644)
    perm_check = subprocess.run(
        [_ansible_playbook_bin(), str(playbook), "--check", "--diff", "-e", json.dumps(base_extra)],
        cwd=REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert perm_check.returncode == 0, perm_check.stdout + perm_check.stderr
    assert "changed=1" in perm_check.stdout, (
        f"Binary-Rechte-Drift (0644) im Check-Mode nicht erkannt:\n{perm_check.stdout}"
    )
    perm_apply = subprocess.run(
        [_ansible_playbook_bin(), str(playbook), "-e", json.dumps(base_extra)],
        cwd=REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert perm_apply.returncode == 0, perm_apply.stdout + perm_apply.stderr
    assert (fake_bin.stat().st_mode & 0o777) == 0o755

    # 6. Loopback-only Bind-Assertion weist Nicht-Loopback-IP & Whitespace-Padding ab
    for bad_host in ("100.64.0.10", " 127.0.0.1 "):
        bad_bind_extra = {**base_extra, "dagu_bind_host": bad_host}
        bad_bind_res = subprocess.run(
            [
                _ansible_playbook_bin(),
                str(playbook),
                "--check",
                "-e",
                json.dumps(bad_bind_extra),
            ],
            cwd=REPO_ROOT,
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert bad_bind_res.returncode != 0, (
            f"Unsicherer/ungueltiger Bind-Host {bad_host!r} haette scheitern muessen"
        )

    # 7. Bootstrap-Check-Mode vor Tailscale-Installation ODER bei gestopptem tailscaled (rc=1, leer)
    fresh_systemd = root_dir / "fresh_systemd"
    fresh_systemd.mkdir(exist_ok=True)
    stopped_ts = tmp_path / "tailscale_stopped"
    stopped_ts.write_text("#!/usr/bin/env bash\nexit 1\n", encoding="utf-8")
    stopped_ts.chmod(0o755)
    for ts_candidate in (str(root_dir / "nonexistent_tailscale"), str(stopped_ts)):
        bootstrap_extra = {
            **base_extra,
            "dagu_systemd_unit_path": str(fresh_systemd / "dagu.service"),
            "dagu_manage_service": True,
            "dagu_tailscale_serve_enabled": True,
            "dagu_tailscale_bin_path": ts_candidate,
        }
        bootstrap_check = subprocess.run(
            [
                _ansible_playbook_bin(),
                str(playbook),
                "--check",
                "--diff",
                "-e",
                json.dumps(bootstrap_extra),
            ],
            cwd=REPO_ROOT,
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert bootstrap_check.returncode == 0, (
            f"Bootstrap --check ({ts_candidate}) fehlgeschlagen:\n"
            f"{bootstrap_check.stdout}\n{bootstrap_check.stderr}"
        )
        assert "Tailscale ist im Check-Mode noch nicht aktiv/verbunden" in bootstrap_check.stdout

    # 8. Funnel-Drift-Recovery + Postcondition + Fremd-Funnel + fehlende CertDomains
    ts_log = tmp_path / "tailscale_calls.log"
    ts_applied_flag = tmp_path / "tailscale_serve_applied"
    ts_stub = tmp_path / "tailscale"
    ts_stub.write_text(
        "#!/usr/bin/env bash\n"
        'if [[ "$1" == "status" && "$2" == "--json" ]]; then\n'
        '  echo \'{"BackendState":"Running","Self":{"DNSName":"de-platform.ts.net."},'
        '"CertDomains":["de-platform.ts.net"]}\'\n'
        "  exit 0\n"
        "fi\n"
        'if [[ "$1" == "serve" && "$2" == "status" && "$3" == "--json" ]]; then\n'
        f'  if [[ -f "{ts_applied_flag}" ]]; then\n'
        '    echo \'{"TCP":{"443":{"HTTPS":true}},"Web":{"de-platform.ts.net:443":'
        '{"Handlers":{"/":{"Proxy":"http://127.0.0.1:8080"}}},"de-platform.ts.net:8443":'
        '{"Handlers":{"/":{"Proxy":"http://127.0.0.1:9999"}}}},"AllowFunnel":'
        '{"de-platform.ts.net:8443":true}}\'\n'
        "  else\n"
        '    echo \'{"TCP":{"443":{"HTTPS":true}},"Web":{"de-platform.ts.net:443":'
        '{"Handlers":{"/":{"Proxy":"http://127.0.0.1:8080"}}}},"AllowFunnel":'
        '{"de-platform.ts.net:443":true}}\'\n'
        "  fi\n"
        "  exit 0\n"
        "fi\n"
        f'printf "%s\\n" "$*" >> "{ts_log}"\n'
        f'touch "{ts_applied_flag}"\n'
        "exit 0\n",
        encoding="utf-8",
    )
    ts_stub.chmod(0o755)
    funnel_extra = {
        **base_extra,
        "dagu_tailscale_serve_enabled": True,
        "dagu_tailscale_bin_path": str(ts_stub),
    }
    funnel_apply = subprocess.run(
        [_ansible_playbook_bin(), str(playbook), "-e", json.dumps(funnel_extra)],
        cwd=REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert funnel_apply.returncode == 0, funnel_apply.stdout + funnel_apply.stderr
    ts_calls = ts_log.read_text(encoding="utf-8").splitlines()
    assert ts_calls == [
        "serve --bg --https=443 http://127.0.0.1:8080",
    ], f"Unerwartete Tailscale-Aufrufe bei Funnel-Drift-Recovery: {ts_calls!r}"

    # 8b. Fehlendes CertDomain (HTTPS im Tailnet deaktiviert) muss fail-fast abbrechen
    ts_no_https = tmp_path / "tailscale_no_https"
    ts_no_https.write_text(
        "#!/usr/bin/env bash\n"
        'if [[ "$1" == "status" && "$2" == "--json" ]]; then\n'
        '  echo \'{"BackendState":"Running","Self":{"DNSName":"de-platform.ts.net."},'
        '"CertDomains":[]}\'\n'
        "  exit 0\n"
        "fi\n"
        "exit 99\n",
        encoding="utf-8",
    )
    ts_no_https.chmod(0o755)
    no_https_res = subprocess.run(
        [
            _ansible_playbook_bin(),
            str(playbook),
            "--check",
            "-e",
            json.dumps(
                {
                    **base_extra,
                    "dagu_tailscale_serve_enabled": True,
                    "dagu_tailscale_bin_path": str(ts_no_https),
                }
            ),
        ],
        cwd=REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert no_https_res.returncode != 0, (
        "Fehlende Tailnet-HTTPS-CertDomains haetten scheitern muessen"
    )

    # 8c. Fremder Funnel-Port (8443 -> Dagu-Backend) muss auch bei gueltigem :443 abbrechen
    ts_foreign_funnel = tmp_path / "tailscale_foreign_funnel"
    ts_foreign_funnel.write_text(
        "#!/usr/bin/env bash\n"
        'if [[ "$1" == "status" && "$2" == "--json" ]]; then\n'
        '  echo \'{"BackendState":"Running","Self":{"DNSName":"de-platform.ts.net."},'
        '"CertDomains":["de-platform.ts.net"]}\'\n'
        "  exit 0\n"
        "fi\n"
        'if [[ "$1" == "serve" && "$2" == "status" && "$3" == "--json" ]]; then\n'
        '  echo \'{"TCP":{"443":{"HTTPS":true}},"Web":{"de-platform.ts.net:443":'
        '{"Handlers":{"/":{"Proxy":"http://127.0.0.1:8080"}}},"de-platform.ts.net:8443":'
        '{"Handlers":{"/":{"Proxy":"http://127.0.0.1:8080"}}}},"AllowFunnel":'
        '{"de-platform.ts.net:8443":true}}\'\n'
        "  exit 0\n"
        "fi\n"
        "exit 0\n",
        encoding="utf-8",
    )
    ts_foreign_funnel.chmod(0o755)
    foreign_funnel_res = subprocess.run(
        [
            _ansible_playbook_bin(),
            str(playbook),
            "--check",
            "-e",
            json.dumps(
                {
                    **base_extra,
                    "dagu_tailscale_serve_enabled": True,
                    "dagu_tailscale_bin_path": str(ts_foreign_funnel),
                }
            ),
        ],
        cwd=REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert foreign_funnel_res.returncode != 0, (
        "Fremder Funnel-Endpunkt auf Dagu-Backend (:8443) haette abbrechen muessen"
    )

    # 8d. Foreground-Funnel mit Trailing-Slash (`http://127.0.0.1:8080/`) muss ebenfalls abbrechen
    ts_fg_funnel = tmp_path / "tailscale_fg_funnel"
    ts_fg_funnel.write_text(
        "#!/usr/bin/env bash\n"
        'if [[ "$1" == "status" && "$2" == "--json" ]]; then\n'
        '  echo \'{"BackendState":"Running","Self":{"DNSName":"de-platform.ts.net."},'
        '"CertDomains":["de-platform.ts.net"]}\'\n'
        "  exit 0\n"
        "fi\n"
        'if [[ "$1" == "serve" && "$2" == "status" && "$3" == "--json" ]]; then\n'
        '  echo \'{"TCP":{"443":{"HTTPS":true}},"Web":{"de-platform.ts.net:443":'
        '{"Handlers":{"/":{"Proxy":"http://127.0.0.1:8080"}}}},"Foreground":{"sess1":'
        '{"Web":{"de-platform.ts.net:10000":{"Handlers":{"/":{"Proxy":"http://127.0.0.1:8080/"}}}},'
        '"AllowFunnel":{"de-platform.ts.net:10000":true}}}}\'\n'
        "  exit 0\n"
        "fi\n"
        "exit 0\n",
        encoding="utf-8",
    )
    ts_fg_funnel.chmod(0o755)
    fg_funnel_res = subprocess.run(
        [
            _ansible_playbook_bin(),
            str(playbook),
            "--check",
            "-e",
            json.dumps(
                {
                    **base_extra,
                    "dagu_tailscale_serve_enabled": True,
                    "dagu_tailscale_bin_path": str(ts_fg_funnel),
                }
            ),
        ],
        cwd=REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert fg_funnel_res.returncode != 0, (
        "Foreground-Funnel auf Dagu-Backend mit Trailing-Slash haette abbrechen muessen"
    )

    # 8e. Belegte Route eines fremden Dienstes auf :443 `/` darf NICHT ueberschrieben werden
    conflict_log = tmp_path / "tailscale_conflict_calls.log"
    ts_conflict = tmp_path / "tailscale_conflict"
    ts_conflict.write_text(
        "#!/usr/bin/env bash\n"
        'if [[ "$1" == "status" && "$2" == "--json" ]]; then\n'
        '  echo \'{"BackendState":"Running","Self":{"DNSName":"de-platform.ts.net."},'
        '"CertDomains":["de-platform.ts.net"]}\'\n'
        "  exit 0\n"
        "fi\n"
        'if [[ "$1" == "serve" && "$2" == "status" && "$3" == "--json" ]]; then\n'
        '  echo \'{"TCP":{"443":{"HTTPS":true}},"Web":{"de-platform.ts.net:443":'
        '{"Handlers":{"/":{"Proxy":"http://127.0.0.1:9999"}}}}}\'\n'
        "  exit 0\n"
        "fi\n"
        f'printf "%s\\n" "$*" >> "{conflict_log}"\n'
        "exit 0\n",
        encoding="utf-8",
    )
    ts_conflict.chmod(0o755)
    conflict_res = subprocess.run(
        [
            _ansible_playbook_bin(),
            str(playbook),
            "-e",
            json.dumps(
                {
                    **base_extra,
                    "dagu_tailscale_serve_enabled": True,
                    "dagu_tailscale_bin_path": str(ts_conflict),
                }
            ),
        ],
        cwd=REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert conflict_res.returncode != 0, (
        "Belegte fremde Tailscale-Route auf :443 `/` haette abbrechen muessen"
    )
    assert not conflict_log.exists(), (
        "Fremde Tailscale-Route darf niemals mit `tailscale serve` ueberschrieben werden"
    )

    # 9. IPv6-Loopback (`::1`) kanonisch als `http://[::1]:8080` -> Check-Mode konvergiert changed=0
    ts_ipv6_stub = tmp_path / "tailscale_ipv6"
    ts_ipv6_stub.write_text(
        "#!/usr/bin/env bash\n"
        'if [[ "$1" == "status" && "$2" == "--json" ]]; then\n'
        '  echo \'{"BackendState":"Running","Self":{"DNSName":"de-platform.ts.net."},'
        '"CertDomains":["de-platform.ts.net"]}\'\n'
        "  exit 0\n"
        "fi\n"
        'if [[ "$1" == "serve" && "$2" == "status" && "$3" == "--json" ]]; then\n'
        '  echo \'{"TCP":{"443":{"HTTPS":true}},"Web":{"de-platform.ts.net:443":'
        '{"Handlers":{"/":{"Proxy":"http://[::1]:8080"}}}}}\'\n'
        "  exit 0\n"
        "fi\n"
        "exit 1\n",
        encoding="utf-8",
    )
    ts_ipv6_stub.chmod(0o755)
    ipv6_extra = {
        **base_extra,
        "dagu_bind_host": "::1",
        "dagu_tailscale_serve_enabled": True,
        "dagu_tailscale_bin_path": str(ts_ipv6_stub),
    }
    ipv6_apply = subprocess.run(
        [_ansible_playbook_bin(), str(playbook), "-e", json.dumps(ipv6_extra)],
        cwd=REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert ipv6_apply.returncode == 0, ipv6_apply.stdout + ipv6_apply.stderr
    ipv6_check = subprocess.run(
        [_ansible_playbook_bin(), str(playbook), "--check", "--diff", "-e", json.dumps(ipv6_extra)],
        cwd=REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert ipv6_check.returncode == 0, ipv6_check.stdout + ipv6_check.stderr
    assert "changed=0" in ipv6_check.stdout, (
        f"IPv6-Loopback-Serve konvergierte nicht auf changed=0:\n{ipv6_check.stdout}"
    )

    # 10. Frisches Serve (`null` JSON) -> ok + changed; Status-Fehler -> fail-closed
    ts_null = tmp_path / "tailscale_null"
    ts_null.write_text(
        "#!/usr/bin/env bash\n"
        'if [[ "$1" == "status" && "$2" == "--json" ]]; then\n'
        '  echo \'{"BackendState":"Running","Self":{"DNSName":"de-platform.ts.net."},'
        '"CertDomains":["de-platform.ts.net"]}\'\n'
        "  exit 0\n"
        "fi\n"
        'if [[ "$1" == "serve" && "$2" == "status" && "$3" == "--json" ]]; then\n'
        '  echo "null"\n'
        "  exit 0\n"
        "fi\n"
        "exit 0\n",
        encoding="utf-8",
    )
    ts_null.chmod(0o755)
    null_check = subprocess.run(
        [
            _ansible_playbook_bin(),
            str(playbook),
            "--check",
            "--diff",
            "-e",
            json.dumps(
                {
                    **base_extra,
                    "dagu_tailscale_serve_enabled": True,
                    "dagu_tailscale_bin_path": str(ts_null),
                }
            ),
        ],
        cwd=REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert null_check.returncode == 0, null_check.stdout + null_check.stderr
    assert "Tailscale HTTPS-Serve (--https=443 -> http://127.0.0.1:8080)" in null_check.stdout

    ts_status_err = tmp_path / "tailscale_serve_status_err"
    ts_status_err.write_text(
        "#!/usr/bin/env bash\n"
        'if [[ "$1" == "status" && "$2" == "--json" ]]; then\n'
        '  echo \'{"BackendState":"Running","Self":{"DNSName":"de-platform.ts.net."},'
        '"CertDomains":["de-platform.ts.net"]}\'\n'
        "  exit 0\n"
        "fi\n"
        "exit 1\n",
        encoding="utf-8",
    )
    ts_status_err.chmod(0o755)
    err_check = subprocess.run(
        [
            _ansible_playbook_bin(),
            str(playbook),
            "--check",
            "-e",
            json.dumps(
                {
                    **base_extra,
                    "dagu_tailscale_serve_enabled": True,
                    "dagu_tailscale_bin_path": str(ts_status_err),
                }
            ),
        ],
        cwd=REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert err_check.returncode != 0, "`tailscale serve status --json` Fehler muss fail-closed sein"

    # 11. TLS-terminierter TCP-Funnel auf Dagu-Loopback (127.0.0.1:8080) muss abbrechen
    ts_tcp_funnel = tmp_path / "tailscale_tcp_funnel"
    ts_tcp_funnel.write_text(
        "#!/usr/bin/env bash\n"
        'if [[ "$1" == "status" && "$2" == "--json" ]]; then\n'
        '  echo \'{"BackendState":"Running","Self":{"DNSName":"de-platform.ts.net."},'
        '"CertDomains":["de-platform.ts.net"]}\'\n'
        "  exit 0\n"
        "fi\n"
        'if [[ "$1" == "serve" && "$2" == "status" && "$3" == "--json" ]]; then\n'
        '  echo \'{"TCP":{"443":{"HTTPS":true},"8443":{"TCPForward":"127.0.0.1:8080",'
        '"TerminateTLS":"de-platform.ts.net"}},"Web":{"de-platform.ts.net:443":'
        '{"Handlers":{"/":{"Proxy":"http://127.0.0.1:8080"}}}},"AllowFunnel":'
        '{"de-platform.ts.net:8443":true}}\'\n'
        "  exit 0\n"
        "fi\n"
        "exit 0\n",
        encoding="utf-8",
    )
    ts_tcp_funnel.chmod(0o755)
    tcp_funnel_res = subprocess.run(
        [
            _ansible_playbook_bin(),
            str(playbook),
            "--check",
            "-e",
            json.dumps(
                {
                    **base_extra,
                    "dagu_tailscale_serve_enabled": True,
                    "dagu_tailscale_bin_path": str(ts_tcp_funnel),
                }
            ),
        ],
        cwd=REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert tcp_funnel_res.returncode != 0, "TCP-Funnel auf Dagu-Listener haette abbrechen muessen"

    # 12. Port-Migration (8080 -> 8081) einer zuvor verwalteten Serve-Route gelingt ohne Konflikt
    (config_dir / "tailscale-serve.target").write_text(
        "# MANAGED BY ANSIBLE\nhttp://127.0.0.1:8080\n", encoding="utf-8"
    )
    mig_flag = tmp_path / "mig_applied"
    mig_log = tmp_path / "mig_calls.log"
    ts_mig = tmp_path / "tailscale_mig"
    ts_mig.write_text(
        "#!/usr/bin/env bash\n"
        'if [[ "$1" == "status" && "$2" == "--json" ]]; then\n'
        '  echo \'{"BackendState":"Running","Self":{"DNSName":"de-platform.ts.net."},'
        '"CertDomains":["de-platform.ts.net"]}\'\n'
        "  exit 0\n"
        "fi\n"
        'if [[ "$1" == "serve" && "$2" == "status" && "$3" == "--json" ]]; then\n'
        f'  if [[ -f "{mig_flag}" ]]; then\n'
        '    echo \'{"TCP":{"443":{"HTTPS":true}},"Web":{"de-platform.ts.net:443":'
        '{"Handlers":{"/":{"Proxy":"http://127.0.0.1:8081"}}}}}\'\n'
        "  else\n"
        '    echo \'{"TCP":{"443":{"HTTPS":true}},"Web":{"de-platform.ts.net:443":'
        '{"Handlers":{"/":{"Proxy":"http://127.0.0.1:8080"}}}}}\'\n'
        "  fi\n"
        "  exit 0\n"
        "fi\n"
        f'printf "%s\\n" "$*" >> "{mig_log}"\n'
        f'touch "{mig_flag}"\n'
        "exit 0\n",
        encoding="utf-8",
    )
    ts_mig.chmod(0o755)
    mig_extra = {
        **base_extra,
        "dagu_bind_port": 8081,
        "dagu_tailscale_serve_enabled": True,
        "dagu_tailscale_bin_path": str(ts_mig),
    }
    mig_apply = subprocess.run(
        [_ansible_playbook_bin(), str(playbook), "-e", json.dumps(mig_extra)],
        cwd=REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert mig_apply.returncode == 0, mig_apply.stdout + mig_apply.stderr
    assert mig_log.read_text(encoding="utf-8").splitlines() == [
        "serve --bg --https=443 http://127.0.0.1:8081"
    ]
    assert "http://127.0.0.1:8081" in (config_dir / "tailscale-serve.target").read_text(
        encoding="utf-8"
    )

    # 13. Funnel mit Pfad im Proxy-URL (`http://127.0.0.1:8080/subpath`) muss abbrechen
    ts_path_funnel = tmp_path / "tailscale_path_funnel"
    ts_path_funnel.write_text(
        "#!/usr/bin/env bash\n"
        'if [[ "$1" == "status" && "$2" == "--json" ]]; then\n'
        '  echo \'{"BackendState":"Running","Self":{"DNSName":"de-platform.ts.net."},'
        '"CertDomains":["de-platform.ts.net"]}\'\n'
        "  exit 0\n"
        "fi\n"
        'if [[ "$1" == "serve" && "$2" == "status" && "$3" == "--json" ]]; then\n'
        '  echo \'{"TCP":{"443":{"HTTPS":true}},"Web":{"de-platform.ts.net:443":'
        '{"Handlers":{"/":{"Proxy":"http://127.0.0.1:8080"}}},"de-platform.ts.net:8443":'
        '{"Handlers":{"/":{"Proxy":"http://127.0.0.1:8080/subpath"}}}},"AllowFunnel":'
        '{"de-platform.ts.net:8443":true}}\'\n'
        "  exit 0\n"
        "fi\n"
        "exit 0\n",
        encoding="utf-8",
    )
    ts_path_funnel.chmod(0o755)
    path_funnel_res = subprocess.run(
        [
            _ansible_playbook_bin(),
            str(playbook),
            "--check",
            "-e",
            json.dumps(
                {
                    **base_extra,
                    "dagu_tailscale_serve_enabled": True,
                    "dagu_tailscale_bin_path": str(ts_path_funnel),
                }
            ),
        ],
        cwd=REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert path_funnel_res.returncode != 0, (
        "Funnel mit Pfad-Suffix auf Dagu-Backend haette abbrechen muessen"
    )

    # 14. Verschattender Mount `/api` auf :443 muss abbrechen ohne `tailscale serve` aufzurufen
    shadow_log = tmp_path / "shadow_calls.log"
    ts_shadow = tmp_path / "tailscale_shadow"
    ts_shadow.write_text(
        "#!/usr/bin/env bash\n"
        'if [[ "$1" == "status" && "$2" == "--json" ]]; then\n'
        '  echo \'{"BackendState":"Running","Self":{"DNSName":"de-platform.ts.net."},'
        '"CertDomains":["de-platform.ts.net"]}\'\n'
        "  exit 0\n"
        "fi\n"
        'if [[ "$1" == "serve" && "$2" == "status" && "$3" == "--json" ]]; then\n'
        '  echo \'{"TCP":{"443":{"HTTPS":true}},"Web":{"de-platform.ts.net:443":'
        '{"Handlers":{"/api":{"Proxy":"http://127.0.0.1:9999"}}}}}\'\n'
        "  exit 0\n"
        "fi\n"
        f'printf "%s\\n" "$*" >> "{shadow_log}"\n'
        "exit 0\n",
        encoding="utf-8",
    )
    ts_shadow.chmod(0o755)
    shadow_res = subprocess.run(
        [
            _ansible_playbook_bin(),
            str(playbook),
            "-e",
            json.dumps(
                {
                    **base_extra,
                    "dagu_tailscale_serve_enabled": True,
                    "dagu_tailscale_bin_path": str(ts_shadow),
                }
            ),
        ],
        cwd=REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert shadow_res.returncode != 0, "Ueberlappender Mount `/api` haette abbrechen muessen"
    assert not shadow_log.exists(), "Bei ueberlappendem Mount darf Serve nicht aufgerufen werden"

    # 15. Fehlgeschlagene Funnel-Bereinigung darf dagu.service bei Fresh-Install nicht starten
    ts_fail_repair = tmp_path / "tailscale_fail_repair"
    ts_fail_repair.write_text(
        "#!/usr/bin/env bash\n"
        'if [[ "$1" == "status" && "$2" == "--json" ]]; then\n'
        '  echo \'{"BackendState":"Running","Self":{"DNSName":"de-platform.ts.net."},'
        '"CertDomains":["de-platform.ts.net"]}\'\n'
        "  exit 0\n"
        "fi\n"
        'if [[ "$1" == "serve" && "$2" == "status" && "$3" == "--json" ]]; then\n'
        '  echo \'{"TCP":{"443":{"HTTPS":true}},"Web":{"de-platform.ts.net:443":'
        '{"Handlers":{"/":{"Proxy":"http://127.0.0.1:8080"}}}},"AllowFunnel":'
        '{"de-platform.ts.net:443":true}}\'\n'
        "  exit 0\n"
        "fi\n"
        "exit 1\n",
        encoding="utf-8",
    )
    ts_fail_repair.chmod(0o755)
    unstarted_unit = root_dir / "unstarted_systemd" / "dagu.service"
    unstarted_unit.parent.mkdir(exist_ok=True)
    fail_repair_res = subprocess.run(
        [
            _ansible_playbook_bin(),
            str(playbook),
            "-e",
            json.dumps(
                {
                    **base_extra,
                    "dagu_systemd_unit_path": str(unstarted_unit),
                    "dagu_manage_service": True,
                    "dagu_tailscale_serve_enabled": True,
                    "dagu_tailscale_bin_path": str(ts_fail_repair),
                }
            ),
        ],
        cwd=REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert fail_repair_res.returncode != 0
    assert not unstarted_unit.exists(), (
        "Bei fehlgeschlagener Funnel-Bereinigung darf dagu.service nicht angelegt/gestartet werden"
    )


def _extract_resolve_stichtage_py(rendered_script: str) -> str:
    match = re.search(
        r"RESOLVE_STICHTAGE_PY\s*<<'PY'\s*\|\|\s*true\n(.*?)\nPY\n",
        rendered_script,
        flags=re.DOTALL,
    )
    assert match is not None, "RESOLVE_STICHTAGE_PY-Block fehlt in inkasso-run-tick.sh.j2"
    return match.group(1)


def _write_fake_psycopg(pkg_dir: Path) -> None:
    (pkg_dir / "psycopg.py").write_text(
        "from datetime import date\n"
        "import os\n\n"
        "class _FakeCursor:\n"
        "    def __init__(self):\n"
        "        self._step = 0\n"
        "    def __enter__(self):\n"
        "        return self\n"
        "    def __exit__(self, *_a):\n"
        "        return False\n"
        "    def execute(self, _sql, _params=None):\n"
        "        self._step += 1\n"
        "    def fetchone(self):\n"
        "        if self._step == 1:\n"
        "            return (os.environ.get('FAKE_BULK_INIT', '1') == '1',)\n"
        "        last_s = os.environ.get('FAKE_LAST_STICHTAG', '')\n"
        "        today_s = os.environ.get('FAKE_TODAY', '')\n"
        "        return (\n"
        "            date.fromisoformat(last_s) if last_s else None,\n"
        "            date.fromisoformat(today_s) if today_s else None,\n"
        "        )\n\n"
        "class _FakeConn:\n"
        "    def __enter__(self):\n"
        "        return self\n"
        "    def __exit__(self, *_a):\n"
        "        return False\n"
        "    def cursor(self):\n"
        "        return _FakeCursor()\n\n"
        "def connect(**_kwargs):\n"
        "    return _FakeConn()\n",
        encoding="utf-8",
    )


def test_tick_wrapper_catchup_resolver_logic(tmp_path: Path) -> None:
    rendered = _render_role_template(DAGU_ROLE_DIR, "inkasso-run-tick.sh.j2")
    py_snippet = _extract_resolve_stichtage_py(rendered)
    _write_fake_psycopg(tmp_path)

    def _run_resolver(
        *,
        last_stichtag: str,
        today: str,
        max_days: str = "31",
        bulk_init: str = "1",
    ) -> subprocess.CompletedProcess[str]:
        env = {
            **os.environ,
            "PYTHONPATH": str(tmp_path),
            "INKASSO_PG_HOST": "inkasso-pg",
            "INKASSO_PG_PORT": "5432",
            "INKASSO_MAX_CATCHUP_DAYS": max_days,
            "FAKE_BULK_INIT": bulk_init,
            "FAKE_LAST_STICHTAG": last_stichtag,
            "FAKE_TODAY": today,
        }
        return subprocess.run(
            [sys.executable, "-c", py_snippet],
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )

    # 1. Normalbetrieb: genau 1 Folgetag
    res_one = _run_resolver(last_stichtag="2026-12-06", today="2026-12-07")
    assert res_one.returncode == 0, res_one.stderr
    assert res_one.stdout.splitlines() == ["2026-12-07"]

    # 2. 14 Tage Offline: lueckenlos 14 Tage bis heute
    res_14 = _run_resolver(last_stichtag="2026-11-23", today="2026-12-07")
    assert res_14.returncode == 0, res_14.stderr
    days_14 = res_14.stdout.splitlines()
    assert len(days_14) == 14
    assert days_14[0] == "2026-11-24"
    assert days_14[-1] == "2026-12-07"

    # 3. Deckel greift bei grossem Rueckstand
    res_cap = _run_resolver(last_stichtag="2026-01-03", today="2026-12-07", max_days="5")
    assert res_cap.returncode == 0, res_cap.stderr
    assert res_cap.stdout.splitlines() == [
        "2026-01-04",
        "2026-01-05",
        "2026-01-06",
        "2026-01-07",
        "2026-01-08",
    ]
    assert "gedeckelt" in res_cap.stderr

    # 4. Idempotenter No-Op wenn Stichtag bereits aktuell
    res_noop = _run_resolver(last_stichtag="2026-12-07", today="2026-12-07")
    assert res_noop.returncode == 0, res_noop.stderr
    assert res_noop.stdout == ""
    assert "Idempotenter No-Op" in res_noop.stderr

    # 5. Fail-Fast ohne abgeschlossenen bulk_init
    res_no_init = _run_resolver(last_stichtag="2026-12-06", today="2026-12-07", bulk_init="0")
    assert res_no_init.returncode == 2
    assert "bulk_init" in res_no_init.stderr

    # 6. Fail-Fast bei ungueltigem max_days (< 2 kann keinen Rueckstand abbauen)
    for invalid_cap in ("0", "1"):
        res_bad_cap = _run_resolver(
            last_stichtag="2026-12-06", today="2026-12-07", max_days=invalid_cap
        )
        assert res_bad_cap.returncode == 2


def test_tick_wrapper_bash_catchup_loop_e2e(tmp_path: Path) -> None:
    stack_dir = tmp_path / "inkasso"
    stack_dir.mkdir()
    for name in ("inkasso-run-dq", "inkasso-run-analytics"):
        observer = tmp_path / name
        observer.write_text('#!/bin/sh\ntest "${FAIL_OBSERVATION:-0}" = 0\n')
        observer.chmod(0o755)

    lock_file = tmp_path / "inkasso-run-tick.lock"
    rendered = _render_role_template(
        DAGU_ROLE_DIR,
        "inkasso-run-tick.sh.j2",
        extra_vars={
            "dagu_wrapper_dir": str(tmp_path),
            "dagu_inkasso_stack_dir": str(stack_dir),
            "dagu_tick_lock_file": str(lock_file),
            "dagu_docker_config_dir": str(tmp_path / "docker-config"),
            "dagu_tick_max_catchup_days": 31,
        },
    )
    wrapper_path = tmp_path / "inkasso-run-tick"
    wrapper_path.write_text(rendered, encoding="utf-8")
    wrapper_path.chmod(0o755)

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    calls_log = tmp_path / "compose_calls.log"
    fake_docker = bin_dir / "docker"
    fake_docker.write_text(
        "#!/usr/bin/env bash\n"
        'if [[ "$1" == "run" ]]; then\n'
        '  if [[ "${FAKE_DOCKER_RUN_FAIL:-0}" == "1" ]]; then\n'
        '    echo "simulated resolver error" >&2\n'
        "    exit 2\n"
        "  fi\n"
        '  printf "%s" "${FAKE_DATES:-}"\n'
        "  exit 0\n"
        "fi\n"
        'if [[ "$1" == "compose" ]]; then\n'
        f'  printf "%s\\n" "$*" >> "{calls_log}"\n'
        '  if [[ -n "${FAKE_COMPOSE_FAIL_ON:-}" && "$*" == *"${FAKE_COMPOSE_FAIL_ON}"* ]]; then\n'
        '    echo "simulated tick failure on ${FAKE_COMPOSE_FAIL_ON}" >&2\n'
        "    exit 1\n"
        "  fi\n"
        "  exit 0\n"
        "fi\n"
        "exit 99\n",
        encoding="utf-8",
    )
    fake_docker.chmod(0o755)
    base_env = {**os.environ, "PATH": f"{bin_dir}:{os.environ.get('PATH', '')}"}

    # 1. Drei Tage Catchup -> exakt 3 serielle compose-tick-Aufrufe
    res_3 = subprocess.run(
        [str(wrapper_path)],
        env={**base_env, "FAKE_DATES": "2026-12-05\n2026-12-06\n2026-12-07\n"},
        capture_output=True,
        text=True,
        check=False,
    )
    assert res_3.returncode == 0, res_3.stderr
    logged = calls_log.read_text(encoding="utf-8").splitlines()
    assert len(logged) == 3
    assert logged[0].endswith("inkasso-sim tick --stichtag 2026-12-05")
    assert logged[1].endswith("inkasso-sim tick --stichtag 2026-12-06")
    assert logged[2].endswith("inkasso-sim tick --stichtag 2026-12-07")

    # 2. Idempotenter No-Op (leere Liste) -> 0 compose-Aufrufe, Exit 0
    calls_log.unlink()
    res_noop = subprocess.run(
        [str(wrapper_path)],
        env={**base_env, "FAKE_DATES": ""},
        capture_output=True,
        text=True,
        check=False,
    )
    assert res_noop.returncode == 0, res_noop.stderr
    assert not calls_log.exists()

    failed_observation = subprocess.run(
        [str(wrapper_path)],
        env={**base_env, "FAKE_DATES": "2026-12-05", "FAIL_OBSERVATION": "1"},
        capture_output=True,
        check=False,
    )
    assert failed_observation.returncode != 0
    assert not calls_log.exists()

    # 3. Resolver-Fehler -> fail-closed, 0 compose-Aufrufe
    res_fail = subprocess.run(
        [str(wrapper_path)],
        env={**base_env, "FAKE_DOCKER_RUN_FAIL": "1"},
        capture_output=True,
        text=True,
        check=False,
    )
    assert res_fail.returncode == 2
    assert not calls_log.exists()

    # 4. Fehler mitten im Catchup (Tag 2 schlaegt fehl) -> fail-fast, Tag 3 wird nicht gestartet
    res_mid_fail = subprocess.run(
        [str(wrapper_path)],
        env={
            **base_env,
            "FAKE_DATES": "2026-12-05\n2026-12-06\n2026-12-07\n",
            "FAKE_COMPOSE_FAIL_ON": "2026-12-06",
        },
        capture_output=True,
        text=True,
        check=False,
    )
    assert res_mid_fail.returncode == 1
    mid_logged = calls_log.read_text(encoding="utf-8").splitlines()
    assert len(mid_logged) == 2
    assert mid_logged[0].endswith("inkasso-sim tick --stichtag 2026-12-05")
    assert mid_logged[1].endswith("inkasso-sim tick --stichtag 2026-12-06")


def test_analytics_wrapper_container_flow(tmp_path: Path) -> None:
    script = tmp_path / "run"
    script.write_text(
        _render_role_template(
            DAGU_ROLE_DIR,
            "inkasso-run-analytics.sh.j2",
            extra_vars={"dagu_inkasso_stack_dir": str(tmp_path)},
        )
    )
    docker = tmp_path / "docker"
    docker.write_text('#!/bin/sh\necho "$*" >> calls\nexit "${EXIT_STATUS:-0}"\n')
    docker.chmod(0o755)
    env = {**os.environ, "PATH": f"{tmp_path}:{os.environ['PATH']}"}
    calls = tmp_path / "calls"
    assert subprocess.run(["bash", str(script), "extra"], env=env).returncode == 2
    assert not calls.exists()
    assert subprocess.run(["bash", str(script)], env={**env, "EXIT_STATUS": "17"}).returncode == 17
    assert len(calls.read_text().splitlines()) == 1
    calls.unlink()
    subprocess.run(["bash", str(script)], env=env, check=True)
    export, build = calls.read_text().splitlines()
    for call in (export, build):
        for flag in (
            "--user 1000:1000",
            "--read-only",
            "--cap-drop ALL",
            "no-new-privileges:true",
            "--memory 5g",
        ):
            assert flag in call
    assert export.endswith("measure.py export") and ".env.ro" in export
    assert (
        build.endswith("measure.py dbt") and "--network none" in build and "--env-file" not in build
    )
