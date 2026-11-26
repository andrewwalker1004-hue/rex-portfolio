#!/bin/bash
#
# backup_rex.sh  (REX-354)
# -------------------------
# Nightly encrypted backup of Rex's SQLite state (jarvis.db) and the
# small data/ directory (Google OAuth tokens, workspace registry) to a
# local rotation directory, optionally pushed off-site via rclone.
#
# Rex_Security_Audit.md flagged this as a real gap: one VPS, one
# unencrypted SQLite file, no backup story — a disk failure is total
# data loss (health history, trade journal, resumes/applications,
# memory). This script, plus restore_rex.sh, close that gap.
#
# Design:
#   - sqlite3's `.backup` command is used instead of a plain `cp`, so a
#     backup taken while Rex is live and writing to jarvis.db can't
#     catch the file mid-write and produce a corrupt copy.
#   - Encrypted with `age` to a PUBLIC key only (AGE_PUBLIC_KEY in
#     .env). The private key never lives on this VPS — if the VPS is
#     ever compromised, an attacker who finds these backup files still
#     can't decrypt any of them. Decryption only happens wherever the
#     private key actually is (the owner's own machine).
#   - Rotation: keeps 7 daily + 4 weekly encrypted archives locally;
#     prunes anything older. The weekly set is just Sunday's daily
#     archive, kept longer — not a separate backup run.
#   - Off-site push via rclone is optional: if BACKUP_RCLONE_REMOTE is
#     unset, the script still runs (local backups beat no backups) but
#     flags off-site as "not_configured" in the status file rather
#     than silently skipping it.
#   - Writes one status JSON to data/backup_status.json after every
#     run (timestamp, ok/fail, bytes, offsite pushed true/false/
#     not_configured) — this is what services/backup_service.py reads
#     for the Control Hub and voice/chat "when did Rex last back up".
#
# Runs from system cron, deliberately NOT from inside the Flask app
# (services/scheduler.py): a backup needs to keep running on schedule
# even if Rex itself crashes, is mid-restart, or is being deployed, and
# the restore side (restore_rex.sh) must never depend on the app being
# importable/healthy in the first place.
#
# ── One-time setup (done by the owner, not run by Rex itself) ──────────────
#   1. On your OWN machine (NOT the VPS):
#        age-keygen -o rex-backup-key.txt
#      Keep that file somewhere safe OFF the VPS (password manager,
#      local disk, wherever). It is the ONLY thing that can decrypt a
#      backup — losing it means the backups are unrecoverable, same as
#      not having them.
#   2. Get just the public key line and put it in the VPS's .env:
#        age-keygen -y rex-backup-key.txt
#        # -> AGE_PUBLIC_KEY=age1....   (add this line to .env on the VPS)
#   3. (Optional, for off-site copies) on the VPS:
#        rclone config
#      to add a remote (Backblaze B2, S3, Google Drive, anything rclone
#      supports — see rclone.org/docs), then add to .env:
#        BACKUP_RCLONE_REMOTE=remotename:rex-backups
#   4. Install dependencies if missing:
#        apt install -y age sqlite3
#        curl https://rclone.org/install.sh | sudo bash   # only if using off-site push
#   5. Add the nightly cron entry (see deploy_backup.sh's printed
#      instructions) so this runs without relying on the app being up.
#
# ── Usage ───────────────────────────────────────────────────────────
#   ./backup_rex.sh
#
set -uo pipefail
# Deliberately NOT `set -e`: a failed off-site push shouldn't abort
# before local rotation/status-writing happens — those still matter.

# REX-484: cron runs a root-owned copy at /usr/local/sbin/rex-backup, so the
# backend path is fixed rather than derived from the script's location.
BACKEND_DIR="${REX_BACKEND_DIR:-/srv/rex/python-backend}"
cd "$BACKEND_DIR" || exit 1

# Read only the two settings this script needs from .env. REX-484: it used
# to `source .env`, which ran whatever was in that file AS ROOT — and .env is
# owned by rexsvc, the user the web app runs as. A plain value read can't
# execute anything.
env_value() {
  grep -E "^${1}=" .env 2>/dev/null | tail -n 1 | cut -d= -f2- | sed -e 's/^["'\'']//' -e 's/["'\'']$//'
}
AGE_PUBLIC_KEY="$(env_value AGE_PUBLIC_KEY)"
BACKUP_RCLONE_REMOTE="$(env_value BACKUP_RCLONE_REMOTE)"

DB_FILE="$BACKEND_DIR/jarvis.db"
DATA_DIR="$BACKEND_DIR/data"
# REX-484: archives live in a root-only directory. They used to be in
# python-backend/backups (owned by rexsvc), where a planted symlink could make
# this root job overwrite any file on the system.
BACKUP_DIR="${REX_BACKUP_DIR:-/var/backups/rex}"
STATUS_FILE="$DATA_DIR/backup_status.json"
TIMESTAMP="$(date -u +%Y%m%dT%H%M%SZ)"
WEEKDAY="$(date -u +%u)"  # 1=Mon .. 7=Sun
STAGE_DIR="$(mktemp -d)"

umask 077
mkdir -p "$BACKUP_DIR/daily" "$BACKUP_DIR/weekly" "$DATA_DIR"
chmod 700 "$BACKUP_DIR"

cleanup() { rm -rf "$STAGE_DIR"; }
trap cleanup EXIT

write_status() {
  # $1=ok(true/false, unquoted)  $2=message  $3=bytes  $4=offsite(true/false/not_configured)
  python3 - "$1" "$2" "$3" "$4" "$TIMESTAMP" "$BACKUP_DIR" "$STATUS_FILE" <<'PYEOF'
import json, sys
ok, message, nbytes, offsite, ts, backup_dir, status_file = sys.argv[1:8]
data = {
    "timestamp_utc": ts,
    "ok": ok == "true",
    "message": message,
    "bytes": int(nbytes) if nbytes.isdigit() else 0,
    "offsite_pushed": offsite,
    "backup_dir": backup_dir,
}
# REX-484: data/ is writable by rexsvc, so never open() a path there as root
# (a symlink would redirect the write). Write a new file with O_EXCL in the
# same directory, then rename it over the old one: rename replaces a symlink
# instead of following it.
import os, tempfile
d = os.path.dirname(status_file)
fd, tmp = tempfile.mkstemp(dir=d, prefix=".backup_status.")
with os.fdopen(fd, "w") as f:
    json.dump(data, f, indent=2)
os.chmod(tmp, 0o644)
os.replace(tmp, status_file)
PYEOF
}

if [ ! -f "$DB_FILE" ]; then
  write_status false "jarvis.db not found at $DB_FILE" 0 not_configured
  echo "ERROR: $DB_FILE not found" >&2
  exit 1
fi

if ! command -v age >/dev/null 2>&1; then
  write_status false "age is not installed (apt install age) - see this script's setup notes" 0 not_configured
  echo "ERROR: age is not installed" >&2
  exit 1
fi

if [ -z "${AGE_PUBLIC_KEY:-}" ]; then
  write_status false "AGE_PUBLIC_KEY not set in .env - see this script's setup notes" 0 not_configured
  echo "ERROR: AGE_PUBLIC_KEY not set in .env" >&2
  exit 1
fi

# 1. Safe online backup of the live DB (sqlite3 .backup, not cp) — safe
#    to run while Rex is up and writing to jarvis.db.
if ! sqlite3 "$DB_FILE" ".backup '$STAGE_DIR/jarvis.db'"; then
  write_status false "sqlite3 .backup failed" 0 not_configured
  echo "ERROR: sqlite3 .backup failed" >&2
  exit 1
fi

# 2. Bundle in the small data/ directory (Google OAuth tokens,
#    workspace registry) so a restore doesn't also require re-authing
#    Google by hand afterward.
mkdir -p "$STAGE_DIR/data"
# data/clips (stream clip autopilot captures) is skipped: it's multi-GB,
# re-capturable, and including it made each nightly archive ~6 GB, which
# with 7+4 rotation fills the disk. Skipped at copy time so it's never
# staged either. Add more names to the ! -name list to exclude others.
if [ -d "$DATA_DIR" ]; then
  find "$DATA_DIR" -mindepth 1 -maxdepth 1 ! -name clips \
    -exec cp -a {} "$STAGE_DIR/data/" \; 2>/dev/null || true
fi
# Don't recurse into our own backup_status.json / backups dir if either
# ever ends up nested under data/.
rm -f "$STAGE_DIR/data/backup_status.json" 2>/dev/null || true
rm -rf "$STAGE_DIR/data/backups" 2>/dev/null || true

# 2b. REX-484: secrets and server config. Without these, losing the VPS
#     loses every API key and REX_FAMILY_DATA_KEY — and without that key the
#     family data in jarvis.db can't be decrypted even from a good backup.
#     Safe to include: the whole archive is encrypted to a public key whose
#     private half is only on the owner's laptop. Restore copies them back by hand
#     (restore_rex.sh prints where they are; it never overwrites .env).
mkdir -p "$STAGE_DIR/secrets"
cp -a "$BACKEND_DIR/.env" "$STAGE_DIR/secrets/backend.env" 2>/dev/null || true
for f in /etc/rex/*.env /etc/systemd/system/rex*.service /etc/nginx/sites-available/rex; do
  [ -f "$f" ] && cp -a "$f" "$STAGE_DIR/secrets/" 2>/dev/null || true
done
[ -d /etc/systemd/system/rex.service.d ] && cp -a /etc/systemd/system/rex.service.d "$STAGE_DIR/secrets/" 2>/dev/null || true

ARCHIVE_NAME="rex_backup_${TIMESTAMP}.tar.gz"
ENCRYPTED_NAME="${ARCHIVE_NAME}.age"

tar -czf "$STAGE_DIR/$ARCHIVE_NAME" -C "$STAGE_DIR" jarvis.db data secrets

# 3. Encrypt to the public key only — this host never holds anything
#    that can decrypt its own backups.
if ! age -r "$AGE_PUBLIC_KEY" -o "$STAGE_DIR/$ENCRYPTED_NAME" "$STAGE_DIR/$ARCHIVE_NAME"; then
  write_status false "age encryption failed" 0 not_configured
  echo "ERROR: age encryption failed" >&2
  exit 1
fi

DEST_DAILY="$BACKUP_DIR/daily/$ENCRYPTED_NAME"
cp "$STAGE_DIR/$ENCRYPTED_NAME" "$DEST_DAILY"
BYTES="$(stat -c%s "$DEST_DAILY" 2>/dev/null || stat -f%z "$DEST_DAILY" 2>/dev/null || echo 0)"

# Sunday's run also gets kept in weekly/ with longer retention.
if [ "$WEEKDAY" = "7" ]; then
  cp "$DEST_DAILY" "$BACKUP_DIR/weekly/$ENCRYPTED_NAME"
fi

# 4. Rotation: keep 7 daily, 4 weekly; prune anything older. Newest-N-
#    kept via `ls -t` rather than `find -mtime` so the retained count
#    stays exact regardless of how often this actually runs.
prune_keep_n() {
  local dir="$1" keep="$2"
  # Filenames are rex_backup_<UTC timestamp>, so name order is age order.
  find "$dir" -maxdepth 1 -type f -name 'rex_backup_*.tar.gz.age' -printf '%f\n' \
    | sort -r | tail -n "+$((keep + 1))" | while IFS= read -r name; do rm -f -- "$dir/$name"; done
}
prune_keep_n "$BACKUP_DIR/daily" 7
prune_keep_n "$BACKUP_DIR/weekly" 4

# 5. Optional off-site push.
OFFSITE_STATUS="not_configured"
if [ -n "${BACKUP_RCLONE_REMOTE:-}" ]; then
  if command -v rclone >/dev/null 2>&1; then
    if rclone copy "$DEST_DAILY" "$BACKUP_RCLONE_REMOTE" --quiet; then
      OFFSITE_STATUS="true"
      # REX-484: keep ~60 days off-site so the free Drive quota doesn't fill.
      rclone delete "$BACKUP_RCLONE_REMOTE" --min-age 60d --quiet || true
    else
      OFFSITE_STATUS="false"
    fi
  else
    OFFSITE_STATUS="false"
  fi
fi

write_status true "backup complete" "$BYTES" "$OFFSITE_STATUS"
echo "Backup complete: $DEST_DAILY ($BYTES bytes, offsite=$OFFSITE_STATUS)"
