#!/usr/bin/env bash
# Nightly backup of the LibreOffice spreadsheets (Jupiter): copy, archive,
# rotate, mirror to Saturn, write a freshness metric. Runs as labadmin, the uid
# the container writes as. Same shape as grist/backup_grist.sh.
set -uo pipefail
umask 077

DATA=${JESS_SHEETS_DATA:-/opt/apps/libreoffice/sheets}
BACKUP_DIR=${JESS_SHEETS_BACKUP_DIR:-/home/labadmin/libreoffice/backups}
REMOTE=${JESS_SHEETS_BACKUP_REMOTE-labadmin@saturn:/home/labadmin/sheets-backups}
METRICS=${JESS_SHEETS_BACKUP_METRICS_PATH-/home/labadmin/node_exporter/textfile_collector/jess_sheets_backup.prom}
KEEP=30

[ -d "$DATA" ] && [ -r "$DATA" ] || { echo "[sheets-backup] $DATA missing or unreadable"; exit 2; }

mkdir -p "$BACKUP_DIR" || exit 2
# A SIGKILL mid-run skips the EXIT trap and leaves a stage dir.
find "$BACKUP_DIR" -maxdepth 1 -name '.stage-*' -mmin +120 -exec rm -rf {} +
STAGE=$(mktemp -d "$BACKUP_DIR/.stage-XXXXXX") || { echo "[sheets-backup] mktemp failed"; exit 2; }
ARCHIVE="$BACKUP_DIR/sheets-$(date -u +%Y%m%d-%H%M%S).tar.gz"
trap 'rm -rf "$STAGE" "$ARCHIVE.tmp"' EXIT

# Regular files only, opened O_NOFOLLOW: the container writes this folder, so a
# planted symlink must not pull a labadmin secret into the archive. A file saved
# while it is read is retried. No file names in the output: they are personal.
if ! COUNT=$(python3 -I - "$DATA" "$STAGE/sheets" <<'PY'
import errno, os, stat, sys, time
src_root, dst_root = sys.argv[1], sys.argv[2]
count = total = 0
def fail(exc):
    # errno only: the message would carry a file name.
    sys.exit(f"[sheets-backup] can't read everything: {errno.errorcode.get(exc.errno, exc.errno)}")
try:
    for dirpath, _dirs, files, dirfd in os.fwalk(src_root, follow_symlinks=False, onerror=fail):
        out = os.path.join(dst_root, os.path.relpath(dirpath, src_root))
        os.makedirs(out, exist_ok=True)
        for name in files:
            if name.startswith(".~lock."):
                continue
            for _ in range(3):
                try:
                    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=dirfd)
                except FileNotFoundError:
                    break  # deleted or renamed since the listing
                except OSError as exc:
                    if exc.errno == errno.ELOOP:
                        break  # symlink
                    fail(exc)
                with os.fdopen(fd, "rb") as f:
                    before = os.fstat(fd)
                    if not stat.S_ISREG(before.st_mode):
                        break
                    total += before.st_size
                    if total > 2 * 1024**3:  # a sparse file could fill the disk
                        sys.exit("[sheets-backup] more than 2 GB of spreadsheets: refusing")
                    with open(os.path.join(out, name), "wb") as g:
                        left = before.st_size  # never more, even if it grows meanwhile
                        while left and (chunk := f.read(min(left, 1 << 20))):
                            g.write(chunk)
                            left -= len(chunk)
                    after = os.fstat(fd)
                os.utime(os.path.join(out, name), ns=(before.st_atime_ns, before.st_mtime_ns))
                if (before.st_size, before.st_mtime_ns) == (after.st_size, after.st_mtime_ns):
                    count += 1
                    break
                time.sleep(2)
            else:
                sys.exit("a spreadsheet kept changing during the copy")
except OSError as exc:
    fail(exc)
print(count)
PY
); then
  echo "[sheets-backup] snapshot failed"; exit 2
fi

# An emptied folder must not count as a good backup and rotate the real ones out.
if [ "$COUNT" = 0 ] && compgen -G "$BACKUP_DIR/sheets-*.tar.gz" >/dev/null; then
  echo "[sheets-backup] the folder is empty but earlier backups exist: nothing written"; exit 2
fi

tar czf "$ARCHIVE.tmp" -C "$STAGE" sheets && mv "$ARCHIVE.tmp" "$ARCHIVE" || { echo "[sheets-backup] archive failed"; exit 2; }

OFFBOX=0
if [ -n "$REMOTE" ]; then
  if rsync -az --timeout=60 "$ARCHIVE" "$REMOTE/"; then OFFBOX=1; else echo "[sheets-backup] off-box rsync failed"; fi
fi

ls -1t "$BACKUP_DIR"/sheets-*.tar.gz 2>/dev/null | tail -n +$((KEEP + 1)) | xargs -r rm -f

if [ -n "$METRICS" ]; then
  mkdir -p "$(dirname "$METRICS")"
  ( umask 022
    cat > "$METRICS.tmp" <<PROM
# HELP jess_sheets_backup_success_timestamp_seconds Unix time of last successful spreadsheets backup.
# TYPE jess_sheets_backup_success_timestamp_seconds gauge
jess_sheets_backup_success_timestamp_seconds $(date +%s)
# HELP jess_sheets_backup_offbox_success Whether the last spreadsheets backup copied off-box (1) or not (0).
# TYPE jess_sheets_backup_offbox_success gauge
jess_sheets_backup_offbox_success $OFFBOX
# HELP jess_sheets_backup_files Number of files in the last spreadsheets backup.
# TYPE jess_sheets_backup_files gauge
jess_sheets_backup_files $COUNT
PROM
  ) && mv "$METRICS.tmp" "$METRICS"
fi

echo "[sheets-backup] wrote $(basename "$ARCHIVE"), offbox=$OFFBOX files=$COUNT"
