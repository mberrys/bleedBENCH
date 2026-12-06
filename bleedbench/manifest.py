"""The corpus manifest: one row per file, versioned by content hash.

`_private/manifest.jsonl` joins the inventory, the family clustering, the page probe, the labels,
the review decisions and the splits into one description of the corpus state. A row holds the
file hash, the hashed family id, the page count, the review decision, and per page the trim size
in inches, the bleed inset in inches per edge, the scored ring width in pixels, the ground-truth
source, the edge class and the invalid reasons per edge (the judge reads both), whether the art
runs past the trim, and why the page can or cannot enter the judge. A file the probe could not
read keeps its row, with `probe_error` and no pages.

`manifest_sha256` is the SHA-256 of the canonical JSON of all rows. Registrations and results
name it, so a result always points at one corpus state. `summary()` is the exportable counts
file (k-anonymous); the manifest itself carries relative paths and never leaves the machine.
"""
from __future__ import annotations

import collections
import hashlib
import json

from . import families as F
from . import splits as S
from .config import AGGREGATES, private_dir
from .geometry import EDGES
from .ingest import inventory, probe, review
from .label import pipeline as LP
from .privacy import K_ANON_FAMILIES, write_export

VERSION = 4
PATH = "manifest.jsonl"
SUMMARY = "manifest_summary.json"
# Art runs past the trim when the ring carries ink beyond the first pixel (FULL or AMBIGUOUS).
PAST_TRIM = ("FULL", "AMBIGUOUS")
# An inferred-trim page has no TrimBox: the probe's size is the media, and the label pipeline
# insets it by the standard bleed on every side.
INFERRED_BLEED_IN = 0.125


def _bleed_in(label: dict, page: dict) -> dict | None:
    """BleedBox inset per edge in inches, from the label flags (dict) or the probe (list)."""
    if page.get("kind") != "pdf":
        return None
    pt = label.get("flags", {}).get("bleed_pt")
    if isinstance(pt, dict):
        return {e: round(pt[e] / 72.0, 4) for e in EDGES}
    pt = page.get("bleed_pt")
    if pt:
        names = ("left", "top", "right", "bottom")                 # probe._inset order
        return {e: round(v / 72.0, 4) for e, v in zip(names, pt)}
    return None


def _trim_in(page: dict, gt_source: str | None) -> list[float] | None:
    """Trim size in inches: the probe's, less the inferred bleed on an inferred-trim page."""
    t = page.get("trim_in")
    if t and (gt_source or page.get("gt_candidate")) == "inferred_trim":
        return [round(v - 2 * INFERRED_BLEED_IN, 4) for v in t]
    return t


def rows() -> list[dict]:
    """Build every row from the current private state (no pixels are read)."""
    inv = inventory.load()
    fam = F.load()
    probes = {p["page_key"]: p for p in probe.load()}
    labels = {r["page_key"]: r for r in LP.load()}
    dec = review.decisions()
    split = S.load()
    verified = S._verified_inferred()
    out = []
    for rec in inv:
        if rec.get("dup_of") or rec["ext"] not in inventory.PRINT_EXT:
            continue
        pages, errors = [], set()
        for pk, p in probes.items():
            if p["sha256"] != rec["sha256"]:
                continue
            if p.get("kind") == "error":            # unreadable: the file is kept, with no pages
                errors.add(p.get("error") or "error")
                continue
            lab = labels.get(pk)
            row = {"page_key": pk, "page_index": p["page_index"], "kind": p["kind"],
                   "trim_in": _trim_in(p, (lab or {}).get("gt_source")), "bleed_in": _bleed_in(lab or {}, p)}
            if lab and "edges" in lab:
                cls = {e["edge"]: e["class"] for e in lab["edges"]}
                row.update({
                    "dpi": lab["dpi"],
                    "gt_source": lab["gt_source"],
                    "edge_class": cls,
                    "scored_px": {e["edge"]: e["scored_px"] for e in lab["edges"]},
                    "invalid": {e["edge"]: sorted(e["invalid"]) for e in lab["edges"]},
                    "art_past_trim": {e: cls[e] in PAST_TRIM for e in EDGES},
                    "eligibility": S.eligibility(lab, dec.get(rec["sha256"]), verified),
                    "split": split.get(pk, {}).get("split"),
                })
            else:
                row.update({"gt_source": p.get("gt_candidate"), "eligibility": "unlabelled", "split": None})
            pages.append(row)
        pages.sort(key=lambda r: r["page_index"])
        row = {
            "manifest_version": VERSION,
            "sha256": rec["sha256"], "relpath": rec["relpath"], "ext": rec["ext"], "bytes": rec["bytes"],
            "family_id": fam.get(rec["sha256"]),
            "review": dec.get(rec["sha256"], "unreviewed"),
            "n_pages": len(pages), "pages": pages,
        }
        if errors:
            row["probe_error"] = sorted(errors)
        out.append(row)
    out.sort(key=lambda r: r["sha256"])
    return out


def canonical(rows: list[dict]) -> bytes:
    """Rows sorted by file hash and pages by index, so the digest does not depend on input order."""
    ordered = [{**r, "pages": sorted(r["pages"], key=lambda p: p["page_index"])} for r in sorted(rows, key=lambda r: r["sha256"])]
    return json.dumps(ordered, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def sha(rows: list[dict]) -> str:
    return hashlib.sha256(canonical(rows)).hexdigest()


def refresh() -> dict:
    """Bring the whole corpus state up to date, in the only order that works.

    Families first (a new file may join or merge families), then labels for pages that have
    none, then splits (built on that family assignment, so `splits.load()` accepts them), then
    the manifest, whose rows carry each page's split.
    """
    fam = F.run()
    try:
        before = {r["page_key"] for r in LP.load()}
    except FileNotFoundError:
        before = set()
    new = [r for r in LP.run() if r["page_key"] not in before]
    sp = S.build()
    s = build()
    return {"families": fam["families"], "labelled": sum(1 for r in new if "edges" in r),
            "label_errors": sum(1 for r in new if "error" in r), "splits": sp, "summary": s}


def build() -> dict:
    r = rows()
    lines = [json.dumps(row, sort_keys=True, ensure_ascii=False) for row in r]
    (private_dir() / PATH).write_text("\n".join(lines) + "\n", encoding="utf-8")
    s = summary(r)
    write_export(s, AGGREGATES / SUMMARY)
    return s


def load() -> list[dict]:
    text = (private_dir() / PATH).read_text(encoding="utf-8")
    return [json.loads(l) for l in text.splitlines() if l.strip()]


def check() -> dict:
    """Compare the manifest on disk with the state it would be rebuilt from."""
    path = private_dir() / PATH
    if not path.exists():
        return {"ok": False, "reason": "missing"}
    on_disk = sha(load())
    now = sha(rows())
    return {"ok": on_disk == now, "manifest_sha256": on_disk, "current_sha256": now}


def summary(rows: list[dict]) -> dict:
    """Exportable counts. Every cell names the families behind it or is suppressed.

    Each table is a partition whose total is public (files.total, pages.total, four edges per
    usable page, the split sizes), so a lone suppressed cell could be read back by subtraction.
    `_cells` therefore hides further cells until the hidden ones together cover K families. No
    table is a function of another: art past the trim is FULL plus AMBIGUOUS, so counting it
    would give a hidden class back, and it is left to the per-page rows. A file with no family
    (excluded before probing) counts toward no family; the pages block names the families that
    have pages, and is suppressed under K of them.
    """
    known = lambda rs: {r["family_id"] for r in rs if r["family_id"] is not None}
    n_all = len(known(rows))
    version = rows[0]["manifest_version"] if rows else VERSION
    out = {"protocol": "bleedbench-v3", "manifest_version": version, "manifest_sha256": sha(rows)}
    if n_all < K_ANON_FAMILIES:
        out["files"] = out["pages"] = out["edges_usable"] = {"suppressed": True}
        return out
    out["files"] = {"total": len(rows), "n_families": n_all,
                    "by_review": _cells((r["review"], r["family_id"]) for r in rows)}
    pages = [(r, p) for r in rows for p in r["pages"]]
    n_paged = len(known(r for r, _ in pages))
    if n_paged < K_ANON_FAMILIES:
        out["pages"] = out["edges_usable"] = {"suppressed": True}
        return out
    usable = [(r, p) for r, p in pages if p.get("eligibility") == S.USABLE]
    # The split sizes add up to the usable count, and usable pages are (nearly all) real-bleed
    # pages, so neither count can serve to hide another cell.
    out["pages"] = {"total": len(pages), "n_families": n_paged,
                    "by_gt_source": _cells(((p.get("gt_source"), r["family_id"]) for r, p in pages),
                                           pinned={"real_bleedbox"}),
                    "by_eligibility": _cells(((p.get("eligibility"), r["family_id"]) for r, p in pages),
                                             pinned={S.USABLE})}
    out["edges_usable"] = _cells((cls, r["family_id"]) for r, p in usable for cls in p["edge_class"].values())
    out["splits"] = _cells((p["split"], r["family_id"]) for r, p in usable if p["split"])
    return out


def _cells(pairs, pinned=frozenset()) -> dict:
    """One partition: {key: {n, n_families}} per key, or one suppressed marker for all of it.

    A key under K families is suppressed, and so are the next smallest keys (never one in
    `pinned`, whose count is public elsewhere) until the suppressed keys together cover K
    families, so their sum, which the partition total gives away, is itself k-anonymous. A
    family of None is no family. The whole partition, keys included, is suppressed when no
    choice gets there, when every key is hidden, or when the hidden keys hold one item each:
    every key present holds at least one, so their sum would give each count back.
    """
    items, fams = collections.Counter(), collections.defaultdict(set)
    for key, fam in pairs:
        items[key] += 1
        if fam is not None:
            fams[key].add(fam)
    hidden = {k for k in items if len(fams[k]) < K_ANON_FAMILIES}
    if hidden:
        union = set().union(*(fams[k] for k in hidden))
        for k in sorted((k for k in items if k not in hidden and k not in pinned), key=lambda k: (items[k], str(k))):
            if len(union) >= K_ANON_FAMILIES:
                break
            hidden.add(k)
            union |= fams[k]
        if (len(union) < K_ANON_FAMILIES or hidden == set(items)
                or sum(items[k] for k in hidden) <= len(hidden)):
            return {"suppressed": True}
    return {str(k): ({"suppressed": True} if k in hidden else {"n": items[k], "n_families": len(fams[k])})
            for k in sorted(items, key=str)}
