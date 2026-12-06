"""Deterministische lokale Ansible-`--check`-Mode-Tests (Fresh + Upgrade-Pfad).

Fängt Check-Mode-Regressionsklassen lokal vor dem Push ab (ohne Molecule / Root / VM 103),
insbesondere:
- `chown failed` auf bereits existierendem PGDATA-Verzeichnis bei noch nicht angelegtem User
  (P1-Bug-Klasse aus Issue #3 / `bf16508`).
- Ungeguardete Handler im `--check`-Mode (Issue #2).
"""

from __future__ import annotations

import grp
import json
import os
import pwd
import shutil
import stat
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent


def _ansible_playbook_bin() -> str:
    """Wählt bevorzugt das gepinnte `.venv/bin/ansible-playbook` (ohne Symlink-Auflösung)."""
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


def _verified_local_user() -> str:
    """Ermittelt einen lokal auflösbaren User+Group-Namen unabhängig von LOGNAME/USER."""
    pw_name = pwd.getpwuid(os.getuid()).pw_name
    try:
        grp.getgrnam(pw_name)
    except KeyError:
        return str(os.getuid())
    return pw_name


def _make_docker_stub(tmp_path: Path, *, running: bool = False) -> Path:
    bin_dir = tmp_path / "stub_bin"
    bin_dir.mkdir(exist_ok=True)
    docker_stub = bin_dir / "docker"
    state = "true" if running else "false"
    docker_stub.write_text(
        "#!/usr/bin/env bash\n"
        'if [[ "$1" == "inspect" ]]; then\n'
        f'  printf "%s\\n" "{state}"\n'
        "  exit 0\n"
        "fi\n"
        'printf "unexpected docker call in check mode: %s\\n" "$*" >&2\n'
        "exit 99\n",
        encoding="utf-8",
    )
    docker_stub.chmod(docker_stub.stat().st_mode | stat.S_IXUSR)
    return bin_dir


def _ansible_env(
    tmp_path: Path,
    *,
    extra: dict[str, str] | None = None,
) -> dict[str, str]:
    """Erstellt eine isolierte Ansible-Umgebung mit schreibbaren Temp-Verzeichnissen."""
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
    }
    if extra:
        env.update(extra)
    return env


def _run_inkasso_check(
    tmp_path: Path,
    *,
    stacks_root: Path,
    data_root: Path,
    docker_running: bool = False,
) -> subprocess.CompletedProcess[str]:
    stub_bin = _make_docker_stub(tmp_path, running=docker_running)
    playbook = tmp_path / "check_inkasso.yml"
    playbook.write_text(
        "---\n"
        "- name: Lokaler Check-Mode-Smoke-Test fuer inkasso-Rolle\n"
        "  hosts: localhost\n"
        "  connection: local\n"
        "  gather_facts: false\n"
        "  become: false\n"
        "  roles:\n"
        "    - role: inkasso\n",
        encoding="utf-8",
    )
    extra_vars = {
        "stacks_root": str(stacks_root),
        "data_root": str(data_root),
        "target_user": _verified_local_user(),
        "inkasso_stack_src": str(REPO_ROOT / "stacks" / "inkasso"),
    }
    env = _ansible_env(
        tmp_path,
        extra={
            "PATH": f"{stub_bin}:{os.environ.get('PATH', '')}",
            "ANSIBLE_ROLES_PATH": str(REPO_ROOT / "ansible" / "roles"),
            "INKASSO_ADMIN_PASSWORD": "test_admin_pw_check_mode_1234",
            "INKASSO_APP_PASSWORD": "test_app_pw_check_mode_1234",
            "INKASSO_ETL_RO_PASSWORD": "test_ro_pw_check_mode_1234",
        },
    )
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


def test_inkasso_role_check_mode_passes_on_fresh_install(tmp_path: Path) -> None:
    stacks_root = tmp_path / "fresh_stacks"
    data_root = tmp_path / "fresh_data"

    res = _run_inkasso_check(tmp_path, stacks_root=stacks_root, data_root=data_root)
    assert res.returncode == 0, f"Fresh --check fehlgeschlagen:\n{res.stdout}\n{res.stderr}"
    assert "failed=0" in res.stdout
    assert "unreachable=0" in res.stdout
    assert "unexpected docker call" not in res.stderr


def test_inkasso_role_check_mode_passes_on_preexisting_pgdata_upgrade_path(
    tmp_path: Path,
) -> None:
    """Reproduziert Upgrade-Pfad: PGDATA + Stack-Dateien existieren bereits, Handler feuert."""
    stacks_root = tmp_path / "existing_stacks"
    data_root = tmp_path / "existing_data"
    pgdata_dir = data_root / "inkasso-pg"
    stack_dir = stacks_root / "inkasso"
    pgdata_dir.mkdir(parents=True)
    stack_dir.mkdir(parents=True)
    # Vorhandene compose.yml mit anderem Inhalt triggert `notify: Restart inkasso-pg` im Check-Mode
    (stack_dir / "compose.yml").write_text("# old version\n", encoding="utf-8")

    res = _run_inkasso_check(
        tmp_path,
        stacks_root=stacks_root,
        data_root=data_root,
        docker_running=True,
    )
    assert res.returncode == 0, (
        f"Upgrade --check gegen vorbestehendes PGDATA fehlgeschlagen:\n{res.stdout}\n{res.stderr}"
    )
    assert "failed=0" in res.stdout
    assert "chown failed" not in res.stdout.lower()
    assert "unexpected docker call" not in res.stderr


def test_check_mode_catches_symbolic_nonexistent_owner_on_existing_dir_negative(
    tmp_path: Path,
) -> None:
    """Negativtest zu `bf16508`: symbolischer Owner auf bestehendem Dir muss scheitern."""
    existing_dir = tmp_path / "existing_pgdata"
    existing_dir.mkdir()
    playbook = tmp_path / "bad_owner_check.yml"
    playbook.write_text(
        "---\n"
        "- name: Negativtest symbolischer nicht-existenter Owner im Check-Mode\n"
        "  hosts: localhost\n"
        "  connection: local\n"
        "  gather_facts: false\n"
        "  become: false\n"
        "  tasks:\n"
        "    - name: PGDATA mit symbolischem Usernamen anlegen\n"
        "      ansible.builtin.file:\n"
        f"        path: {existing_dir}\n"
        "        state: directory\n"
        "        owner: inkasso_nonexistent_check_user\n"
        "        group: 70\n"
        '        mode: "0700"\n',
        encoding="utf-8",
    )
    env = _ansible_env(tmp_path)
    res = subprocess.run(
        [_ansible_playbook_bin(), str(playbook), "--check"],
        cwd=REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert res.returncode != 0
    combined = (res.stdout + "\n" + res.stderr).lower()
    assert "chown failed" in combined


def test_ansible_helper_prefers_venv_binary_and_ignores_logname() -> None:
    venv_ansible = Path(sys.executable).parent / "ansible-playbook"
    if venv_ansible.is_file():
        assert _ansible_playbook_bin() == str(venv_ansible)

    old_logname = os.environ.get("LOGNAME")
    os.environ["LOGNAME"] = "nonexistent_logname_user_99999"
    try:
        assert _verified_local_user() != "nonexistent_logname_user_99999"
    finally:
        if old_logname is None:
            os.environ.pop("LOGNAME", None)
        else:
            os.environ["LOGNAME"] = old_logname
