"""The judge: contract, trim identity, restraint, per-strip scoring, resume, seal, subprocess, summary."""
import sys

import numpy as np
import pytest

from bleedbench import judge
from bleedbench.baselines.classical import INCUMBENT, PAGE_FILLERS
from bleedbench.geometry import EDGES, TrimBox
from bleedbench.privacy import validate_export
from bleedbench.store import InputStore, LabelStore

B, b = 48, 38          # 300 DPI: the input store meta carries only B and dpi, as the live store does
PAPER = 255


def put_page(tmp_path, key, *, W=100, H=90, classes=None, widths=None, invalid=None, seed=0, padded=None):
    """A random canvas with real GT in the ring. NO_INK edges get a paper ring and paper trim edge."""
    classes = classes or dict.fromkeys(EDGES, "FULL")
    widths = widths or dict.fromkeys(EDGES, 37)
    invalid = invalid or {}
    rng = np.random.default_rng(seed)
    gt = rng.integers(0, 256, (H + 2 * B, W + 2 * B, 3), dtype=np.uint8)
    paper = {"top": (slice(0, B + 2), slice(None)), "bottom": (slice(B + H - 2, None), slice(None)),
             "left": (slice(None), slice(0, B + 2)), "right": (slice(None), slice(B + W - 2, None))}
    for e, c in classes.items():
        if c == "NO_INK":
            gt[paper[e]] = PAPER
    ins, lab = InputStore(tmp_path / "input_store"), LabelStore(tmp_path / "label_store")
    ins.put(key, gt, W, H, B, {"dpi": 300, "gt_source": "real_bleedbox"})
    lab.put(key, gt, np.zeros(gt.shape[:2], bool) if padded is None else padded,
            {"scored_px": widths, "gt_source": "real_bleedbox",
             "edges": [{"edge": e, "class": classes[e], "scored_px": widths[e], "invalid": invalid.get(e, [])}
                       for e in EDGES]})
    return ins, lab, gt


def gt_filler(gt):
    """Returns the real bleed: the best a filler can do."""
    def fill(page, trim, bleed_px):
        H, W = page.shape[:2]
        return gt[B - bleed_px:B + H + bleed_px, B - bleed_px:B + W + bleed_px].copy()
    return fill


def white(page, trim, bleed_px):
    out = np.full((trim.height + 2 * bleed_px, trim.width + 2 * bleed_px, 3), PAPER, np.uint8)
    out[bleed_px:-bleed_px, bleed_px:-bleed_px] = trim.crop(page)
    return out


# --- contract ------------------------------------------------------------------------------------
@pytest.mark.parametrize("kind", sorted(PAGE_FILLERS))
def test_classical_page_fillers_keep_the_contract(kind):
    page = np.random.default_rng(1).integers(0, 256, (30, 41, 3), dtype=np.uint8)
    out = PAGE_FILLERS[kind](page, TrimBox.of(page), 7)
    assert out.shape == (44, 55, 3) and out.dtype == np.uint8
    assert judge.check_output(page, TrimBox.of(page), 7, out) == 0


def test_edge_repeat_is_the_plain_edge_repeat_with_its_own_corners():
    src = np.random.default_rng(2).integers(0, 256, (20, 25, 3), dtype=np.uint8)
    out = PAGE_FILLERS[INCUMBENT](src, TrimBox.of(src), 5)
    ref = np.pad(src, ((5, 5), (5, 5), (0, 0)), mode="edge")
    assert np.array_equal(out, ref)


def test_check_output_names_the_violation():
    page = np.zeros((10, 10, 3), np.uint8)
    trim = TrimBox.of(page)
    for bad, kind in [(np.zeros((5, 5, 3), np.uint8), "shape"), (np.zeros((14, 14, 3), np.float32), "dtype"),
                      ([[0]], "shape")]:
        with pytest.raises(judge.ContractViolation) as e:
            judge.check_output(page, trim, 2, bad)
        assert e.value.kind == kind
    out = np.zeros((14, 14, 3), np.uint8)
    out[5, 5] = 1
    assert judge.check_output(page, trim, 2, out) == 1


# --- one page ------------------------------------------------------------------------------------
def test_the_real_bleed_scores_zero(tmp_path):
    ins, lab, gt = put_page(tmp_path, "p:0")
    page = judge.load_page("p:0", ins, lab)
    r = judge.judge_one(page, gt_filler(gt))
    assert r["status"] == "ok" and r["fail"] == 0 and r["trim_violations"] == 0
    assert r["n_full"] == 4 and r["mae"] == 0 and r["delta_e"] == 0 and r["seam_step"] == 0
    assert r["ssim"] == pytest.approx(1.0)
    assert r["full_px"] == (100 + 2 * 37) * (90 + 2 * 37) - 100 * 90


def test_strips_partition_the_ring_at_per_edge_widths(tmp_path):
    classes = {"top": "FULL", "right": "AMBIGUOUS", "bottom": "STOP", "left": "NO_INK"}
    widths = {"top": 37, "right": 20, "bottom": 37, "left": 10}
    ins, lab, gt = put_page(tmp_path, "p:1", classes=classes, widths=widths)
    page = judge.load_page("p:1", ins, lab)
    assert page.counts == {"n_full": 1, "n_ambiguous": 1, "n_no_ink": 1, "n_stop": 1, "n_unscored": 0}
    n = {s.edge: s.ctx.nU for s in page.strips}
    assert n == {"top": 37 * (10 + 100 + 20), "right": 20 * 90, "left": 10 * 90}   # top owns both corners
    r = judge.judge_one(page, gt_filler(gt))
    assert r["mae"] == 0 and r["ambiguous_mae"] == 0 and r["no_ink_accept"] == 1
    r = judge.judge_one(page, white)
    assert r["full_px"] == n["top"] and r["mae"] > 50          # white over random art
    assert r["ambiguous_px"] == n["right"] and r["ambiguous_mae"] > 50
    assert r["no_ink_px"] == n["left"] and r["no_ink_accept"] == 1 and r["no_ink_false_ink"] == 0


def test_invalid_zero_width_and_padded_pixels_are_not_scored(tmp_path):
    widths = {"top": 37, "right": 0, "bottom": 37, "left": 37}
    padded = np.zeros((90 + 2 * B, 100 + 2 * B), bool)
    padded[:B, :B + 50] = True                                  # over the left half of the top strip
    ins, lab, gt = put_page(tmp_path, "p:2", widths=widths, invalid={"bottom": ["V5_marks_in_ring"]}, padded=padded)
    page = judge.load_page("p:2", ins, lab)
    assert page.counts["n_unscored"] == 2 and page.counts["n_full"] == 2
    top = next(s for s in page.strips if s.edge == "top")
    assert top.ctx.nU == 37 * (100 + 37) - 37 * (37 + 50)


def test_a_changed_trim_pixel_fails_the_page(tmp_path):
    ins, lab, gt = put_page(tmp_path, "p:3")
    page = judge.load_page("p:3", ins, lab)

    def touch(page_, trim, bleed_px):
        out = gt_filler(gt)(page_, trim, bleed_px)
        out[bleed_px + 3, bleed_px + 4] ^= 1
        return out

    r = judge.judge_one(page, touch)
    assert r["trim_violations"] == 1 and r["fail"] == 1 and r["fail_reason"] == "trim"
    assert r["mae"] == 0                                         # the ring is still scored


def test_ink_on_a_paper_edge_fails_the_page(tmp_path):
    classes = {"top": "FULL", "right": "NO_INK", "bottom": "FULL", "left": "NO_INK"}
    ins, lab, gt = put_page(tmp_path, "p:4", classes=classes)
    page = judge.load_page("p:4", ins, lab)
    assert judge.judge_one(page, gt_filler(gt))["no_ink_accept"] == 1

    def inky(page_, trim, bleed_px):
        out = gt_filler(gt)(page_, trim, bleed_px)
        out[bleed_px + 10:bleed_px + 20, :bleed_px] = 0
        return out

    r = judge.judge_one(page, inky)
    assert r["no_ink_accept"] == 0 and r["no_ink_blob_px"] > 0 and r["no_ink_false_ink"] > 0
    assert r["fail"] == 1 and r["fail_reason"] == "no_ink_ink"


def test_ink_the_real_bleed_has_is_not_false_ink(tmp_path):
    """A paper edge can still carry a small inked feature, and the top strip owns corners that sit
    next to FULL sides. The real bleed passes; only ink added where it is paper fails."""
    classes = {"top": "NO_INK", "right": "FULL", "bottom": "FULL", "left": "FULL"}
    ins, lab, gt = put_page(tmp_path, "p:8", classes=classes)
    rng = np.random.default_rng(3)
    gt[B - 37:B, :B] = rng.integers(0, 200, (37, B, 3))              # corner art beside a FULL side
    gt[B - 20:B, B + 40:B + 43] = 0                                   # a rule crossing the paper edge
    ins.put("p:8", gt, 100, 90, B, {"dpi": 300, "gt_source": "real_bleedbox"})
    lab.put("p:8", gt, np.zeros(gt.shape[:2], bool), lab.labels("p:8"))
    page = judge.load_page("p:8", ins, lab)
    r = judge.judge_one(page, gt_filler(gt))
    assert r["no_ink_accept"] == 1 and r["no_ink_false_ink"] == 0 and r["fail"] == 0

    def smear(page_, trim, bleed_px):
        out = gt_filler(gt)(page_, trim, bleed_px)
        out[:bleed_px, bleed_px + 60:bleed_px + 64] = 0               # ink where the real bleed is paper
        return out

    r = judge.judge_one(page, smear)
    assert r["no_ink_accept"] == 0 and r["no_ink_blob_px"] >= 4 * 37 and r["fail_reason"] == "no_ink_ink"


# --- a run ---------------------------------------------------------------------------------------
def _split(keys, fam="fam_a"):
    return {k: {"family": fam, "split": "dev", "gt_source": "real_bleedbox"} for k in keys}


def test_run_records_errors_and_resumes_without_repeating(tmp_path):
    ins, lab, gt = put_page(tmp_path, "p:5")
    calls = []

    def counting(page, trim, bleed_px):
        calls.append(1)
        return PAGE_FILLERS["stretch"](page, trim, bleed_px)

    def wrong(page, trim, bleed_px):
        return np.zeros((1, 1, 3), np.uint8)

    def boom(page, trim, bleed_px):
        raise RuntimeError("no")

    fillers = {"ok": counting, "wrong": wrong, "boom": boom}
    root = tmp_path / "runs" / "r1"
    rows = judge.run("r1", ["p:5"], fillers, _split(["p:5"]), inputs=ins, labels=lab, root=root)
    by = {r["method"]: r for r in rows}
    assert list(by) == [INCUMBENT, "ok", "wrong", "boom"]
    assert by["wrong"]["fail_reason"] == "contract:shape" and by["wrong"]["mae"] is None
    assert by["boom"]["fail_reason"] == "error:RuntimeError"
    assert by["ok"]["severe"] in (0, 1) and by[INCUMBENT]["severe"] == 0
    assert isinstance(by["ok"]["mae"], float) and by["ok"]["n_full"] == 4

    # a hard kill mid-row leaves a torn line: it is dropped and only that pair is redone
    path = root / "pages.csv"
    text = path.read_text(encoding="utf-8")
    path.write_text(text[:text.rstrip().rfind("\n") + 1] + "p:5,fam_a,dev,boom,er", encoding="utf-8")
    rows2 = judge.run("r1", ["p:5"], fillers, _split(["p:5"]), inputs=ins, labels=lab, root=root)
    assert len(calls) == 1 and len(rows2) == 4
    assert [r["method"] for r in rows2] == [INCUMBENT, "ok", "wrong", "boom"]


def test_a_filler_cannot_open_the_label_store(tmp_path):
    ins, lab, _ = put_page(tmp_path, "p:6")

    def sneaky(page, trim, bleed_px):
        LabelStore(tmp_path / "label_store")
        return PAGE_FILLERS[INCUMBENT](page, trim, bleed_px)

    rows = judge.run("r2", ["p:6"], {"sneaky": sneaky}, _split(["p:6"]), inputs=ins, labels=lab,
                     root=tmp_path / "r2")
    assert rows[-1]["fail_reason"] == "error:LabelAccessDuringInference"


FILL_SCRIPT = """
import json, sys
import numpy as np
from PIL import Image
d = sys.argv[1]
page = np.asarray(Image.open(d + "/page.png").convert("RGB"))
a = json.load(open(d + "/args.json"))
x0, y0, x1, y1 = a["trim"]
b = a["bleed_px"]
Image.fromarray(np.pad(page[y0:y1, x0:x1], ((b, b), (b, b), (0, 0)), mode="edge")).save(d + "/out.png")
"""


def test_subprocess_filler_round_trip(tmp_path):
    script = tmp_path / "fill.py"
    script.write_text(FILL_SCRIPT, encoding="utf-8")
    page = np.random.default_rng(7).integers(0, 256, (40, 50, 3), dtype=np.uint8)
    out = judge.SubprocessFiller([sys.executable, str(script)])(page, TrimBox.of(page), 7)
    assert np.array_equal(out, PAGE_FILLERS[INCUMBENT](page, TrimBox.of(page), 7))


def test_a_filler_is_known_by_its_command_and_the_files_it_names(tmp_path):
    script = tmp_path / "fill.py"
    script.write_text(FILL_SCRIPT, encoding="utf-8")
    f = judge.SubprocessFiller([sys.executable, str(script)])
    first = judge.identity("cand", f)
    assert first == judge.identity("cand", judge.SubprocessFiller([sys.executable, str(script)]))
    script.write_text(FILL_SCRIPT + "\n# revised\n", encoding="utf-8")            # same path, new script
    assert judge.identity("cand", f) != first
    assert judge.identity("stretch", PAGE_FILLERS["stretch"]).startswith("classical:stretch:")


def test_pinned_weights_and_python_source_are_part_of_the_identity(tmp_path):
    weights = tmp_path / "model"
    (weights / "sub").mkdir(parents=True)
    (weights / "sub" / "w.bin").write_bytes(b"\x00" * 8)
    f = judge.SubprocessFiller([sys.executable, "-c", "pass"], pins=[weights])
    before = judge.identity("cand", f)
    assert ":pins:" in before and before == judge.identity("cand", f)
    (weights / "sub" / "w.bin").write_bytes(b"\x01" * 8)                       # new weights, same paths
    assert judge.identity("cand", f) != before
    with pytest.raises(FileNotFoundError):
        judge.identity("cand", judge.SubprocessFiller(["x"], pins=[tmp_path / "gone"]))
    mod = tmp_path / "pyfill.py"
    mod.write_text("def fill(page, trim, bleed_px):\n    return page\n", encoding="utf-8")
    import importlib.util
    spec = importlib.util.spec_from_file_location("pyfill", mod)
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    one = judge.identity("py", m.fill)
    mod.write_text("def fill(page, trim, bleed_px):\n    return page.copy()\n", encoding="utf-8")
    assert judge.identity("py", m.fill) != one                                   # its source changed
    with pytest.raises(ValueError, match="pins are for external"):
        judge.filler("stretch", pins=[weights])


class _Scaled:
    """A configurable Python filler: two instances differ only in their settings."""

    def __init__(self, gain, table):
        self.gain, self.table = gain, table

    def __call__(self, page, trim, bleed_px):
        return PAGE_FILLERS[INCUMBENT](page, trim, bleed_px)


def test_a_python_fillers_configuration_is_part_of_its_identity():
    import functools
    a = judge.identity("f", _Scaled(1.0, np.zeros(4)))
    assert a == judge.identity("f", _Scaled(1.0, np.zeros(4)))                     # same settings, same filler
    assert a != judge.identity("f", _Scaled(2.0, np.zeros(4)))
    assert a != judge.identity("f", _Scaled(1.0, np.ones(4)))                      # arrays by content
    fill = PAGE_FILLERS[INCUMBENT]
    p1 = judge.identity("p", functools.partial(lambda page, trim, bleed_px, k: fill(page, trim, bleed_px), k=1))
    p2 = judge.identity("p", functools.partial(lambda page, trim, bleed_px, k: fill(page, trim, bleed_px), k=2))
    assert p1 != p2
    versioned = _Scaled(1.0, np.zeros(4))
    versioned.version = "medic-2.3"                                                 # an explicit version wins
    assert judge.identity("f", versioned).endswith(":version:medic-2.3")


def test_a_bound_method_carries_its_instance_configuration(tmp_path):
    class Fill:
        def __init__(self, gain):
            self.gain = gain

        def fill(self, page, trim, bleed_px):
            return PAGE_FILLERS[INCUMBENT](page, trim, bleed_px)

    assert judge.identity("m", Fill(1).fill) == judge.identity("m", Fill(1).fill)
    assert judge.identity("m", Fill(1).fill) != judge.identity("m", Fill(2).fill)
    v = Fill(1)
    v.version = "r7"
    assert judge.identity("m", v.fill).endswith(":version:r7")
    weights = tmp_path / "w.bin"
    weights.write_bytes(b"a")
    v.pins = [weights]
    before = judge.identity("m", v.fill)
    weights.write_bytes(b"b")                                                       # the instance's pins count
    assert judge.identity("m", v.fill) != before
    ins, lab, _ = put_page(tmp_path, "p:8")
    root = tmp_path / "rb"
    judge.run("rb", ["p:8"], {"m": Fill(1).fill}, _split(["p:8"]), inputs=ins, labels=lab, root=root)
    with pytest.raises(judge.StaleRun, match="another implementation"):           # other settings, same method
        judge.run("rb", ["p:8"], {"m": Fill(2).fill}, _split(["p:8"]), inputs=ins, labels=lab, root=root)
    rows = judge.run("rb", ["p:8"], {"m": Fill(1).fill}, _split(["p:8"]), inputs=ins, labels=lab, root=root)
    assert [r["method"] for r in rows] == [INCUMBENT, "m"]                          # the same settings resume


def test_a_bound_method_under_partials_keeps_its_instance(tmp_path):
    import functools

    class Fill:
        def __init__(self, gain):
            self.gain = gain

        def fill(self, page, trim, bleed_px, scale=1):
            return PAGE_FILLERS[INCUMBENT](page, trim, bleed_px)

    wrap = lambda f: functools.partial(functools.partial(f, scale=1))               # nested partials
    assert judge.identity("w", wrap(Fill(1).fill)) == judge.identity("w", wrap(Fill(1).fill))
    assert judge.identity("w", wrap(Fill(1).fill)) != judge.identity("w", wrap(Fill(2).fill))
    assert judge._source_sha(wrap(Fill(1).fill)) == judge._source_sha(Fill(1).fill)  # this file, not functools'
    v1, v2 = Fill(1), Fill(1)
    v1.version, v2.version = "r1", "r2"
    assert judge.identity("w", wrap(v1.fill)) != judge.identity("w", wrap(v2.fill))  # the instance's version
    assert judge.identity("w", functools.partial(v1.fill, scale=1)) != \
        judge.identity("w", functools.partial(v1.fill, scale=2))                    # beside the arguments
    weights = tmp_path / "w.bin"
    weights.write_bytes(b"a")
    v1.pins = [weights]
    before = judge.identity("w", wrap(v1.fill))
    weights.write_bytes(b"b")                                                       # the instance's pins
    assert judge.identity("w", wrap(v1.fill)) != before
    ins, lab, _ = put_page(tmp_path, "p:9")
    root = tmp_path / "rw"
    judge.run("rw", ["p:9"], {"w": wrap(Fill(1).fill)}, _split(["p:9"]), inputs=ins, labels=lab, root=root)
    with pytest.raises(judge.StaleRun, match="another implementation"):
        judge.run("rw", ["p:9"], {"w": wrap(Fill(2).fill)}, _split(["p:9"]), inputs=ins, labels=lab, root=root)
    rows = judge.run("rw", ["p:9"], {"w": wrap(Fill(1).fill)}, _split(["p:9"]), inputs=ins, labels=lab, root=root)
    assert [r["method"] for r in rows] == [INCUMBENT, "w"]


def _fill_a(page, trim, bleed_px, k=0):
    return PAGE_FILLERS[INCUMBENT](page, trim, bleed_px)


def _fill_b(page, trim, bleed_px, k=0):
    return PAGE_FILLERS["stretch"](page, trim, bleed_px)


def test_partials_of_two_functions_in_one_file_stay_apart():
    import functools
    a, b = functools.partial(_fill_a, k=1), functools.partial(_fill_b, k=1)
    assert judge.identity("p", a) != judge.identity("p", b)                       # same file, same arguments
    assert judge.identity("p", a) == judge.identity("p", functools.partial(_fill_a, k=1))
    la, lb = (lambda page, trim, bleed_px: page), \
        (lambda page, trim, bleed_px: page)
    assert judge.identity("l", la) != judge.identity("l", lb)                     # two lambdas of one scope
    sa, sb = (lambda page, trim, bleed_px, k: page + 1), (lambda page, trim, bleed_px, k: page + 2)
    assert judge.identity("s", functools.partial(sa, k=1)) != \
        judge.identity("s", functools.partial(sb, k=1))                           # two on one line, alike
    assert judge.identity("s", functools.partial(sa, k=1)) == judge.identity("s", functools.partial(sa, k=1))

    def named(page, trim, bleed_px):                                                # a def keeps its plain line
        return page
    assert judge._where(named).endswith(f"@{named.__code__.co_firstlineno}")


def test_a_call_for_no_pages_cannot_swap_a_method(tmp_path):
    ins, lab, _ = put_page(tmp_path, "p:7")
    root, split = tmp_path / "rs", _split(["p:7", "p:other"])
    judge.run("rs", ["p:7"], {"m": _fill_a}, split, inputs=ins, labels=lab, root=root)
    for keys in ([], ["p:other"]):                                                # no pages, or other pages
        with pytest.raises(judge.StaleRun, match="another implementation"):
            judge.run("rs", keys, {"m": _fill_b}, split, inputs=ins, labels=lab, root=root)
    rows = judge.run("rs", ["p:7"], {"m": _fill_a}, split, inputs=ins, labels=lab, root=root)
    assert [r["method"] for r in rows] == [INCUMBENT, "m"]                          # the same one resumes


def test_subprocess_filler_that_writes_nothing_breaks_the_contract(tmp_path):
    ins, lab, _ = put_page(tmp_path, "p:7")
    script = tmp_path / "nothing.py"
    script.write_text("pass\n", encoding="utf-8")
    page = judge.load_page("p:7", ins, lab)
    r = judge.judge_one(page, judge.SubprocessFiller([sys.executable, str(script)]))
    assert r["fail_reason"] == "contract:missing"


def test_filler_specs():
    assert judge.filler("stretch") == ("stretch", PAGE_FILLERS["stretch"])
    name, f = judge.filler("medic=python fill.py --fast")
    assert name == "medic" and f.command == ["python", "fill.py", "--fast"]
    # a classical name on a command would be scored as the built-in; text_fill would fail the export
    for bad in ("nope", "two words=x", "a/b=x", "edge_repeat=python x.py", "stretch=python x.py",
                "text_fill=python x.py"):
        with pytest.raises(ValueError):
            judge.filler(bad)


# --- summary -------------------------------------------------------------------------------------
def _rows(n_fam, better=3.0):
    rows = []
    for i in range(n_fam):
        for j in range(2):
            for method, mae in ((INCUMBENT, 10.0 + i), ("better", 10.0 + i - better + 0.1 * j)):
                rows.append({**dict.fromkeys(judge.FIELDS), "page_key": f"k{i}_{j}", "family": f"fam{i}",
                             "split": "test", "method": method, "status": "ok", "fail": 0, "fail_reason": "",
                             "trim_violations": 0, "mae": mae, "delta_e": mae / 2, "ssim": 0.9, "seam_step": 1.0,
                             "a6_fail": 0, "severe": 0, "no_ink_accept": 1, "no_ink_false_ink": 0.0})
    return rows


def test_summary_is_exportable_and_pairs_against_the_incumbent():
    s = judge.summarise(_rows(6))
    validate_export(s)
    d = s["methods"]["better"]["delta_mae"]
    assert d["mean"] == pytest.approx(-2.95) and d["bound"] < 0 and d["bound_side"] == "upper"
    assert d["n_families"] == 6 and d["sd_family"] == pytest.approx(0.0, abs=1e-9)
    assert s["methods"][INCUMBENT]["mae"]["n_families"] == 6
    assert s["methods"]["better"]["hard_fail"]["events"] == 0


def test_summary_suppresses_cells_under_k_families():
    s = judge.summarise(_rows(3))
    validate_export(s)
    m = s["methods"]["better"]
    assert m["mae"] == m["delta_mae"] == m["pages"] == m["severe"] == {"suppressed": True}
