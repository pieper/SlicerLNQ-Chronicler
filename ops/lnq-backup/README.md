# Chronicle backups and box health

Two small timers on `lnq-chronicle`. Both run as the system user `lnq-backup` and use stdlib Python only:

| unit | when | what |
|---|---|---|
| `lnq-couch-backup.timer` | daily 03:30 UTC (± 10 min; catches up after downtime) | dumps `lnq`, `lnq-dev`, `chronicle` to the CephFS share, prunes old dumps, then refreshes health |
| `lnq-health.timer` | every 15 min | writes disk / backup / update state to `lnq-ops/health:chronicle` |

LNQ Studio's dashboard shows the health document as the **Chronicle** badge next to the Js2 badge.
Hover over it for details. Nobody needs to SSH in to learn that the disk is filling or a backup
stopped.

## Where things are

- **Scripts:** `/opt/lnq-backup/`, installed from this directory by `install-remote.sh`.
- **Credentials:** `/etc/lnq-ops/couch-admin.conf`, owned `root:lnq-backup`, mode 0640. It holds:
  - `COUCH_URL=http://127.0.0.1:5984`
  - `COUCHDB_ADMIN_PASSWORD=...`
- **Backups:** `/media/share/LNQ-data/backups/couchdb/<db>/<db>-YYYYmmddTHHMMSSZ.jsonl.gz`.
  - Each file is gzipped JSON lines: a header line, one document per line (attachments inline,
    base64), then an end marker with the row count.
  - Files are written under a temporary name and renamed only after the row count checks out.
  - `latest.json` in each db directory describes the newest good dump.
- **Retention:** the newest dump of each of the 14 most recent days, plus the newest of each of the
  12 most recent months. The newest dump is never deleted.
- **Health:** `lnq-ops/health:chronicle` holds the current state. `lnq-ops/health:chronicle:YYYY-MM-DD`
  keeps one record per day. A local copy is kept at `/var/lib/lnq-health/health.json`, for when
  CouchDB itself is down.

## Warnings raised

- Root disk (where CouchDB keeps its data) below 15 % or 2 GB free.
- Backup share below 10 % free.
- A database with no good backup within 36 h.
- Reboot required.
- More than 30 pending updates.
- CouchDB or lnq-auth not answering.

## Check

```sh
systemctl list-timers 'lnq-*'
journalctl -u lnq-couch-backup -n 20      # last backup run
journalctl -u lnq-health -n 5
sudo -u lnq-backup /usr/bin/python3 -I /opt/lnq-backup/lnq_health.py --conf /etc/lnq-ops/couch-admin.conf --print
/usr/bin/python3 -I /opt/lnq-backup/lnq_couch_backup.py --verify /media/share/LNQ-data/backups/couchdb/lnq/<file>
```

## Restore (disaster recovery)

Restore writes with `_bulk_docs` and `new_edits: false`, so every document keeps its exact
revision. Design documents (the validator) go in last, so older documents are never judged by
newer rules. Restore into a scratch database first and look at it:

```sh
F=/media/share/LNQ-data/backups/couchdb/lnq/lnq-20261124T033012Z.jsonl.gz
sudo -u lnq-backup /usr/bin/python3 -I /opt/lnq-backup/lnq_couch_backup.py --conf /etc/lnq-ops/couch-admin.conf \
    --restore "$F" --into lnq-restore-check
```

Then, only if `lnq` itself is lost or damaged:

```sh
# (optionally) curl -X DELETE .../lnq   -- a fresh, empty lnq; otherwise --yes-merge merges revisions into it
sudo -u lnq-backup /usr/bin/python3 -I /opt/lnq-backup/lnq_couch_backup.py --conf /etc/lnq-ops/couch-admin.conf \
    --restore "$F" --into lnq --yes-overwrite-production
```

Re-apply `_security` afterwards: backups contain documents, not the database's security object.
For `lnq` and `lnq-dev` that is the members roles from `ops/lnq-auth/deploy.sh`.

What is not in a backup:
- `_local` documents, deleted-document tombstones, and the bodies of conflicting revisions (the
  winning revision is kept);
- the `_security` object.

## Install / update

`ops/lnq-auth/deploy.sh` copies this directory to `/opt/lnq-backup`, writes the conf, and runs:

```sh
sudo sh -s < ops/lnq-backup/install-remote.sh
```

That script is idempotent:
- creates the user;
- fixes the conf's ownership and permissions;
- creates the backup directory on the share and checks the user can write there;
- installs the units, then enables both timers;
- runs one backup and one health check, and prints a summary.

## Tests

```sh
python3 ops/lnq-backup/test_lnq_backup.py            # retention + warning rules (pure)
LNQ_BACKUP_TEST_CONF=/path/to/LOCAL.conf python3 ops/lnq-backup/test_lnq_backup.py -v
```

The second command also round-trips backup → restore → identical revisions, bodies and attachment
bytes, and writes and rewrites the health document. It needs a local throwaway CouchDB; the tests
refuse a non-local URL.
