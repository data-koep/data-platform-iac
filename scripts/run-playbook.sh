#!/usr/bin/env bash
# Clean-Git Anti-Drift Deploy-Wrapper fuer Ansible (ADR 0001).
# Erzwingt:
#   1. Sauberen Git-Arbeitsbaum (bricht bei uncommitteten/untracked Aenderungen ab).
#   2. Fuer jedes echte Apply (ohne --check/--syntax-check): Branch == main UND
#      exakter Sync mit origin/main (kein Bypass-Flag).
#   3. Pflichtmaessigen Pre-Flight-Lauf (`--check --diff`) vor jedem echten Apply.
#   4. Automatischen Proxmox-Snapshot (`pre_deploy_<ts>_<sha>`) vor VM-103-Deploys
#      (site.yml / Tags; Warnung bei > 3 pre_deploy-Snapshots).
#   5. Sichere .env-Rechte (0600), falls eine lokale .env vorhanden ist.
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

git_common_dir="$(git -C "$REPO_DIR" rev-parse --git-common-dir)"
if [[ "$git_common_dir" != /* ]]; then
  git_common_dir="$REPO_DIR/$git_common_dir"
fi
MAIN_REPO_DIR="$(cd "$git_common_dir/.." && pwd)"

ENV_FILE=""
if [[ -f "$REPO_DIR/.env" ]]; then
  ENV_FILE="$REPO_DIR/.env"
elif [[ "$MAIN_REPO_DIR" != "$REPO_DIR" && -f "$MAIN_REPO_DIR/.env" ]]; then
  ENV_FILE="$MAIN_REPO_DIR/.env"
fi

if [[ -n "$ENV_FILE" ]]; then
  env_mode="$(stat -c '%a' "$ENV_FILE")"
  if [[ "$env_mode" != "600" ]]; then
    echo "FEHLER: $ENV_FILE hat unsichere Dateirechte ($env_mode statt 600). Bitte 'chmod 600 .env' ausfuehren." >&2
    exit 2
  fi
  set -a
  # shellcheck disable=SC1090
  source "$ENV_FILE"
  set +a
fi

if command -v ansible-playbook >/dev/null 2>&1; then
  ANSIBLE_PLAYBOOK_BIN="$(command -v ansible-playbook)"
elif [[ -x "$REPO_DIR/.venv/bin/ansible-playbook" ]]; then
  ANSIBLE_PLAYBOOK_BIN="$REPO_DIR/.venv/bin/ansible-playbook"
elif [[ "$MAIN_REPO_DIR" != "$REPO_DIR" && -x "$MAIN_REPO_DIR/.venv/bin/ansible-playbook" ]]; then
  ANSIBLE_PLAYBOOK_BIN="$MAIN_REPO_DIR/.venv/bin/ansible-playbook"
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
needs_auto_snapshot=0
if [[ "$target" == *.yml || "$target" == *.yaml ]]; then
  if [[ -f "$target" ]]; then
    ANSIBLE_CMD+=("$target")
    if [[ "$target" == "site.yml" ]]; then
      needs_auto_snapshot=1
    fi
  elif [[ -f "playbooks/$target" ]]; then
    ANSIBLE_CMD+=("playbooks/$target")
  else
    echo "FEHLER: Playbook nicht gefunden: ansible/$target" >&2
    exit 2
  fi
elif [[ "$target" == "all" ]]; then
  ANSIBLE_CMD+=("site.yml")
  needs_auto_snapshot=1
else
  ANSIBLE_CMD+=("site.yml" "--tags" "$target")
  needs_auto_snapshot=1
fi

if [[ "$is_dry_run" -eq 1 ]]; then
  exec "${ANSIBLE_CMD[@]}" "$@"
fi

current_branch="$(git -C "$REPO_DIR" symbolic-ref --quiet --short HEAD || true)"
if [[ "$current_branch" != "main" ]]; then
  echo "FEHLER: Echtes Apply ist nur vom Branch 'main' erlaubt (aktuell: '${current_branch:-DETACHED}')." >&2
  echo "Auf Feature-Branches sind nur Dry-Runs (--check --diff / --syntax-check) zulaessig." >&2
  exit 2
fi

echo "[run-playbook] Branch 'main' OK. Pruefe Sync mit origin/main (git fetch)..."
if ! git -C "$REPO_DIR" fetch --quiet origin main; then
  echo "FEHLER: Konnte origin/main nicht abrufen. Kein Produktiv-Apply ohne verifizierten Remote-Sync." >&2
  exit 2
fi

head_sha="$(git -C "$REPO_DIR" rev-parse HEAD)"
origin_main_sha="$(git -C "$REPO_DIR" rev-parse origin/main)"
if [[ "$head_sha" != "$origin_main_sha" ]]; then
  echo "FEHLER: Lokales main ($head_sha) weicht von origin/main ($origin_main_sha) ab." >&2
  echo "Bitte zuerst PR auf GitHub mergen und lokal 'git pull --ff-only' ausfuehren." >&2
  exit 2
fi

echo "[run-playbook] Clean Git & main==origin/main OK. Starte verpflichtenden Pre-Flight (--check --diff)..."
"${ANSIBLE_CMD[@]}" --check --diff "$@"

if [[ "$needs_auto_snapshot" -eq 1 ]]; then
  short_sha="$(git -C "$REPO_DIR" rev-parse --short=7 HEAD)"
  snap_ts="$(date -u +%Y%m%d_%H%M%S)"
  snap_name="pre_deploy_${snap_ts}_${short_sha}"
  echo "[run-playbook] Erstelle automatischen Proxmox-Snapshot '${snap_name}' vor VM-103-Apply..."
  "$ANSIBLE_PLAYBOOK_BIN" playbooks/proxmox-snapshot.yml \
    -e "proxmox_snapshot_name=${snap_name}" \
    -e "proxmox_snapshot_description=Auto pre-deploy snapshot for main@${short_sha}"
fi

echo "[run-playbook] Pre-Flight erfolgreich. Starte Apply (--diff)..."
exec "${ANSIBLE_CMD[@]}" --diff "$@"
