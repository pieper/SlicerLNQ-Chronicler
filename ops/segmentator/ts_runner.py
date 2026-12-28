#!/opt/lnq/tsenv/bin/python
"""TotalSegmentator over the LNQ Annotate cases, one at a time, from a queue (Steve, 2026-12-28).

For LNQ Annotate's anatomy flags: an axillary finding should never sit by a femur, and a "node" that
is mostly aorta or bowel is suspect. Public data only (the NIH CT Lymph Nodes collection, already on
the LNQ-data share). Runs on a Js2 GPU instance as the lnq-segmentator systemd unit.

Per case (a case whose done.json exists only gets the EXTRA tasks it lacks; see below):
  1. the CT NRRD (the grid the app uses) -> NIfTI on local disk
  2. TotalSegmentator 2.18.0: total (117 structures, 1.5 mm, written back on the CT's own grid),
     body, trunk_cavities, and the EXTRA tasks; each --ml. A task that fails is logged and left out.
  3. each output must have the CT's exact grid (size, spacing, origin, direction) or the case fails
  4. derived/totalsegmentator-2.18.0/ct_lymph_nodes/<case>/: <task>.nrrd (uint8 labels), regions.nrrd,
     run.json, done.json
  5. published into the served payload folder web-payloads/ct_lymph_nodes/v1/<case>/:
     anat-total.nrrd, anat-regions.nrrd, anatomy.json (written last, atomically: the app looks for it),
     and web-payloads/ct_lymph_nodes/v1/anatomy-index.json lists the cases that have it.

EXTRA tasks (Steve, 2026-12-28: more of what a node can be mistaken for; all free, Apache-2.0):
abdominal_muscles (pectoralis major, serratus, latissimus: the walls of the axilla; T4-L4 only),
breasts (the axillary tail), pleural_pericard_effusion (pericardial fluid, the recesses). Their labels
are merged into the published anat-total.nrrd at ids from EXTRA_BASE up, only where `total` has none
(labels.nrrd in the derived folder), so the app's probe, Display and overlap notes see them.
A case already done by an earlier version gets just the extra tasks and is published again.

Several runners (systemd units lnq-segmentator, -b, -c) can share the queue: a case is taken with an
O_EXCL lock file (.lock in its derived folder; one older than 30 min is stale) and skipped if busy.

Regions (a coarse grid, about 4 mm): which lymph-node group a place belongs to, by rules over the
structures. Version 1, to be tuned against the flag report:
  mediastinal     trunk_cavities' mediastinum, dilated 5 mm
  abdominopelvic  its abdominal and pelvic cavities, dilated 5 mm
  inguinal        within 50 mm of a femur, no higher than 30 mm above the femoral heads, not abdominopelvic
  axillary        within 60 mm of a humerus or scapula, outside the chest (lungs + 10 mm, the thoracic
                  cavity, the pericardium, the mediastinum), not one of the above
  (trunk_cavities' labels: abdominal_cavity, which takes in the pelvis, thoracic_cavity, pericardium, mediastinum)
  (first match wins in that order; inside the body only)

  ts_runner.py QUEUE_FILE            (one case id per line, processed in order)
  ts_runner.py --merge-check CASE    (no TotalSegmentator: the merged labels of a done case, counted)
"""
import hashlib, json, os, shutil, subprocess, sys, tempfile, time, traceback
import numpy as np
import SimpleITK as sitk

TS_VERSION = "2.18.0"
SHARE = "/media/share/LNQ-data"
CT_DIR = f"{SHARE}/idc/ct_lymph_nodes/nrrd"
OUT = f"{SHARE}/derived/totalsegmentator-{TS_VERSION}/ct_lymph_nodes"
PAY = f"{SHARE}/web-payloads/ct_lymph_nodes/v1"
WORK = "/opt/lnq/work"
TASKS = ["total", "body", "trunk_cavities"]          # the regions need these
EXTRA = ["abdominal_muscles", "breasts", "pleural_pericard_effusion"]
EXTRA_SKIP = {"lung_pleural"}                      # the lungs are in total already
EXTRA_BASE = 120
REGIONS = {1: "axillary", 2: "mediastinal", 3: "abdominopelvic", 4: "inguinal"}
COARSE_MM = 4.0


def log(**kw):
    kw["t"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    line = json.dumps(kw)
    print(line, flush=True)
    with open(f"{OUT}/runner.log.jsonl", "a") as f:
        f.write(line + "\n")


def sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for b in iter(lambda: f.read(1 << 20), b""):
            h.update(b)
    return h.hexdigest()


def class_map(task):
    from totalsegmentator.map_to_binary import class_map as cm
    return {int(k): v for k, v in cm[task].items()}


def same_grid(a, b):
    return (a.GetSize() == b.GetSize() and np.allclose(a.GetSpacing(), b.GetSpacing(), atol=1e-4)
            and np.allclose(a.GetOrigin(), b.GetOrigin(), atol=1e-3) and np.allclose(a.GetDirection(), b.GetDirection(), atol=1e-5))


def category(name):
    """What a structure is, for the app's overlap flag (a lymph node is none of these)."""
    n = name
    if any(k in n for k in ("vertebrae", "rib_", "sternum", "costal_cartilages", "clavicula", "scapula", "humerus", "femur", "hip_", "sacrum", "skull")):
        return "bone"
    if n == "heart" or "atrial_appendage" in n:
        return "heart"
    if any(k in n for k in ("aorta", "vena_cava", "artery", "vein", "vena_", "portal", "brachiocephalic", "subclavian", "carotid", "pulmonary")):
        return "vessel"
    if any(k in n for k in ("liver", "spleen", "kidney", "pancreas", "adrenal", "gallbladder", "thyroid", "prostate", "urinary_bladder")):
        return "organ"
    if any(k in n for k in ("esophagus", "stomach", "duodenum", "small_bowel", "colon")):
        return "gut"
    if any(k in n for k in ("gluteus", "iliopsoas", "autochthon", "pectoralis", "rectus_abdominis", "serratus", "latissimus",
                            "trapezius", "oblique", "erector_spinae", "transversospinalis", "psoas", "quadratus_lumborum")):
        return "muscle"
    if "breast" in n:
        return "breast"
    if "effusion" in n:
        return "fluid"
    if "lung" in n:
        return "lung"
    if "trachea" in n:
        return "airway"
    if any(k in n for k in ("brain", "spinal_cord")):
        return "nervous"
    return "other"


def coarse_grid(ct):
    """An integer-factor coarse grid over the CT (about COARSE_MM), voxel centres at the block centres."""
    sp = np.array(ct.GetSpacing()); f = np.maximum(1, np.round(COARSE_MM / sp)).astype(int)
    size = [int(np.ceil(s / k)) for s, k in zip(ct.GetSize(), f)]
    D = np.array(ct.GetDirection()).reshape(3, 3)
    origin = np.array(ct.GetOrigin()) + D @ ((f - 1) / 2 * sp)
    ref = sitk.Image(size, sitk.sitkUInt8)
    ref.SetSpacing(tuple(float(x) for x in f * sp)); ref.SetOrigin(tuple(float(x) for x in origin)); ref.SetDirection(ct.GetDirection())
    return ref, [int(x) for x in f]


def regions(ct, labs, names):
    """The region map on the coarse grid (see the module docstring)."""
    ref, f = coarse_grid(ct)
    down = {t: sitk.GetArrayFromImage(sitk.Resample(img, ref, sitk.Transform(), sitk.sitkNearestNeighbor, 0, sitk.sitkUInt8))
            for t, img in labs.items()}
    def m(task, *keys, exact=False):
        if task not in down: return None
        ids = [i for i, n in names[task].items() if (n in keys if exact else any(k in n for k in keys))]
        return np.isin(down[task], ids) if ids else None
    def dist(mask):
        if mask is None or not mask.any(): return None
        im = sitk.GetImageFromArray(mask.astype(np.uint8)); im.CopyInformation(ref)
        return sitk.GetArrayFromImage(sitk.SignedMaurerDistanceMap(im, insideIsPositive=False, squaredDistance=False, useImageSpacing=True))
    def dil(mask, mm):
        d = dist(mask)
        return None if d is None else d <= mm
    shape = sitk.GetArrayFromImage(ref).shape
    body = m("body", "body", exact=False)
    if body is None:
        body = sitk.GetArrayFromImage(sitk.Resample(ct, ref, sitk.Transform(), sitk.sitkLinear, -1024)) > -500
    R = np.zeros(shape, np.uint8)
    used = {}
    med = dil(m("trunk_cavities", "mediastin"), 5)
    abd = m("trunk_cavities", "abdom", "pelvi")
    abd = dil(abd, 5)
    if med is not None: R[(R == 0) & med & body] = 2; used["mediastinal"] = int((R == 2).sum())
    if abd is not None: R[(R == 0) & abd & body] = 3; used["abdominopelvic"] = int((R == 3).sum())
    femur = m("total", "femur")
    dfem = dist(femur)
    if dfem is not None:
        zs = sitk.GetArrayFromImage(ref).shape[0]
        # physical z (superior +) of each coarse slice, and the top of the femurs
        zc = np.array([ref.TransformIndexToPhysicalPoint((0, 0, k))[2] for k in range(zs)])
        ztop = zc[np.nonzero(femur.any(axis=(1, 2)))[0]].max()
        below = (zc <= ztop + 30)[:, None, None]
        ing = (dfem <= 50) & below & body
        if abd is not None: ing &= ~abd
        R[(R == 0) & ing] = 4; used["inguinal"] = int((R == 4).sum())
    arm = m("total", "humerus", "scapula")
    darm = dist(arm)
    if darm is not None:
        chest = dil(m("total", "lung_"), 10)
        if chest is None: chest = np.zeros(shape, bool)
        if med is not None: chest |= med
        tc = m("trunk_cavities", "thoracic_cavity", "pericardium")
        if tc is not None: chest |= tc
        ax = (darm <= 60) & body & ~chest
        R[(R == 0) & ax] = 1; used["axillary"] = int((R == 1).sum())
    out = sitk.GetImageFromArray(R); out.CopyInformation(ref)
    return out, f, used


def write_nrrd(img, path):
    tmp = path + ".tmp.nrrd"
    sitk.WriteImage(img, tmp, True)
    os.replace(tmp, path)
    os.chmod(path, 0o644)


def extra_ids():
    """(task, structure) -> its id in the merged labels: EXTRA_BASE up, in a fixed order."""
    out, nid = {}, EXTRA_BASE
    for task in EXTRA:
        for k, v in sorted(class_map(task).items()):
            if v in EXTRA_SKIP: continue
            out[(task, v)] = nid; nid += 1
    return out


def merged_labels(od, run):
    """total, plus the extra tasks' structures where total has none: (image, {id: name}, extra tasks used)."""
    tot = sitk.ReadImage(f"{od}/total.nrrd")
    L = sitk.GetArrayFromImage(tot)
    names = {int(k): v for k, v in run["labels"]["total"].items()}
    ids, used = extra_ids(), []
    for task in EXTRA:
        if task not in run["tasks_ok"] or not os.path.exists(f"{od}/{task}.nrrd"): continue
        lut = np.zeros(256, np.uint8)
        for k, v in run["labels"][task].items():
            if (task, v) in ids: lut[int(k)] = ids[(task, v)]; names[ids[(task, v)]] = v
        E = lut[sitk.GetArrayFromImage(sitk.ReadImage(f"{od}/{task}.nrrd"))]
        L = np.where(L == 0, E, L)
        used.append(task)
    out = sitk.GetImageFromArray(L); out.CopyInformation(tot)
    return out, names, used


def publish(case, run):
    d = f"{PAY}/{case}"
    if not os.path.isdir(d):
        log(case=case, event="no-payload-folder"); return False
    lab, names, used = merged_labels(f"{OUT}/{case}", run)
    write_nrrd(lab, f"{OUT}/{case}/labels.nrrd")
    shutil.copyfile(f"{OUT}/{case}/labels.nrrd", f"{d}/anat-total.nrrd.tmp"); os.replace(f"{d}/anat-total.nrrd.tmp", f"{d}/anat-total.nrrd")
    shutil.copyfile(f"{OUT}/{case}/regions.nrrd", f"{d}/anat-regions.nrrd.tmp"); os.replace(f"{d}/anat-regions.nrrd.tmp", f"{d}/anat-regions.nrrd")
    for p in ("anat-total.nrrd", "anat-regions.nrrd"): os.chmod(f"{d}/{p}", 0o644)
    doc = {
        "schema": 1, "case_id": case, "tool": "TotalSegmentator", "version": TS_VERSION, "license": "Apache-2.0 (code and weights)",
        "created_at": run["finished_at"], "tasks": run["tasks_ok"],
        "labels": {"file": "anat-total.nrrd", "sha256": sha256(f"{d}/anat-total.nrrd"), "task": "total", "extra_tasks": used,
                   "names": {str(k): v for k, v in names.items()}, "categories": {str(k): category(v) for k, v in names.items()}},
        "regions": {"file": "anat-regions.nrrd", "sha256": sha256(f"{d}/anat-regions.nrrd"), "factor": run["region_factor"],
                    "names": {str(k): v for k, v in REGIONS.items()}, "rules": "v1", "voxels": run["region_voxels"]},
        "resolution": "TotalSegmentator infers at 1.5 mm; labels written on the CT's own grid",
    }
    tmp = f"{d}/anatomy.json.tmp"
    with open(tmp, "w") as f: json.dump(doc, f)
    os.replace(tmp, f"{d}/anatomy.json"); os.chmod(f"{d}/anatomy.json", 0o644)
    index()
    return True


def index():
    have = sorted(c for c in os.listdir(PAY) if os.path.exists(f"{PAY}/{c}/anatomy.json"))
    tmp = f"{PAY}/anatomy-index.json.tmp"
    with open(tmp, "w") as f: json.dump({"tool": "TotalSegmentator", "version": TS_VERSION, "cases": have,
                                         "updated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}, f)
    os.replace(tmp, f"{PAY}/anatomy-index.json"); os.chmod(f"{PAY}/anatomy-index.json", 0o644)


def take_lock(od):
    """This case for this runner (an O_EXCL file on the share), or None when another runner has it."""
    p = f"{od}/.lock"
    for _ in range(2):
        try:
            fd = os.open(p, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
            os.write(fd, f"{os.uname().nodename} {os.getpid()} {time.time():.0f}\n".encode()); os.close(fd)
            return p
        except FileExistsError:
            try:
                if time.time() - os.path.getmtime(p) > 1800: os.remove(p); continue
            except FileNotFoundError:
                continue
            return None
    return None


def segment(case, ct, nii, wd, task):
    """One TotalSegmentator task on the CT: its labels on the CT's grid, or None (logged)."""
    outp = f"{wd}/{task}.nii.gz"
    r = subprocess.run(["/opt/lnq/tsenv/bin/TotalSegmentator", "-i", nii, "-o", outp, "--ml", "--task", task,
                        "--nr_thr_resamp", "8", "--nr_thr_saving", "8", "--quiet"], capture_output=True, text=True)
    if r.returncode != 0 or not os.path.exists(outp):
        log(case=case, task=task, event="task-failed", rc=r.returncode, err=(r.stderr or r.stdout)[-800:])
        if task == "total": raise RuntimeError(f"total failed: {(r.stderr or r.stdout)[-300:]}")
        return None
    img = sitk.Cast(sitk.ReadImage(outp), sitk.sitkUInt8)
    if not same_grid(img, ct):
        raise RuntimeError(f"{task}: grid differs from the CT ({img.GetSize()} {img.GetOrigin()} vs {ct.GetSize()} {ct.GetOrigin()})")
    img.CopyInformation(ct)
    return img


def run_case(case):
    od = f"{OUT}/{case}"
    os.makedirs(od, exist_ok=True)
    lock = take_lock(od)
    if not lock: return "busy"
    try:
        return run_locked(case, od)
    finally:
        try: os.remove(lock)
        except FileNotFoundError: pass


def run_locked(case, od):
    done = os.path.exists(f"{od}/done.json")
    run = json.load(open(f"{od}/run.json")) if done else None
    todo = TASKS + EXTRA if not done else [t for t in EXTRA if t not in run["tasks_ok"] and t not in run.get("tasks_failed", [])]
    if done and not todo:
        pub = f"{PAY}/{case}/anatomy.json"
        if not os.path.exists(pub) or "extra_tasks" not in json.load(open(pub))["labels"]:
            publish(case, run)
        return "skipped"
    t0 = time.time()
    ct = sitk.ReadImage(f"{CT_DIR}/{case}_0000.nrrd")
    wd = tempfile.mkdtemp(dir=WORK)
    try:
        nii = f"{wd}/ct.nii.gz"
        sitk.WriteImage(ct, nii)
        labs, names, ok, failed, secs = {}, {}, [], [], {}
        for task in todo:
            t1 = time.time()
            img = segment(case, ct, nii, wd, task)
            secs[task] = round(time.time() - t1, 1)
            if img is None: failed.append(task); continue
            write_nrrd(img, f"{od}/{task}.nrrd")
            labs[task] = img; names[task] = class_map(task); ok.append(task)
        stamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        if done:
            # an earlier version's case: add the extra tasks, publish again
            run["tasks_ok"] += ok; run["tasks_failed"] = run.get("tasks_failed", []) + failed
            run["labels"].update({t: {str(k): v for k, v in n.items()} for t, n in names.items()})
            run["seconds"].update(secs); run["extras_at"] = stamp
            tmp = f"{od}/run.json.tmp"
            with open(tmp, "w") as f: json.dump(run, f)
            os.replace(tmp, f"{od}/run.json")
            published = publish(case, run)
            log(case=case, event="extras", seconds=round(time.time() - t0, 1), tasks=ok, failed=failed, task_seconds=secs, published=published)
            return "extras"
        reg, factor, used = regions(ct, labs, names)
        write_nrrd(reg, f"{od}/regions.nrrd")
        run = {"case_id": case, "ts_version": TS_VERSION, "tasks_ok": ok, "tasks_failed": failed, "seconds": secs,
               "total_seconds": round(time.time() - t0, 1),
               "labels": names, "region_factor": factor, "region_voxels": used, "ct_size": list(ct.GetSize()),
               "finished_at": stamp,
               "gpu": subprocess.run(["nvidia-smi", "--query-gpu=name", "--format=csv,noheader"], capture_output=True, text=True).stdout.strip()}
        with open(f"{od}/run.json", "w") as f: json.dump(run, f)
        published = publish(case, run)
        with open(f"{od}/done.json", "w") as f: json.dump({"finished_at": run["finished_at"], "published": published}, f)
        log(case=case, event="done", seconds=run["total_seconds"], tasks=ok, task_seconds=secs, regions=used, published=published)
        return "done"
    finally:
        shutil.rmtree(wd, ignore_errors=True)


def main():
    if sys.argv[1] == "--merge-check":
        run = json.load(open(f"{OUT}/{sys.argv[2]}/run.json"))
        lab, names, used = merged_labels(f"{OUT}/{sys.argv[2]}", run)
        a = sitk.GetArrayFromImage(lab); u, c = np.unique(a, return_counts=True)
        print("extra tasks merged:", used, "| ids:", {names.get(int(k), k): int(v) for k, v in zip(u, c) if k >= EXTRA_BASE})
        print("categories:", sorted({category(v) for v in names.values()}))
        return
    os.makedirs(OUT, exist_ok=True); os.makedirs(WORK, exist_ok=True)
    queue = [l.strip() for l in open(sys.argv[1]) if l.strip() and not l.startswith("#")]
    log(event="start", cases=len(queue), first=queue[:3])
    n = {"done": 0, "extras": 0, "skipped": 0, "busy": 0, "failed": 0}
    for case in queue:
        try:
            n[run_case(case)] += 1
        except Exception as e:
            n["failed"] += 1
            log(case=case, event="failed", error=str(e)[-500:], trace=traceback.format_exc()[-1500:])
    log(event="all-done", **n)
    with open(f"{OUT}/ALL-DONE.json", "w") as f: json.dump({**n, "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}, f)


if __name__ == "__main__":
    main()
