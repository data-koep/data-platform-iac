"""Negativ- und Positivtests für den Anti-Drift-Wrapper `scripts/run-playbook.sh`."""

from __future__ import annotations

import os
import shutil
import stat
import subprocess
from pathlib import Path

import pytest

import risk_gate as rg

REPO_ROOT = Path(__file__).resolve().parent.parent
WRAPPER_SRC = REPO_ROOT / "scripts" / "run-playbook.sh"


def _git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
        text=True,
    )
    return proc.stdout.strip()


def _create_sandbox_repo(tmp_path: Path) -> tuple[Path, Path, Path]:
    """Erstellt ein isoliertes Git-Repo mit lokalem Bare-Remote `origin` und Fake-Ansible."""
    origin_dir = tmp_path / "origin.git"
    work_dir = tmp_path / "repo"
    bin_dir = tmp_path / "fake-bin"
    log_file = tmp_path / "ansible_calls.log"

    origin_dir.mkdir()
    _git(origin_dir, "init", "--bare", "-b", "main")

    work_dir.mkdir()
    _git(work_dir, "init", "-b", "main")
    _git(work_dir, "config", "user.name", "Test User")
    _git(work_dir, "config", "user.email", "test@example.com")
    _git(work_dir, "remote", "add", "origin", str(origin_dir))

    scripts_dir = work_dir / "scripts"
    ansible_dir = work_dir / "ansible"
    playbooks_dir = ansible_dir / "playbooks"
    scripts_dir.mkdir(parents=True)
    playbooks_dir.mkdir(parents=True)

    wrapper_dst = scripts_dir / "run-playbook.sh"
    shutil.copy2(WRAPPER_SRC, wrapper_dst)
    wrapper_dst.chmod(wrapper_dst.stat().st_mode | stat.S_IXUSR)

    (ansible_dir / "ansible.cfg").write_text("[defaults]\n", encoding="utf-8")
    (ansible_dir / "site.yml").write_text("---\n- hosts: all\n", encoding="utf-8")
    (playbooks_dir / "00-proxmox-vm103.yml").write_text("---\n- hosts: proxmox\n", encoding="utf-8")
    (playbooks_dir / "proxmox-snapshot.yml").write_text("---\n- hosts: proxmox\n", encoding="utf-8")

    _git(work_dir, "add", ".")
    _git(work_dir, "commit", "-m", "init sandbox")
    _git(work_dir, "push", "-u", "origin", "main")

    bin_dir.mkdir()
    fake_ansible = bin_dir / "ansible-playbook"
    fake_ansible.write_text(
        f"#!/usr/bin/env bash\nprintf '%s\\n' \"$*\" >> {log_file}\nexit 0\n",
        encoding="utf-8",
    )
    fake_ansible.chmod(0o755)

    return work_dir, bin_dir, log_file


def _run_wrapper(
    work_dir: Path,
    bin_dir: Path,
    *args: str,
) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    env["PATH"] = f"{bin_dir}:{env.get('PATH', '')}"
    return subprocess.run(
        ["bash", str(work_dir / "scripts" / "run-playbook.sh"), *args],
        cwd=work_dir,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )


def test_risk_gate_classifies_deploy_wrapper_and_tests_as_critical() -> None:
    assert rg.classify_path("scripts/run-playbook.sh") == "CRITICAL"
    assert rg.classify_path("tests/test_run_playbook.py") == "CRITICAL"


def test_dirty_git_working_tree_is_blocked(tmp_path: Path) -> None:
    work_dir, bin_dir, log_file = _create_sandbox_repo(tmp_path)
    (work_dir / "untracked.txt").write_text("dirty\n", encoding="utf-8")

    res = _run_wrapper(work_dir, bin_dir, "site.yml", "--check", "--diff")

    assert res.returncode == 2
    assert "dirty git status" in res.stderr
    assert not log_file.exists()


def test_feature_branch_blocks_real_apply_without_bypass(tmp_path: Path) -> None:
    work_dir, bin_dir, log_file = _create_sandbox_repo(tmp_path)
    _git(work_dir, "checkout", "-b", "feat/test-guard")

    res = _run_wrapper(work_dir, bin_dir, "site.yml")

    assert res.returncode == 2
    assert "nur vom Branch 'main' erlaubt" in res.stderr
    assert not log_file.exists()


def test_feature_branch_allows_dry_run(tmp_path: Path) -> None:
    work_dir, bin_dir, log_file = _create_sandbox_repo(tmp_path)
    _git(work_dir, "checkout", "-b", "feat/test-dry-run")

    res = _run_wrapper(work_dir, bin_dir, "site.yml", "--check", "--diff")

    assert res.returncode == 0
    calls = log_file.read_text(encoding="utf-8").splitlines()
    assert calls == ["site.yml --check --diff"]


def test_unpushed_local_main_commit_blocks_real_apply(tmp_path: Path) -> None:
    work_dir, bin_dir, log_file = _create_sandbox_repo(tmp_path)
    (work_dir / "README.md").write_text("local only\n", encoding="utf-8")
    _git(work_dir, "add", "README.md")
    _git(work_dir, "commit", "-m", "local unpushed main commit")

    res = _run_wrapper(work_dir, bin_dir, "site.yml")

    assert res.returncode == 2
    assert "weicht von origin/main" in res.stderr
    assert not log_file.exists()


@pytest.mark.parametrize(
    ("target", "expected_base_cmd"),
    [
        ("site.yml", "site.yml"),
        ("all", "site.yml"),
        ("vm-base", "site.yml --tags vm-base"),
    ],
)
def test_synced_main_vm103_deploy_runs_preflight_autosnapshot_then_apply(
    tmp_path: Path,
    target: str,
    expected_base_cmd: str,
) -> None:
    work_dir, bin_dir, log_file = _create_sandbox_repo(tmp_path)

    res = _run_wrapper(work_dir, bin_dir, target)

    assert res.returncode == 0, res.stderr
    calls = log_file.read_text(encoding="utf-8").splitlines()
    assert len(calls) == 3
    assert calls[0] == f"{expected_base_cmd} --check --diff"
    assert calls[1].startswith(
        "playbooks/proxmox-snapshot.yml -e proxmox_snapshot_name=pre_deploy_"
    )
    assert calls[2] == f"{expected_base_cmd} --diff"


@pytest.mark.parametrize(
    "playbook",
    [
        "playbooks/00-proxmox-vm103.yml",
        "playbooks/proxmox-snapshot.yml",
    ],
)
def test_synced_main_proxmox_playbooks_skip_autosnapshot(
    tmp_path: Path,
    playbook: str,
) -> None:
    work_dir, bin_dir, log_file = _create_sandbox_repo(tmp_path)

    res = _run_wrapper(work_dir, bin_dir, playbook)

    assert res.returncode == 0, res.stderr
    calls = log_file.read_text(encoding="utf-8").splitlines()
    assert calls == [f"{playbook} --check --diff", f"{playbook} --diff"]


def test_linked_worktree_uses_main_repo_env_and_venv_fallback(tmp_path: Path) -> None:
    work_dir, _bin_dir, log_file = _create_sandbox_repo(tmp_path)

    # .venv + .env liegen ausschließlich im Haupt-Repo, nicht im verknüpften Worktree
    venv_bin = work_dir / ".venv" / "bin"
    venv_bin.mkdir(parents=True)
    fake_ansible = venv_bin / "ansible-playbook"
    fake_ansible.write_text(
        f'#!/usr/bin/env bash\nprintf \'%s|%s\\n\' "${{WT_ENV_SENTINEL:-}}" "$*" >> {log_file}\n',
        encoding="utf-8",
    )
    fake_ansible.chmod(0o755)

    env_file = work_dir / ".env"
    env_file.write_text("WT_ENV_SENTINEL=from_main_env\n", encoding="utf-8")
    env_file.chmod(0o600)

    wt_dir = tmp_path / "wt-feature"
    _git(work_dir, "worktree", "add", "-b", "feat/worktree-check", str(wt_dir), "main")

    # Isolierter PATH ohne ansible-playbook erzwingt den .venv-Fallback auf das Haupt-Repo
    clean_bin = tmp_path / "clean-bin"
    clean_bin.mkdir()
    for tool in ("bash", "git", "stat", "dirname", "mkdir", "date", "sed", "env"):
        found = shutil.which(tool)
        if found:
            (clean_bin / tool).symlink_to(found)
    env = os.environ.copy()
    env["PATH"] = str(clean_bin)
    res = subprocess.run(
        [
            str(clean_bin / "bash"),
            str(wt_dir / "scripts" / "run-playbook.sh"),
            "site.yml",
            "--check",
            "--diff",
        ],
        cwd=wt_dir,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert res.returncode == 0, res.stderr
    assert log_file.read_text(encoding="utf-8").splitlines() == [
        "from_main_env|site.yml --check --diff"
    ]

    # Negativtest: unsichere .env-Rechte im Haupt-Repo blockieren auch im Worktree
    env_file.chmod(0o644)
    blocked = subprocess.run(
        [
            str(clean_bin / "bash"),
            str(wt_dir / "scripts" / "run-playbook.sh"),
            "site.yml",
            "--check",
            "--diff",
        ],
        cwd=wt_dir,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert blocked.returncode == 2
    assert "unsichere Dateirechte" in blocked.stderr
