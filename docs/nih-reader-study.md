# NIH reader study: do non-expert reads of the NIH CTs train a model that holds up on the TIMC ground truth?

**Status (2026-12-25):**
- **Set up:** the projects, the app and the training and export tooling are in place.
- **Not started:** the reads (Steve) and the scoring script.

**Who reads:** Steve (`pieper`), as a non-expert. His labels are kept apart from Tagwa's expert round.

## The question

**Primary.** Train a model on the 90 NIH CT Lymph Nodes chest CTs (IDC `ct_lymph_nodes`, the
`MED_LYMPH` cases) and on nothing else. Its labels are Steve's per-model reviews in LNQ Annotate v2.
How well does that model do against the TIMC-annotated LNQ ground truth that today's models were
trained on?

**Secondary.** Does Steve's review add anything over the models' own unreviewed output on the same CTs?

**Why it matters.** If non-expert review is enough to carry a model's skill to new data, Tagwa's
expert time can go to reviewing the retrained model's output. Correcting the first pass of every
case would no longer need her.

## Ground truth: the TIMC sets

I took "LNQ TIMC training data" to mean the expert-annotated sets that trained today's four models
(to confirm). All four resolve to files on the share; checked with read-only dry-run exports on the
box, 2026-12-25.

| anatomy | project (the round before the NIH cases) | cases | status | model trained on it |
|---|---|---|---|---|
| mediastinal | `project:6ad8daf8-2c42-4dd5-bb40-5d9f22ac3435` (LNQ mediastinal v2; LNQ2023 fully annotated) | 120 | approved | mediastinal-v1, 5 folds |
| axillary | `project:9d987353-7a11-411a-8a92-3b28a177fcc8` (LNQ axillary v2) | 20 | approved | axillary-v1, 5 folds |
| abdominopelvic | `project:9ab0132f-2763-4802-9cc6-f2bebf13b479` (LNQ abdominopelvic v2; retro6) | 68 | `submitted_for_review` | abdominopelvic-v1 |
| inguinal | `project:6df510d9-c66b-485d-9e09-5f4998151103` (Inguinal LN retro1) | 20 approved (49 others not approved) | approved | inguinal-retro1 |

**Out-of-fold predictions of the current models are already on the share.** nnU-Net saved each
fold's validation cases, so every ground-truth case has a prediction from a model that did not
train on it. The baseline arm therefore costs no GPU time.
- mediastinal: 5 × 24 cases, in `/media/share/LNQ-data/LNQStudio-work/LNQ-mediastinal-train/nnUNet_results/Dataset002_LNQmediastinal/nnUNetTrainer__nnUNetResEncUNetMPlans__3d_fullres/fold_*/validation/`;
- axillary: 5 × 4 cases, under `LNQ-axillary-train/.../Dataset003_LNQaxillary/...`.

## Endpoints

- **Primary endpoint: mediastinal.**
  - 86 of the 90 NIH cases have at least 1 mL of mediastinal model output.
  - The ground truth has 120 cases.
- **Secondary endpoint: axillary.**
  - 35 of 90 NIH cases have output.
  - Its ground truth is only 20 cases, so expect wide confidence intervals.
- **Not endpoints in round 1: abdominopelvic and inguinal.**
  - The NIH `MED_LYMPH` scans are chest CTs. Model output in those classes is mostly upper-abdomen
    nodes or axillary nodes misread as inguinal: the swap Tagwa described.
  - Decide those tabs anyway. A rejection is a hard negative, and a reassignment moves a cluster
    into the axillary or mediastinal label.
  - The NIH abdominal set (`ABD_LYMPH`, 86 cases) would make them endpoints. It needs the four
    models run on it and payloads built: a phase 2.

## Arms

Every arm is scored on the same ground-truth cases, so all comparisons are paired by case.

| arm | trained on | labels | GPU |
|---|---|---|---|
| **A** reference | the TIMC set itself (today's model) | expert | none (out-of-fold predictions exist) |
| **B** model only | the NIH cases Steve completed | the model's own p ≥ 0.5 output, unreviewed (bit of the payload `seg0.nrrd`) | one run |
| **C** reader | the same NIH cases | Steve's v2 review | one run |
| D (later) | the same NIH cases | Tagwa's expert review | one run |
| E (later) | TIMC + NIH (C's labels) | expert + reader | 5 folds, scored on the TIMC held-out folds |

**The contrasts:**
- **C − B, the value of the review.** This is the clean comparison. B and C use the same CTs and the
  same frozen case list, and both start from the same model proposals. The only difference is the
  reader's decisions.
- **C vs A: does a model trained only on NIH come close to the TIMC-trained one?**
- **B vs A: what training on the model's own output alone loses.**
- **D vs C: expert vs non-expert review.** Later, when Tagwa reads the same cases.
- **E vs A: does adding the reader's NIH cases improve the TIMC-trained model?** This is the
  "improve the models" question, and the plan for it is in its own section below.

**Caveat: leakage.**
- The NIH proposals came from the published models, and those were trained on all the TIMC cases
  (the ensemble of every fold). Arms B and C inherit that knowledge.
- So **C vs A is not a clean "NIH only" generalisation claim.**
- C − B is clean, because the leakage is identical in both arms.
- A leakage-free "NIH only" number would need proposals from a model that never saw the test cases,
  and none exists today.

## Reading protocol (Steve)

**Where:** `https://lnq-chronicle.isomics.dev/annotate/`.
- Username `pieper`, with the password you set on 2026-11-24. If it's forgotten,
  `ops/lnq-auth/deploy.sh invite pieper` prints a new set-a-password link.
- The header shows **NIH reader study · pieper**. Your saves go only to your four projects (below),
  never into Tagwa's chains.
- *show the main round* on the worklist opens her round, view only.

**Per case:**
1. Read the CT tab first.
2. Then go through each model tab.
3. In each tab, set that model's threshold, then decide every cluster: accept, reject or reassign.
4. On Finish, *Mark complete*, then *Save & next*.

The same scope as Tagwa's round 1 applies: no pixel editing "unless it's very bizarre", so the time
per case stays comparable.
- **Training counts only complete anatomies.** An anatomy's save is `approved` only when nothing is
  left unset in it.
- **Mediastinal and axillary must be complete** for a case to count.

**Order:** worklist order (`MED_LYMPH_001`, …). That makes "the first N cases" well defined for the
learning curve.

**Time** is logged with every save (events and `timing.active_s`). Nothing to record by hand.

## Bookkeeping on the server (production `lnq`, written 2026-12-25)

**Cohort**
- `cohort:06cea0d2-e7ea-4182-8f41-e43ad371de75`, "IDC ct_lymph_nodes mediastinum (90 cases)", v2.
  Its predecessor is the 1-case pilot `cohort:eb8e8954…`.
- **Resolution:** `cohortresolution:ca131a35-9b81-4470-ac29-ee3661364028`, with 90 cases.
  - The CTs are at `/media/share/LNQ-data/idc/ct_lymph_nodes/nrrd/<case>_0000.nrrd`: the same files
    the app shows.
  - Nothing is carried forward from other cohorts.

**Projects.** One per anatomy, standalone (no predecessor), so a training run on one sees only these
reads. Each has members admin + pieper (annotator), the anatomy's current protocol, and
`reader_study: {reader: pieper, expertise: non-expert, label: "NIH reader study"}`.

| anatomy | project | training_workspace |
|---|---|---|
| mediastinal | `project:ef52eb9d-c3a6-406e-9077-0a79156524d4` | `/media/share/LNQ-data/LNQStudio-work/nih-reader-study/pieper/mediastinal` |
| axillary | `project:aa41dbd3-3238-40af-9904-8bb917870042` | `…/nih-reader-study/pieper/axillary` |
| abdominopelvic | `project:58e304b5-943d-46fa-97e9-36993c1a249d` | `…/nih-reader-study/pieper/abdominopelvic` |
| inguinal | `project:df2e538b-8664-4aa0-bfe1-81f00d276019` | `…/nih-reader-study/pieper/inguinal` |

**The app**
- `config.readers.pieper` in `SlicerLNQ/web/annotate-config.prod.json` sends his saves to these
  projects.
- lnq-auth gives him `lnq-annotator`, so he can write in `lnq`.
- The main round stays view only for him. This is a client-side rule: the validator checks who
  wrote a document, not which project it belongs to.

**Annotations**
- Ids are `annotation:lnqweb.<project8>.<case>.vNNN`, `created_by: pieper`, with `review.schema = 2`.
- Each anatomy has its own chain per case. `status` is `approved` only when that anatomy is complete.

**Training jobs** (`bin/plan-training.py`, new 2026-12-25)
- **The case list is frozen in the job** (`training_annotation_ids`), and the runner now exports
  exactly that list. Before this, it re-exported whatever was approved when each fold started.
- **Each job group gets its own workspace,** `<project workspace>/<label>`, so no run reuses another
  run's preprocessed data.
- **Labels and arm:** `config.label_source` says where the labels come from (`annotations`, or
  `model-seg0` for arm B). `config.experiment` and `config.arm` name the run.
- **ModelGeneration:** the runner copies `training_job_id`, `label_source`, `experiment` and `arm`
  into it.

**Datasets**
- Every exported dataset has `lnq_export.json`: the selection, each case's annotation id and the
  label's sha256.
- Web labels are fetched from CouchDB, and their sha256 is checked against the Blob id.

## Running it

**0. Before the first training run:** update the public gist that trainer instances fetch their
scripts from (see `docs/training.md`). The export and the runner changed on 2026-12-25:
```sh
gh gist edit ea740fee37abde0f4aa2612338b410a7 bin/trainer-runner.py
gh gist edit ea740fee37abde0f4aa2612338b410a7 bin/export-nnunet-dataset.py
```

**1. Checkpoints for the learning curve:** train at N = 45 and N = 90 completed cases. Add N = 20 if
the reads go slower than expected. At each N, for mediastinal:
```sh
# arm C: the first N cases Steve completed, his labels
bin/plan-training.py --project-id project:ef52eb9d-c3a6-406e-9077-0a79156524d4 --annotator pieper \
    --max-cases 45 --label nih-pieper-med-reader-n45 --experiment nih-reader-2026-12 --arm reader --yes
# arm B: exactly the same cases, the model's own output as labels
bin/plan-training.py --project-id project:ef52eb9d-c3a6-406e-9077-0a79156524d4 \
    --same-cases-as trainingjob:<arm C's job> --labels-from-model /media/share/LNQ-data/web-payloads/ct_lymph_nodes/v1 \
    --label nih-pieper-med-modelonly-n45 --experiment nih-reader-2026-12 --arm model-only --yes
```
- Each command prints the `bin/trainer.sh create …` line that starts its instance.
- `--folds all` (the default) trains one model on every case, which fits an external test set.
- Run B and C on two g3.xl instances at the same time. Four parallel folds once ran 3× slower on
  the share, but two should be fine.
- For axillary, run the same with the axillary project and `-ax-` labels.

**2. Predict the ground truth** on the same instance, before shelving it:
1. Export the TIMC set once into a test workspace:
   `export-nnunet-dataset.py --project-id project:6ad8daf8… --output-root …/nih-reader-study/testsets/nnUNet_raw --dataset-id 900 --task-name TIMCmediastinal`.
2. Then `nnUNetv2_predict -d <arm dataset> -c 3d_fullres -p nnUNetResEncUNetMPlans -f all -i <testset>/imagesTr -o <arm>/pred-timc`.
   Expect about 1–2 GPU-hours for 120 cases.

**3. Score each arm against the TIMC labels** (paired by case):
- per-case voxel Dice;
- node level, with a node being a 26-connected component, found if any predicted voxel touches it:
  sensitivity overall and for short axis ≥ 10 mm and ≥ 15 mm;
- false-positive clusters per case;
- total volume error.

The measures are the ones in `SlicerLNQ/LNQTrainer/server/lnq_trainer_server/evaluate.py`.
**Not built yet:** a scoring script on top of it (`bin/score-predictions.py`), and recording each
arm × test set as an InferenceRun doc with its metrics blob.

## What would count (set before seeing results)

**Metrics**
- **Primary:** mean per-case Dice on the 120 mediastinal TIMC cases.
- **Secondary:** sensitivity for nodes with short axis ≥ 10 mm, and false-positive clusters per case.

**Statistics:** paired bootstrap 95 % CIs over cases for C − B and C − A, and Wilcoxon signed-rank on
per-case Dice.

**Noise:** nnU-Net run-to-run noise is about 0.03 Dice; the LNQ Trainer benchmarks showed 0.527 vs
0.500 for identical settings. A difference smaller than that is not a result. If C − B is near it,
retrain both arms with 5 folds and compare the ensembles.

**Reading the outcome**
- **C ≥ B + 0.03, and C within about 0.05 of A:** non-expert review of the NIH cases is a usable
  substitute for the first pass. Tagwa's time then goes to expert review of the retrained model.
- **C ≈ B:** the review mostly confirms the model. The value of reading lies elsewhere: in false
  positives and missed nodes, which the node-level measures show.

## Budget

- **Reading:** a few minutes per case is the v2 target, so 90 cases is about 4–8 h of Steve's time.
  The real per-case time comes out of the saves.
- **GPU (g3.xl, 64 SU/h):**
  - one fold-all run on about 90 cases is ~10–12 h (35 s/epoch × 1000 epochs, solo), so about 700 SU;
  - mediastinal B + C at two checkpoints is 4 runs, about 2,800 SU;
  - axillary at N = 90 is 2 more runs, about 1,400 SU;
  - prediction on the test sets adds about 1–2 h per arm.

## Later: "can reads improve the models?" (arm E)

- Train the TIMC set plus Steve's NIH labels with 5 folds, keeping the TIMC fold splits
  (`splits_final.json` on the share).
- Score on each fold's held-out TIMC cases, against arm A's out-of-fold numbers.
- That needs a project whose case list is the TIMC set plus the reader's. Use `plan-training.py` on
  a new project chaining both, or a two-project export. Not built.

## Open questions for Steve

1. Is "LNQ TIMC training data" the four sets in the table above, or a different TIMC export?
2. Is mediastinal the primary endpoint, with axillary secondary?
3. Are the checkpoints at 45 and 90 cases right, or should there be more points (e.g. 20 / 45 / 90)?
4. The abdominopelvic ground truth is `submitted_for_review`, not `approved`. Is it fine for
   scoring if abdominopelvic ever becomes an endpoint?
