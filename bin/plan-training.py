#!/usr/bin/env python3
"""Plan an nnU-Net training run as TrainingJob docs, with the bookkeeping an experiment needs.

LNQ Studio's "Plan training" button makes five folds on dataset 1 in the project's workspace. This
is the command-line version for experiments (first use: the NIH reader study, 2026-12-25):

  * the case list is FROZEN in the jobs (training_annotation_ids) and the trainer runner exports
    exactly that list, so every fold trains on the same cases however much the reader saves meanwhile;
  * every job group gets a workspace of its own, <project training_workspace>/<label> (nnUNet_raw,
    preprocessed, results), so no run ever reuses another run's preprocessed data or dataset id;
  * --same-cases-as JOB copies another job's frozen list: the "model only, no review" control
    (--labels-from-model) then trains on exactly the reader's cases;
  * --max-cases N takes the first N cases the reader completed (by save time), for a learning curve;
  * config.experiment / config.arm name the experiment and arm, and the runner copies the job id
    into the ModelGeneration;
  * --project-id given once per anatomy plans ONE multi-class model (2026-12-26): label k is the
    k-th anatomy in axillary, mediastinal, abdominopelvic, inguinal order (config.classes), and a
    case counts only when every anatomy's head is approved (for a reader: all four tabs marked
    complete). The job is filed under the first --project-id.

DRY RUN unless --yes. Prints the bin/trainer.sh commands that start the instances.

Examples:
  bin/plan-training.py --project-id project:<reader mediastinal> --label nih-pieper-med-reader \\
      --annotator pieper --arm reader --experiment nih-reader-2026-12 --yes
  bin/plan-training.py --project-id project:<reader mediastinal> --label nih-pieper-med-modelonly \\
      --same-cases-as trainingjob:<the reader job> --arm model-only --experiment nih-reader-2026-12 \\
      --labels-from-model /media/share/LNQ-data/web-payloads/ct_lymph_nodes/v1 --yes

  bin/plan-training.py --project-id project:<reader mediastinal> --project-id project:<reader axillary> \\
      --project-id project:<reader abdominopelvic> --project-id project:<reader inguinal> \\
      --label nih-pieper-4class-reader-n20 --annotator pieper --max-cases 20 --arm reader --yes

Reads chronicle.conf (COUCH_URL overrides https://DOMAIN_NAME).
"""
import argparse, base64, datetime, json, os, re, sys, urllib.error, urllib.parse, urllib.request, uuid

HERE = os.path.dirname(os.path.abspath(__file__))
ANATOMY_BIT = {"axillary": 0, "mediastinal": 1, "abdominopelvic": 2, "inguinal": 3}


def load_conf(path):
    conf = {}
    with open(path) as f:
        for line in f:
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                conf[k.strip()] = v.strip().strip('"').strip("'")
    return conf


class Couch:
    def __init__(self, conf, db):
        self.base = conf.get("COUCH_URL", "").rstrip("/") or f"https://{conf['DOMAIN_NAME']}"
        self.db = db
        tok = base64.b64encode(f"admin:{conf['COUCHDB_ADMIN_PASSWORD']}".encode()).decode()
        self.h = {"Authorization": "Basic " + tok, "Content-Type": "application/json; charset=utf-8"}

    def req(self, method, path, body=None):
        data = json.dumps(body, ensure_ascii=False).encode() if body is not None else None
        r = urllib.request.Request(f"{self.base}/{self.db}{path}", data=data, method=method, headers=self.h)
        try:
            with urllib.request.urlopen(r, timeout=60) as resp:
                return resp.status, json.load(resp)
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read() or b"{}")

    def get(self, docid):
        s, d = self.req("GET", "/" + urllib.parse.quote(docid, safe=""))
        return d if s == 200 else None

    def by_prefix(self, p):
        q = urllib.parse.urlencode({"include_docs": "true", "startkey": json.dumps(p), "endkey": json.dumps(p + "￰")})
        s, d = self.req("GET", f"/_all_docs?{q}")
        return [r["doc"] for r in d.get("rows", []) if r.get("doc")]


def now():
    return datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--project-id", required=True, action="append",
                    help="the project; give it once per anatomy for one multi-class model")
    ap.add_argument("--label", required=True, help="names the run, its ModelGeneration and its workspace (letters, digits, -)")
    ap.add_argument("--folds", default="all", help='"all" (one model on every case; default) or e.g. 0,1,2,3,4')
    ap.add_argument("--annotator", help="only heads created by this user")
    ap.add_argument("--status", default="approved")
    ap.add_argument("--same-cases-as", metavar="JOB_OR_LABEL",
                    help="freeze exactly this job's training_annotation_ids (a trainingjob: id, or a run label)")
    ap.add_argument("--max-cases", type=int, help="the first N cases completed (by save time)")
    ap.add_argument("--labels-from-model", metavar="PAYLOADS_DIR",
                    help="model-only control: labels are bit --bit of <dir>/<case>/seg0.nrrd (path on the trainer)")
    ap.add_argument("--bit", type=int, help="with --labels-from-model (default: the project's anatomy)")
    ap.add_argument("--experiment", help="experiment name, recorded in config.experiment")
    ap.add_argument("--arm", help="experiment arm, recorded in config.arm (e.g. reader, model-only)")
    ap.add_argument("--workspace", help="default: <project training_workspace>/<label>")
    ap.add_argument("--epochs", type=int, default=1000)
    ap.add_argument("--planner", default="nnUNetPlannerResEncM")
    ap.add_argument("--plans", default="nnUNetResEncUNetMPlans")
    ap.add_argument("--by", default="pieper", help="created_by of the jobs")
    ap.add_argument("--db", default="lnq")
    ap.add_argument("--conf", default=os.environ.get("CHRONICLE_CONF", os.path.join(HERE, "..", "chronicle.conf")))
    ap.add_argument("--yes", action="store_true", help="write the TrainingJob docs (otherwise a dry run)")
    a = ap.parse_args()
    if not re.match(r"^[A-Za-z0-9][A-Za-z0-9-]{0,60}$", a.label):
        sys.exit("--label: letters, digits and - only")
    folds = ["all"] if a.folds == "all" else [int(x) for x in a.folds.split(",")]
    c = Couch(load_conf(a.conf), a.db)

    pids = a.project_id
    if len(set(pids)) != len(pids):
        sys.exit("--project-id: the same project twice")
    projects = []
    for pid in pids:
        p = c.get(pid)
        if not p or p.get("type") != "Project":
            sys.exit(f"{pid} is not a Project in {a.db}")
        projects.append(p)
    project, a.project_id = projects[0], pids[0]          # the job is filed under the first
    classes = None
    if len(pids) > 1:
        if a.bit is not None:
            sys.exit("--bit is for a single-class model; a multi-class model uses each project's anatomy")
        bad = [p["_id"] for p in projects if p.get("anatomy") not in ANATOMY_BIT]
        if bad:
            sys.exit(f"{bad[0]} has no anatomy of {list(ANATOMY_BIT)}")
        if len({p["anatomy"] for p in projects}) != len(projects):
            sys.exit("two projects with the same anatomy")
        if len({p.get("cohort_id") for p in projects}) != 1:
            sys.exit("the projects have different cohorts; one multi-class model needs one set of CTs")
        classes = [{"value": k + 1, "anatomy": p["anatomy"], "bit": ANATOMY_BIT[p["anatomy"]], "project_id": p["_id"]}
                   for k, p in enumerate(sorted(projects, key=lambda p: ANATOMY_BIT[p["anatomy"]]))]
    chains = {}
    for pid in pids:
        chain, cur = set(), pid
        while cur and cur not in chain:
            chain.add(cur)
            cur = (c.get(cur) or {}).get("predecessor")
        chains[pid] = chain
    order = [cl["project_id"] for cl in classes] if classes else pids   # class order

    jobs = [j for j in c.by_prefix("trainingjob:") if j.get("type") == "TrainingJob"]
    if a.same_cases_as:
        # a job id, or a label (every job of a label has the same frozen list)
        src = next((j for j in jobs if a.same_cases_as in (j["_id"], j.get("label"))), None)
        if not src:
            sys.exit(f"no TrainingJob with id or label {a.same_cases_as}")
        src_classes = (src.get("config") or {}).get("classes")
        src_pids = sorted(cl["project_id"] for cl in src_classes) if src_classes else [src.get("project_id")]
        if src_pids != sorted(pids):
            sys.exit(f"refusing: {src['_id']} ({src.get('label')}) was planned on {src_pids}, not {sorted(pids)}")
        ids = list(src["training_annotation_ids"])
        anns = {d["_id"]: d for d in c.by_prefix("annotation:") if d["_id"] in set(ids)}
        heads = [anns[i] for i in ids if i in anns]
        if len(heads) != len(ids):
            sys.exit(f"{len(ids) - len(heads)} of {a.same_cases_as}'s annotations are missing")
    else:
        anns = [d for d in c.by_prefix("annotation:") if d.get("type") == "Annotation"]
        if a.annotator:
            anns = [d for d in anns if d.get("created_by") == a.annotator]
        anns.sort(key=lambda d: (d.get("case_id") or "", d.get("version") or 0))
        old_web = set()

        def usable_heads(pid):
            """{case: head} of the project's chain, for heads with --status (v2 web saves only)."""
            head = {}
            for d in anns:
                if d.get("project_id") in chains[pid]:
                    head[d["case_id"]] = d
            out = {}
            for case, d in head.items():
                if d.get("status") != a.status:
                    continue
                if d["_id"].startswith("annotation:lnqweb.") and (d.get("review") or {}).get("schema") != 2:
                    old_web.add(d["_id"])
                    continue
                out[case] = d
            return out
        per = [usable_heads(pid) for pid in order]
        cases_all = set.intersection(*(set(h) for h in per))
        partial = set.union(*(set(h) for h in per)) - cases_all
        # the order the reader completed them: a multi-class case is complete when its last anatomy is
        done = sorted(cases_all, key=lambda case: max(h[case].get("created_at") or "" for h in per))
        if a.max_cases:
            done = done[:a.max_cases]
        heads = [h[case] for case in done for h in per]
        ids = [d["_id"] for d in heads]
        if old_web:
            print(f"  ({len(old_web)} web head(s) from the earlier tool skipped)")
        if classes:
            print(f"  {len(cases_all)} case(s) {a.status} in all {len(per)} anatomies"
                  + (f"; {len(partial)} more in only some, left out: {', '.join(sorted(partial)[:6])}" if partial else ""))
    if not ids:
        sys.exit(f"no {a.status} annotations in {', '.join(pids)}{' by ' + a.annotator if a.annotator else ''}"
                 + (" with every anatomy complete" if classes else ""))

    base_ws = project.get("training_workspace")
    if classes and base_ws:
        base_ws = os.path.dirname(base_ws.rstrip("/")) + "/multiclass"   # beside the per-anatomy workspaces
    workspace = a.workspace or (f"{base_ws.rstrip('/')}/{a.label}" if base_ws else None)
    if not workspace:
        sys.exit("the project has no training_workspace; pass --workspace")
    clash = [j["_id"] for j in jobs if (j.get("config") or {}).get("training_workspace") == workspace]
    if clash:
        sys.exit(f"refusing: workspace {workspace} is already used by {clash[:3]}; choose another --label")
    if any(j.get("label") == a.label for j in jobs):
        sys.exit(f"refusing: a TrainingJob labelled {a.label!r} exists already")

    label_source = {"kind": "annotations"}
    if a.labels_from_model and classes:
        label_source = {"kind": "model-seg0", "payloads": a.labels_from_model,
                        "bits": {cl["anatomy"]: cl["bit"] for cl in classes},
                        "models": {p["anatomy"]: p.get("model") for p in projects}}
    elif a.labels_from_model:
        bit = a.bit if a.bit is not None else ANATOMY_BIT.get(project.get("anatomy") or "")
        if bit is None:
            sys.exit("--labels-from-model needs --bit (the project has no anatomy)")
        label_source = {"kind": "model-seg0", "payloads": a.labels_from_model, "bit": bit,
                        "model": project.get("model")}
    task = "LNQ" + re.sub(r"[^A-Za-z0-9]", "", a.label.title())[:40]
    stamp = now()
    cases = sorted({d["case_id"] for d in heads})
    by = sorted({d.get("created_by") for d in heads})
    print(f"{'WRITING' if a.yes else 'DRY RUN (nothing written)'}: {a.db} on {c.base}")
    print(f"  project   {project['name']!r} ({a.project_id})")
    print(f"  cases     {len(cases)} ({len(ids)} {a.status} annotation(s)) by {', '.join(map(str, by))}: {', '.join(cases[:6])}{' ...' if len(cases) > 6 else ''}")
    if classes:
        print(f"  classes   " + ", ".join(f"{cl['value']} {cl['anatomy']} ({cl['project_id'][:16]})" for cl in classes))
    print(f"  labels    {label_source}")
    print(f"  workspace {workspace}   (Dataset001_{task})")
    print(f"  folds     {folds}, {a.epochs} epochs, {a.planner} / {a.plans} / 3d_fullres")
    docs = []
    for fold in folds:
        cfg = {"framework": "nnUNetv2", "planner": a.planner, "plans_identifier": a.plans,
               "config_name": "3d_fullres", "fold": fold, "dataset_id": 1, "task_name": task,
               "total_epochs": a.epochs, "training_workspace": workspace, "label_source": label_source,
               "experiment": a.experiment, "arm": a.arm,
               "planned_by": "SlicerLNQ-Chronicler bin/plan-training.py"}
        if classes:
            cfg["classes"] = classes
        docs.append({
            "_id": f"trainingjob:{uuid.uuid4()}", "type": "TrainingJob", "name": f"{a.label} / fold {fold}",
            "created_at": stamp, "created_by": a.by, "version": 1, "predecessor": None,
            "project_id": a.project_id, "label": a.label, "training_annotation_ids": ids,
            "config": cfg,
            "status": "pending", "started_at": None, "finished_at": None, "last_heartbeat_at": None,
            "current_epoch": None, "latest_metrics": None, "host": None, "log_ref": None,
            "model_generation_id": None, "notes": ""})
    if not a.yes:
        print("dry run: pass --yes to create " + ", ".join(d["name"] for d in docs))
        return
    for d in docs:
        s, r = c.req("PUT", "/" + urllib.parse.quote(d["_id"], safe=""), d)
        if s not in (201, 202):
            sys.exit(f"PUT {d['_id']} -> {s} {r}")
        print(f"  created {d['_id']}  ({d['name']})")
    print("\nstart one instance per job (from this repo):")
    for i, d in enumerate(docs):
        name = f"lnq-{a.label[:40]}-f{d['config']['fold']}".lower()
        print(f"  bin/trainer.sh create --training-job-id {d['_id']} --name {name}{' --no-fip' if i else ''}")


if __name__ == "__main__":
    main()
