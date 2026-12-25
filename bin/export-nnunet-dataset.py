#!/usr/bin/env python3
"""Export a Project's approved Annotations as an nnU-Net v2 dataset directory.

For every case_id in the project's CohortResolution where the head Annotation
matches --status (default approved) and has a seg_ref, this writes:

  <output_root>/Dataset<NNN>_<task>/imagesTr/<case_id>_0000.nrrd  ->  CT (from cohort)
  <output_root>/Dataset<NNN>_<task>/labelsTr/<case_id>.nrrd       ->  seg (from annotation)
  <output_root>/Dataset<NNN>_<task>/dataset.json                  -> nnU-Net manifest

Mode:
  --link-mode symlink  (default; same approach as lnq-retro6.py)
  --link-mode copy     (forks the data — slower, more disk)

LNQ Annotate (web) saves keep their label bytes as a CouchDB attachment on the Blob. Those are
downloaded (sha256 checked against the content-addressed Blob id) and written into labelsTr as
real files, whatever --link-mode says. Only per-model review saves (review.schema == 2) are
used; a web head from the earlier tool counts as "old web format" and is skipped.

Bookkeeping options (2026-12-25, the NIH reader study):
  --annotation-ids FILE   use exactly these Annotations (JSON list, or one id per line), e.g. a
                          TrainingJob's frozen training_annotation_ids, so every fold of a job trains
                          on the same cases even while the reader keeps saving;
  --annotator USER        only heads created by USER;
  --labels-from-model DIR the "model only, no review" control: the same cases as the annotations
                          select, but each label is the model's own p>=0.5 output, bit --bit of
                          DIR/<case>/seg0.nrrd (LNQ Annotate payloads; --bit defaults to the
                          project's anatomy);
  --db                    the database (default lnq).
Every export writes <dataset>/lnq_export.json: what was selected, from where, and each label's sha256.

Files referenced via local-uri are resolved with --base-canonical / --base-local
so paths stored as /media/share/LNQ-data/... map to the Mac mount when running
locally, the same way the Slicer module does it.

Typical use:

  bin/export-nnunet-dataset.py \\
      --project-id project:<uuid> \\
      --output-root /private/tmp/media/share/LNQ-data/Inguinal-LN/nnUNet_raw \\
      --dataset-id 1 \\
      --task-name LNQinguinal \\
      --label-name inguinal_ln

Reads chronicle.conf for DOMAIN_NAME and COUCHDB_ADMIN_PASSWORD (COUCH_URL, if set, overrides
https://DOMAIN_NAME, e.g. a local test CouchDB).
"""

from __future__ import annotations

import argparse
import datetime
import gzip
import hashlib
import json
import os
import shutil
import sys
import urllib.parse

try:
    import requests
except ImportError:
    print("Need 'requests'.", file=sys.stderr)
    sys.exit(1)


def load_conf(path: str) -> dict:
    out = {}
    with open(path) as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, _, v = line.partition("=")
            out[k.strip()] = v.strip().strip('"').strip("'")
    return out


class Chronicle:
    def __init__(self, base_url: str, db: str, password: str):
        self.base = base_url.rstrip("/")
        self.db = db
        self.s = requests.Session()
        self.s.auth = ("admin", password)

    def get(self, doc_id: str) -> dict:
        r = self.s.get(f"{self.base}/{self.db}/{urllib.parse.quote(doc_id, safe='')}")
        r.raise_for_status()
        return r.json()

    def attachment(self, doc_id: str, name: str) -> bytes:
        q = urllib.parse.quote
        r = self.s.get(f"{self.base}/{self.db}/{q(doc_id, safe='')}/{q(name, safe='')}")
        r.raise_for_status()
        return r.content

    def list_by_type(self, type_name: str) -> list:
        prefix = {
            "Cohort": "cohort:", "Protocol": "protocol:", "Project": "project:",
            "CohortResolution": "cohortresolution:", "Annotation": "annotation:",
            "ModelGeneration": "modelgeneration:", "InferenceRun": "inferencerun:",
        }[type_name]
        r = self.s.get(
            f"{self.base}/{self.db}/_all_docs",
            params={
                "startkey": json.dumps(prefix),
                "endkey": json.dumps(prefix + "￰"),
                "include_docs": "true",
            })
        r.raise_for_status()
        return [row["doc"] for row in r.json().get("rows", [])
                if row.get("doc") and not row["id"].startswith("_design")]


_RESOLVABLE_LOCATION_KINDS = ("local-uri", "equivalent-volume")


def resolve_local_path(ref, chronicle, canonical: str, local: str) -> str | None:
    """Translate a file reference into a filesystem path on this machine.
    Accepts both shapes:
      - new: {"blob_id": "blob:..."}      -> look up Blob, walk locations
      - legacy: {"kind": "local-uri", "value": "file://..."}  -> direct
    Walks every entry in locations whose kind is one of:
      - "local-uri":          file at value is byte-identical to the Blob
                              (file_sha256 == Blob _id suffix)
      - "equivalent-volume":  file at value differs in encoding but its
                              decompressed voxel array is sha256-equivalent
                              to the canonical version (recorded as
                              voxel_sha256 on the entry). Used when an
                              upstream pipeline re-encoded the file but the
                              scientific content is unchanged.
    Applies the canonical->local mount rewrite at every hop. Does NOT follow
    symlinks; nnU-Net is happy with symlinked inputs."""
    if not ref:
        return None
    # Some early imports stored the Mac mount point (/private/tmp + canonical); treat those paths
    # as canonical so they resolve on Jetstream too (the rewrite below maps them back on the Mac).
    mac = "/private/tmp" + canonical if canonical else None

    def demac(v: str) -> str:
        return v[len("/private/tmp"):] if mac and v.startswith(mac + "/") else v
    # Blob-keyed: pull the Blob doc, walk its locations.
    blob_id = ref.get("blob_id")
    if blob_id:
        try:
            blob = chronicle.get(blob_id)
        except Exception:
            return None
        if blob is None:
            return None
        for loc in blob.get("locations") or []:
            if loc.get("kind") not in _RESOLVABLE_LOCATION_KINDS:
                continue
            v = loc.get("value") or ""
            if v.startswith("file://"):
                v = v[len("file://"):]
            v = demac(v)
            if canonical and local and v.startswith(canonical):
                candidate = local + v[len(canonical):]
                if os.path.lexists(candidate):
                    return candidate
            if os.path.lexists(v):
                return v
        return None
    # Legacy shape.
    value = ref.get("value")
    if not value:
        return None
    if value.startswith("file://"):
        value = value[len("file://"):]
    value = demac(value)
    if canonical and local and value.startswith(canonical):
        candidate = local + value[len(canonical):]
        if os.path.lexists(candidate):
            return candidate
    return value


ANATOMY_BIT = {"axillary": 0, "mediastinal": 1, "abdominopelvic": 2, "inguinal": 3}


def is_web(ann: dict) -> bool:
    return str(ann.get("_id", "")).startswith("annotation:lnqweb.")


def web_label_bytes(seg_ref: dict, chronicle) -> bytes:
    """An LNQ Annotate label: the Blob's attachment, checked against its content-addressed id."""
    blob_id, name = seg_ref["blob_id"], seg_ref.get("attachment")
    if not name:
        atts = (chronicle.get(blob_id).get("_attachments") or {})
        if len(atts) != 1:
            raise RuntimeError(f"{blob_id}: {len(atts)} attachments and no attachment name in the seg_ref")
        name = next(iter(atts))
    data = chronicle.attachment(blob_id, name)
    sha = hashlib.sha256(data).hexdigest()
    if blob_id != f"blob:{sha}":
        raise RuntimeError(f"{blob_id}/{name}: content sha256 is {sha}")
    return data


def split_nrrd(data: bytes):
    """(header text, raw voxel bytes) of an attached-data NRRD (raw or gzip)."""
    i = data.find(b"\n\n")
    if i < 0:
        raise RuntimeError("not an NRRD with attached data")
    header = data[:i].decode("latin-1")
    body = data[i + 2:]
    fields = {k.strip(): v.strip() for k, _, v in (l.partition(":") for l in header.splitlines()[1:]) if not k.startswith("#")}
    if fields.get("encoding") == "gzip":
        body = gzip.decompress(body)
    elif fields.get("encoding") != "raw":
        raise RuntimeError(f"NRRD encoding {fields.get('encoding')} not handled")
    return header, fields, body


def model_label_bytes(seg0_path: str, bit: int) -> bytes:
    """Bit `bit` of an LNQ Annotate payload seg0.nrrd (each model's p>=0.5 output) as a 0/1 NRRD on
    the same grid (header kept, so the geometry is the CT's)."""
    with open(seg0_path, "rb") as f:
        header, fields, body = split_nrrd(f.read())
    if fields.get("type") not in ("unsigned char", "uchar", "uint8"):
        raise RuntimeError(f"{seg0_path}: type {fields.get('type')}, expected unsigned char")
    table = bytes(((v >> bit) & 1) for v in range(256))
    lines = [l for l in header.splitlines() if not l.startswith("encoding:")]
    lines.insert(1, f"# lnq export: model-only label, bit {bit} of {os.path.basename(seg0_path)} (p>=0.5, unreviewed)")
    lines.append("encoding: gzip")
    return ("\n".join(lines) + "\n\n").encode("latin-1") + gzip.compress(body.translate(table), 6)


def link_or_copy(src: str, dst: str, mode: str) -> None:
    # Idempotent: if src and dst already resolve to the same file (e.g. the
    # source data is already living at the canonical Dataset###/imagesTr
    # path because conversion wrote it there), leave it alone. Without this
    # check, a symlink-mode export would point the file at itself and
    # nnUNet's verify_dataset_integrity blows up with "Too many levels of
    # symbolic links" on first read.
    src_abs = os.path.abspath(src)
    if os.path.lexists(dst):
        try:
            if os.path.samefile(src_abs, dst):
                return
        except OSError:
            pass
        os.remove(dst)
    if mode == "copy":
        shutil.copyfile(src, dst)
    else:
        # symlink to the absolute source path so the dataset dir is portable
        # within the mount layout (same canonical -> local override applies).
        os.symlink(src_abs, dst)


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                  formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--project-id", required=True, help="Project doc _id")
    ap.add_argument("--output-root", required=True,
                    help="Where the Dataset<NNN>_<task> dir gets created.")
    ap.add_argument("--dataset-id", type=int, default=0,
                    help="Numeric dataset id (default: 0). Embedded in the directory name.")
    ap.add_argument("--task-name", required=True,
                    help="Short task identifier, e.g. 'LNQinguinal'.")
    ap.add_argument("--label-name", default=None,
                    help="Foreground label name in dataset.json (default: derived from protocol's first non-background color_table entry or 'lesion').")
    ap.add_argument("--status", default="approved",
                    help="Annotation status filter (default: approved).")
    ap.add_argument("--link-mode", default="symlink", choices=("symlink", "copy"))
    ap.add_argument("--base-canonical", default="/media/share/LNQ-data",
                    help="Canonical Manila mount prefix in seg_ref values.")
    ap.add_argument("--base-local", default="/private/tmp/media/share/LNQ-data",
                    help="Local mount prefix to substitute for canonical paths.")
    ap.add_argument("--conf", default="chronicle.conf")
    ap.add_argument("--db", default="lnq", help="database (default lnq)")
    ap.add_argument("--annotation-ids", help="use exactly these Annotations: a JSON list or one id per line "
                    "(e.g. a TrainingJob's frozen training_annotation_ids)")
    ap.add_argument("--annotator", help="only heads created by this user")
    ap.add_argument("--labels-from-model", metavar="PAYLOADS_DIR",
                    help="model-only control: labels from bit --bit of PAYLOADS_DIR/<case>/seg0.nrrd for the same cases")
    ap.add_argument("--bit", type=int, default=None, help="with --labels-from-model: the model's bit (default: the project's anatomy)")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    if not os.path.isfile(args.conf):
        print(f"Missing {args.conf}", file=sys.stderr)
        sys.exit(1)
    conf = load_conf(args.conf)
    base_url = conf.get("COUCH_URL") or f"https://{conf.get('DOMAIN_NAME', 'lnq-chronicle.isomics.dev')}"
    chronicle = Chronicle(base_url, args.db, conf["COUCHDB_ADMIN_PASSWORD"])

    project = chronicle.get(args.project_id)
    if project.get("type") != "Project":
        print(f"--project-id {args.project_id} is not a Project", file=sys.stderr)
        sys.exit(1)

    # Cohort + resolution.
    # The newest resolution of the project's cohort or, if it has none (a rename-only cohort
    # version, like 'LNQ abdominopelvic cohort' v2), of the nearest predecessor cohort that has one.
    all_res = chronicle.list_by_type("CohortResolution")
    cohort_id, seen, resolutions = project["cohort_id"], set(), []
    while cohort_id and cohort_id not in seen and not resolutions:
        seen.add(cohort_id)
        resolutions = [r for r in all_res if r.get("cohort_id") == cohort_id]
        if not resolutions:
            try:
                cohort_id = chronicle.get(cohort_id).get("predecessor")
            except Exception:
                cohort_id = None
    if not resolutions:
        print(f"No CohortResolution for cohort {project['cohort_id']} or its predecessors", file=sys.stderr)
        sys.exit(1)
    if cohort_id != project["cohort_id"]:
        print(f"(cases from {cohort_id}'s resolution: {project['cohort_id']} has none of its own)")
    resolutions.sort(key=lambda r: (r.get("resolved_at") or r.get("created_at") or ""))
    cases_by_id = {c["case_id"]: c for c in resolutions[-1].get("cases", [])}

    # Walk the project's predecessor chain backward — Annotations may live
    # under v1 even though the head we were given is v2 (chronicle typed-doc
    # immutability). Match annotations whose project_id is in the chain.
    project_chain = set()
    cur = args.project_id
    while cur and cur not in project_chain:
        project_chain.add(cur)
        try:
            d = chronicle.get(cur)
        except Exception:
            break
        cur = d.get("predecessor")

    # Latest Annotation per case across the project chain (or exactly the given ones).
    annotations = [a for a in chronicle.list_by_type("Annotation")
                   if a.get("project_id") in project_chain]
    if args.annotator:
        annotations = [a for a in annotations if a.get("created_by") == args.annotator]
    head_by_case: dict[str, dict] = {}
    wanted = None
    if args.annotation_ids:
        with open(args.annotation_ids) as f:
            txt = f.read().strip()
        wanted = json.loads(txt) if txt.startswith("[") else [l.strip() for l in txt.splitlines() if l.strip()]
        by_id = {a["_id"]: a for a in annotations}
        missing = [i for i in wanted if i not in by_id]
        if missing:
            print(f"--annotation-ids: {len(missing)} not in this project chain"
                  f"{' by ' + args.annotator if args.annotator else ''}, e.g. {missing[:3]}", file=sys.stderr)
            sys.exit(1)
        for i in wanted:
            a = by_id[i]
            if a["case_id"] in head_by_case:
                print(f"--annotation-ids: two annotations for {a['case_id']}", file=sys.stderr)
                sys.exit(1)
            head_by_case[a["case_id"]] = a
    else:
        annotations.sort(key=lambda a: (a.get("case_id") or "", a.get("version") or 0))
        for ann in annotations:
            head_by_case[ann["case_id"]] = ann   # later versions overwrite earlier
    model_bit = args.bit if args.bit is not None else ANATOMY_BIT.get(project.get("anatomy") or "")
    if args.labels_from_model and model_bit is None:
        print("--labels-from-model needs --bit (the project has no anatomy)", file=sys.stderr)
        sys.exit(1)

    # Resolve label name from the Protocol if not specified.
    label_name = args.label_name
    if label_name is None:
        try:
            protocol = chronicle.get(project["protocol_id"])
            ct = protocol.get("color_table") or []
            for row in ct:
                if str(row.get("label")) != "0" and row.get("name"):
                    label_name = (row["name"]
                                  .replace(" ", "_").replace("(", "")
                                  .replace(")", "").lower())
                    break
        except Exception:
            pass
    if not label_name:
        label_name = "lesion"

    # Build output paths.
    dataset_dirname = f"Dataset{args.dataset_id:03d}_{args.task_name}"
    dataset_dir = os.path.join(args.output_root, dataset_dirname)
    images_dir = os.path.join(dataset_dir, "imagesTr")
    labels_dir = os.path.join(dataset_dir, "labelsTr")
    if not args.dry_run:
        os.makedirs(images_dir, exist_ok=True)
        os.makedirs(labels_dir, exist_ok=True)

    included = []
    skipped_no_head = []
    skipped_wrong_status = []
    skipped_no_seg = []
    skipped_no_ct = []
    skipped_seg_missing = []
    skipped_ct_missing = []
    skipped_old_web = []
    manifest_cases = []

    for case_id, case in sorted(cases_by_id.items()):
        head = head_by_case.get(case_id)
        if head is None:
            skipped_no_head.append(case_id)
            continue
        if head.get("status") != args.status:
            skipped_wrong_status.append((case_id, head.get("status")))
            continue
        seg_ref = head.get("seg_ref")
        if not seg_ref:
            skipped_no_seg.append(case_id)
            continue
        if is_web(head) and (head.get("review") or {}).get("schema") != 2:
            skipped_old_web.append(case_id)   # the earlier web tool's saves are not labels v2 trusts
            continue
        ct_path = resolve_local_path(case.get("ct_ref"), chronicle,
                                     args.base_canonical, args.base_local)
        if not ct_path:
            skipped_no_ct.append(case_id)
            continue
        if not os.path.lexists(ct_path):
            skipped_ct_missing.append((case_id, ct_path))
            continue
        label_bytes, seg_path, source = None, None, "annotation"
        if args.labels_from_model:
            seg_path = os.path.join(args.labels_from_model, case_id, "seg0.nrrd")
            source = f"model bit {model_bit}"
            if not os.path.isfile(seg_path):
                skipped_seg_missing.append((case_id, seg_path))
                continue
            label_bytes = model_label_bytes(seg_path, model_bit)
        elif is_web(head):
            label_bytes = web_label_bytes(seg_ref, chronicle)
            seg_path = f"{seg_ref['blob_id']}/{seg_ref.get('attachment')}"
        else:
            seg_path = resolve_local_path(seg_ref, chronicle,
                                          args.base_canonical, args.base_local)
            if not seg_path or not os.path.lexists(seg_path):
                skipped_seg_missing.append((case_id, seg_path))
                continue
        dst = os.path.join(labels_dir, f"{case_id}.nrrd")
        if not args.dry_run:
            link_or_copy(ct_path, os.path.join(images_dir, f"{case_id}_0000.nrrd"), args.link_mode)
            if label_bytes is not None:
                tmp = dst + ".tmp"        # atomic: a reader never sees a missing or half-written label
                with open(tmp, "wb") as f:
                    f.write(label_bytes)
                os.replace(tmp, dst)
            else:
                link_or_copy(seg_path, dst, args.link_mode)
        manifest_cases.append({
            "case_id": case_id, "annotation_id": head["_id"], "created_by": head.get("created_by"),
            "status": head.get("status"), "label_source": source, "label_from": seg_path,
            "label_sha256": hashlib.sha256(label_bytes).hexdigest() if label_bytes is not None else None,
            "ct": ct_path})
        included.append(case_id)

    manifest = {
        "channel_names": {"0": "CT"},
        "labels": {"background": "0", label_name: "1"},
        "numTraining": len(included),
        "file_ending": ".nrrd",
    }
    if not args.dry_run:
        with open(os.path.join(dataset_dir, "dataset.json"), "w") as f:
            json.dump(manifest, f, indent=2)
        # labelsTr must hold exactly these cases (nnU-Net trains on whatever is there). Cases left
        # from an earlier export are removed, but ONLY symlinks and label files an earlier export
        # wrote itself (listed in its lnq_export.json): some datasets keep their real CTs and ground
        # truth in imagesTr/labelsTr, and those are never deleted. Anything else stops the export.
        keep = {f"{c}.nrrd" for c in included}
        mine = set()
        try:
            with open(os.path.join(dataset_dir, "lnq_export.json")) as f:
                mine = {f"{c['case_id']}.nrrd" for c in json.load(f).get("cases", []) if c.get("label_sha256")}
        except (OSError, ValueError):
            pass
        stale, unsafe = [], []
        for n in sorted(os.listdir(labels_dir)):
            if not n.endswith(".nrrd") or n in keep:
                continue
            lab = os.path.join(labels_dir, n)
            img = os.path.join(images_dir, n[:-len(".nrrd")] + "_0000.nrrd")
            if not (os.path.islink(lab) or n in mine) or (os.path.lexists(img) and not os.path.islink(img)):
                unsafe.append(n)
                continue
            os.remove(lab)
            if os.path.lexists(img):
                os.remove(img)
            stale.append(n)
        if unsafe:
            print(f"REFUSING: {len(unsafe)} case(s) in {labels_dir} are not in this selection and are real files "
                  f"(not written by this exporter), e.g. {unsafe[:3]}; nnU-Net would train on them. "
                  "Export into a fresh dataset directory.", file=sys.stderr)
            sys.exit(1)
        with open(os.path.join(dataset_dir, "lnq_export.json"), "w") as f:
            json.dump({
                "exported_at": datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds"),
                "exporter": "SlicerLNQ-Chronicler bin/export-nnunet-dataset.py",
                "couch": base_url, "db": args.db, "project_id": args.project_id,
                "project_chain": sorted(project_chain), "status": args.status,
                "annotator": args.annotator, "annotation_ids": wanted,
                "label_source": (f"model: bit {model_bit} of {args.labels_from_model}/<case>/seg0.nrrd"
                                 if args.labels_from_model else "annotations"),
                "removed_stale": stale, "cases": manifest_cases}, f, indent=1)

    print(f"Dataset: {dataset_dir}")
    print(f"  included:                {len(included)}")
    print(f"  skipped no head ann:     {len(skipped_no_head)}")
    print(f"  skipped wrong status:    {len(skipped_wrong_status)}")
    print(f"  skipped no seg_ref:      {len(skipped_no_seg)}")
    print(f"  skipped no ct_ref:       {len(skipped_no_ct)}")
    print(f"  skipped seg file gone:   {len(skipped_seg_missing)}")
    print(f"  skipped ct file gone:    {len(skipped_ct_missing)}")
    print(f"  skipped old web format:  {len(skipped_old_web)}")
    if skipped_seg_missing[:3] or skipped_ct_missing[:3]:
        print()
        for c, p in (skipped_seg_missing + skipped_ct_missing)[:6]:
            print(f"    missing: {c}  -> {p}")
    if args.dry_run:
        print()
        print("(dry-run; no files written)")


if __name__ == "__main__":
    main()
