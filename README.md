# bleedBENCH

An independent second judge for **bleed fillers in print production**, and a versioned home for the print-job corpus it judges on.

A filler takes a page's trim and hands back the page with a bleed ring (0.125 in, 38 px at 300 DPI) added on every side. bleedBENCH checks three things on real print jobs whose files carry the real bleed. The trim must be untouched. Paper edges must stay paper. And it measures how far the ring is from the real bleed. Intervals resample whole client families, and every method is compared with `edge_repeat` on the same pages.

The corpus, and everything derived from it except k-anonymous aggregates, never leaves the machine.

Read [`docs/DESIGN.md`](docs/DESIGN.md) for the v3 shape. The v2.1 specification, its training code, synthetic pages, tile runner and audits are in [`archive/v2.1/`](archive/v2.1/).

## Install and test

```bash
python -m venv .venv
.venv/Scripts/python -m pip install -e ".[dev]"    # Windows; use .venv/bin/python elsewhere
.venv/Scripts/python -m pytest                     # public tests, no corpus needed
```

## The filler contract

```python
def fill(page: np.ndarray, trim: TrimBox, bleed_px: int) -> np.ndarray
```

`page` is `(H, W, 3)` uint8 RGB holding the trim content only. `trim` is a half-open `(x0, y0, x1, y1)` rectangle inside it. The result is `(th + 2b, tw + 2b, 3)`, and the trim at offset `(b, b)` must be bit-identical to the input. This is medic's `fill(image, trim, bleed_px)`, so medic's fills plug in without a wrapper.

An external filler is a command. bleedBENCH writes `page.png` and `args.json` (`{"trim": [x0, y0, x1, y1], "bleed_px": b}`) to a temporary directory and runs `command <dir>`. The command writes `out.png` there. The command runs with your own filesystem permissions, so it could read the labels in `_private/` directly. It is not a sandbox, and an untrusted filler needs a boundary of its own (another user account, a container).

## Using it

Set `BLEEDBENCH_CORPUS` to the corpus folder. Private outputs go to `_private/`, which is gitignored. `BLEEDBENCH_PRIVATE` moves them elsewhere. Only `_private/` is ignored, so put that folder outside the repository or add it to `.gitignore`.

```bash
python -m bleedbench init-salt
python -m bleedbench intake <files or folders>     # copy new jobs in, hash, probe, contact sheet
# fill the decision column in _private/review/pii_queue.csv (include / exclude / include_no_export)
python -m bleedbench manifest build                 # families, labels, splits, manifest, power line
python -m bleedbench score --dev dev1 --filler stretch --filler "medic=python medic_fill.py"
python -m bleedbench power --effect 1.0 --sd 0.8     # sd: the dev run's sd_family for the delta
python -m bleedbench register --method medic --effect 1.0 --sd 0.8
python -m bleedbench score --registration reg_<id> --filler "medic=python medic_fill.py"
python -m pytest -m private                          # leakage checks and a live judge smoke test
```

A dev run scores any fillers on the dev split as often as you like. A run ID resumes: repeating `--dev dev1` scores only the (page, filler) pairs it has not scored yet, so give each new filler revision a new run ID and reuse one only to finish the same run. A run records each filler and refuses to resume with a different one, or after the split moved under it. An external filler is recorded by its command, the files the command names, and every file or folder given with `--pin NAME=PATH`. A Python filler is recorded by the source file that defines it and its configuration: a `version` attribute if it has one, or else a partial's arguments and the attributes of the object it is or is bound to. Code or weights a command loads on its own are invisible unless pinned, so pin them, for example `--filler "medic=python medic_fill.py" --pin medic=../medic/medic --pin medic=../medic/weights`. The hold-out is always `test`, which dev runs never read, and it is scored once per registration. `register` freezes the corpus state, a digest of the hold-out's input and label files, the methods, the pass rule and the power calculation. `score --registration` refuses a tampered registration, a corpus or label file that moved since, a split with no dev page to check the fillers on first, a second process while one is running, and a second pass. It scores copies of the hold-out files checked against the digest. If those files changed, restore them: the same corpus state cannot be registered twice, so an intended change needs a rebuilt manifest before a new registration. The pass rule is one-sided at 95 percent. The upper bound of the family-bootstrap paired MAE difference against `edge_repeat` must be below zero over at least five families (`min_families`, a protocol choice frozen with the rule), and no hold-out page may fail the trim or the contract.

## Layout

```text
bleedbench/judge.py          filler contract, SubprocessFiller, per-strip scoring, runs, summaries, the registered pass
bleedbench/registration.py   frozen pre-registration, one per corpus state; the hold-out is `test`
bleedbench/power.py          families needed for an effect; MDE; zero-event bounds
bleedbench/manifest.py       one versioned row per corpus file; manifest_sha256
bleedbench/ingest/           intake, inventory, exclusions, probe, review queue
bleedbench/render, label/    trim-aligned rendering; edge classes, depth, vector evidence
bleedbench/families.py, splits.py, census.py
bleedbench/baselines/        classical fills as fillers; edge_repeat is the incumbent
bleedbench/harness/          per-strip metrics, statistics, the label-store seal
aggregates/                  k-anonymous exports: census_c0.json, manifest_summary.json
tools/check_no_private.py    pre-commit guard against corpus-derived files
```

## Privacy

`_corpus/`, `_private/`, `runs/`, images, PDFs, archives and weights are gitignored. `tools/check_no_private.py` blocks staged files from private paths, binary types, files over 2 MB, and any private token, searched in the name and text of every file that is not a blocked binary type. The tokens are client names, people and anything else that must never be committed, one per line (`#` starts a comment, case is ignored), in `tokens.txt` in the private folder: `_private/tokens.txt`, or `$BLEEDBENCH_PRIVATE/tokens.txt` when that is set. Nothing creates the list. Without it the guard prints a note and checks only paths, types and sizes. The guard only checks when it runs, and nothing installs it, so run `python tools/check_no_private.py` on the staged files before each commit. To make that automatic, write this to `.git/hooks/pre-commit` and make it executable with `chmod +x .git/hooks/pre-commit` (add an `export BLEEDBENCH_PRIVATE=...` line if you use one):

```sh
#!/bin/sh
exec python tools/check_no_private.py
```

Every exported aggregate passes `privacy.validate_export`. A cell is an object whose values are scalars or lists of scalars (an interval's bounds) and include a number. Every cell carries `n_families >= 5` or is exactly `{"suppressed": true}`, so `{"p": 0.5, "ci95": [0.1, 0.9]}` is refused. The one exemption is an object under a `method` key, which describes the method rather than a population. The archived v2.1 aggregates predate this check. Where a table's total is public, more cells are suppressed until the suppressed ones together cover five families, so no count can be read back by subtraction. A table is suppressed whole, its keys with it, when every cell would be hidden or when the hidden cells could only hold one page each. A file with no family counts toward no family. Strings pass an allowlist with no whitespace or paths. Family and file ids are HMAC-SHA256 with a salt that is never exported.

## Licence

Apache-2.0. See [`LICENSE`](LICENSE).
