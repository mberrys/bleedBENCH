"""The manifest joins inventory, families, probe, labels, review and splits into versioned rows."""
import json

import pytest

from bleedbench import manifest as M
from bleedbench.geometry import EDGES
from bleedbench.privacy import ExportViolation, validate_export


def _edge(e, cls, s=37):
    return {"edge": e, "class": cls, "scored_px": s, "invalid": [], "depth_q90": 30.0}


def _sha(c):
    return c * 64


@pytest.fixture
def state(tmp_path, monkeypatch):
    """Six files in six families: A real bleed, B pseudo, C raster, D excluded, E unreviewed, F real bleed."""
    from bleedbench import families as F, splits
    monkeypatch.setattr(M, "private_dir", lambda *p: tmp_path.joinpath(*p))
    monkeypatch.setattr(F, "private_dir", lambda *p: tmp_path.joinpath(*p))
    monkeypatch.setattr(splits, "private_dir", lambda *p: tmp_path.joinpath(*p))
    monkeypatch.setattr(M, "AGGREGATES", tmp_path / "agg")
    keys = "ABCDEF"
    inv = [{"sha256": _sha(k), "relpath": f"jobs/{k}.pdf", "ext": ".pdf", "bytes": 10, "dup_of": None} for k in keys]
    inv.append({"sha256": _sha("X"), "relpath": "jobs/x.html", "ext": ".html", "bytes": 1, "dup_of": None})
    pages = [{"page_key": f"{k * 16}:0", "sha256": _sha(k), "page_index": 0, "kind": "pdf",
              "trim_in": [8.5, 11.0], "bleed_pt": [9.0, 9.0, 0.0, 9.0]} for k in keys]
    labels = []
    for k in keys:
        if k in "AF":
            labels.append({"page_key": f"{k * 16}:0", "sha256": _sha(k), "gt_source": "real_bleedbox", "dpi": 300,
                           "flags": {"bleed_pt": {"left": 9.0, "top": 9.0, "right": 9.0, "bottom": 9.0}},
                           "edges": [_edge("top", "FULL"), _edge("right", "NO_INK"),
                                     _edge("bottom", "AMBIGUOUS"), _edge("left", "STOP")]})
        else:
            labels.append({"page_key": f"{k * 16}:0", "sha256": _sha(k), "gt_source": "pseudo", "dpi": 300,
                           "flags": {}, "edges": [_edge(e, "STOP") for e in EDGES]})
    dec = {_sha(k): "include" for k in "ABCF"}
    dec[_sha("D")] = "exclude"
    split = {f"{k * 16}:0": {"family": f"fam_{k}", "split": "dev" if k == "A" else "test",
                             "gt_source": "real_bleedbox"} for k in "AF"}
    monkeypatch.setattr(M.inventory, "load", lambda: inv)
    monkeypatch.setattr(M.F, "load", lambda: {_sha(k): f"fam_{k}" for k in keys})
    monkeypatch.setattr(M.probe, "load", lambda: pages)
    monkeypatch.setattr(M.LP, "load", lambda: labels)
    monkeypatch.setattr(M.review, "decisions", lambda: dec)
    monkeypatch.setattr(M.S, "load", lambda: split)
    monkeypatch.setattr(M.S, "_verified_inferred", lambda: set())
    return inv, dec


def test_rows_describe_every_print_file_with_its_pages(state):
    rows = M.rows()
    assert "".join(r["sha256"][0] for r in rows) == "ABCDEF"    # html is out; sorted by hash
    a, b, d, e, f = rows[0], rows[1], rows[3], rows[4], rows[5]
    assert a["family_id"] == "fam_A" and a["review"] == "include" and a["n_pages"] == 1
    assert a["manifest_version"] == M.VERSION and a["relpath"] == "jobs/A.pdf"
    pa = a["pages"][0]
    assert pa["bleed_in"] == {"left": 0.125, "top": 0.125, "right": 0.125, "bottom": 0.125}
    assert pa["art_past_trim"] == {"top": True, "right": False, "bottom": True, "left": False}
    assert pa["eligibility"] == "usable" and pa["split"] == "dev"
    assert pa["edge_class"]["top"] == "FULL" and pa["scored_px"]["top"] == 37
    assert b["pages"][0]["bleed_in"] == {"left": 0.125, "top": 0.125, "right": 0.0, "bottom": 0.125}
    assert b["pages"][0]["eligibility"] == "no_real_bleed" and b["pages"][0]["split"] is None
    assert d["review"] == "exclude" and d["pages"][0]["eligibility"] == "excluded_by_review"
    assert e["review"] == "unreviewed" and e["pages"][0]["eligibility"] == "excluded_by_review"
    assert f["pages"][0]["split"] == "test"


def test_sha_is_canonical_and_tracks_the_state(state):
    rows = M.rows()
    assert M.sha(rows) == M.sha(list(reversed(rows)))               # order-free
    assert M.sha(rows) == M.sha([{**r, "pages": list(reversed(r["pages"]))} for r in rows])
    before = M.sha(rows)
    state[1][_sha("A")] = "exclude"
    assert M.sha(M.rows()) != before


def test_build_writes_jsonl_and_an_exportable_summary(state):
    s = M.build()
    validate_export(s)
    on_disk = [json.loads(l) for l in (M.private_dir() / M.PATH).read_text(encoding="utf-8").splitlines()]
    assert M.sha(on_disk) == s["manifest_sha256"] == M.sha(M.rows())
    assert (M.AGGREGATES / M.SUMMARY).exists()
    assert s["files"]["total"] == 6 and s["files"]["by_review"]["include"] == {"suppressed": True}   # 4 families
    assert s["pages"]["by_eligibility"]["excluded_by_review"] == {"suppressed": True}   # 2 families
    assert s["pages"]["by_gt_source"]["pseudo"] == {"suppressed": True}                # 4 families
    assert s["edges_usable"]["FULL"] == {"suppressed": True}          # 2 families behind it
    assert s["splits"] == {"dev": {"suppressed": True}, "test": {"suppressed": True}}
    assert M.check()["ok"]


def test_check_reports_a_stale_or_missing_manifest(state):
    assert M.check() == {"ok": False, "reason": "missing"}
    M.build()
    assert M.check()["ok"]
    state[1][_sha("A")] = "exclude"
    c = M.check()
    assert not c["ok"] and c["manifest_sha256"] != c["current_sha256"]


def test_summary_suppresses_a_corpus_under_k_families(state):
    from bleedbench.privacy import K_ANON_FAMILIES
    rows = [r for r in M.rows() if r["sha256"][0] in "ABC"]
    s = M.summary(rows)
    validate_export(s)
    assert s["files"] == s["pages"] == s["edges_usable"] == {"suppressed": True}
    assert len(M.rows()) >= K_ANON_FAMILIES


def test_summary_cells_carry_k_families_or_are_suppressed(state):
    s = M.summary(M.rows())
    validate_export(s)
    for cell in s["pages"]["by_eligibility"].values():
        assert cell == {"suppressed": True} or cell["n_families"] >= 5
    with pytest.raises(ExportViolation):
        validate_export({"pages": {"usable": 3, "by_x": {"y": {"n_families": 1}}}})
