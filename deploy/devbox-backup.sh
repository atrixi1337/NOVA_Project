#!/usr/bin/env bash
# Nightly Nova backup (run ON THE DEV BOX — it already has SSH access to the phone)
# =================================================================================
# Pulls a consistent snapshot of the phone's nova_history.db plus its .env into
# ~/NOVA_Project_backups/<date>/ and keeps the last KEEP_DAYS daily folders.
#
#   deploy/devbox-backup.sh            # one backup run
#   deploy/devbox-backup.sh --loop     # stay running; back up when >22h since last
#
# Cron line (preferred): see the schedule printed at the end of a run.
# NOTE: the backup folder contains the phone's .env (runtime vars + auth passphrase;
# upstream API keys now live in the encrypted vault, not here) — keep it private.
# The vault CIPHERTEXT (~/.nova/vault.enc) is pulled alongside; the MASTER KEY
# (~/.nova/master.key) is deliberately NEVER pulled here. Back it up separately
# (see README_RESTORE.md "Vault"), so no single archive can decrypt the keys.

set -uo pipefail

PHONE_USER="u0_a318"
PHONE_HOST="${PHONE_HOST:-192.168.0.12}"   # DHCP: changes when the phone moves network
PHONE_PORT="8022"
KEY="$HOME/.ssh/nova_phone_key"
KH="$HOME/.ssh/nova_phone_known_hosts"
BACKUP_ROOT="$HOME/NOVA_Project_backups"
# Host key is looked up under this recorded name whatever IP the phone has, so a
# different device answering on PHONE_HOST is refused instead of trusted as new.
HOST_ALIAS="[192.168.10.112]:8022"
KEEP_DAYS=14       # number of COMPLETE backups to keep
MIN_GAP_HOURS=22   # loop mode: minimum hours between backups

SSH_OPTS=(-i "$KEY" -p "$PHONE_PORT" -o "UserKnownHostsFile=$KH" -o "HostKeyAlias=$HOST_ALIAS" -o "StrictHostKeyChecking=yes" -o "ConnectTimeout=15")
SSH_CMD=(ssh "${SSH_OPTS[@]}" "$PHONE_USER@$PHONE_HOST")
SCP_CMD=(scp -P "$PHONE_PORT" -i "$KEY" -o "UserKnownHostsFile=$KH" -o "HostKeyAlias=$HOST_ALIAS" -o "StrictHostKeyChecking=yes")

STAMP_FILE="$BACKUP_ROOT/.last-backup"

# A backup counts only if both essential files are there and non-empty.
is_complete() { [ -s "$1/nova_history.db" ] && [ -s "$1/.env" ]; }

# Keep the newest KEEP_DAYS complete backups. Empty/incomplete folders never
# count toward that number and are never deleted here.
prune_backups() {
  local d
  for d in "$BACKUP_ROOT"/2*/; do
    d="${d%/}"
    is_complete "$d" && printf '%s\n' "$d"
  done | sort | head -n -"$KEEP_DAYS" | while read -r old; do
    rm -rf "$old"
    echo "[$(date '+%F %T')] pruned $old"
  done
}

# Pull into a hidden staging folder; the dated folder only appears on success.
do_backup() {
  local stage rc
  stage="$(mktemp -d "$BACKUP_ROOT/.partial-XXXXXX")" || return 1
  pull_backup "$stage"; rc=$?
  rm -rf "$stage"
  return "$rc"
}

pull_backup() {
  local date dir final
  date="$(date +%F)"
  final="$BACKUP_ROOT/$date"
  dir="$1"

  echo "[$(date '+%F %T')] snapshotting DB on the phone..."
  if ! "${SSH_CMD[@]}" 'python "$HOME/NOVA_Project/deploy/phone-snapshot-db.py"'; then
    echo "[$(date '+%F %T')] ERROR: snapshot failed"; return 1
  fi

  echo "[$(date '+%F %T')] pulling snapshot + .env..."
  if ! "${SCP_CMD[@]}" "$PHONE_USER@$PHONE_HOST:nova_db_snapshot.db" "$dir/nova_history.db"; then
    echo "[$(date '+%F %T')] ERROR: scp DB failed"; return 1
  fi
  if ! "${SCP_CMD[@]}" "$PHONE_USER@$PHONE_HOST:NOVA_Project/.env" "$dir/.env"; then
    echo "[$(date '+%F %T')] ERROR: scp .env failed"; return 1
  fi
  "${SSH_CMD[@]}" 'rm -f "$HOME/nova_db_snapshot.db"'
  # vault CIPHERTEXT + non-secret provider registry. NEVER master.key.
  for f in vault.enc providers.json; do
    "${SCP_CMD[@]}" "$PHONE_USER@$PHONE_HOST:.nova/$f" "$dir/$f" 2>/dev/null || echo "[$(date '+%F %T')] note: no ~/.nova/$f on the phone yet"
  done

  if ! is_complete "$dir"; then
    echo "[$(date '+%F %T')] ERROR: pulled files are empty"; return 1
  fi
  chmod 600 "$dir"/nova_history.db "$dir"/.env "$dir"/vault.enc "$dir"/providers.json 2>/dev/null
  mkdir -p "$final" && chmod 700 "$final" && mv -f "$dir"/nova_history.db "$dir"/.env "$final"/ || {
    echo "[$(date '+%F %T')] ERROR: could not store backup in $final"; return 1; }
  for f in vault.enc providers.json; do
    [ -f "$dir/$f" ] && mv -f "$dir/$f" "$final"/
  done
  dir="$final"
  date +%s > "$STAMP_FILE"

  prune_backups

  echo "[$(date '+%F %T')] backup complete: $dir ($(du -sh "$dir" | cut -f1))"
  echo "cron suggestion: 15 4 * * * $PWD/deploy/devbox-backup.sh >> $BACKUP_ROOT/backup.log 2>&1"
}

mkdir -p "$BACKUP_ROOT"

if [ "${1:-}" = "--loop" ]; then
  echo "[$(date '+%F %T')] backup loop started (min gap ${MIN_GAP_HOURS}h)"
  while true; do
    last=0
    [ -f "$STAMP_FILE" ] && last="$(cat "$STAMP_FILE" 2>/dev/null || echo 0)"
    now="$(date +%s)"
    gap=$(( (now - last) / 3600 ))
    if [ "$gap" -ge "$MIN_GAP_HOURS" ]; then
      do_backup || true
    fi
    sleep 1800
  done
else
  do_backup
fi
