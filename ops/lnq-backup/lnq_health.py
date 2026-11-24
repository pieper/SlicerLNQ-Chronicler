#!/usr/bin/env python3
"""Chronicle box health, written where LNQ Studio can show it (no SSH needed).

Every run collects:
  * disk: the root filesystem (CouchDB's data lives there) and the backup destination;
  * backups: the newest good backup per database (from <dest>/<db>/latest.json);
  * updates: pending apt upgrades (and how many are -security), whether a reboot is required;
  * uptime, and whether CouchDB (/_up) and lnq-auth (/auth/healthz) answer.
It then derives warnings and writes the result as the untyped document `health:chronicle` in the
database `lnq-ops` (created if missing; admin-only), replacing it in place. It also writes one
history document per day, `health:chronicle:YYYY-MM-DD` (the day's last run wins), and a local
copy at --state (default /var/lib/lnq-health/health.json) for when CouchDB itself is down.

Warnings: root disk < 15 % free or < 2 GB free; backup destination < 10 % free; a database with
no good backup within 36 h; reboot required; > 30 pending updates; CouchDB or lnq-auth not answering.

  lnq_health.py [--conf /etc/lnq-ops/couch-admin.conf] [--dest DIR] [--ops-db lnq-ops] [--print]

Exits non-zero only when it cannot do its own job (e.g. cannot write the document). Stdlib, 3.9+.
"""
import argparse
import datetime
import json
import os
import shutil
import socket
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from lnq_couch_backup import DEFAULT_CONF, DEFAULT_DBS, DEFAULT_DEST, Couch, load_conf  # noqa: E402

DOC_ID = "health:chronicle"
LIMITS = {"root_free_pct": 15.0, "root_free_gb": 2.0, "dest_free_pct": 10.0, "backup_max_age_h": 36.0,
          "max_pending_updates": 30}


def disk(path):
    try:
        u = shutil.disk_usage(path)
    except OSError as e:
        return {"path": path, "error": str(e)}
    return {"path": path, "total_gb": round(u.total / 1e9, 2), "free_gb": round(u.free / 1e9, 2),
            "free_pct": round(100.0 * u.free / u.total, 1) if u.total else None}


def backups(dest, dbs, now):
    out = {}
    for db in dbs:
        p = os.path.join(dest, db, "latest.json")
        try:
            with open(p) as f:
                b = json.load(f)
            t = datetime.datetime.fromisoformat(b["finished_at"])
            out[db] = {"file": b.get("file"), "rows": b.get("rows"), "bytes": b.get("bytes"), "finished_at": b["finished_at"],
                       "age_h": round((now - t).total_seconds() / 3600, 2), "ok": bool(b.get("ok"))}
        except FileNotFoundError:
            out[db] = {"missing": True}
        except Exception as e:  # unreadable latest.json is itself a finding
            out[db] = {"error": str(e)}
    return out


def pending_updates():
    try:
        r = subprocess.run(["apt", "list", "--upgradable"], capture_output=True, text=True, timeout=120)
    except (FileNotFoundError, subprocess.TimeoutExpired, OSError):
        return None
    lines = [ln for ln in r.stdout.splitlines() if "upgradable from" in ln]
    # "pkg/noble-updates,noble-security 1.2 amd64 [upgradable from: 1.1]": the suites are in the first field
    return {"count": len(lines), "security": sum(1 for ln in lines if "-security" in ln.split(" ", 1)[0])}


def reboot_required():
    if not os.path.exists("/var/run/reboot-required"):
        return {"required": False}
    pkgs = []
    try:
        with open("/var/run/reboot-required.pkgs") as f:
            pkgs = sorted({ln.strip() for ln in f if ln.strip()})
    except OSError:
        pass
    return {"required": True, "packages": pkgs[:20]}


def uptime_s():
    try:
        with open("/proc/uptime") as f:
            return int(float(f.read().split()[0]))
    except (OSError, ValueError, IndexError):
        return None


def answers(url, expect_body=None, timeout=5):
    try:
        with urllib.request.urlopen(url, timeout=timeout) as r:
            body = r.read(200).decode(errors="replace")
            return r.status == 200 and (expect_body is None or expect_body in body)
    except Exception:
        return False


def warnings(state, limits=LIMITS):
    """Pure: the human-readable warnings for a collected state."""
    w = []
    root = state.get("disk", {}).get("root", {})
    if "error" in root:
        w.append(f"root disk unreadable: {root['error']}")
    elif root.get("free_pct") is not None and (root["free_pct"] < limits["root_free_pct"] or root["free_gb"] < limits["root_free_gb"]):
        w.append(f"root disk low: {root['free_gb']} GB ({root['free_pct']}%) free")
    dest = state.get("disk", {}).get("backup_dest", {})
    if "error" in dest:
        w.append(f"backup destination unavailable: {dest['error']}")
    elif dest.get("free_pct") is not None and dest["free_pct"] < limits["dest_free_pct"]:
        w.append(f"backup destination low: {dest['free_gb']} GB ({dest['free_pct']}%) free")
    for db, b in sorted(state.get("backups", {}).items()):
        if b.get("missing"):
            w.append(f"no backup of {db} yet")
        elif b.get("error"):
            w.append(f"backup record of {db} unreadable")
        elif not b.get("ok"):
            w.append(f"last backup of {db} failed")
        elif b.get("age_h", 0) > limits["backup_max_age_h"]:
            w.append(f"backup of {db} is {b['age_h']:.0f} h old")
    if state.get("reboot", {}).get("required"):
        w.append("reboot required")
    up = state.get("updates")
    if up and up.get("count", 0) > limits["max_pending_updates"]:
        w.append(f"{up['count']} pending updates ({up.get('security', 0)} security)")
    svc = state.get("services", {})
    if svc.get("couchdb") is False:
        w.append("CouchDB not answering")
    if svc.get("lnq_auth") is False:
        w.append("lnq-auth not answering")
    return w


def collect(conf, dest, dbs, auth_url, now=None):
    now = now or datetime.datetime.now(datetime.timezone.utc)
    st = {
        "host": socket.gethostname(), "updated_at": now.isoformat(timespec="seconds"),
        "disk": {"root": disk("/"), "backup_dest": disk(dest)},
        "backups": backups(dest, dbs, now),
        "updates": pending_updates(), "reboot": reboot_required(), "uptime_s": uptime_s(),
        "services": {"couchdb": answers(conf["COUCH_URL"].rstrip("/") + "/_up"),
                     "lnq_auth": answers(auth_url, "ok") if auth_url else None},
        "limits": LIMITS,
    }
    st["warnings"] = warnings(st)
    st["status"] = "warn" if st["warnings"] else "ok"
    return st


def put_replacing(c, db, doc_id, body):
    """PUT body as doc_id, replacing whatever revision is there (one retry on a race)."""
    qdb, qid = urllib.parse.quote(db, safe=""), urllib.parse.quote(doc_id, safe="")
    for _ in range(3):
        s, cur = c.req("GET", f"/{qdb}/{qid}")
        doc = dict(body, _id=doc_id, kind="lnq-health")
        if s == 200:
            doc["_rev"] = cur["_rev"]
        s, r = c.req("PUT", f"/{qdb}/{qid}", doc)
        if s in (201, 202):
            return r["rev"]
        if s != 409:
            raise RuntimeError(f"PUT {db}/{doc_id}: HTTP {s} {r}")
    raise RuntimeError(f"PUT {db}/{doc_id}: kept conflicting")


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--conf", default=DEFAULT_CONF)
    ap.add_argument("--dest", default=DEFAULT_DEST)
    ap.add_argument("--db", nargs="+", default=DEFAULT_DBS, help="databases whose backups are expected")
    ap.add_argument("--ops-db", default="lnq-ops")
    ap.add_argument("--auth-url", default="http://127.0.0.1:8789/auth/healthz", help="'' to skip the lnq-auth check")
    ap.add_argument("--state", default="/var/lib/lnq-health/health.json")
    ap.add_argument("--no-history", action="store_true")
    ap.add_argument("--print", action="store_true", help="print the document; write nothing")
    a = ap.parse_args(argv)
    conf = load_conf(a.conf)
    st = collect(conf, a.dest, a.db, a.auth_url or None)
    if a.print:
        print(json.dumps(st, indent=1))
        return 0
    try:
        d = os.path.dirname(a.state)
        if d:
            os.makedirs(d, exist_ok=True)
        tmp = a.state + ".partial"
        with open(tmp, "w") as f:
            json.dump(st, f, indent=1)
        os.replace(tmp, a.state)
    except OSError as e:
        print(f"note: could not write {a.state}: {e}", file=sys.stderr)
    c = Couch(conf, timeout=30)
    s, _ = c.req("PUT", f"/{urllib.parse.quote(a.ops_db, safe='')}")
    if s not in (201, 202, 412):
        print(f"cannot create {a.ops_db}: HTTP {s}", file=sys.stderr)
        return 1
    rev = put_replacing(c, a.ops_db, DOC_ID, st)
    if not a.no_history:
        put_replacing(c, a.ops_db, f"{DOC_ID}:{st['updated_at'][:10]}", st)
    print(f"{st['status']}: {'; '.join(st['warnings']) or 'no warnings'} ({a.ops_db}/{DOC_ID} rev {rev.split('-')[0]})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
