#!/usr/bin/env bash
# Clean-Git Anti-Drift Deploy-Wrapper fuer Ansible (ADR 0001).
# Erzwingt:
#   1. Sauberen Git-Arbeitsbaum (bricht bei uncommitteten/untracked Aenderungen ab).
#   2. Pflichtmaessigen Pre-Flight-Lauf (`--check --diff`) vor jedem echten Apply.
#   3. Sichere .env-Rechte (0600), falls eine lokale .env vorhanden ist.
#
# Beispiele:
#   scripts/run-playbook.sh playbooks/00-proxmox-vm103.yml --check --diff
#   scripts/run-playbook.sh playbooks/00-proxmox-vm103.yml
#   scripts/run-playbook.sh site.yml --check --diff
#   scripts/run-playbook.sh all --check --diff
#   scripts/run-playbook.sh vm-base --check --diff
#   scripts/run-playbook.sh playbooks/proxmox-snapshot.yml -e proxmox_snapshot_name=s01_vm103_base
set -euo pipefail

if [[ $# -lt 1 || "$1" == "-h" || "$1" == "--help" ]]; then
  sed -n '2,14p' "$0"
  exit 0
fi

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"

if ! git -C "$REPO_DIR" rev-parse --is-inside-work-tree >/dev/null 2>&1; then
  echo "FEHLER: $REPO_DIR ist kein Git-Repository – Anti-Drift-Pruefung fehlgeschlagen." >&2
  exit 2
fi

dirty_status="$(git -C "$REPO_DIR" status --porcelain --untracked-files=normal)"
if [[ -n "$dirty_status" ]]; then
  echo "FEHLER: Git-Arbeitsbaum ist nicht sauber (dirty git status)." >&2
  echo "Bitte Aenderungen zuerst committen oder bereinigen, bevor Ansible laeuft:" >&2
  echo "$dirty_status" >&2
  exit 2
fi

if [[ -f "$REPO_DIR/.env" ]]; then
  env_mode="$(stat -c '%a' "$REPO_DIR/.env")"
  if [[ "$env_mode" != "600" ]]; then
    echo "FEHLER: $REPO_DIR/.env hat unsichere Dateirechte ($env_mode statt 600). Bitte 'chmod 600 .env' ausfuehren." >&2
    exit 2
  fi
  set -a
  # shellcheck disable=SC1091
  source "$REPO_DIR/.env"
  set +a
fi

if command -v ansible-playbook >/dev/null 2>&1; then
  ANSIBLE_PLAYBOOK_BIN="$(command -v ansible-playbook)"
elif [[ -x "$REPO_DIR/.venv/bin/ansible-playbook" ]]; then
  ANSIBLE_PLAYBOOK_BIN="$REPO_DIR/.venv/bin/ansible-playbook"
else
  echo "FEHLER: ansible-playbook weder im PATH noch in .venv/bin gefunden." >&2
  exit 127
fi

export ANSIBLE_CONFIG="$REPO_DIR/ansible/ansible.cfg"
mkdir -p "$REPO_DIR/.ansible/tmp"
cd "$REPO_DIR/ansible"

target="$1"
shift
target="${target#ansible/}"

is_dry_run=0
for arg in "$@"; do
  case "$arg" in
    --check|-C|--syntax-check|--list-tasks|--list-tags|--list-hosts)
      is_dry_run=1
      ;;
  esac
done

ANSIBLE_CMD=("$ANSIBLE_PLAYBOOK_BIN")
if [[ "$target" == *.yml || "$target" == *.yaml ]]; then
  if [[ -f "$target" ]]; then
    ANSIBLE_CMD+=("$target")
  elif [[ -f "playbooks/$target" ]]; then
    ANSIBLE_CMD+=("playbooks/$target")
  else
    echo "FEHLER: Playbook nicht gefunden: ansible/$target" >&2
    exit 2
  fi
elif [[ "$target" == "all" ]]; then
  ANSIBLE_CMD+=("site.yml")
else
  ANSIBLE_CMD+=("site.yml" "--tags" "$target")
fi

if [[ "$is_dry_run" -eq 1 ]]; then
  exec "${ANSIBLE_CMD[@]}" "$@"
fi

echo "[run-playbook] Clean Git OK. Starte verpflichtenden Pre-Flight (--check --diff)..."
"${ANSIBLE_CMD[@]}" --check --diff "$@"

echo "[run-playbook] Pre-Flight erfolgreich. Starte Apply (--diff)..."
exec "${ANSIBLE_CMD[@]}" --diff "$@"
