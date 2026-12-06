"""Family-disjoint splits: dev and test (the hold-out), by client family.

A family never spans the two. Greedy, seeded, stratified on (families, FULL edges, NO_INK edges).
A family larger than CAP of the hold-out would dominate it, so it is held in dev and reported.

Only a page with a human review decision of `include` and real ground truth enters a split:
its file carries a BleedBox, or its inferred trim was verified by hand. `include_no_export`
pages stay in the corpus and out of the judge, because every judge result is an exportable
family aggregate. `eligibility()` names the reason for every other page.
"""
from __future__ import annotations

import hashlib
import json
import warnings
from collections import defaultdict

from . import families as F
from .config import private_dir
from .ingest import review
from .label import pipeline as LP
from .privacy import K_ANON_FAMILIES
from .seeds import unit

PARTS = {"dev": 0.5, "test": 0.5}
HOLDOUT = "test"
CAP = 0.20
SEED = "bleedbench-splits-v3"
USABLE = "usable"
REAL_SOURCES = ("real_bleedbox", "inferred_trim")


def _verified_inferred() -> set[str]:
    f = private_dir("review") / "inferred_verified.txt"
    return {l.strip() for l in f.read_text().splitlines() if l.strip()} if f.exists() else set()


def eligibility(rec: dict, decision: str | None, verified: set[str]) -> str:
    """Why a labelled page can or cannot enter the judge."""
    if decision != "include":
        return "excluded_by_review" if decision in (None, "exclude") else "include_no_export"
    src = rec["gt_source"]
    if src == "inferred_trim" and rec["page_key"] not in verified:
        return "unverified_trim"
    if src not in REAL_SOURCES:
        return "no_real_bleed"
    return USABLE


def usable_pages() -> list[dict]:
    dec = review.decisions()
    verified = _verified_inferred()
    fam = F.load()
    out = []
    for r in LP.load():
        if "edges" not in r or eligibility(r, dec.get(r["sha256"]), verified) != USABLE:
            continue
        ok = [e for e in r["edges"] if not e["invalid"]]
        out.append({"page_key": r["page_key"], "sha256": r["sha256"], "family": fam.get(r["sha256"]),
                    "gt_source": r["gt_source"],
                    "full": sum(e["class"] == "FULL" for e in ok),
                    "no_ink": sum(e["class"] == "NO_INK" for e in ok)})
    return out


def _assign(fams: dict[str, dict], targets: dict[str, float],
            allowed: dict[str, tuple[str, ...]] | None = None) -> dict[str, str]:
    """Greedy, largest family first: put each family where the squared deviation of
    (families, FULL edges, NO_INK edges) from the target shares is smallest. Family count
    weighs three times an edge count, because the judge's intervals resample families."""
    keys = ("families", "full", "no_ink")
    weight = {"families": 3.0, "full": 1.0, "no_ink": 1.0}
    tot = {k: sum(f[k] for f in fams.values()) for k in keys}
    cur = {s: dict.fromkeys(keys, 0) for s in targets}

    def cost() -> float:
        c = 0.0
        for s, share in targets.items():
            for k in keys:
                if tot[k]:
                    c += (cur[s][k] / (share * tot[k]) - 1) ** 2 * weight[k]
        return c

    out = {}
    for f in sorted(fams, key=lambda f: (-fams[f]["pages"], unit(SEED, f))):
        best = None
        for s in (allowed or {}).get(f, tuple(targets)):
            for k in keys:
                cur[s][k] += fams[f][k]
            c = cost() + 1e-9 * unit(SEED, f, s)
            for k in keys:
                cur[s][k] -= fams[f][k]
            if best is None or c < best[0]:
                best = (c, s)
        out[f] = best[1]
        for k in keys:
            cur[best[1]][k] += fams[f][k]
    return out


def build() -> dict:
    pages = usable_pages()
    by_fam: dict[str, dict] = defaultdict(lambda: {"pages": 0, "families": 1, "full": 0, "no_ink": 0})
    for p in pages:
        f = by_fam[p["family"]]
        f["pages"] += 1
        f["full"] += p["full"]
        f["no_ink"] += p["no_ink"]
    tot = sum(v["pages"] for v in by_fam.values())
    forced = {f for f, v in by_fam.items() if v["pages"] > CAP * PARTS[HOLDOUT] * tot}
    cap_forced = set(forced)
    # In a small corpus every family exceeds the cap. Forcing them all would leave the hold-out
    # empty, so the cap is waived (and reported) when too few families would remain to score.
    if len(by_fam) - len(forced) < K_ANON_FAMILIES:
        forced = set()
    fam_split = _assign(dict(by_fam), PARTS, {f: ("dev",) for f in forced})
    rows = [{"page_key": p["page_key"], "family": p["family"], "split": fam_split[p["family"]],
             "gt_source": p["gt_source"]} for p in pages]
    blob = json.dumps({"seed": SEED, "parts": PARTS, "families_sha256": _families_sha(), "pages": rows},
                      sort_keys=True).encode()
    sha = hashlib.sha256(blob).hexdigest()
    (private_dir() / "splits.json").write_bytes(blob)
    summary = defaultdict(lambda: {"pages": 0, "families": set()})
    for r in rows:
        s = summary[r["split"]]
        s["pages"] += 1
        s["families"].add(r["family"])
    # The cap is applied before assignment, against the expected hold-out size; check it against
    # the hold-out that resulted, and report (not fix) any family above it.
    held = summary[HOLDOUT]["pages"] if HOLDOUT in summary else 0
    breached = sum(1 for f, s in fam_split.items() if s == HOLDOUT and held and by_fam[f]["pages"] > CAP * held)
    return {"sha256": sha, "held_in_dev": len(forced),
            "cap_waived": bool(cap_forced and not forced), "cap_breached": breached,
            "splits": {k: {"pages": v["pages"], "families": len(v["families"])} for k, v in sorted(summary.items())}}


class StaleSplits(RuntimeError):
    pass


def _families_sha() -> str:
    """Digest of the family *assignment*: a format-only rewrite of families.json must not
    invalidate splits, so the canonical (sorted-keys) JSON form is hashed, not the raw bytes."""
    try:
        fam = F.load()
    except FileNotFoundError as e:
        raise StaleSplits("families.json is missing; run families.run() before "
                          "splits.build() or splits.load()") from e
    return hashlib.sha256(json.dumps(fam, sort_keys=True).encode()).hexdigest()


def load() -> dict[str, dict]:
    """Splits are only valid for the family assignment they were built from: if families.json
    changed since (e.g. families.run() re-clustered), a family could span two partitions."""
    d = json.loads((private_dir() / "splits.json").read_text())
    built_on = d.get("families_sha256")
    if built_on is None:
        _check_legacy_disjoint(d["pages"])
    elif built_on != _families_sha():
        raise StaleSplits("families.json changed since splits.json was built; run splits.build()")
    rows = d["pages"]
    if any(r["split"] not in PARTS for r in rows):
        raise StaleSplits("splits.json has partitions other than dev/test; run splits.build()")
    return {r["page_key"]: r for r in rows}


def _check_legacy_disjoint(rows: list[dict]) -> None:
    """A split written before the digest existed is accepted only if every page's stored family
    is its current family, and no family spans two partitions (fail closed). Any re-clustering
    -- a split across partitions, or a merge/split within one -- would leave stale family IDs in
    the rows that census and the cluster bootstraps group by, so it requires a rebuild."""
    sha_of = {r["page_key"]: r["sha256"] for r in LP.load()}
    fam = F.load()
    seen: dict[str, set[str]] = defaultdict(set)
    for r in rows:
        f = fam.get(sha_of.get(r["page_key"], ""))
        if f is None:
            raise StaleSplits("legacy splits.json: a page has no current family; run splits.build()")
        if f != r["family"]:
            raise StaleSplits("legacy splits.json: family assignment changed since it was built; run splits.build()")
        seen[f].add(r["split"])
    for f, sp in sorted(seen.items()):          # a family must sit in exactly one partition
        if len(sp) > 1:
            raise StaleSplits(f"legacy splits.json: family {f} spans splits {sorted(sp)}; run splits.build()")
    warnings.warn("splits.json predates the families digest (families unchanged); "
                  "rebuild with splits.build() to record it", stacklevel=3)


def sha() -> str:
    return hashlib.sha256((private_dir() / "splits.json").read_bytes()).hexdigest()
