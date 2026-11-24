#!/usr/bin/env python3
"""Tests for lnq_couch_backup.py and lnq_health.py.

The retention and warning tests are pure. The round-trip and health-document tests need a LOCAL
throwaway CouchDB (never lnq-chronicle), whose KEY=VALUE conf (COUCH_URL=http://127.0.0.1:...,
COUCHDB_ADMIN_PASSWORD) is given in $LNQ_BACKUP_TEST_CONF. They use their own scratch databases
(lnq-backup-test-<pid>-*) and delete them afterwards.

  LNQ_BACKUP_TEST_CONF=/path/local.conf python3 ops/lnq-backup/test_lnq_backup.py -v
"""
import base64
import datetime
import gzip
import hashlib
import json
import os
import random
import shutil
import sys
import tempfile
import unittest
import urllib.parse

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import lnq_couch_backup as B  # noqa: E402
import lnq_health as H  # noqa: E402

UTC = datetime.timezone.utc
CONF_PATH = os.environ.get("LNQ_BACKUP_TEST_CONF")


def name_at(t, db="lnq"):
    return f"{db}-{t.strftime('%Y%m%dT%H%M%SZ')}.jsonl.gz"


class Retention(unittest.TestCase):
    def test_only_backup_is_kept(self):
        n = name_at(datetime.datetime(2020, 1, 1, tzinfo=UTC))
        self.assertEqual(B.select_keep([n]), {n})
        self.assertEqual(B.select_keep([n], keep_daily=0, keep_monthly=0), {n})

    def test_daily_and_monthly(self):
        t0 = datetime.datetime(2026, 11, 23, 3, 30, tzinfo=UTC)
        names = [name_at(t0 - datetime.timedelta(days=d)) for d in range(400)]           # one per day, 400 days
        names += [name_at(t0 - datetime.timedelta(days=d, hours=1)) for d in range(3)]  # earlier same-day extras on 3 days
        keep = B.select_keep(names)
        days = [name_at(t0 - datetime.timedelta(days=d)) for d in range(14)]
        for n in days:
            self.assertIn(n, keep)
        for d in range(3):                                   # same-day older extras go
            self.assertNotIn(name_at(t0 - datetime.timedelta(days=d, hours=1)), keep)
        months = {}
        for n in names:
            t = B.parse_stamp(B.NAME_RE.match(n).group("ts"))
            months.setdefault((t.year, t.month), []).append((t, n))
        recent = sorted(months, reverse=True)[:12]
        for m in recent:
            self.assertIn(max(months[m])[1], keep)          # the newest of each of the 12 recent months
        old = [n for m in months if m not in recent for _, n in months[m]]
        self.assertTrue(old and not (set(old) & keep))      # nothing older than 12 months
        self.assertLessEqual(len(keep), 14 + 12)

    def test_foreign_names_ignored(self):
        t = datetime.datetime(2026, 1, 1, tzinfo=UTC)
        keep = B.select_keep([name_at(t), "notes.txt", "lnq-garbage.jsonl.gz", ".lnq-x.partial", "latest.json"])
        self.assertEqual(keep, {name_at(t)})

    def test_prune_deletes_only_parsed_unkept(self):
        d = tempfile.mkdtemp()
        try:
            t0 = datetime.datetime(2026, 11, 23, tzinfo=UTC)
            names = [name_at(t0 - datetime.timedelta(days=k), "lnq-dev") for k in range(40)]
            for n in names + ["latest.json", "README", name_at(t0, "lnq")]:        # another db's name, unrelated files
                open(os.path.join(d, n), "w").close()
            gone = B.prune(d, "lnq-dev", 14, 12)
            left = set(os.listdir(d))
            self.assertEqual(set(gone) & left, set())
            self.assertTrue({"latest.json", "README", name_at(t0, "lnq")} <= left)
            self.assertIn(names[0], left)
            self.assertEqual(len([n for n in left if n.startswith("lnq-dev-")]), len(B.select_keep(names)))
        finally:
            shutil.rmtree(d)


class Warnings(unittest.TestCase):
    def base(self):
        return {"disk": {"root": {"free_gb": 5.0, "free_pct": 26.0}, "backup_dest": {"free_gb": 250.0, "free_pct": 25.0}},
                "backups": {"lnq": {"ok": True, "age_h": 3.0}}, "reboot": {"required": False},
                "updates": {"count": 3, "security": 1}, "services": {"couchdb": True, "lnq_auth": True}}

    def test_quiet(self):
        self.assertEqual(H.warnings(self.base()), [])

    def test_each(self):
        cases = [
            (lambda s: s["disk"]["root"].update(free_pct=9.0, free_gb=1.7), "root disk low"),
            (lambda s: s["disk"]["root"].update(free_pct=40.0, free_gb=1.5), "root disk low"),
            (lambda s: s["disk"].update(backup_dest={"error": "No such file"}), "backup destination unavailable"),
            (lambda s: s["backups"].update(lnq={"ok": True, "age_h": 40.0}), "40 h old"),
            (lambda s: s["backups"].update(lnq={"missing": True}), "no backup of lnq"),
            (lambda s: s["backups"].update(lnq={"ok": False, "age_h": 1}), "failed"),
            (lambda s: s.update(reboot={"required": True}), "reboot required"),
            (lambda s: s.update(updates={"count": 70, "security": 12}), "70 pending updates (12 security)"),
            (lambda s: s["services"].update(couchdb=False), "CouchDB not answering"),
            (lambda s: s["services"].update(lnq_auth=False), "lnq-auth not answering"),
        ]
        for mutate, text in cases:
            s = self.base()
            mutate(s)
            w = H.warnings(s)
            self.assertTrue(any(text in x for x in w), (text, w))
        s = self.base()
        s["updates"] = None                                   # no apt (macOS): no warning
        s["services"]["lnq_auth"] = None                      # check disabled
        self.assertEqual(H.warnings(s), [])


@unittest.skipUnless(CONF_PATH, "set LNQ_BACKUP_TEST_CONF to a LOCAL CouchDB conf")
class RoundTrip(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.conf = B.load_conf(CONF_PATH)
        u = cls.conf["COUCH_URL"]
        if not (u.startswith("http://127.0.0.1:") or u.startswith("http://localhost:")):
            raise unittest.SkipTest(f"refusing a non-local CouchDB: {u}")
        cls.c = B.Couch(cls.conf)
        p = f"lnq-backup-test-{os.getpid()}"
        cls.src, cls.dst, cls.ops = f"{p}-src", f"{p}-dst", f"{p}-ops"
        cls.tmp = tempfile.mkdtemp()
        for db in (cls.src, cls.dst, cls.ops):
            cls.c.req("DELETE", f"/{db}")
        s, _ = cls.c.req("PUT", f"/{cls.src}")
        assert s in (201, 202), s
        cls.make_docs()

    @classmethod
    def tearDownClass(cls):
        for db in (cls.src, cls.dst, cls.ops, cls.src + "-merge"):
            cls.c.req("DELETE", f"/{db}")
        shutil.rmtree(cls.tmp, ignore_errors=True)

    @classmethod
    def put(cls, db, doc):
        s, r = cls.c.req("PUT", f"/{db}/{urllib.parse.quote(doc['_id'], safe='')}", doc)
        assert s in (201, 202), (s, r, doc["_id"])
        return r["rev"]

    @classmethod
    def make_docs(cls):
        rnd = random.Random(7)
        # a "legacy" doc without a type, written BEFORE the validator below exists
        cls.put(cls.src, {"_id": "legacy-untyped", "note": "predates the validator"})
        for i in range(57):                                   # > several pages at --page 10
            cls.put(cls.src, {"_id": f"annotation:lnqweb.abcd1234.MED_LYMPH_{i:03d}.v001", "type": "Annotation", "version": 1,
                              "predecessor": None, "case_id": f"MED_LYMPH_{i:03d}", "status": "in_progress",
                              "notes": "large conglomerate — real (Tagwa)", "ml": 12.5 + i})
        for i in range(6):                                    # Blobs with binary attachments, every byte value
            data = bytes(range(256)) + bytes(rnd.getrandbits(8) for _ in range(30000 + i * 1000))
            sha = hashlib.sha256(data).hexdigest()
            cls.put(cls.src, {"_id": f"blob:{sha}", "type": "Blob", "version": 1, "predecessor": None, "sha256": sha,
                              "size": len(data), "_attachments": {f"x{i}.seg.nrrd": {
                                  "content_type": "application/octet-stream", "data": base64.b64encode(data).decode()}}})
        # a doc with history (2 revisions)
        r1 = cls.put(cls.src, {"_id": "blob:history", "type": "Blob", "locations": []})
        cls.put(cls.src, {"_id": "blob:history", "_rev": r1, "type": "Blob", "locations": [{"kind": "https", "value": "x"}]})
        cls.put(cls.src, {"_id": "_design/lnq", "validate_doc_update":
                          "function(n,o,u){ if(!n._deleted && !n.type && n._id.indexOf('_design/')!==0) throw({forbidden:'type required'}); }"})

    def all_docs(self, db):
        out = {}
        for d in B.iter_docs(self.c, db, page=7):
            atts = {}
            for k, a in (d.pop("_attachments", None) or {}).items():
                atts[k] = (a.get("digest"), a.get("content_type"), hashlib.sha256(base64.b64decode(a["data"])).hexdigest())
            d.pop("_conflicts", None)
            out[d["_id"]] = (d, atts)
        return out

    def test_1_roundtrip(self):
        r = B.backup_db(self.c, self.src, self.tmp, page=10)
        self.assertTrue(r["ok"], r)
        self.assertEqual(r["rows"], 57 + 6 + 3)
        self.assertTrue(os.path.basename(r["file"]).startswith(self.src + "-"))
        self.assertFalse([n for n in os.listdir(os.path.join(self.tmp, self.src)) if n.endswith(".partial")])
        with open(os.path.join(self.tmp, self.src, "latest.json")) as f:
            latest = json.load(f)
        self.assertTrue(latest["ok"] and latest["rows"] == r["rows"])
        h, docs, f = B.read_backup(r["file"])
        self.assertEqual((h["db"], h["doc_count"], f["rows"], len(docs)), (self.src, r["rows"], r["rows"], r["rows"]))
        res = B.restore(self.c, r["file"], self.dst)
        self.assertEqual(res["errors"], [])
        self.assertEqual(res["doc_count"], r["rows"])
        a, b = self.all_docs(self.src), self.all_docs(self.dst)
        self.assertEqual(set(a), set(b))
        for k in a:
            self.assertEqual(a[k], b[k], k)                     # same _rev, body and attachment bytes/digests
        self.assertTrue(a["blob:history"][0]["_rev"].startswith("2-"))
        s, i = self.c.req("GET", f"/{self.dst}/legacy-untyped")
        self.assertEqual(s, 200)                                # design doc went in last
        # the validator is live in the restored db
        s, _ = self.c.req("PUT", f"/{self.dst}/another-untyped", {"x": 1})
        self.assertEqual(s, 403)

    def test_2_restore_guards(self):
        r = B.backup_db(self.c, self.src, self.tmp, page=50)
        with self.assertRaises(SystemExit):
            B.restore(self.c, r["file"], "lnq")                 # production needs the explicit flag (refused before any I/O)
        with self.assertRaises(SystemExit):
            B.restore(self.c, r["file"], self.src)              # non-empty target needs --yes-merge
        res = B.restore(self.c, r["file"], self.src, yes_merge=True)
        self.assertEqual(res["errors"], [])                     # same revisions: a no-op merge

    def test_3_truncated_file_refused(self):
        r = B.backup_db(self.c, self.src, self.tmp, page=50)
        with gzip.open(r["file"], "rt") as f:
            lines = f.readlines()
        bad = os.path.join(self.tmp, "truncated.jsonl.gz")
        with gzip.open(bad, "wt") as f:
            f.writelines(lines[:-1])
        with self.assertRaises(ValueError):
            B.read_backup(bad)
        self.assertEqual(B.main(["--verify", r["file"]]), 0)

    def test_4_missing_db_skipped(self):
        self.assertIsNone(B.backup_db(self.c, "lnq-backup-test-does-not-exist", self.tmp))

    def test_5_cli_backup_and_prune(self):
        conf = os.path.join(self.tmp, "c.conf")
        with open(conf, "w") as f:
            f.write(f"COUCH_URL={self.conf['COUCH_URL']}\nCOUCHDB_ADMIN_PASSWORD={self.conf['COUCHDB_ADMIN_PASSWORD']}\n")
        dest = os.path.join(self.tmp, "cli")
        os.makedirs(os.path.join(dest, self.src))
        old = datetime.datetime(2024, 1, 1, tzinfo=UTC)
        for k in range(30):                                     # 30 stale same-month dailies -> most get pruned
            open(os.path.join(dest, self.src, name_at(old + datetime.timedelta(days=k), self.src)), "w").close()
        rc = B.main(["--conf", conf, "--dest", dest, "--db", self.src, "lnq-backup-test-does-not-exist"])
        self.assertEqual(rc, 0)
        left = sorted(n for n in os.listdir(os.path.join(dest, self.src)) if n.endswith(".jsonl.gz"))
        self.assertEqual(len(left), len(B.select_keep(left)))
        self.assertLessEqual(len(left), 14 + 12)

    def test_6_health_doc(self):
        conf = os.path.join(self.tmp, "h.conf")
        with open(conf, "w") as f:
            f.write(f"COUCH_URL={self.conf['COUCH_URL']}\nCOUCHDB_ADMIN_PASSWORD={self.conf['COUCHDB_ADMIN_PASSWORD']}\n")
        B.backup_db(self.c, self.src, self.tmp, page=50)
        args = ["--conf", conf, "--dest", self.tmp, "--db", self.src, "--ops-db", self.ops, "--auth-url", "",
                "--state", os.path.join(self.tmp, "state", "health.json")]
        self.assertEqual(H.main(args), 0)
        s, d1 = self.c.req("GET", f"/{self.ops}/health:chronicle")
        self.assertEqual(s, 200)
        self.assertEqual(d1["kind"], "lnq-health")
        self.assertIn(d1["status"], ("ok", "warn"))
        self.assertFalse(d1["backups"][self.src].get("missing"))
        self.assertLess(d1["backups"][self.src]["age_h"], 1)
        self.assertNotIn("COUCHDB_ADMIN_PASSWORD", json.dumps(d1))
        self.assertNotIn(self.conf["COUCHDB_ADMIN_PASSWORD"], json.dumps(d1))
        self.assertEqual(H.main(args), 0)                       # second run replaces in place
        s, d2 = self.c.req("GET", f"/{self.ops}/health:chronicle")
        self.assertTrue(d2["_rev"].startswith("2-"), d2["_rev"])
        s, hist = self.c.req("GET", f"/{self.ops}/health:chronicle:{d2['updated_at'][:10]}")
        self.assertEqual(s, 200)
        self.assertTrue(os.path.exists(os.path.join(self.tmp, "state", "health.json")))
        # a db that was never backed up is a warning
        self.assertEqual(H.main(args[:5] + [self.src, "never-backed-up"] + args[6:]), 0)
        s, d3 = self.c.req("GET", f"/{self.ops}/health:chronicle")
        self.assertIn("no backup of never-backed-up yet", d3["warnings"])


if __name__ == "__main__":
    unittest.main()
