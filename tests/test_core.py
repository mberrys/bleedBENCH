"""Geometry, colour and the analytic metric self-tests (no private data)."""
import numpy as np
import pytest

from bleedbench import config
from bleedbench.baselines import classical as C
from bleedbench.colour import de2000, srgb_to_lab
from bleedbench.geometry import EDGES, Geometry, canvas_masks, rot, unrot
from bleedbench.harness.metrics import tile_metrics


# --- geometry -----------------------------------------------------------------------------------
@pytest.mark.parametrize("dpi,b,a,B", [(150, 19, 13, 32), (300, 38, 10, 48), (600, 75, 5, 80)])
def test_band_table(dpi, b, a, B):
    assert config.bleed_px(dpi) == b
    assert config.apron_px(b) == a
    assert config.band_px(b) == B


def test_5mm_bleed():
    assert config.bleed_px(300, 5 / 25.4) == 60 and config.band_px(60) == 64


def test_v12_scored_ring():
    assert config.ring_scored_px(9.0, 300) == 37        # 0.125 in -> 37.5 px -> 37 scored
    assert config.ring_scored_px(18.0, 300) == 38       # 0.25 in -> capped at b
    assert config.ring_scored_px(9.0, 150) == 18


def test_canvas_masks_per_edge_widths():
    """V12 per edge: each arm of the ring (and of a corner) is scored at its own width."""
    g = Geometry.at(300)
    B, W, H = g.B, 1200, 1400
    unk, sc = canvas_masks(W, H, g, sides={"top": 37, "left": 19, "right": 0, "bottom": 99})
    x, y = B + 100, B + 100                                     # a column / row inside the trim span
    assert sc[B - 37:B, x].all() and not sc[B - 38, x]          # top arm: 37 rows
    assert sc[y, B - 19:B].all() and not sc[y, B - 20]          # left arm: 19 cols
    assert not sc[y, B + W:].any()                              # right: no bleed, unscored
    assert sc[B + H:B + H + g.s, x].all() and not sc[B + H + g.s, x]   # bottom: capped at s
    assert sc[B - 37:B, B - 19:B].all()                         # tl corner spans both arms
    assert not sc[B - 38, B - 19:B].any() and not sc[B - 37:B, B - 20].any()
    assert not (sc & ~unk).any()
    assert sc.sum() == 37 * W + g.s * W + 19 * H + 19 * (37 + g.s)   # top arm, bottom (capped), left arm, tl+bl corners


def test_legacy_splits_checked_against_current_families(monkeypatch):
    from bleedbench import splits
    monkeypatch.setattr(splits.LP, "load", lambda: [{"page_key": "a", "sha256": "s1"},
                                                    {"page_key": "b", "sha256": "s2"}])
    # stale family IDs: a merge within one partition left rows that no longer match the census
    monkeypatch.setattr(splits.F, "load", lambda: {"s1": "fam_x", "s2": "fam_z"})
    with pytest.raises(splits.StaleSplits, match="family assignment changed"):
        splits._check_legacy_disjoint([{"page_key": "a", "family": "fam_x", "split": "val"},
                                       {"page_key": "b", "family": "fam_y", "split": "val"}])
    # current family IDs, but one family sits in two partitions
    monkeypatch.setattr(splits.F, "load", lambda: {"s1": "fam_x", "s2": "fam_x"})
    with pytest.raises(splits.StaleSplits, match="spans splits"):
        splits._check_legacy_disjoint([{"page_key": "a", "family": "fam_x", "split": "val"},
                                       {"page_key": "b", "family": "fam_x", "split": "test"}])
    # a page whose sha256 has no current family at all
    monkeypatch.setattr(splits.F, "load", lambda: {"s1": "fam_x"})
    with pytest.raises(splits.StaleSplits, match="no current family"):
        splits._check_legacy_disjoint([{"page_key": "a", "family": "fam_x", "split": "val"},
                                       {"page_key": "b", "family": "fam_y", "split": "val"}])
    # families unchanged, each family in one partition: accepted with a warning
    monkeypatch.setattr(splits.F, "load", lambda: {"s1": "fam_x", "s2": "fam_x"})
    with pytest.warns(UserWarning):
        splits._check_legacy_disjoint([{"page_key": "a", "family": "fam_x", "split": "val"},
                                       {"page_key": "b", "family": "fam_x", "split": "val"}])


def test_splits_load_digest_tamper_and_legacy(tmp_path, monkeypatch):
    """load()'s three branches: digest present (and matching / tampered), and a legacy file."""
    import hashlib
    import json
    from bleedbench import families as FAM, splits
    monkeypatch.setattr(splits, "private_dir", lambda *p: tmp_path.joinpath(*p))
    monkeypatch.setattr(FAM, "private_dir", lambda *p: tmp_path.joinpath(*p))
    fam = {"s1": "fam_x", "s2": "fam_y"}
    (tmp_path / "families.json").write_text(json.dumps(fam, indent=0))
    rows = [{"page_key": "a", "family": "fam_x", "split": "dev"},
            {"page_key": "b", "family": "fam_y", "split": "test"}]
    canon = hashlib.sha256(json.dumps(fam, sort_keys=True).encode()).hexdigest()

    def write_splits(digest=None):
        d = {"seed": "s", "pages": rows}
        if digest is not None:
            d["families_sha256"] = digest
        (tmp_path / "splits.json").write_text(json.dumps(d))

    write_splits(canon)                                # matching digest: accepted
    assert splits.load() == {"a": rows[0], "b": rows[1]}
    raw = (tmp_path / "families.json").read_bytes()
    # format-only rewrite: re-indented *and* key-reordered, same assignment
    (tmp_path / "families.json").write_text(json.dumps({"s2": fam["s2"], "s1": fam["s1"]}, indent=4))
    assert (tmp_path / "families.json").read_bytes() != raw
    assert splits._families_sha() == canon and len(splits.load()) == 2   # same assignment, same digest
    (tmp_path / "families.json").write_text(json.dumps({"s1": "fam_z", "s2": "fam_y"}, indent=0))
    with pytest.raises(splits.StaleSplits, match="families.json changed"):   # tampered families
        splits.load()
    # legacy file (no digest): checked against the current families, then accepted
    (tmp_path / "families.json").write_text(json.dumps({"s1": "fam_x", "s2": "fam_x"}, indent=0))
    monkeypatch.setattr(splits.LP, "load", lambda: [{"page_key": "a", "sha256": "s1"},
                                                    {"page_key": "b", "sha256": "s2"}])
    legacy = [{"page_key": "a", "family": "fam_x", "split": "dev"},
              {"page_key": "b", "family": "fam_x", "split": "dev"}]
    (tmp_path / "splits.json").write_text(json.dumps({"seed": "s", "pages": legacy}))
    with pytest.warns(UserWarning):
        got = splits.load()
    assert set(got) == {"a", "b"} and got["b"] == legacy[1]
    # families.json gone with a digest present: StaleSplits, not a bare FileNotFoundError
    write_splits(canon)
    (tmp_path / "families.json").unlink()
    with pytest.raises(splits.StaleSplits, match="families.json is missing"):
        splits.load()
    # a digest-carrying file with a partition name from an older protocol is refused, not reused
    (tmp_path / "families.json").write_text(json.dumps(fam, indent=0))
    write_splits(canon)
    (tmp_path / "splits.json").write_text(json.dumps({"seed": "s", "families_sha256": canon,
                                                    "pages": [dict(rows[0], split="val")]}))
    with pytest.raises(splits.StaleSplits, match="other than dev/test"):
        splits.load()


def test_splits_build_records_a_stable_digest(tmp_path, monkeypatch):
    import hashlib
    import json
    from bleedbench import families as FAM, splits
    monkeypatch.setattr(splits, "private_dir", lambda *p: tmp_path.joinpath(*p))
    monkeypatch.setattr(FAM, "private_dir", lambda *p: tmp_path.joinpath(*p))
    fam = {"s1": "fam_a", "s2": "fam_b"}
    (tmp_path / "families.json").write_text(json.dumps(fam, indent=0))
    monkeypatch.setattr(splits, "usable_pages", lambda: [
        {"page_key": "a", "sha256": "s1", "family": "fam_a", "gt_source": "real_bleedbox",
         "full": 2, "no_ink": 1},
        {"page_key": "b", "sha256": "s2", "family": "fam_b", "gt_source": "real_bleedbox",
         "full": 1, "no_ink": 0}])
    first, second = splits.build(), splits.build()
    assert first["sha256"] == second["sha256"]         # two consecutive builds agree
    assert {r["split"] for r in splits.load().values()} == {"dev", "test"}   # one family each
    assert first["cap_waived"]                                   # two families cannot fill a capped hold-out
    canon = hashlib.sha256(json.dumps(fam, sort_keys=True).encode()).hexdigest()
    assert json.loads((tmp_path / "splits.json").read_text())["families_sha256"] == canon


def test_scored_ring_wider_than_band_is_clamped_at_construction():
    """b=38, a=0 -> B=38. A 60 px request is clamped to b so `g.s` stays the effective width;
    neither the uniform nor the per-edge mask can then start a slice before the canvas."""
    with pytest.warns(UserWarning, match="scored"):
        g = Geometry(b=38, a=0, scored=60)
    W, H = 600, 400
    unk, sc = canvas_masks(W, H, g)
    assert g.s == g.b == 38                             # g.s reports the effective width
    assert (sc == unk).all()                           # the whole band is scored
    assert sc[: g.B].all() and not sc[g.B:g.B + H, g.B:g.B + W].any()
    _, sc_sides = canvas_masks(W, H, g, sides={e: 60 for e in EDGES})
    assert (sc_sides == unk).all()                     # per-edge widths are clamped too


def test_rotation_roundtrip():
    a = np.arange(48).reshape(6, 8)
    for r in (0, 90, 180, 270):
        assert (unrot(rot(a, r), r) == a).all()


# --- colour (Sharma, Wu, Dalal 2005 reference pairs) -------------------------------------------
SHARMA = [((50, 2.6772, -79.7751), (50, 0, -82.7485), 2.0425),
          ((50, 3.1571, -77.2803), (50, 0, -82.7485), 2.8615),
          ((50, 2.8361, -74.0200), (50, 0, -82.7485), 3.4412),
          ((50, 0, 0), (50, -1, 2), 2.3669),
          ((50, 2.5, 0), (73, 25, -18), 27.1492),
          ((50, 2.5, 0), (61, -5, 29), 22.8977),
          ((60.2574, -34.0099, 36.2677), (60.4626, -34.1751, 39.4387), 1.2644),
          ((2.0776, 0.0795, -1.1350), (0.9033, -0.0636, -0.5514), 0.9082)]


@pytest.mark.parametrize("l1,l2,ref", SHARMA)
def test_ciede2000(l1, l2, ref):
    assert abs(float(de2000(np.array(l1), np.array(l2))) - ref) < 1e-4


def test_srgb_white_is_d50_white():
    lab = srgb_to_lab(np.array([255, 255, 255]))
    assert abs(lab[0] - 100) < 1e-3 and abs(lab[1]) < 1e-2 and abs(lab[2]) < 1e-2


# --- §9.3 analytic self-tests --------------------------------------------------------------------
def _edge_case(gt):
    g = Geometry.at(300)
    unk = np.zeros(gt.shape[:2], bool)
    unk[: g.B] = True
    sc = np.zeros_like(unk)
    sc[g.B - g.b: g.B] = True
    inp = gt.copy()
    inp[unk] = 0
    return g, inp, unk, sc


def test_solid_page_copy_is_perfect():
    gt = np.full((512, 512, 3), (40, 120, 200), np.uint8)
    g, inp, unk, sc = _edge_case(gt)
    for fn in (C.edge_repeat, C.stretch, C.mirror, C.linear_extrapolation):
        m = tile_metrics(fn(inp, unk), inp, gt, unk, sc, content_class="flat", edge_class="FULL")
        assert m["mae"] == 0 and m["delta_e"] == 0 and m["solid_drift"] == 0
        assert m["trim_violations"] == 0 and m["final_trim_identity"]


def test_gt_copy_is_perfect():
    rng = np.random.default_rng(0)
    gt = rng.integers(0, 256, (512, 512, 3), dtype=np.uint8)
    g, inp, unk, sc = _edge_case(gt)
    m = tile_metrics(C.gt_copy(inp, unk, gt), inp, gt, unk, sc, content_class="texture")
    assert m["mae"] == 0 and m["delta_e"] == 0 and m["seam_step"] == 0 and m["boundary_gradient_error"] == 0
    assert abs(m["ssim"] - 1) < 1e-9 and m["invented_area"] == 0


def test_vertical_gradient_edge_repeat_19_5s():
    g = Geometry.at(300)
    y = np.arange(512)
    col = np.clip(150 + (g.B - y), 0, 255).astype(np.uint8)          # slope s = 1 level/px
    gt = np.repeat(np.repeat(col[:, None, None], 512, 1), 3, 2)
    _, inp, unk, sc = _edge_case(gt)
    m = tile_metrics(C.edge_repeat(inp, unk), inp, gt, unk, sc, content_class="gradient")
    assert abs(m["mae"] - 19.5) < 1e-9


def test_edge_repeat_rotation_equivariant():
    g = Geometry.at(300)
    rng = np.random.default_rng(1)
    gt = rng.integers(0, 256, (512, 512, 3), dtype=np.uint8)
    _, inp, unk, sc = _edge_case(gt)
    base = tile_metrics(C.edge_repeat(inp, unk), inp, gt, unk, sc)["mae"]
    for r in (90, 180, 270):
        ri, ru, rs, rg = rot(inp, r), rot(unk, r), rot(sc, r), rot(gt, r)
        assert tile_metrics(C.edge_repeat(ri, ru), ri, rg, ru, rs)["mae"] == pytest.approx(base, abs=1e-12)


def test_paper_fill_on_no_ink_and_stop():
    gt = np.full((512, 512, 3), 255, np.uint8)
    g, inp, unk, sc = _edge_case(gt)
    m = tile_metrics(C.paper_fill(inp, unk), inp, gt, unk, sc, edge_class="STOP")
    assert m["mae"] == 0 and m["stop_false_ink"] == 0 and m["stop_accept"] == 1
    gt2 = gt.copy()
    gt2[g.B:] = (30, 30, 30)                                            # ink stops at the trim
    _, inp2, _, _ = _edge_case(gt2)
    m2 = tile_metrics(C.edge_repeat(inp2, unk), inp2, gt2, unk, sc, edge_class="STOP")
    assert m2["stop_false_ink"] > 0 and m2["stop_accept"] == 0
    assert "ink" not in m2["abs_fail_reason"]          # v2.1: STOP is missing bleed, not a restraint event
    ink = inp.copy()
    ink[unk] = (0, 0, 0)
    m3 = tile_metrics(ink, inp, gt, unk, sc, edge_class="NO_INK")
    assert m3["stop_accept"] == 0 and "no_ink_ink" in m3["abs_fail_reason"]


def test_trim_violation_detected_and_clamped():
    gt = np.full((512, 512, 3), 90, np.uint8)
    g, inp, unk, sc = _edge_case(gt)
    raw = C.edge_repeat(inp, unk)
    raw[g.B + 3, 10] = (0, 0, 0)
    m = tile_metrics(raw, inp, gt, unk, sc, content_class="flat")
    assert m["trim_violations"] == 1 and m["final_trim_identity"] and m["preclamp_changed_max"] == 90


def test_classical_never_touch_known():
    rng = np.random.default_rng(2)
    gt = rng.integers(0, 256, (512, 512, 3), dtype=np.uint8)
    g = Geometry.at(300)
    unk = np.zeros((512, 512), bool)
    unk[: g.B] = True
    unk[:, : g.B] = True                                                # corner L
    inp = gt.copy()
    inp[unk] = 0
    for name, fn in C.CLASSICAL.items():
        out = fn(inp, unk)
        assert (out[~unk] == inp[~unk]).all(), name
        assert out.shape == inp.shape and out.dtype == np.uint8


def test_checkerboard_gt_copy_ssim_one():
    gt = np.zeros((512, 512, 3), np.uint8)
    gt[((np.indices((512, 512)).sum(0)) % 2) == 0] = (255, 0, 0)
    gt[((np.indices((512, 512)).sum(0)) % 2) == 1] = (0, 0, 255)
    g, inp, unk, sc = _edge_case(gt)
    m = tile_metrics(C.gt_copy(inp, unk, gt), inp, gt, unk, sc)
    assert m["mae"] == 0 and abs(m["ssim"] - 1) < 1e-9


def test_determinism_classical():
    rng = np.random.default_rng(3)
    gt = rng.integers(0, 256, (512, 512, 3), dtype=np.uint8)
    g, inp, unk, sc = _edge_case(gt)
    for fn in C.CLASSICAL.values():
        assert (fn(inp, unk) == fn(inp, unk)).all()


def test_full_threshold_scales_with_the_scored_ring():
    from bleedbench.label.edges import full_min_px
    assert full_min_px(38) == 30          # 300 DPI
    assert full_min_px(19) == 15          # 150 DPI
    assert full_min_px(1) == 2            # floor keeps FULL above STOP


def test_band_reads_stored_values_with_a_dpi_fallback():
    from bleedbench.store import band
    assert band({"B": 48, "dpi": 300, "b": 38, "a": 10}) == (38, 10)
    assert band({"B": 48, "dpi": 300}) == (38, 10)       # older store: derive from B and dpi
    assert band({"B": 38, "dpi": 300}) == (38, 0)        # legacy v1 band


def test_eligibility_names_why_a_page_stays_out():
    from bleedbench.splits import eligibility
    real = {"page_key": "p", "gt_source": "real_bleedbox"}
    pseudo = {"page_key": "p", "gt_source": "pseudo"}
    inferred = {"page_key": "p", "gt_source": "inferred_trim"}
    assert eligibility(real, "include", set()) == "usable"
    assert eligibility(inferred, "include", {"p"}) == "usable"
    assert eligibility(inferred, "include", set()) == "unverified_trim"
    assert eligibility(pseudo, "include", set()) == "no_real_bleed"
    assert eligibility(real, "exclude", set()) == "excluded_by_review"
    assert eligibility(real, None, set()) == "excluded_by_review"
    assert eligibility(real, "include_no_export", set()) == "include_no_export"


def test_splits_build_reports_a_family_over_the_cap_in_the_resulting_holdout(tmp_path, monkeypatch):
    import json
    from bleedbench import families as FAM, splits
    monkeypatch.setattr(splits, "private_dir", lambda *p: tmp_path.joinpath(*p))
    monkeypatch.setattr(FAM, "private_dir", lambda *p: tmp_path.joinpath(*p))
    sizes = [100, 1, 1, 1, 1, 1]
    fam = {f"s{i}": f"fam_{i}" for i in range(len(sizes))}
    (tmp_path / "families.json").write_text(json.dumps(fam, indent=0))
    pages = [{"page_key": f"p{i}_{j}", "sha256": f"s{i}", "family": f"fam_{i}", "gt_source": "real_bleedbox",
              "full": 1, "no_ink": 0} for i, n in enumerate(sizes) for j in range(n)]
    monkeypatch.setattr(splits, "usable_pages", lambda: pages)
    r = splits.build()
    held = [f for f, s in {r_["family"]: r_["split"] for r_ in splits.load().values()}.items() if s == "test"]
    assert not r["cap_waived"] and held and "fam_0" not in held
    assert r["cap_breached"] == len(held)        # 1 page each of a 1/len(held) hold-out, above 20 percent
