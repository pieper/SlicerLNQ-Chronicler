#!/usr/bin/env python3
"""Create the per-anatomy correction projects that LNQ Annotate (SlicerLNQ/web) writes into.

For each of the four anatomies a NEW project version is created whose predecessor is that
anatomy's current head project, so a training job on the new head inherits every approved
annotation of the earlier rounds through the predecessor chain and adds the new collection's
corrections on top. Later re-annotation rounds repeat this (v+1).

--dev mode (the 2026-11-23 prototype):
  * writes ONLY to the target database (default lnq-dev), never to production `lnq`;
  * copies the four head projects + their protocols from `lnq` (read-only) so chains resolve;
  * creates a DEV cohort + resolution over the given cases and four projects named
    "DEV - ct_lymph_nodes correction - <anatomy>" with pieper as annotator;
  * prints the config.json the web app reads (project ids per anatomy).

--prod mode (Tagwa's round in production `lnq`). DRY RUN unless --yes-write-production:
  * per anatomy: head = the anatomy's current head project in `lnq`;
  * a new Cohort version (predecessor = the head's cohort) whose sources are the head cohort's
    plus IDC ct_lymph_nodes, and a CohortResolution with the head's latest resolved cases plus
    the new cases. bin/export-nnunet-dataset.py takes CT refs from the HEAD project's latest
    resolution, so the earlier rounds' cases must be carried forward or they drop out of training;
  * a new Project version (predecessor = head) "ct_lymph_nodes correction - <anatomy>", members
    admin, the annotator (default idris) and a reviewer (default pieper; web access for pieper
    is view-only, granted by lnq-auth, not by this list);
  * refuses if a "ct_lymph_nodes correction" project already exists (run once per round);
  * --out writes the production config.json for web/build-annotate.ts --prod-config.

--reader USER mode (a reader study on the NIH cases ONLY, e.g. Steve's non-expert reads, 2026-12-25).
DRY RUN unless --yes-write-production:
  * one new version of the NIH cohort ("IDC ct_lymph_nodes mediastinum"; created if absent) whose
    resolution is exactly the given cases, nothing carried forward;
  * four STANDALONE projects (predecessor None) "<study> (<USER>) - <anatomy>", members admin + USER
    as annotator, with `reader_study: {reader, expertise, label}`. Standalone on purpose: a training
    job on one of them exports only these reads (no TIMC/LNQ2023 ground truth through a chain);
  * the protocol is the anatomy's current one, so labels mean the same thing as the main round's;
  * training_workspace = <--workspace-root>/<USER>/<anatomy>: the trainer runner puts this project's
    nnUNet_raw / preprocessed / results there, apart from every other project's;
  * refuses if USER already has projects for that study label;
  * --merge-config FILE adds `readers[USER] = {label, projects}` to that config.json (the web app then
    sends USER's saves to these projects; everyone else keeps the main round's).

Usage:
  bin/deploy-design.sh lnq-dev                      # create db + validator first
  bin/setup-annotate-projects.py --dev --db lnq-dev --cases MED_LYMPH_001 MED_LYMPH_021 ...
  bin/setup-annotate-projects.py --prod --cases-from ~/lnq-data/web-payloads/ct_lymph_nodes/v1/index.json
  bin/setup-annotate-projects.py --prod --cases-from ... --yes-write-production --out annotate-config.prod.json
  bin/setup-annotate-projects.py --reader pieper --cases-from ~/lnq-data/web-payloads/ct_lymph_nodes/v1/index.json \
      [--yes-write-production --merge-config ../SlicerLNQ/web/annotate-config.prod.json]

COUCH_URL in the conf (CHRONICLE_CONF=...) points everything at another CouchDB, e.g. a local
throwaway one for tests.
"""
import argparse, base64, datetime, json, os, sys, urllib.error, urllib.parse, urllib.request, uuid

HERE = os.path.dirname(os.path.abspath(__file__))
ANATOMIES = [  # anatomy -> name of its current head project in production `lnq`
    {"anatomy": "axillary", "model": "axillary-v1", "head_name": "LNQ axillary", "bit": 0},
    {"anatomy": "mediastinal", "model": "mediastinal-v1", "head_name": "LNQ mediastinal", "bit": 1},
    {"anatomy": "abdominopelvic", "model": "abdominopelvic-v1", "head_name": "LNQ abdominopelvic", "bit": 2},
    {"anatomy": "inguinal", "model": "inguinal-v1", "head_name": "Inguinal LN retro1", "bit": 3},
]


def load_conf():
    conf = {}
    with open(os.environ.get("CHRONICLE_CONF", os.path.join(HERE, "..", "chronicle.conf"))) as f:
        for line in f:
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                conf[k.strip()] = v.strip().strip('"').strip("'")
    return conf


class Couch:
    def __init__(self, conf):
        # COUCH_URL (e.g. a local throwaway CouchDB for tests) overrides https://DOMAIN_NAME
        self.base = conf.get("COUCH_URL", "").rstrip("/") or f"https://{conf['DOMAIN_NAME']}"
        tok = base64.b64encode(f"admin:{conf['COUCHDB_ADMIN_PASSWORD']}".encode()).decode()
        self.h = {"Authorization": "Basic " + tok, "Referer": self.base, "Content-Type": "application/json; charset=utf-8"}

    def req(self, method, path, body=None):
        data = json.dumps(body, ensure_ascii=False).encode() if body is not None else None
        r = urllib.request.Request(self.base + path, data=data, method=method, headers=self.h)
        try:
            with urllib.request.urlopen(r, timeout=60) as resp:
                return resp.status, json.load(resp)
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read() or b"{}")

    def get(self, db, docid):
        s, d = self.req("GET", f"/{db}/{urllib.parse.quote(docid, safe='')}")
        return d if s == 200 else None

    def by_prefix(self, db, p):
        q = urllib.parse.urlencode({"include_docs": "true", "startkey": json.dumps(p), "endkey": json.dumps(p + "￰")})
        s, d = self.req("GET", f"/{db}/_all_docs?{q}")
        return [r["doc"] for r in d.get("rows", [])]

    def put_new(self, db, doc):
        s, d = self.req("PUT", f"/{db}/{urllib.parse.quote(doc['_id'], safe='')}", doc)
        if s not in (201, 202, 409):
            raise RuntimeError(f"PUT {doc['_id']} -> {s} {d}")
        return s


def now():
    return datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds")


def heads(projects):
    preds = {p.get("predecessor") for p in projects if p.get("predecessor")}
    return [p for p in projects if p["_id"] not in preds]


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    mode = ap.add_mutually_exclusive_group(required=True)
    mode.add_argument("--dev", action="store_true", help="dev database (default lnq-dev)")
    mode.add_argument("--prod", action="store_true", help="production `lnq` (dry run unless --yes-write-production)")
    mode.add_argument("--reader", metavar="USER", help="a reader study on these cases only, for USER (dry run unless --yes-write-production)")
    ap.add_argument("--study", default="NIH reader study", help="reader: the study label (project names, app header)")
    ap.add_argument("--expertise", default="non-expert", help="reader: recorded on the projects (non-expert | expert)")
    ap.add_argument("--merge-config", help="reader: add readers[USER] to this config.json")
    ap.add_argument("--workspace-root", default="/media/share/LNQ-data/LNQStudio-work/nih-reader-study",
                    help="reader: each project's training_workspace is <root>/<USER>/<anatomy> (nnUNet_raw/preprocessed/results "
                         "of its own, so its training runs never share a dataset id with anyone else's)")
    ap.add_argument("--db", default=None, help="target database (dev: lnq-dev; prod: lnq)")
    ap.add_argument("--source-db", default="lnq")
    ap.add_argument("--user", default="pieper", help="dev: the dev annotator (created_by / member)")
    ap.add_argument("--annotator", default="idris", help="prod: the annotator")
    ap.add_argument("--reviewer", default="pieper", help="prod: listed as reviewer (web access is view-only)")
    ap.add_argument("--cases", nargs="+")
    ap.add_argument("--cases-from", help="payload index.json: every built case")
    ap.add_argument("--ct-root", default="/media/share/LNQ-data/idc/ct_lymph_nodes/nrrd")
    ap.add_argument("--yes-write-production", action="store_true")
    ap.add_argument("--out", help="write config.json here as well as printing it")
    a = ap.parse_args()
    if a.cases_from:
        with open(os.path.expanduser(a.cases_from)) as f:
            a.cases = (a.cases or []) + [x["case_id"] for x in json.load(f)["cases"] if x["case_id"] not in (a.cases or [])]
    if not a.cases:
        sys.exit("give --cases or --cases-from")
    if a.prod:
        return prod_main(a, Couch(load_conf()))
    if a.reader:
        return reader_main(a, Couch(load_conf()))
    a.db = a.db or "lnq-dev"
    if a.db == "lnq":
        sys.exit("refusing: --dev never writes production `lnq`")

    c = Couch(load_conf())
    s, _ = c.req("GET", f"/{a.db}")
    if s != 200:
        sys.exit(f"database {a.db} missing; run bin/deploy-design.sh {a.db} first")

    src_heads = {p["name"]: p for p in heads(c.by_prefix(a.source_db, "project:"))}
    stamp = now()
    cohort = {
        "_id": f"cohort:{uuid.uuid4()}", "type": "Cohort", "version": 1, "predecessor": None,
        "name": "DEV ct_lymph_nodes demo cohort", "created_at": stamp, "created_by": a.user,
        "description": "LNQ Annotate prototype cases (IDC ct_lymph_nodes, NIH masks ignored).",
        "sources": [{"kind": "idc-query", "value": "ct_lymph_nodes", "body_part": "MEDIASTINUM"}],
    }
    res = {
        "_id": f"cohortresolution:{uuid.uuid4()}", "type": "CohortResolution", "version": 1,
        "predecessor": None, "name": f"DEV resolution ({len(a.cases)} cases)", "created_at": stamp,
        "created_by": a.user, "cohort_id": cohort["_id"], "resolved_at": stamp, "resolver": "setup-annotate-projects --dev",
        "cases": [{"case_id": cid, "study_uid": None, "series_uid": None, "patient_id": cid,
                   "ct_ref": {"kind": "local-uri", "value": f"file://{a.ct_root}/{cid}_0000.nrrd"}}
                  for cid in a.cases],
    }
    c.put_new(a.db, cohort)
    c.put_new(a.db, res)

    out = {"db": a.db, "dev": True, "user": a.user, "cohort_id": cohort["_id"], "resolution_id": res["_id"],
           "cases": a.cases, "projects": {}}
    for an in ANATOMIES:
        head = src_heads.get(an["head_name"])
        if not head:
            sys.exit(f"no head project named {an['head_name']!r} in {a.source_db}")
        proto = c.get(a.source_db, head["protocol_id"])
        for d in (head, proto):          # copy so the dev chain resolves inside the dev db
            d = {k: v for k, v in d.items() if k != "_rev"}
            c.put_new(a.db, d)
        proj = {
            "_id": f"project:{uuid.uuid4()}", "type": "Project", "version": int(head["version"]) + 1,
            "predecessor": head["_id"], "name": f"DEV - ct_lymph_nodes correction - {an['anatomy']}",
            "created_at": stamp, "created_by": a.user, "cohort_id": cohort["_id"], "protocol_id": head["protocol_id"],
            "project_kind": "annotation", "anatomy": an["anatomy"], "model": an["model"],
            "members": [{"user": "admin", "role": "admin"}, {"user": a.user, "role": "annotator"},
                        {"user": a.user, "role": "reviewer"}],
        }
        c.put_new(a.db, proj)
        out["projects"][an["anatomy"]] = {"project_id": proj["_id"], "predecessor": head["_id"],
                                          "protocol_id": head["protocol_id"], "model": an["model"], "bit": an["bit"]}
    txt = json.dumps(out, indent=1)
    print(txt)
    if a.out:
        with open(a.out, "w") as f:
            f.write(txt + "\n")


CT_SOURCE = {"kind": "idc-query", "value": "ct_lymph_nodes", "body_part": "MEDIASTINUM"}
ROUND_NAME = "ct_lymph_nodes correction"


def latest_resolution(c, db, cohort_id):
    """The newest CohortResolution of this cohort or, if it has none, of the nearest predecessor
    cohort that has one (a rename-only cohort version, like 'LNQ abdominopelvic cohort' v2, has no
    resolution of its own). Returns (resolution or None, cohort hops back)."""
    q = urllib.parse.urlencode({"include_docs": "true", "startkey": json.dumps("cohortresolution:"),
                                "endkey": json.dumps("cohortresolution:\ufff0")})
    s, d = c.req("GET", f"/{db}/_all_docs?{q}")
    alls = [r["doc"] for r in d.get("rows", [])]
    seen, hops = set(), 0
    while cohort_id and cohort_id not in seen:
        seen.add(cohort_id)
        rs = [r for r in alls if r.get("cohort_id") == cohort_id]
        if rs:
            rs.sort(key=lambda r: (r.get("resolved_at") or r.get("created_at") or ""))
            return rs[-1], hops
        cohort_id = (c.get(db, cohort_id) or {}).get("predecessor")
        hops += 1
    return None, hops


# Early imports from the Mac stored the Mac mount point (/private/tmp/media/share/LNQ-data) instead
# of the canonical /media/share/LNQ-data that every machine maps from.
MAC_MOUNT = "file:///private/tmp/media/share/LNQ-data/"
CANONICAL = "file:///media/share/LNQ-data/"


def canonical_case(case):
    ref = case.get("ct_ref") or {}
    v = ref.get("value") or ""
    if ref.get("kind") == "local-uri" and v.startswith(MAC_MOUNT):
        return dict(case, ct_ref=dict(ref, value=CANONICAL + v[len(MAC_MOUNT):])), True
    return case, False


def canonical_source(src):
    if not isinstance(src, dict) or src.get("kind") != "local-uri":
        return src
    v = src.get("value") or ""
    for mac, canon in ((MAC_MOUNT, CANONICAL), (MAC_MOUNT[len("file://"):], CANONICAL[len("file://"):])):
        if v.startswith(mac):
            return dict(src, value=canon + v[len(mac):])
    return src


def prod_main(a, c):
    db = a.db or "lnq"
    write = a.yes_write_production
    s, _ = c.req("GET", f"/{db}")
    if s != 200:
        sys.exit(f"database {db} missing")
    projects = c.by_prefix(db, "project:")
    if any(p.get("name", "").startswith(ROUND_NAME) for p in projects):
        sys.exit(f"refusing: a '{ROUND_NAME}' project already exists in {db}; this runs once per round")
    src_heads = {p["name"]: p for p in heads(projects)}
    stamp = now()
    new_cases = [{"case_id": cid, "study_uid": None, "series_uid": None, "patient_id": cid,
                  "ct_ref": {"kind": "local-uri", "value": f"file://{a.ct_root}/{cid}_0000.nrrd"}} for cid in a.cases]
    plan, out = [], {"db": db, "dev": False, "cases": a.cases, "projects": {}}
    print(f"{'WRITING' if write else 'DRY RUN (nothing written)'}: {db} on {c.base}, {len(a.cases)} new cases, "
          f"annotator {a.annotator}, reviewer {a.reviewer}")
    for an in ANATOMIES:
        head = src_heads.get(an["head_name"])
        if not head:
            sys.exit(f"no head project named {an['head_name']!r} in {db}")
        hc = c.get(db, head["cohort_id"])
        if not hc:
            sys.exit(f"{head['name']}: cohort {head['cohort_id']} missing")
        hr, hops = latest_resolution(c, db, hc["_id"])
        carried, fixed = [], 0
        for x in (hr or {}).get("cases", []):
            x, f = canonical_case(x)
            carried.append(x)
            fixed += f
        have = {x["case_id"] for x in carried}
        dup = [x["case_id"] for x in new_cases if x["case_id"] in have]
        cases = carried + [x for x in new_cases if x["case_id"] not in have]
        sources = [canonical_source(s) for s in hc["sources"]]
        sources += [] if CT_SOURCE in sources else [CT_SOURCE]
        cohort = {"_id": f"cohort:{uuid.uuid4()}", "type": "Cohort", "version": int(hc["version"]) + 1,
                  "predecessor": hc["_id"], "name": f"{hc['name']} + ct_lymph_nodes", "created_at": stamp,
                  "created_by": "admin", "description": f"{hc.get('description', '').strip()} Plus IDC ct_lymph_nodes "
                  "(LNQ Annotate web corrections; NIH masks ignored).".strip(), "sources": sources}
        res = {"_id": f"cohortresolution:{uuid.uuid4()}", "type": "CohortResolution", "version": 1, "predecessor": None,
               "name": f"{an['anatomy']}: {len(carried)} carried + {len(cases) - len(carried)} ct_lymph_nodes",
               "created_at": stamp, "created_by": "admin", "cohort_id": cohort["_id"], "resolved_at": stamp,
               "resolver": "setup-annotate-projects --prod", "cases": cases}
        proj = {"_id": f"project:{uuid.uuid4()}", "type": "Project", "version": int(head["version"]) + 1,
                "predecessor": head["_id"], "name": f"{ROUND_NAME} - {an['anatomy']}", "created_at": stamp,
                "created_by": "admin", "cohort_id": cohort["_id"], "protocol_id": head["protocol_id"],
                "project_kind": "annotation", "anatomy": an["anatomy"], "model": an["model"],
                "members": [{"user": "admin", "role": "admin"}, {"user": a.annotator, "role": "annotator"},
                            {"user": a.reviewer, "role": "reviewer"}]}
        src = f" (from {hr['_id']}, on the cohort {hops} version(s) back)" if hr and hops else ""
        print(f"  {an['anatomy']:15s} head {head['name']!r} v{head['version']} -> v{proj['version']}; cohort v{hc['version']} -> "
              f"v{cohort['version']}; resolution {len(carried)} carried"
              f"{'' if hr else ' (NO resolution anywhere in the cohort chain)'}"
              f"{src}{f', {fixed} Mac-mount ct paths made canonical' if fixed else ''} + {len(cases) - len(carried)} new"
              f"{f', {len(dup)} already there' if dup else ''}")
        plan.append((cohort, res, proj))
        out["projects"][an["anatomy"]] = {"project_id": proj["_id"], "predecessor": head["_id"],
                                          "protocol_id": head["protocol_id"], "model": an["model"], "bit": an["bit"]}
    if not write:
        print("dry run: pass --yes-write-production to create these 12 documents")
        return
    for cohort, res, proj in plan:
        for d in (cohort, res, proj):
            st = c.put_new(db, d)
            if st not in (201, 202):
                sys.exit(f"PUT {d['_id']} -> {st}")
    txt = json.dumps(out, indent=1)
    print(txt)
    if a.out:
        with open(a.out, "w") as f:
            f.write(txt + "\n")


NIH_COHORT_NAME = "IDC ct_lymph_nodes mediastinum"


def reader_main(a, c):
    db = a.db or "lnq"
    write = a.yes_write_production
    if not __import__("re").match(r"^[a-z][a-z0-9_.-]{0,63}$", a.reader):
        sys.exit(f"bad user name {a.reader!r}")
    s, _ = c.req("GET", f"/{db}")
    if s != 200:
        sys.exit(f"database {db} missing")
    projects = [p for p in c.by_prefix(db, "project:") if p.get("type") == "Project"]
    mine = [p for p in projects if (p.get("reader_study") or {}).get("reader") == a.reader
            and (p.get("reader_study") or {}).get("label") == a.study]
    if mine:
        sys.exit(f"refusing: {a.reader} already has {len(mine)} '{a.study}' project(s) in {db}: {[p['_id'] for p in mine]}")
    stamp = now()
    # the NIH cohort: a new version of the existing one (its v1 was a 1-case pilot), or a fresh one
    cohorts = [d for d in c.by_prefix(db, "cohort:") if d.get("type") == "Cohort" and d.get("name", "").startswith(NIH_COHORT_NAME)]
    preds = {d.get("predecessor") for d in cohorts}
    head = next((d for d in sorted(cohorts, key=lambda d: d.get("version", 0), reverse=True) if d["_id"] not in preds), None)
    cohort = {"_id": f"cohort:{uuid.uuid4()}", "type": "Cohort", "version": int(head["version"]) + 1 if head else 1,
              "predecessor": head["_id"] if head else None, "name": f"{NIH_COHORT_NAME} ({len(a.cases)} cases)",
              "created_at": stamp, "created_by": "admin",
              "description": "NIH CT Lymph Nodes (IDC ct_lymph_nodes), mediastinal CTs, for reader studies on the NIH "
                             "cases only. The NIH masks are ignored.",
              "sources": [CT_SOURCE]}
    res = {"_id": f"cohortresolution:{uuid.uuid4()}", "type": "CohortResolution", "version": 1, "predecessor": None,
           "name": f"{NIH_COHORT_NAME}: {len(a.cases)} cases", "created_at": stamp, "created_by": "admin",
           "cohort_id": cohort["_id"], "resolved_at": stamp, "resolver": f"setup-annotate-projects --reader {a.reader}",
           "cases": [{"case_id": cid, "study_uid": None, "series_uid": None, "patient_id": cid,
                      "ct_ref": {"kind": "local-uri", "value": f"file://{a.ct_root}/{cid}_0000.nrrd"}} for cid in a.cases]}
    print(f"{'WRITING' if write else 'DRY RUN (nothing written)'}: {db} on {c.base}: '{a.study}' for {a.reader} "
          f"({a.expertise}), {len(a.cases)} cases; cohort {head['_id'] + ' v' + str(head['version']) if head else '(new)'} "
          f"-> v{cohort['version']}")
    docs, cfg_projects = [cohort, res], {}
    for an in ANATOMIES:
        # the anatomy's current protocol: from its newest project that names the anatomy, else the old head name
        cands = [p for p in projects if p.get("anatomy") == an["anatomy"] and not p.get("reader_study")] or \
                [p for p in projects if p.get("name") == an["head_name"]]
        if not cands:
            sys.exit(f"no project for {an['anatomy']} in {db} to take the protocol from")
        src = max(cands, key=lambda p: (p.get("version", 0), p.get("created_at", "")))
        proj = {"_id": f"project:{uuid.uuid4()}", "type": "Project", "version": 1, "predecessor": None,
                "name": f"{a.study} ({a.reader}) - {an['anatomy']}", "created_at": stamp, "created_by": "admin",
                "cohort_id": cohort["_id"], "protocol_id": src["protocol_id"], "project_kind": "annotation",
                "anatomy": an["anatomy"], "model": an["model"],
                "description": f"{a.reader}'s {a.expertise} reads of the NIH cases with LNQ Annotate v2 (per-model review "
                               f"of {an['model']}). Standalone: no predecessor, so training sees only these reads.",
                "reader_study": {"reader": a.reader, "expertise": a.expertise, "label": a.study},
                "training_workspace": f"{a.workspace_root}/{a.reader}/{an['anatomy']}",
                "members": [{"user": "admin", "role": "admin"}, {"user": a.reader, "role": "annotator"}]}
        docs.append(proj)
        cfg_projects[an["anatomy"]] = {"project_id": proj["_id"], "predecessor": None,
                                       "protocol_id": src["protocol_id"], "model": an["model"], "bit": an["bit"]}
        print(f"  {an['anatomy']:15s} {proj['_id']}  protocol {src['protocol_id']} (from {src['name']!r})")
    if not write:
        print(f"dry run: pass --yes-write-production to create these {len(docs)} documents")
        return
    for d in docs:
        st = c.put_new(db, d)
        if st not in (201, 202):
            sys.exit(f"PUT {d['_id']} -> {st}")
    entry = {"label": f"{a.study} · {a.reader}", "projects": cfg_projects}
    print(json.dumps({"readers": {a.reader: entry}}, indent=1))
    if a.merge_config:
        with open(a.merge_config) as f:
            cfg = json.load(f)
        if cfg.get("db") != db:
            sys.exit(f"{a.merge_config} is for db {cfg.get('db')}, not {db}; not merged")
        cfg.setdefault("readers", {})[a.reader] = entry
        with open(a.merge_config, "w") as f:
            f.write(json.dumps(cfg, indent=1) + "\n")
        print(f"merged readers[{a.reader}] into {a.merge_config}")


if __name__ == "__main__":
    main()
