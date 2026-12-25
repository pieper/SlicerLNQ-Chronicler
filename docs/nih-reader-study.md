# NIH reader study: do non-expert reads of the NIH CTs train a model that holds up on the TIMC ground truth?

**Status (2026-12-25):**
- **Set up:** the projects, the app and the training and export tooling are in place.
- **Not started:** the reads (Steve) and the scoring script.
- **Steve's answers (2026-12-25):**
  - The ground truth is the four sets below.
  - All four anatomies are endpoints, not just mediastinal and axillary: many `MED_LYMPH` scans are
    full torso, and the model sometimes swaps axillary and inguinal there.
  - Checkpoints are 20, then 45 and 90.
- **Still open:** which abdominopelvic version is the ground truth (below).

**Who reads:** Steve (`pieper`), as a non-expert. His labels are kept apart from Tagwa's expert round.

## The question

**Primary.** Train models on the 90 NIH CT Lymph Nodes CTs (IDC `ct_lymph_nodes`, the
`MED_LYMPH` cases) and on nothing else, one per anatomy. Their labels are Steve's per-model reviews in LNQ Annotate v2.
How well do those models do against the TIMC-annotated LNQ ground truth that today's models were
trained on?

**Secondary.** Does Steve's review add anything over the models' own unreviewed output on the same CTs?

**Why it matters.** If non-expert review is enough to carry a model's skill to new data, Tagwa's
expert time can go to reviewing the retrained model's output. Correcting the first pass of every
case would no longer need her.

## Ground truth: the TIMC sets

"LNQ TIMC training data" means the expert-annotated sets that trained today's four models (Steve
confirmed this, 2026-12-25). All four resolve to files on the share; checked with read-only dry-run
exports on the box.

| anatomy | project (the round before the NIH cases) | cases | who made the labels | model trained on it |
|---|---|---|---|---|
| mediastinal | `project:6ad8daf8-2c42-4dd5-bb40-5d9f22ac3435` (LNQ mediastinal v2; LNQ2023 fully annotated) | 120 approved | Tagwa Idris (from the LNQ2023 DICOM SEGs) | mediastinal-v1, 5 folds |
| axillary | `project:9d987353-7a11-411a-8a92-3b28a177fcc8` (LNQ axillary v2) | 20 approved | Tagwa Idris (phase 2 dual-label segmentations) | axillary-v1, 5 folds |
| abdominopelvic | `project:9ab0132f-2763-4802-9cc6-f2bebf13b479` (LNQ abdominopelvic v2; chained to "LNQ retro (imported)") | 69 cases, six versions each: **ground truth to choose, below** | v1 manual; v2–v6 the retro rounds | abdominopelvic-v1 (retro6, 5 folds), trained on v6 |
| inguinal | `project:6df510d9-c66b-485d-9e09-5f4998151103` (Inguinal LN retro1) | 20 approved (49 others not approved) | Syed (`syed-inguinal-v1`), some refined by Tagwa, with a second review | inguinal-retro1, 4 of 5 folds |

**Abdominopelvic: which version is the ground truth?** Each of the 69 cases has a six-version chain.
- **v1** is `approved`, with producer "manual", from `LNQ-retro/segmentations/`.
- **v2–v6** are `submitted_for_review`, recorded as producer *model* `retro2` … `retro6`, from
  `LNQ-retro/retroN/retroN-segmentations/`.
- **Today's abdominopelvic-v1 model was trained on v6.**
- **v1 and v6 differ a great deal.** Over the 69 cases the median Dice between them is 0.16, v6 has
  3.3 times v1's labelled volume, and v6 is larger in 52 cases. 8 cases are empty in both.
- **Both choices work with the tooling:**
  - **v6:** `--status submitted_for_review`, the heads. This is what my first dry run used, which
    found 68 with a label.
  - **v1:** `--annotation-ids` with a list of the v1 ids.

**Out-of-fold predictions of the current models are already on the share.** nnU-Net saved each
fold's validation cases, so the ground-truth cases have predictions from a model that did not train
on them. The baseline arm therefore costs no GPU time.

| anatomy | out-of-fold cases | where (`/media/share/LNQ-data/…`) |
|---|---|---|
| mediastinal | 120 (5 × 24) | `LNQStudio-work/LNQ-mediastinal-train/nnUNet_results/Dataset002_LNQmediastinal/nnUNetTrainer__nnUNetResEncUNetMPlans__3d_fullres/fold_*/validation/` |
| axillary | 20 (5 × 4) | `LNQStudio-work/LNQ-axillary-train/nnUNet_results/Dataset003_LNQaxillary/…/fold_*/validation/` |
| abdominopelvic | 69 (14, 14, 14, 14, 13) | `LNQ-retro/retro6/nnUNet_results/Dataset000_LNQretro/nnUNetTrainer__nnUNetResEncUNetMPlans__3d_fullres/fold_*/validation/` |
| inguinal | **16 of 20**: fold 4 was never trained, so its 4 cases have no held-out prediction | `Inguinal_Syed/nnUNet_results/Dataset001_LNQinguinal/nnUNetTrainer__nnUNetResEncUNetMPlans__3d_fullres/fold_0..3/validation/` |

`splits_final.json` is next to each dataset's preprocessed data.

## Endpoints

**All four anatomies are endpoints**, each scored separately against its own ground truth.
- **Why all four:** many of the NIH `MED_LYMPH` scans are full torso, not chest only. The model also
  swaps axillary and inguinal in some of them, so a reader's reassignments are training signal for
  both classes.
- **Size of each test:**

| anatomy | NIH cases with ≥ 1 mL of model output | ground-truth cases | arm A (out of fold) |
|---|---|---|---|
| mediastinal | 86 of 90 | 120 | 120 |
| abdominopelvic | 54 | 68–69 (version to choose) | 69 |
| inguinal | 48 | 20 | 16 |
| axillary | 35 | 20 | 20 |

- **Mediastinal gives the tightest answer.** Axillary and inguinal have only 20 ground-truth cases
  each, so expect wide confidence intervals there.
- **Small checkpoints are thin for some classes.** At N = 20, axillary may have only about 8 NIH
  cases with any output (35/90 × 20). The rest are negatives.
- **Later:** the NIH abdominal set (`ABD_LYMPH`, 86 cases) would add more abdominopelvic and inguinal
  training cases. It needs the four models run on it and payloads built.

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
3. In each tab, set that model's threshold, then decide every finding: accept, reject or reassign.
4. On Finish, *Mark complete*, then *Save & next*.

The same scope as Tagwa's round 1 applies: no pixel editing "unless it's very bizarre", so the time
per case stays comparable.
- **Training counts only complete anatomies.** An anatomy's save is `approved` only when nothing is
  left unset in it and its tab is marked complete.
- **Mark complete on all four tabs of every case.** *Mark complete* is per model tab, not per case.
  - An anatomy left unmarked stays `in_progress` and drops out of that anatomy's training set.
  - The four case lists then stop matching.
  - The worklist shows each anatomy's progress.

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

**1. Checkpoints for the learning curve:** N = 20 completed cases first. Twenty was enough for a
good start on some earlier models. Then N = 45 and N = 90, if 20 isn't enough. At each N, plan arms
C and B for all four anatomies (run from the Chronicler repo; prints each job and its
`bin/trainer.sh create …` line; drop `--yes` for a dry run first):
```sh
N=20; X=nih-reader-2026-12; PAY=/media/share/LNQ-data/web-payloads/ct_lymph_nodes/v1
for a in mediastinal:ef52eb9d-c3a6-406e-9077-0a79156524d4 axillary:aa41dbd3-3238-40af-9904-8bb917870042 \
         abdominopelvic:58e304b5-943d-46fa-97e9-36993c1a249d inguinal:df2e538b-8664-4aa0-bfe1-81f00d276019; do
  name=${a%%:*}; pid=project:${a#*:}
  # arm C: the first N cases Steve completed in this anatomy, his labels
  bin/plan-training.py --project-id $pid --annotator pieper --max-cases $N \
      --label nih-pieper-$name-reader-n$N --experiment $X --arm reader --yes
  # arm B: exactly the same cases, the model's own p >= 0.5 output as labels
  bin/plan-training.py --project-id $pid --same-cases-as nih-pieper-$name-reader-n$N --labels-from-model $PAY \
      --label nih-pieper-$name-modelonly-n$N --experiment $X --arm model-only --yes
done
```
- **"The first N"** means the first N approved heads by save time. Planning when exactly N are done
  takes all of them.
- **`--same-cases-as` takes a job id or a run label.** It refuses a job from another project.
- **`--folds all`** (the default) trains one model on every case, which fits an external test set.
- **Parallel runs:** eight runs per checkpoint means eight g3.xl instances. Four parallel folds once
  ran 3× slower on the share. So start them in two waves of four, or check the share's I/O after the
  first few start.

**2. Predict the ground truth** on the same instance, before shelving it:
1. **Export each ground-truth set once** into a shared test workspace (`T=/media/share/LNQ-data/LNQStudio-work/nih-reader-study/testsets/nnUNet_raw`):

   | anatomy | command |
   |---|---|
   | mediastinal | `bin/export-nnunet-dataset.py --project-id project:6ad8daf8-2c42-4dd5-bb40-5d9f22ac3435 --output-root $T --dataset-id 900 --task-name TIMCmediastinal` |
   | axillary | `bin/export-nnunet-dataset.py --project-id project:9d987353-7a11-411a-8a92-3b28a177fcc8 --output-root $T --dataset-id 901 --task-name TIMCaxillary` |
   | abdominopelvic | `bin/export-nnunet-dataset.py --project-id project:9ab0132f-2763-4802-9cc6-f2bebf13b479 --output-root $T --dataset-id 902 --task-name TIMCabdominopelvic`, followed by `--status submitted_for_review` (v6) or `--annotation-ids <v1 list>` (v1) |
   | inguinal | `bin/export-nnunet-dataset.py --project-id project:6df510d9-c66b-485d-9e09-5f4998151103 --output-root $T --dataset-id 903 --task-name TIMCinguinal` |

2. **Predict with each arm's model:** `nnUNetv2_predict -d <arm dataset> -c 3d_fullres -p nnUNetResEncUNetMPlans -f all -i $T/<test dataset>/imagesTr -o <arm workspace>/pred-timc`.
   - Each anatomy's model predicts only its own set.
   - Expect about 1–2 GPU-hours for mediastinal (120 cases), about 1 h for abdominopelvic, and well
     under 1 h each for axillary and inguinal.

**3. Score each arm against the TIMC labels** (paired by case):
- per-case voxel Dice;
- node level, with a node being a 26-connected component, found if any predicted voxel touches it:
  sensitivity overall and for short axis ≥ 10 mm and ≥ 15 mm;
- false-positive findings per case (predicted 26-connected components touching no true node);
- total volume error.

The measures are the ones in `SlicerLNQ/LNQTrainer/server/lnq_trainer_server/evaluate.py`.
**Not built yet:** a scoring script on top of it (`bin/score-predictions.py`), and recording each
arm × test set as an InferenceRun doc with its metrics blob.

## What would count (set before seeing results)

**Metrics**
- **Primary:** mean per-case Dice on each anatomy's ground truth. Each anatomy is reported on its own,
  with no pooled number.
- **Secondary:** sensitivity for nodes with short axis ≥ 10 mm, and false-positive findings per case.

**Statistics**
- Paired bootstrap 95 % CIs over cases for C − B and C − A, and Wilcoxon signed-rank on per-case Dice.
- **Inguinal against A uses the 16 cases** that have out-of-fold predictions. B and C are scored on
  all 20, and C − B uses all 20.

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
  - **One fold-all run** is ~10–12 h (35 s/epoch × 1000 epochs, solo), so about 700 SU.
    - nnU-Net's epoch is a fixed number of iterations, so a 20-case run costs about the same as a
      90-case run.
  - **One checkpoint** is four anatomies × arms B and C, 8 runs: about 5,600 SU. Predicting the
    ground truth adds about 400 SU, so about **6,000 SU per checkpoint**.
  - **N = 20 alone** is about 6,000 SU. All three checkpoints (20 / 45 / 90) are about **18,000 SU**.
  - Check the allocation balance before starting.
- **A cheaper design, not built:** one 4-class model per arm instead of four binary ones.
  - That is 2 runs per checkpoint, about 1,500 SU.
  - It learns the axillary / inguinal distinction directly.
  - It needs a 4-label export, and it is no longer the same model type as today's four.

## Later: "can reads improve the models?" (arm E)

- Train the TIMC set plus Steve's NIH labels with 5 folds, keeping the TIMC fold splits
  (`splits_final.json` on the share).
- Score on each fold's held-out TIMC cases, against arm A's out-of-fold numbers.
- That needs a project whose case list is the TIMC set plus the reader's. Use `plan-training.py` on
  a new project chaining both, or a two-project export. Not built.

## Decided (Steve, 2026-12-25)

1. The ground truth is the four sets in the table above.
2. All four anatomies are endpoints. Many `MED_LYMPH` scans are full torso, and some have axillary /
   inguinal mix-ups, so they are good for training.
3. Checkpoints: N = 20 first, then 45 and 90 if needed.

## Open questions for Steve

1. **Abdominopelvic ground truth:** v1 (manual) or v6 (retro6, which trained today's model)? See
   "Abdominopelvic: which version is the ground truth?" above.
2. **Four binary models per arm, or one 4-class model?** About 6,000 vs 1,500 SU per checkpoint. See
   Budget.
