#!/bin/sh
# Install / update LNQ Chronicle backups + health on the box. Run as root, idempotent:
#   sudo sh -s < ops/lnq-backup/install-remote.sh
# Expects (put there by ops/lnq-auth/deploy.sh):
#   /opt/lnq-backup/                    this directory (scripts, units, README)
#   /etc/lnq-ops/couch-admin.conf       COUCH_URL=http://127.0.0.1:5984 + COUCHDB_ADMIN_PASSWORD
# Does: service user lnq-backup; conf readable by it (root:lnq-backup 0640); backup destination
# on the CephFS share; units into /etc/systemd/system; both timers enabled; one backup and one
# health run now; a short summary.
set -eu

SRC=/opt/lnq-backup
CONF=/etc/lnq-ops/couch-admin.conf
DEST=/media/share/LNQ-data/backups/couchdb
USER_NAME=lnq-backup
UNITS="lnq-couch-backup.service lnq-couch-backup.timer lnq-health.service lnq-health.timer"

[ "$(id -u)" = 0 ] || { echo "run as root" >&2; exit 1; }
for f in lnq_couch_backup.py lnq_health.py $UNITS; do
  [ -f "$SRC/$f" ] || { echo "missing $SRC/$f" >&2; exit 1; }
done
[ -f "$CONF" ] || { echo "missing $CONF" >&2; exit 1; }
mountpoint -q /media/share/LNQ-data || { echo "/media/share/LNQ-data is not mounted" >&2; exit 1; }

# 1. service user (no login, no home)
if ! id "$USER_NAME" >/dev/null 2>&1; then
  useradd --system --no-create-home --home-dir /nonexistent --shell /usr/sbin/nologin "$USER_NAME"
  echo "created user $USER_NAME"
fi

# 2. credentials readable by the service user only (and root)
chown root:"$USER_NAME" /etc/lnq-ops "$CONF"
chmod 0750 /etc/lnq-ops
chmod 0640 "$CONF"

# 3. scripts: root-owned, not writable by the service user
chown -R root:root "$SRC"
chmod 0755 "$SRC"
rm -rf "$SRC/__pycache__"
find "$SRC" -type d -exec chmod 0755 {} +
find "$SRC" -type f -exec chmod 0644 {} +
chmod 0755 "$SRC/lnq_couch_backup.py" "$SRC/lnq_health.py"

# 4. backup destination on the share
install -d -m 0755 "$(dirname "$DEST")"
install -d -m 0750 -o "$USER_NAME" -g "$USER_NAME" "$DEST"
# check the service user can really write there (CephFS ownership/permissions)
probe="$DEST/.write-test.$$"
if ! su -s /bin/sh -c "touch '$probe' && rm -f '$probe'" "$USER_NAME"; then
  echo "$USER_NAME cannot write $DEST" >&2
  exit 1
fi

# 5. units
for u in $UNITS; do
  install -m 0644 "$SRC/$u" "/etc/systemd/system/$u"
done
systemctl daemon-reload
systemctl enable --now lnq-couch-backup.timer lnq-health.timer

# 6. one backup now (its ExecStartPost also refreshes the health document)
echo "running a backup now..."
if systemctl start lnq-couch-backup.service; then
  backup_result=ok
else
  backup_result=FAILED
fi
journalctl -u lnq-couch-backup.service -n 12 --no-pager -o cat || true
echo "newest backup files:"
for d in "$DEST"/*/; do
  [ -d "$d" ] || continue
  ls -1t "$d" | grep '\.jsonl\.gz$' | head -2 | while read -r f; do
    printf '  %s %s\n' "$(du -h "$d$f" | cut -f1)" "$d$f"
  done
done

# 7. and one health run on its own (shows the current warnings)
if systemctl start lnq-health.service; then
  health_result=ok
else
  health_result=FAILED
fi
journalctl -u lnq-health.service -n 3 --no-pager -o cat || true

echo
echo "summary"
echo "  backup run:  $backup_result"
echo "  health run:  $health_result"
systemctl list-timers --no-pager lnq-couch-backup.timer lnq-health.timer | sed -n '1,3p'
echo "  backups in:  $DEST   (restore: see $SRC/README.md)"
echo "  health doc:  lnq-ops/health:chronicle   (LNQ Studio dashboard: 'Chronicle' badge)"
[ "$backup_result" = ok ] && [ "$health_result" = ok ]
