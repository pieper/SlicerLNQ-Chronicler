#!/usr/bin/env python3
"""Nightly CouchDB backup for the LNQ Chronicle box, and the restore that goes with it.

Backup (default): for each database, page through
  _all_docs?include_docs=true&attachments=true
and write gzipped JSON lines to <dest>/<db>/<db>-YYYYmmddTHHMMSSZ.jsonl.gz:
  line 1      {"lnq_couch_backup": 1, "db": ..., "doc_count": ..., "update_seq": ..., "started_at": ...}
  lines 2..   one document per line, attachments inline (base64, as CouchDB returns them)
  last line   {"lnq_couch_backup_end": true, "rows": N, "finished_at": ...}
The file is written under a temporary name and renamed only after the row count checks out, so a
crash never leaves a half file that looks complete. <dest>/<db>/latest.json records the newest
good backup (lnq_health.py reads it). Old files are pruned: the newest per day for the 14 most
recent days with a backup, and the newest per month for the 12 most recent months. The newest
file is always kept, and pruning only happens after a good dump.

Restore (disaster recovery):
  lnq_couch_backup.py --restore FILE --into DB [--yes-overwrite-production] [--yes-merge]
writes the documents back with _bulk_docs new_edits=false, so revisions are kept exactly. Design
documents go in last, so the validator never judges older documents by newer rules. --into lnq
needs --yes-overwrite-production. A non-empty target needs --yes-merge.

Credentials: --conf FILE (default /etc/lnq-ops/couch-admin.conf), KEY=VALUE lines with COUCH_URL
(e.g. http://127.0.0.1:5984) and COUCHDB_ADMIN_PASSWORD. The password is never printed.

Stdlib only, Python 3.9+.
"""
import argparse
import base64
import datetime
import gzip
import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request

DEFAULT_CONF = "/etc/lnq-ops/couch-admin.conf"
DEFAULT_DEST = "/media/share/LNQ-data/backups/couchdb"
DEFAULT_DBS = ["lnq", "lnq-dev", "chronicle"]
NAME_RE = re.compile(r"^(?P<db>.+)-(?P<ts>\d{8}T\d{6}Z)\.jsonl\.gz$")


def log(msg):
    print(msg, flush=True)


def load_conf(path):
    conf = {}
    with open(path) as f:
        for line in f:
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                conf[k.strip()] = v.strip().strip('"').strip("'")
    if not conf.get("COUCH_URL") or not conf.get("COUCHDB_ADMIN_PASSWORD"):
        raise SystemExit(f"{path}: COUCH_URL and COUCHDB_ADMIN_PASSWORD are required")
    return conf


class Couch:
    def __init__(self, conf, timeout=120):
        self.base = conf["COUCH_URL"].rstrip("/")
        tok = base64.b64encode(f"admin:{conf['COUCHDB_ADMIN_PASSWORD']}".encode()).decode()
        self.h = {"Authorization": "Basic " + tok, "Accept": "application/json"}
        self.timeout = timeout

    def req(self, method, path, body=None):
        data = None
        h = dict(self.h)
        if body is not None:
            # raw UTF-8, never \\u escapes: some CouchDB builds' JSON decoder has crashed on them
            data = json.dumps(body, ensure_ascii=False).encode()
            h["Content-Type"] = "application/json; charset=utf-8"
        r = urllib.request.Request(self.base + path, data=data, method=method, headers=h)
        try:
            with urllib.request.urlopen(r, timeout=self.timeout) as resp:
                return resp.status, json.loads(resp.read() or b"null")
        except urllib.error.HTTPError as e:
            raw = e.read()
            try:
                return e.code, json.loads(raw or b"{}")
            except ValueError:
                return e.code, {"error": raw[:200].decode(errors="replace")}

    def info(self, db):
        s, d = self.req("GET", f"/{urllib.parse.quote(db, safe='')}")
        return d if s == 200 else None


def utcnow():
    return datetime.datetime.now(datetime.timezone.utc)


def stamp(t):
    return t.strftime("%Y%m%dT%H%M%SZ")


def parse_stamp(s):
    return datetime.datetime.strptime(s, "%Y%m%dT%H%M%SZ").replace(tzinfo=datetime.timezone.utc)


# ── retention (pure) ────────────────────────────────────────────────────────────
def select_keep(names, keep_daily=14, keep_monthly=12):
    """Which backup file names to keep. `names` are basenames; ones that don't look like
    <db>-YYYYmmddTHHMMSSZ.jsonl.gz are ignored (never returned for deletion either: callers
    delete only parsed names not in the result). Keeps:
      * the newest file of each of the `keep_daily` most recent UTC days that have a backup;
      * the newest file of each of the `keep_monthly` most recent months that have a backup;
      * always the newest file overall (so the only backup is never deleted).
    """
    parsed = []
    for n in names:
        m = NAME_RE.match(n)
        if m:
            try:
                parsed.append((parse_stamp(m.group("ts")), n))
            except ValueError:
                pass
    if not parsed:
        return set()
    parsed.sort(reverse=True)                       # newest first
    keep = {parsed[0][1]}
    days, months = {}, {}
    for t, n in parsed:
        days.setdefault(t.date(), n)               # first seen = newest of that day
        months.setdefault((t.year, t.month), n)
    for d in sorted(days, reverse=True)[:keep_daily]:
        keep.add(days[d])
    for m in sorted(months, reverse=True)[:keep_monthly]:
        keep.add(months[m])
    return keep


def prune(dbdir, db, keep_daily, keep_monthly):
    names = [n for n in os.listdir(dbdir) if NAME_RE.match(n) and NAME_RE.match(n).group("db") == db]
    keep = select_keep(names, keep_daily, keep_monthly)
    gone = []
    for n in names:
        if n not in keep:
            os.remove(os.path.join(dbdir, n))
            gone.append(n)
    return gone


# ── backup ──────────────────────────────────────────────────────────────────────
def iter_docs(c, db, page=20):
    """Every document (design docs included, _local and deleted not), attachments inline,
    `page` at a time so memory stays bounded."""
    qdb = urllib.parse.quote(db, safe="")
    startkey = None
    while True:
        q = {"include_docs": "true", "attachments": "true", "conflicts": "true", "limit": str(page + 1)}
        if startkey is not None:
            q["startkey"] = json.dumps(startkey)
        s, d = c.req("GET", f"/{qdb}/_all_docs?{urllib.parse.urlencode(q)}")
        if s != 200:
            raise RuntimeError(f"{db}: _all_docs HTTP {s} {d}")
        rows = d.get("rows", [])
        for r in rows[:page]:
            if "doc" in r and r["doc"] is not None:
                yield r["doc"]
        if len(rows) <= page:
            return
        startkey = rows[page]["key"]


def backup_db(c, db, dest, page=20, now=None):
    """-> dict(file, rows, doc_count_start, doc_count_end, ok, note)."""
    info0 = c.info(db)
    if info0 is None:
        return None
    t0 = now or utcnow()
    dbdir = os.path.join(dest, db)
    os.makedirs(dbdir, exist_ok=True)
    name = f"{db}-{stamp(t0)}.jsonl.gz"
    final = os.path.join(dbdir, name)
    tmp = os.path.join(dbdir, f".{name}.partial")
    header = {"lnq_couch_backup": 1, "db": db, "doc_count": info0.get("doc_count"),
              "doc_del_count": info0.get("doc_del_count"), "update_seq": info0.get("update_seq"),
              "started_at": t0.isoformat(timespec="seconds"), "couch": c.base}
    rows = 0
    try:
        with open(tmp, "wb") as raw:
            os.chmod(tmp, 0o640)
            with gzip.GzipFile(fileobj=raw, mode="wb", compresslevel=6, mtime=0) as gz:
                gz.write((json.dumps(header, ensure_ascii=False) + "\n").encode())
                for doc in iter_docs(c, db, page):
                    gz.write((json.dumps(doc, ensure_ascii=False, separators=(",", ":")) + "\n").encode())
                    rows += 1
                gz.write((json.dumps({"lnq_couch_backup_end": True, "rows": rows,
                                      "finished_at": utcnow().isoformat(timespec="seconds")}) + "\n").encode())
            raw.flush()
            os.fsync(raw.fileno())
        info1 = c.info(db) or {}
        n0 = info0.get("doc_count", 0)
        n1 = info1.get("doc_count", n0)
        ok = min(n0, n1) <= rows <= max(n0, n1)
        note = "" if rows == n0 else f"doc_count moved during the dump ({n0} -> {n1}); {rows} rows written"
        if not ok:
            os.remove(tmp)
            return {"db": db, "file": None, "rows": rows, "doc_count_start": n0, "doc_count_end": n1, "ok": False,
                    "note": f"row count {rows} outside [{min(n0, n1)}, {max(n0, n1)}]; backup discarded"}
        os.replace(tmp, final)
    except BaseException:
        if os.path.exists(tmp):
            os.remove(tmp)
        raise
    size = os.path.getsize(final)
    latest = {"db": db, "file": name, "rows": rows, "bytes": size, "started_at": header["started_at"],
              "finished_at": utcnow().isoformat(timespec="seconds"), "ok": True, "note": note}
    ltmp = os.path.join(dbdir, ".latest.json.partial")
    with open(ltmp, "w") as f:
        json.dump(latest, f)
    os.replace(ltmp, os.path.join(dbdir, "latest.json"))
    return dict(latest, file=final, doc_count_start=n0, doc_count_end=n1)


# ── restore ─────────────────────────────────────────────────────────────────────
def read_backup(path):
    """-> (header, docs list, footer). Raises ValueError on a truncated or foreign file."""
    header, footer, docs = None, None, []
    with gzip.open(path, "rt", encoding="utf-8") as f:
        for i, line in enumerate(f):
            obj = json.loads(line)
            if i == 0:
                if obj.get("lnq_couch_backup") != 1:
                    raise ValueError(f"{path}: not an lnq_couch_backup file")
                header = obj
            elif obj.get("lnq_couch_backup_end"):
                footer = obj
            else:
                if footer is not None:
                    raise ValueError(f"{path}: documents after the end marker")
                docs.append(obj)
    if header is None or footer is None:
        raise ValueError(f"{path}: truncated (no end marker)")
    if footer["rows"] != len(docs):
        raise ValueError(f"{path}: end marker says {footer['rows']} rows, file has {len(docs)}")
    return header, docs, footer


def restore(c, path, into, yes_production=False, yes_merge=False, batch_docs=50, batch_bytes=16_000_000):
    if into == "lnq" and not yes_production:
        raise SystemExit("refusing to restore into production `lnq` without --yes-overwrite-production")
    header, docs, footer = read_backup(path)
    qdb = urllib.parse.quote(into, safe="")
    info = c.info(into)
    if info is None:
        s, d = c.req("PUT", f"/{qdb}")
        if s not in (201, 202):
            raise SystemExit(f"cannot create {into}: HTTP {s} {d}")
        log(f"created database {into}")
    elif info.get("doc_count", 0) > 0 and not yes_merge:
        raise SystemExit(f"{into} already has {info['doc_count']} documents; pass --yes-merge to merge revisions into it")
    # design docs last: the validator must not judge older documents by newer rules
    ordered = [d for d in docs if not d["_id"].startswith("_design/")] + [d for d in docs if d["_id"].startswith("_design/")]
    errors, sent, batch, size = [], 0, [], 0

    def flush():
        nonlocal batch, size, sent
        if not batch:
            return
        s, res = c.req("POST", f"/{qdb}/_bulk_docs", {"docs": batch, "new_edits": False})
        if s not in (201, 202):
            raise SystemExit(f"_bulk_docs HTTP {s}: {res}")
        for r in res or []:
            if isinstance(r, dict) and r.get("error"):
                errors.append(r)
        sent += len(batch)
        batch, size = [], 0

    for d in ordered:
        d = {k: v for k, v in d.items() if k != "_conflicts"}
        n = len(json.dumps(d, ensure_ascii=False))
        if batch and (len(batch) >= batch_docs or size + n > batch_bytes):
            flush()
        batch.append(d)
        size += n
    flush()
    after = c.info(into) or {}
    return {"into": into, "rows": len(docs), "sent": sent, "errors": errors, "doc_count": after.get("doc_count"),
            "source_db": header.get("db"), "source_started_at": header.get("started_at")}


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--conf", default=DEFAULT_CONF)
    ap.add_argument("--dest", default=DEFAULT_DEST)
    ap.add_argument("--db", nargs="+", default=DEFAULT_DBS, help="databases to back up (missing ones are skipped)")
    ap.add_argument("--page", type=int, default=20, help="documents per _all_docs page")
    ap.add_argument("--keep-daily", type=int, default=14)
    ap.add_argument("--keep-monthly", type=int, default=12)
    ap.add_argument("--no-prune", action="store_true")
    ap.add_argument("--restore", metavar="FILE")
    ap.add_argument("--into", metavar="DB")
    ap.add_argument("--yes-overwrite-production", action="store_true")
    ap.add_argument("--yes-merge", action="store_true")
    ap.add_argument("--verify", metavar="FILE", help="check a backup file (header, end marker, row count) and exit")
    a = ap.parse_args(argv)

    if a.verify:
        h, docs, f = read_backup(a.verify)
        log(f"ok: {a.verify}: db {h['db']}, {len(docs)} docs, started {h['started_at']}, finished {f['finished_at']}")
        return 0
    c = Couch(load_conf(a.conf))
    if a.restore:
        if not a.into:
            raise SystemExit("--restore needs --into DB")
        r = restore(c, a.restore, a.into, a.yes_overwrite_production, a.yes_merge)
        log(f"restored {r['sent']} of {r['rows']} docs from {r['source_db']} ({r['source_started_at']}) into {r['into']}; "
            f"now {r['doc_count']} docs; {len(r['errors'])} errors")
        for e in r["errors"][:20]:
            log(f"  {e.get('id')}: {e.get('error')} {e.get('reason', '')}")
        return 1 if r["errors"] else 0

    failed = 0
    for db in a.db:
        try:
            r = backup_db(c, db, a.dest, a.page)
        except Exception as e:
            log(f"FAIL {db}: {e}")
            failed += 1
            continue
        if r is None:
            log(f"skip {db}: no such database")
            continue
        if not r["ok"]:
            log(f"FAIL {db}: {r['note']}")
            failed += 1
            continue
        msg = f"ok {db}: {r['rows']} docs, {r['bytes'] / 1e6:.1f} MB -> {r['file']}"
        if r["note"]:
            msg += f" ({r['note']})"
        log(msg)
        if not a.no_prune:
            gone = prune(os.path.join(a.dest, db), db, a.keep_daily, a.keep_monthly)
            if gone:
                log(f"  pruned {len(gone)} old backup(s) of {db}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
