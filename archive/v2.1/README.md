# Archive: bleedBENCH v2.1

Everything in this directory was live at commit `419f891` (the merge of PR #4,
"Issue #1 follow-ups") and moved here by the v3 redesign. See
`docs/DESIGN.md` for why each piece left. Nothing under `archive/` is
importable as `bleedbench.*` or collected by pytest.

| Path | What it was |
|---|---|
| `SPEC.md` | The v2.1 specification. Rule names that live code still cites (V1 to V14, DD74, DD84, DD86) are defined here. |
| `HANDOFF.md` | v2.1 state and next steps. |
| `reviews/`, `docs/review-checklist.md` | Independent audits of v2.0 and v2.1. |
| `bleedbench/train/` | Strip U-Net, LaMa FFC port, tile sampler, trainers, gate training. |
| `bleedbench/bleedgen.py` | Procedural synthetic pages with census-fitted priors. |
| `bleedbench/harness/gate.py`, `report.py`, `aggregate.py`, `run.py` | Confidence gate, dev report, tile aggregation with the seven-method oracle, and the tile runner. |
| `bleedbench/baselines/lama.py`, `bleedbench/safe_ckpt.py` | big-LaMa filler and its restricted weight loader. |
| `bleedbench/features.py` | Gate features. Its content-class half lives on as `bleedbench/content.py`. |
| `tools/verify_spec_numbers.py` | Arithmetic checks for the spec. |
| `aggregates/dev_c0.json`, `transfer_c0.json`, `cost_c0.json` | Model comparison tables on the C0 corpus. |
| `tests/` | Tests for the modules above. |

To read the v2.1 tree as it ran, use `git show 419f891:<path>`.
