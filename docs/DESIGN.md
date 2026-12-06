# bleedBENCH redesign: an independent second judge for medic

This document explains the v3 shape of the repository. It replaces the v2.1
specification, which is now under `archive/v2.1/`.

## What bleedBENCH is for

bleedBENCH has two jobs.

1. It is a clean, versioned home for the print-job corpus.
2. It is an independent second judge for medic. A filler hands back a bled
   page. bleedBENCH tells you whether the trim is untouched, whether paper
   edges stayed paper, and how far the ring is from the real bleed, with
   intervals that respect client families.

It does not train models. It does not generate synthetic pages. It does not
grow a specification. v2.1 did all three, and the result was 1,703 lines of
spec, a training package, and a synthetic-page generator whose rankings did
not transfer to real pages (Spearman 0.64, below the 0.8 target). The
measurements that did work are kept.

## Target layout

```text
bleedbench/
  __main__.py        CLI: init-salt, intake, review, manifest build|check, power, register, score
  config.py          paths, bleed_px
  colour.py          CIEDE2000
  geometry.py        TrimBox, Geometry, canvas_masks, rot, unrot (tile placement removed)
  content.py         content class of a strip from its GT (moved out of features.py)
  privacy.py         hashed ids, strict export validator
  store.py           InputStore, LabelStore (label access refused during inference)
  seeds.py
  ingest/            intake, inventory (incremental), exclusions, probe, review queue
  render/            trim-aligned PDF render
  label/             edge classes, vector evidence, render + label pipeline
  families.py        client-family clustering
  splits.py          dev / test split by family
  census.py          corpus description (edge classes, depth, quiet share)
  manifest.py        NEW  versioned manifest of every file and page
  judge.py           NEW  Filler contract, incumbent, scorer, runner
  registration.py    NEW  frozen pre-registration, one scoring pass per hold-out
  power.py           NEW  families needed for an effect size
  baselines/         classical fills as page fillers; edge_repeat is the incumbent
  harness/metrics.py per-strip metrics A to D, restraint, severe
  harness/stats.py   Clopper-Pearson, ICC, family-cluster bootstrap
  harness/learned.py sealed(): label-store tripwire around a filler call
aggregates/
  census_c0.json        corpus description, k-anonymous
  manifest_summary.json counts from the manifest, k-anonymous
docs/DESIGN.md
archive/v2.1/           everything removed, with a README that maps old names
```

## What is removed and why

| Removed | Reason |
|---|---|
| `bleedbench/train/` (models, FFC, data, trainers, gates) | Model training. Out of scope. |
| `bleedbench/bleedgen.py` | Synthetic pages. They do not rank methods like real pages. |
| `bleedbench/harness/gate.py`, `report.py`, `aggregate.py` | Gate tuning and the dev table for trained models. |
| `bleedbench/harness/run.py` | The tile runner. The judge scores whole pages, so the four-orientation trick, tile placement, `run_parallel` and part merging have no caller. |
| `bleedbench/baselines/lama.py`, `bleedbench/safe_ckpt.py` | A model filler and its weight loader. medic brings its own models. |
| `bleedbench/features.py` gate half | `tile_features` fed the gate. The content-class half moves to `content.py` because the metrics need it. |
| `geometry.py` tile placement (`place_tiles`, `cut_tile`, `cut_all`, `latent_regen`, `whole_page_margins`) | Only the tile runner called them. |
| `SPEC.md`, `reviews/`, `docs/review-checklist.md`, `HANDOFF.md`, `tools/verify_spec_numbers.py` | The v2.1 spec and its audits. Kept in the archive for the rule history (V1 to V14, DD decisions). |
| `aggregates/dev_c0.json`, `transfer_c0.json`, `cost_c0.json` | Model comparison tables. |
| `pyproject.toml` `ml` extra | Torch is no longer a dependency of this repo. |
| tests for the modules above | A test for deleted code tests nothing. They move to `archive/v2.1/tests/`. |

Kept on purpose. `census.py` describes the corpus (edge classes, hidden-bleed
depth, quiet share) and is the numerical backing for the manifest summary.
`baselines/classical.py` holds reference fillers that are not models, and the
incumbent lives there.

## The filler contract

```python
def fill(page: np.ndarray, trim: TrimBox, bleed_px: int) -> np.ndarray
```

- `page` is an `(H, W, 3)` uint8 RGB array. When the judge calls a filler,
  `page` holds the trim content only. No pixel outside the trim ever leaves
  the label store, so a filler cannot read ground truth by accident.
- `trim` is a half-open pixel rectangle `(x0, y0, x1, y1)` inside `page`.
- `bleed_px` is the ring width to add on every side.
- The result has shape `(th + 2b, tw + 2b, 3)`, and the trim pixels at
  offset `(b, b)` are bit-identical to the input.

This is medic's existing `fill(image, trim, bleed_px)` signature, so medic's
fills plug in without a wrapper. bleedBENCH defines its own `TrimBox`
(`geometry.TrimBox`) and never imports medic.

Two ways to supply a filler.

- In process. Any callable with the contract. `judge` wraps each call in
  `harness.learned.sealed()`, which makes `LabelStore` refuse to open. That
  is a tripwire, not a sandbox. A filler that already holds a store handle
  or reads `_private/` directly is still in process.
- Out of process. `SubprocessFiller(command)` writes `page.png` and
  `args.json` to a temporary directory, runs the command, and reads
  `out.png` back. medic's side is a small script that reads those two files
  and writes the third. Nothing of bleedBENCH runs in that process.

## How a page is scored

The judge takes the ground-truth canvas from the label store (trim plus the
real bleed ring), gives the filler the trim content, and gets back a bled
page. Then it checks four things.

1. **Trim untouched.** The output shape is right and every trim pixel equals
   the input. One changed pixel fails the page.
2. **Paper edges stay paper.** On each edge labelled `NO_INK`, count ring
   pixels more than 2 ΔE00 from paper where the real bleed is paper, 1 px
   clear of the real bleed's own ink (`no_ink_false_ink`, `no_ink_blob_px`).
   As built, this is not v2.1's `stop_false_ink`, which counted all ink.
   On the live corpus that rule failed the real bleed itself on 3 of 18
   pages. A `NO_INK` edge can carry a small inked feature (the class allows
   2 percent of the trim edge), and the top and bottom strips own corners
   that sit next to `FULL` sides.
3. **Error inside the real bleed ring.** Each edge is a strip. The top and
   bottom strips include their corner squares, so the four strips partition
   the ring. Each strip is scored with the existing `metrics.prepare` and
   `metrics.score` on the V12 scored width, with 16 rows of trim context so
   the seam metrics have a known side. `FULL` edges carry the fidelity
   metrics (MAE, ΔE00, SSIM, seam step). `AMBIGUOUS` edges are measured and
   reported apart. `STOP` edges have no ground truth and are counted only.
   An edge with a V5, V11 or V13 flag, or a scored width of 0, is not
   scored, and render padding is masked out of every strip.
   As built, the window carries 64 rows of trim, not 16. The metrics read
   only 8 (`prepare` crops there), so they are unchanged. The content class
   reads a 64 px known band, as it did on v2.1 tiles. A filler returns `b`
   pixels and the canvas band is `B = b + a`. The apron beyond the output
   is taken from ground truth, so SSIM windows at the outer edge of the
   ring see neutral context, not black.
4. **Intervals from whole families.** The unit is the page. The judge
   bootstraps families with `stats.cluster_bootstrap`, once for each method
   and once for the paired difference against the incumbent on the same
   pages, with the same seed so the draws pair.

A page fails when a trim pixel changed, when the filler broke the contract
(wrong shape or dtype, no output) or raised, or when it put ink on a
`NO_INK` edge where the real bleed is paper. A page with no scored `FULL` edge has no MAE, not an MAE of 0,
and drops out of the fidelity cells and the paired difference. The v2.1 A6
absolute rules are kept as a diagnostic (`a6_fail`), not as a page failure.

A page is severe when its MAE is more than `2 x incumbent MAE + 2` on the
same page. The incumbent is `edge_repeat`, and it runs beside every method
in every pass. The v2.1 oracle over seven methods is gone with the tile
runner.

## Pre-registration

A scoring pass on the hold-out needs a frozen registration first.

```json
{
  "registration_id": "reg_<sha12>",
  "manifest_sha256": "<corpus state>",
  "splits_sha256": "<split state>",
  "artifacts_sha256": "<every input and label file the judge reads for the hold-out>",
  "holdout": "test",
  "methods": ["medic_router"],
  "incumbent": "edge_repeat",
  "pass_rule": {"kind": "paired_ci", "metric": "mae", "direction": "lower", "level": 0.95,
                "require_no_hard_fail": true, "min_families": 5},
  "power": {"metric": "mae", "effect": 1.0, "sd_family_delta": 0.8, "alpha": 0.05, "power": 0.8,
            "families_needed": 6, "families_available": 13, "mde_available": 0.58},
  "seed": 0,
  "n_boot": 2000,
  "frozen_sha256": "<hash of this file with this field null>"
}
```

The pass rule is one-sided at `level`. For a lower-is-better metric, the
95th percentile of the family-bootstrap paired difference must be below
zero. That is the same one-sided α = 0.05 the power calculation assumes. A
two-sided 95 percent interval would test at 0.025. With
`require_no_hard_fail`, a hold-out page that failed the trim or the contract
also fails the rule, so a filler cannot drop hard pages out of the paired
difference by crashing on them. The percentile bootstrap is liberal with
few families, which the `few_cluster` flag on every cell reports. A paired
difference over fewer than `min_families` families fails the rule
(`few_families`) whatever its bound: with one family every resample draws
it, and the bound is that family's mean. The default of 5 matches the
export threshold. It is a protocol choice, frozen with the rule, and a
registration may raise it.

The hold-out is always `test`. Dev runs read every other split, so no dev
run can touch a registered hold-out, and the preflight page is a dev page.
`registration.freeze()` refuses a second registration for the same corpus
state; its duplicate check and its write hold one lock, and the file appears
complete or not at all. `judge.score()` checks the frozen hash, checks that
the manifest and splits on disk still match after it reads the split, copies
the hold-out's input and label files (canvas, metadata, GT, padding mask,
labels) into the pass folder, checks the copies against the frozen
`artifacts_sha256` and scores from them, so a store write after the check
cannot reach the pass. It refuses if a result already exists for that
registration. Changed hold-out files are restored, not re-registered: the
same corpus state cannot be registered twice, so an intended change goes
through a rebuilt manifest first. A second process on the same
registration is refused while the first holds the pass; the operating
system drops that lock if the first one dies, so a crashed pass resumes.
Resuming continues the same pass with the same filler implementations. A
new pass needs a new corpus state.

`families_available` counts hold-out families with at least one scorable
`FULL` edge, from labels only. Every pass-rule metric is a `FULL`-edge
metric, so a family without one has no paired difference. On the current
corpus that is 13 of the 18 hold-out families, and 5 of the 16 dev families.

Before touching the hold-out, `score` runs every filler on one dev page.
A filler that cannot produce a bled page there (a mistyped command, a
crash) stops the pass, so it cannot fail every hold-out page and spend the
registration. A split with no page outside the hold-out stops the pass too.

The judge evaluates the pass rule and writes `pass: true` or `false` beside
the numbers it used, in the result's `verdict`, next to the paired cell for
the registered metric. A rule that misses narrowly is written as a miss. The
result is `_private/registered_runs/<registration_id>/result.json`, apart from
dev runs, written last and in one step, and it passes the export validator.
Its per-page rows are in `pages.csv` beside it, and `registration.json` names
the registration that folder belongs to. A partial `pages.csv` from the same
registration means resume, one from anywhere else means refuse, and a result
file means refuse. The preflight runs until the first hold-out row is saved,
so a pass that stopped before scoring anything still checks its fillers on a
dev page first. Only hold-out pages and the registered methods enter the
verdict. The preflight also stops a filler that changes a trim pixel.

## Growing the corpus

```bash
python -m bleedbench intake <files or directories>   # copy, hash, probe, contact sheet
# fill the decision column in _private/review/pii_queue.csv
python -m bleedbench manifest build                  # families, labels, splits, manifest
python -m bleedbench score --dev dev1 --filler stretch --filler "medic=python medic_fill.py"
```

The order inside `manifest build` is forced. Families come first, then
labels for new pages, then splits, then the manifest. The manifest rows
carry each page's split, and a re-cluster makes `splits.load()` refuse the
old splits. A dev run scores the dev split as often as you like and reports
`sd_family` for the paired difference, which is the input to `power` and
`register`. A run ID resumes: repeating `--dev dev1` scores only the
(page, filler) pairs it has not scored yet, so each filler revision needs a
new run ID. `<run>/fillers.json` records each filler, and the run refuses
to resume with another implementation while it holds any row of that
method, whichever pages a call asks for, or once the split moved under it,
so a stale run ID fails rather than reporting old rows. An external filler is
recorded by its command, the content of the files the command names, and
every file or folder pinned with `--pin NAME=PATH`. A Python filler is
recorded by the module, name and start (line and column) of the code under its partials,
the source file that defines it, its configuration and its `pins` attribute. The configuration is its `version` attribute when
it declares one (for a bound method, its instance's). Otherwise it is a
partial's arguments and the attributes of a callable object or of the
instance a method is bound to (arrays by content). Partials are looked
through: what they wrap still brings its `version`, attributes and `pins`. A closure's captured settings
cannot be read, so a closure that carries any needs a `version`. Nothing can see code or weights a command loads on its own, so a
filler that loads any must pin them; an unpinned change resumes as if
nothing changed.

`intake` is incremental. A file whose size and mtime match its last
inventory record keeps its hash; `intake --rehash` hashes everything again
and re-extracts every archive member (after a restore that kept both). The
inventory is written in one step, and its records carry the cache version
that wrote them: records from an older writer are never reused, so the first
run after an upgrade hashes and lists everything once. A file whose content
the corpus still holds (a copy the inventory saw still hashes to it) is not
copied, and a name clash never overwrites. `manifest build`
re-clusters families, labels pages that have no label yet, writes the
manifest, rebuilds the splits, and prints the power line for the hold-out.

The manifest is `_private/manifest.jsonl`, one row per file. Each row holds
the file hash, the hashed family id, the page count, the review decision,
and per page the trim size in inches, the bleed inset in inches per edge,
the scored ring width in pixels, the ground-truth source, the edge class and
the invalid reasons per edge (the judge reads both, so a registration's
manifest digest covers them), and `art_past_trim` per edge (true when the
class is `FULL` or `AMBIGUOUS`). The exported summary counts edge classes
only: art past the trim is the sum of two classes, so counting it too would
give a suppressed class back. An inferred-trim page's trim size is the media less the
standard bleed. Manifest version 4 added the per-edge reasons and that trim
size, so a manifest built before it reads as stale until `manifest build`
runs. Rows
that cannot enter the judge say why (`excluded_by_review`, `no_real_bleed`,
`unverified_trim`). `manifest_sha256` is the SHA-256 of the canonical JSON.
Registrations and results name it, so a result always points at one corpus
state.

## Power

`power.families_needed(effect, sd_family_delta)` returns the number of
families a one-sided paired test at α = 0.05 needs for 80 percent power to
detect a per-family mean difference of `effect`. It uses the normal
approximation with Guenther's small-sample correction,
`n = ((z_0.95 + z_0.80) σ / δ)² + z_0.95² / 2`. A simulated paired t test
confirms it gives about 80 percent power. For δ = 1.0 and σ = 0.8 that is
6 families. `power.mde(n, sd)` is the
inverse. `power.zero_event_families(target)` returns the smallest family
count whose Clopper-Pearson upper bound on zero events is at most `target`.
`sd_family_delta` comes from a dev run. The registration records all of it,
at α = 1 − the pass rule's `level`.

The formula treats each family mean as one equally weighted observation,
while the registered statistic weights pages, so a family with more pages
counts for more. With very uneven family sizes the power line is an
approximation, and the hold-out has fewer effective families than it
counts.

## Privacy and leakage closures from issue #1

- Export. Every leaf object in an exported aggregate that carries a number
  now carries `n_families >= 5` or is exactly `{"suppressed": true}`.
  Groups that only hold other objects are not cells. Keys and values share
  one string allowlist with no whitespace. `census_c0.json` is regenerated
  so its five bare cells carry `n_families`.
- Labels. A filler sees trim content only. `sealed()` is the tripwire for
  in-process fillers. `SubprocessFiller` keeps bleedBENCH out of the
  filler's process, but it is not a sandbox: the command runs with the
  judge's filesystem permissions and could read `_private/label_store`
  directly. An untrusted filler needs its own filesystem boundary (another
  user account, a container).
- Gates. `gate.assert_gate_code` was never called. The gate is gone, and the
  pre-registration replaces its job of fixing the rule before the numbers.
- Split hygiene. A family never spans dev and test. `splits.load()` refuses
  a split file built on a different family assignment.

## Splits

Two partitions, `dev` and `test`, assigned by family with the existing
seeded greedy stratification on (pages, FULL edges, NO_INK edges). A family
larger than 20 percent of the hold-out is held in `dev` and reported. Only
pages with a review decision of `include` and a real bleed box (or a
verified inferred trim) enter a split.

## Tests

Kept from v2.1. Geometry ring masks, CIEDE2000 reference pairs, the
analytic metric self-tests, classical fills, label raster cases, the
`sealed()` tripwire, privacy validator, private leakage checks, render
offset boxes, stats, and the pre-commit guard.

Archived with their modules. Tile placement, the training data sampler, the
model architectures, the tile runner merge, the aggregate oracle and gate.

New. `test_manifest`, `test_judge` (contract, trim identity, restraint,
per-strip scoring, resume, sealed, subprocess round trip),
`test_registration` (freeze, tamper, second registration refused, second
pass refused), `test_power` (closed form against a simulated check),
`test_intake` (new files only, name clashes, incremental inventory). The
private suite adds a manifest-current check and a judge run on live dev
pages.

## Delivery

One branch, `redesign`. Commits in this order. Archive, splits and export
guard, manifest, judge, registration and power, intake, docs. Each commit
passes the public suite. The private suite runs against the live `_private/`
state before the last commit.
