# NIH reader study: do non-expert reads of the NIH CTs train a model that holds up on the TIMC ground truth?

**Status (2026-12-26):**
- **Set up:** the projects, the app, and the training and export tooling, including one 4-class
  model per arm (built and tested on a local CouchDB, 2026-12-26).
- **Not started:** the reads (Steve; none saved as of 26 Dec) and the scoring script.
- **Decided:** everything, listed under "Decided" at the end. Steve's answers of 25 and 26 Dec:
  - The ground truth is the four TIMC sets below; for abdominopelvic, the v6 (retro6) version.
  - All four anatomies are endpoints.
  - Checkpoints are 20, then 45 and 90.
  - The reader arm trains **one 4-class model**, not four binary ones.

**Who reads:** Steve (`pieper`), as a non-expert. His labels are kept apart from Tagwa's expert round.

## The question

**Primary.** Train one 4-class model (axillary, mediastinal, abdominopelvic, inguinal) on the 90
NIH CT Lymph Nodes CTs (IDC `ct_lymph_nodes`, the `MED_LYMPH` cases) and on nothing else. Its labels
are Steve's per-model reviews in LNQ Annotate v2. How well does it do, anatomy by anatomy, against
the TIMC-annotated LNQ ground truth that today's models were trained on?

**Secondary.** Does Steve's review add anything over the models' own unreviewed output on the same CTs?

**Why it matters.** If non-expert review is enough to carry a model's skill to new data, Tagwa's
expert time can go to reviewing the retrained model's output. Correcting the first pass of every
case would no longer need her.

## Ground truth: the TIMC sets

"LNQ TIMC training data" means the expert-annotated sets that trained today's four models (Steve
confirmed this, 2026-12-25).
- **Each set is exactly the list its model trained on.** The export takes a model's id
  (`--annotation-ids modelgeneration:…`), so later saves in those projects can't change the ground
  truth.
- **All four resolve to files on the share:** 120, 20, 69 and 20 cases, checked with read-only dry-run
  exports on the box (2026-12-26).

| anatomy | project (the round before the NIH cases) | cases | who made the labels | model trained on it |
|---|---|---|---|---|
| mediastinal | `project:6ad8daf8-2c42-4dd5-bb40-5d9f22ac3435` (LNQ mediastinal v2; LNQ2023 fully annotated) | 120 approved | Tagwa Idris (from the LNQ2023 DICOM SEGs) | mediastinal-v1, 5 folds |
| axillary | `project:9d987353-7a11-411a-8a92-3b28a177fcc8` (LNQ axillary v2) | 20 approved | Tagwa Idris (phase 2 dual-label segmentations) | axillary-v1, 5 folds |
| abdominopelvic | `project:9ab0132f-2763-4802-9cc6-f2bebf13b479` (LNQ abdominopelvic v2; chained to "LNQ retro (imported)") | 69, the **v6** (retro6) version of each | v1 manual, then retro rounds 2–6, each reviewed and fixed by people | abdominopelvic-v1 (retro6, 5 folds), trained on v6 |
| inguinal | `project:6df510d9-c66b-485d-9e09-5f4998151103` (Inguinal LN retro1) | 20 approved (49 others not approved) | Syed (`syed-inguinal-v1`), some refined by Tagwa, with a second review | inguinal-retro1, 4 of 5 folds |

**Abdominopelvic: v6 is the ground truth (Steve, 2026-12-26).** Each of the 69 cases has a
six-version chain.
- **v1** is `approved`, with producer "manual", from `LNQ-retro/segmentations/`.
- **v2–v6** come from the retro rounds 2–6 (`LNQ-retro/retroN/retroN-segmentations/`). People
  reviewed and fixed every round.
  - Chronicle records them as producer *model* `retro2` … `retro6`, status `submitted_for_review`.
    That undersells them, but the records are immutable, so this note is the correction.
- **Why v6 and not v1.** The aim is to quantify the nodes as accurately as possible, then use the
  quantities (and perhaps radiomics) to study disease states and treatment response. Reproducing
  one person's outline is not the aim, and v6 is the best quantification there is.
- **v1 and v6 differ a great deal**, for the record: over the 69 cases the median Dice between them is
  0.16, v6 has 3.3 times v1's labelled volume, and v6 is larger in 52 cases. 8 cases are empty in
  both.
- **Which annotations:** exactly abdominopelvic-v1's training list,
  `modelgeneration:a3aab2fd-7c59-48fc-b596-53a7d2065011` (69 annotations, all version 6).
  - "The newest version of each case" would lose one: `case_0178` has a version 7 with no label (a
    review status saved from Slicer on 2026-05-09). That is why an earlier dry run found 68.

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
| abdominopelvic | 54 | 69 (v6) | 69 |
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
| **B** model only | the NIH cases Steve completed | the models' own p ≥ 0.5 output, unreviewed (the payload `seg0.nrrd` bits) | one 4-class run |
| **C** reader | the same NIH cases | Steve's v2 review, all four anatomies | one 4-class run |
| D (later) | the same NIH cases | Tagwa's expert review | one run |
| E (later) | TIMC + NIH (C's labels) | expert + reader | 5 folds, scored on the TIMC held-out folds |

**One 4-class model per arm (Steve, 2026-12-26).**
- **Why now and not before:** today's four models are binary because the TIMC sets label different
  scans for each anatomy. In this study Steve reads all four anatomies on every case, so every
  training case is labelled for every class.
- **B is 4-class too.** That keeps C − B a comparison of labels alone, with the same model type,
  cases and training.
- **A stays as today's four binary models.** So C vs A also compares a 4-class model with four binary
  ones.
- Details are under "The 4-class model" below.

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

## The 4-class model

- **Classes:** 1 axillary, 2 mediastinal, 3 abdominopelvic, 4 inguinal (the payload bit order, plus
  one); 0 is background. They are in `dataset.json` and in the job's `config.classes`.
- **Which cases:** a case counts only when **all four anatomies are complete** (each tab's save is
  `approved`). Its completion time, for "the first N", is the time of its last anatomy's save.
  `plan-training.py` reports the cases complete in only some anatomies and leaves them out.
- **Where it is filed:** under the mediastinal reader project, the first `--project-id`.
  - `config.classes` lists all four projects, and the ModelGeneration copies it.
  - The workspace is `…/nih-reader-study/pieper/multiclass/<label>`.
- **Reader labels (C):** the four saved anatomies merged into one label map.
  - LNQ Annotate gives each voxel one class, so they shouldn't overlap.
  - If two saves do claim a voxel (a stale head), the later save wins. The count is in
    `lnq_export.json` (`contested_voxels`) and is printed.
- **Model-only labels (B):** the four bits of the payload `seg0.nrrd`.
  - The payload builder already gives a voxel claimed by two models to the more probable one, so
    the bits never overlap: 0 of 23.2 million labelled voxels across the 90 cases (checked
    2026-12-26).
  - The export stops if it ever finds a voxel with two bits.
- **Tested** on a local CouchDB with synthetic saves built from real payloads. The tests covered:
  - a case with one tab left incomplete (left out);
  - a reassignment, and a stale overlapping save;
  - the model-only labels, and "the first N";
  - the planner's refusals;
  - nnU-Net's label checks: values, and size, spacing, origin and direction against each CT.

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
   When unsure, give a **confidence** first (shift+1 … shift+5; 1 low, 5 high). It is optional, and
   leaving it empty is fine.
4. On Finish, *Mark complete*, then *Save & next*.

The same scope as Tagwa's round 1 applies: no pixel editing "unless it's very bizarre", so the time
per case stays comparable.
- **Training counts only complete anatomies.** An anatomy's save is `approved` only when nothing is
  left unset in it and its tab is marked complete.
- **Mark complete on all four tabs of every case.** *Mark complete* is per model tab, not per case.
  - The 4-class model uses a case only when all four of its anatomies are complete. One tab left
    unmarked drops the whole case.
  - The worklist shows each anatomy's progress.

**Order:** worklist order (`MED_LYMPH_001`, …). That makes "the first N cases" well defined for the
learning curve.

**Time** is logged with every save (events and `timing.active_s`), and since 2026-12-26 with every
decision (`time_s`, and `open_s` while the finding was open). Nothing to record by hand.

**Confidence and checking (2026-12-26).**
- Every decision can carry a confidence of 1–5.
- The **Decisions** tab lists the decisions in the order made, filtered by confidence.
- **An expert can check the reads:** the worklist link "check pieper's reads"
  (`/annotate/lnq-annotate-worklist.html?review=pieper`) starts at confidence ≤ 3.
  - Enter on an unchanged decision is an agreement.
  - Anything else overrides it, and Steve's decision stays in the decision's `history`.
  - The checker's save is the next version of Steve's chain.
- **Arm C is unaffected.** `--annotator pieper` takes Steve's own versions, and C's frozen list
  names them by id.
- **A later arm, C′ (Steve's reads after an expert checked those rated ≤ N):** C's cases, but each
  case's newest version (the checked one). The measure is what an expert's partial check adds, and
  at what cost in expert time (the checks' `time_s`).
  - **Not built:** `--same-cases-as` copies C's exact ids, which are Steve's versions. C′ needs a
    `plan-training.py` option that takes the current heads of those cases instead.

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
- **Multi-class jobs** (`--project-id` once per anatomy) carry `config.classes`. The runner hands the
  export every class's project, and the export writes one dataset with a label per class.

**Datasets**
- Every exported dataset has `lnq_export.json`: the selection, each case's annotation id and the
  label's sha256.
- Web labels are fetched from CouchDB, and their sha256 is checked against the Blob id.

## Running it

**0. Before the first training run:** update the public gist that trainer instances fetch their
scripts from (see `docs/training.md`). The export and the runner changed on 2026-12-25 and 26:
```sh
gh gist edit ea740fee37abde0f4aa2612338b410a7 bin/trainer-runner.py
gh gist edit ea740fee37abde0f4aa2612338b410a7 bin/export-nnunet-dataset.py
```

**1. Checkpoints for the learning curve:** N = 20 completed cases first. Twenty was enough for a
good start on some earlier models. Then N = 45 and N = 90, if 20 isn't enough. At each N, plan arm C,
then arm B on exactly C's cases. Run this from the Chronicler repo; each command prints its job and
its `bin/trainer.sh create …` line. Drop `--yes` for a dry run first.
```sh
N=20; X=nih-reader-2026-12; PAY=/media/share/LNQ-data/web-payloads/ct_lymph_nodes/v1
P4="--project-id project:ef52eb9d-c3a6-406e-9077-0a79156524d4 --project-id project:aa41dbd3-3238-40af-9904-8bb917870042 \
    --project-id project:58e304b5-943d-46fa-97e9-36993c1a249d --project-id project:df2e538b-8664-4aa0-bfe1-81f00d276019"
# arm C: the first N cases Steve completed in all four anatomies, his labels
bin/plan-training.py $P4 --annotator pieper --max-cases $N \
    --label nih-pieper-4class-reader-n$N --experiment $X --arm reader --yes
# arm B: exactly the same cases, the models' own p >= 0.5 output as labels
bin/plan-training.py $P4 --same-cases-as nih-pieper-4class-reader-n$N --labels-from-model $PAY \
    --label nih-pieper-4class-modelonly-n$N --experiment $X --arm model-only --yes
```
(In zsh, use `${=P4}`, or put the four `--project-id`s on each line.)
- **"The first N"** means the first N cases whose four anatomies are all approved, ordered by each
  case's last save. Planning when exactly N are done takes all of them.
- **`--same-cases-as` takes a job id or a run label.** It refuses a job planned on other projects.
- **`--folds all`** (the default) trains one model on every case, which fits an external test set.
- **Two instances per checkpoint**, one per arm, so the share's I/O is not a concern. (Four parallel
  folds once ran 3× slower on it.)

**2. Predict the ground truth** on the same instance, before shelving it:
1. **Export each ground-truth set once** into a shared test workspace
   (`T=/media/share/LNQ-data/LNQStudio-work/nih-reader-study/testsets/nnUNet_raw`). Each uses exactly
   the list its model trained on. All four were dry-run on the box on 2026-12-26: 120, 20, 69 and 20
   cases.

   | anatomy | command (`E="bin/export-nnunet-dataset.py --output-root $T"`) |
   |---|---|
   | mediastinal | `$E --project-id project:6ad8daf8-2c42-4dd5-bb40-5d9f22ac3435 --dataset-id 900 --task-name TIMCmediastinal --annotation-ids modelgeneration:af15e855-bbfa-457c-9bc0-d35298e4f281` |
   | axillary | `$E --project-id project:9d987353-7a11-411a-8a92-3b28a177fcc8 --dataset-id 901 --task-name TIMCaxillary --annotation-ids modelgeneration:2d0bc60c-46a8-424c-b765-174915a9a86f` |
   | abdominopelvic | `$E --project-id project:9ab0132f-2763-4802-9cc6-f2bebf13b479 --dataset-id 902 --task-name TIMCabdominopelvic --annotation-ids modelgeneration:a3aab2fd-7c59-48fc-b596-53a7d2065011 --status submitted_for_review` |
   | inguinal | `$E --project-id project:6df510d9-c66b-485d-9e09-5f4998151103 --dataset-id 903 --task-name TIMCinguinal --annotation-ids modelgeneration:6b5869fe-5ada-4420-97a2-ff2aeef37687` |

   The model ids are fold 0 of mediastinal-v1 and axillary-v1, abdominopelvic-v1 (retro6), and fold 0
   of inguinal-retro1. Every fold of a model has the same list.

2. **Predict with each arm's model:** `nnUNetv2_predict -d <arm dataset> -c 3d_fullres -p nnUNetResEncUNetMPlans -f all -i $T/<test dataset>/imagesTr -o <arm workspace>/pred-timc/<test dataset>`.
   - The one 4-class model predicts all four sets (229 cases), and each set is scored on its own class.
   - Expect about 3–4 GPU-hours per arm.

**3. Score each arm against the TIMC labels** (paired by case). For a 4-class arm, set *k* is scored on
class *k* of the prediction:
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
- **Primary:** mean per-case Dice on each anatomy's ground truth, using that anatomy's class. Each
  anatomy is reported on its own, with no pooled number.
- **Secondary:**
  - sensitivity for nodes with short axis ≥ 10 mm, and false-positive findings per case;
  - **any-class Dice:** the prediction's four classes merged against the same ground truth. A node
    found but given the wrong class counts as a miss in the primary Dice and as a hit here, so the
    gap between the two measures class confusion (e.g. axillary vs inguinal). It also compares
    detection fairly with arm A's binary models.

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
    - Four classes instead of one barely change that.
  - **One checkpoint** is two runs, arms B and C: about 1,400 SU. Predicting the four ground-truth
    sets adds about 400 SU (3–4 GPU-hours per arm), so about **1,800 SU per checkpoint**.
  - **All three checkpoints** (20 / 45 / 90) are about **5,400 SU**, against about 18,000 for four
    binary models per arm.
  - Check the allocation balance before starting.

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

## Decided (Steve, 2026-12-26)

4. **Abdominopelvic ground truth is v6.** The retro rounds were reviewed and fixed by people, and the
   aim is the most accurate quantification, not a match to one person's outline.
5. **The reader arm is one 4-class model.** Steve reads all four classes on every case.

## Defaults I chose (say if you'd rather not)

- **Checking starts at confidence ≤ 3, and decisions without a confidence are hidden.** "No
  confidence too" shows them. The checker can change both, and the page remembers the choice.

- **Arm B is 4-class too,** so C − B compares labels alone.
- **Each ground-truth set is its model's frozen training list,** not "whatever is approved in that
  project now".
