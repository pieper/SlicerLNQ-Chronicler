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
    into the ModelGeneration.

DRY RUN unless --yes. Prints the bin/trainer.sh commands that start the instances.

Examples:
  bin/plan-training.py --project-id project:<reader mediastinal> --label nih-pieper-med-reader \\
      --annotator pieper --arm reader --experiment nih-reader-2026-12 --yes
  bin/plan-training.py --project-id project:<reader mediastinal> --label nih-pieper-med-modelonly \\
      --same-cases-as trainingjob:<the reader job> --arm model-only --experiment nih-reader-2026-12 \\
      --labels-from-model /media/share/LNQ-data/web-payloads/ct_lymph_nodes/v1 --yes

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
    ap.add_argument("--project-id", required=True)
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

    project = c.get(a.project_id)
    if not project or project.get("type") != "Project":
        sys.exit(f"{a.project_id} is not a Project in {a.db}")
    chain, cur = set(), a.project_id
    while cur and cur not in chain:
        chain.add(cur)
        cur = (c.get(cur) or {}).get("predecessor")

    jobs = [j for j in c.by_prefix("trainingjob:") if j.get("type") == "TrainingJob"]
    if a.same_cases_as:
        # a job id, or a label (every job of a label has the same frozen list)
        src = next((j for j in jobs if a.same_cases_as in (j["_id"], j.get("label"))), None)
        if not src:
            sys.exit(f"no TrainingJob with id or label {a.same_cases_as}")
        if src.get("project_id") != a.project_id:
            sys.exit(f"refusing: {src['_id']} ({src.get('label')}) belongs to {src.get('project_id')}, not {a.project_id}")
        ids = list(src["training_annotation_ids"])
        anns = {d["_id"]: d for d in c.by_prefix("annotation:") if d["_id"] in set(ids)}
        heads = [anns[i] for i in ids if i in anns]
        if len(heads) != len(ids):
            sys.exit(f"{len(ids) - len(heads)} of {a.same_cases_as}'s annotations are missing")
    else:
        anns = [d for d in c.by_prefix("annotation:") if d.get("type") == "Annotation" and d.get("project_id") in chain]
        if a.annotator:
            anns = [d for d in anns if d.get("created_by") == a.annotator]
        anns.sort(key=lambda d: (d.get("case_id") or "", d.get("version") or 0))
        head = {}
        for d in anns:
            head[d["case_id"]] = d
        heads, old_web = [], 0
        for d in head.values():
            if d.get("status") != a.status:
                continue
            if d["_id"].startswith("annotation:lnqweb.") and (d.get("review") or {}).get("schema") != 2:
                old_web += 1
                continue
            heads.append(d)
        heads.sort(key=lambda d: d.get("created_at") or "")       # the order the reader completed them
        if a.max_cases:
            heads = heads[:a.max_cases]
        ids = [d["_id"] for d in heads]
        if old_web:
            print(f"  ({old_web} web head(s) from the earlier tool skipped)")
    if not ids:
        sys.exit(f"no {a.status} annotations in {a.project_id}'s chain{' by ' + a.annotator if a.annotator else ''}")

    base_ws = project.get("training_workspace")
    workspace = a.workspace or (f"{base_ws.rstrip('/')}/{a.label}" if base_ws else None)
    if not workspace:
        sys.exit("the project has no training_workspace; pass --workspace")
    clash = [j["_id"] for j in jobs if (j.get("config") or {}).get("training_workspace") == workspace]
    if clash:
        sys.exit(f"refusing: workspace {workspace} is already used by {clash[:3]}; choose another --label")
    if any(j.get("label") == a.label for j in jobs):
        sys.exit(f"refusing: a TrainingJob labelled {a.label!r} exists already")

    label_source = {"kind": "annotations"}
    if a.labels_from_model:
        bit = a.bit if a.bit is not None else ANATOMY_BIT.get(project.get("anatomy") or "")
        if bit is None:
            sys.exit("--labels-from-model needs --bit (the project has no anatomy)")
        label_source = {"kind": "model-seg0", "payloads": a.labels_from_model, "bit": bit,
                        "model": project.get("model")}
    task = "LNQ" + re.sub(r"[^A-Za-z0-9]", "", a.label.title())[:40]
    stamp = now()
    cases = sorted(d["case_id"] for d in heads)
    by = sorted({d.get("created_by") for d in heads})
    print(f"{'WRITING' if a.yes else 'DRY RUN (nothing written)'}: {a.db} on {c.base}")
    print(f"  project   {project['name']!r} ({a.project_id})")
    print(f"  cases     {len(ids)} {a.status} annotation(s) by {', '.join(map(str, by))}: {', '.join(cases[:6])}{' ...' if len(cases) > 6 else ''}")
    print(f"  labels    {label_source}")
    print(f"  workspace {workspace}   (Dataset001_{task})")
    print(f"  folds     {folds}, {a.epochs} epochs, {a.planner} / {a.plans} / 3d_fullres")
    docs = []
    for fold in folds:
        docs.append({
            "_id": f"trainingjob:{uuid.uuid4()}", "type": "TrainingJob", "name": f"{a.label} / fold {fold}",
            "created_at": stamp, "created_by": a.by, "version": 1, "predecessor": None,
            "project_id": a.project_id, "label": a.label, "training_annotation_ids": ids,
            "config": {"framework": "nnUNetv2", "planner": a.planner, "plans_identifier": a.plans,
                       "config_name": "3d_fullres", "fold": fold, "dataset_id": 1, "task_name": task,
                       "total_epochs": a.epochs, "training_workspace": workspace, "label_source": label_source,
                       "experiment": a.experiment, "arm": a.arm,
                       "planned_by": "SlicerLNQ-Chronicler bin/plan-training.py"},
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
