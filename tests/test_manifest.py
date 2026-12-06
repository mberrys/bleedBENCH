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
    assert s["files"]["total"] == 6 and s["files"]["n_families"] == s["pages"]["n_families"] == 6
    # every key is under five families, so each partition is suppressed whole, its keys with it
    for table in (s["files"]["by_review"], s["pages"]["by_eligibility"], s["pages"]["by_gt_source"],
                  s["edges_usable"], s["splits"]):
        assert table == {"suppressed": True}
    assert M.check()["ok"]


def test_an_unreadable_file_keeps_its_row_and_counts_toward_no_family(state):
    inv, _ = state
    inv.append({"sha256": _sha("G"), "relpath": "jobs/G.pdf", "ext": ".pdf", "bytes": 3, "dup_of": None})
    M.probe.load().append({"page_key": f"{'G' * 16}:0", "sha256": _sha("G"), "kind": "error",
                           "relpath": "jobs/G.pdf", "error": "PdfReadError"})
    rows = M.rows()
    g = next(r for r in rows if r["sha256"] == _sha("G"))
    assert g["pages"] == [] and g["n_pages"] == 0 and g["probe_error"] == ["PdfReadError"]
    assert g["family_id"] is None and "probe_error" not in rows[0]
    s = M.summary(rows)
    assert s["files"]["total"] == 7 and s["files"]["n_families"] == 6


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
    table = s["pages"]["by_eligibility"]
    assert table == {"suppressed": True} or all(
        c == {"suppressed": True} or c["n_families"] >= 5 for c in table.values())
    with pytest.raises(ExportViolation):
        validate_export({"pages": {"usable": 3, "by_x": {"y": {"n_families": 1}}}})


def _derivable(s: dict) -> list[str]:
    """Suppressed counts that sums and differences of the released numbers pin down exactly.

    The public relations: each table adds up to its total, the edge classes to four edges per
    usable page, and the split sizes to the usable page count. Every key present holds at least
    one item, so hidden keys whose known sum equals their number hold one each. A table derived
    from another (art past the trim is FULL + AMBIGUOUS) must not be exported at all. A table
    suppressed whole, keys included, publishes nothing."""
    import numpy as np
    whole = lambda t: t is None or t.get("suppressed") is True
    files, pages = s["files"], s["pages"]
    if whole(files):
        return []
    pages = {} if whole(pages) else pages
    tables = {"files": files["by_review"], "gt": pages.get("by_gt_source"), "elig": pages.get("by_eligibility"),
              "cls": s["edges_usable"], "split": s.get("splits")}
    tables = {t: ({} if whole(c) else c) for t, c in tables.items()}
    files_total, pages_total = files["total"], pages.get("total")
    edges, splits = tables["cls"], tables["split"]
    assert set(edges) <= {"FULL", "AMBIGUOUS", "NO_INK", "STOP"}, "a derived edge table is exported"
    unknown = [(t, k) for t, cells in tables.items() for k, c in cells.items() if c.get("suppressed")]
    col = {u: i for i, u in enumerate(unknown)}
    n_x = len(unknown) + 1                       # + the usable page count, when it is hidden
    usable = ("elig", "usable")

    def term(t, k):
        """(coefficient row over unknowns, known constant) for one cell."""
        row = np.zeros(n_x)
        if (t, k) in col:
            row[col[(t, k)]] = 1
            return row, 0.0
        return row, float(tables[t][k]["n"])

    eqs = []

    def equal(lhs: list, rhs: list, const: float = 0.0):
        row, c = np.zeros(n_x), const
        for t, k in lhs:
            r, v = term(t, k)
            row, c = row + r, c - v
        for t, k in rhs:
            r, v = term(t, k)
            row, c = row - r, c + v
        eqs.append(row)

    totals = {"files": files_total, "gt": pages_total, "elig": pages_total}
    for t, total in totals.items():
        if tables[t]:
            equal([(t, k) for k in tables[t]], [], total)
    if "usable" in tables["elig"]:              # a partition suppressed whole states no sum at all
        u = [usable]
        if splits:
            equal([("split", k) for k in splits], u)
        if edges:
            equal([("cls", k) for k in edges], u * 4)
        if not tables["elig"]["usable"].get("suppressed"):
            totals.update(split=tables["elig"]["usable"]["n"], cls=4 * tables["elig"]["usable"]["n"])
    A = np.array(eqs)[:, :len(unknown)] if eqs else np.zeros((0, len(unknown)))
    rank = np.linalg.matrix_rank(A) if len(A) else 0
    out = []
    for (t, k), i in col.items():
        e = np.zeros((1, len(unknown)))
        e[0, i] = 1
        if np.linalg.matrix_rank(np.vstack([A, e])) == rank:
            out.append(f"{t}.{k}")
    for t, total in totals.items():               # positivity: hidden keys that can only hold one each
        hidden = [k for k, c in tables[t].items() if c.get("suppressed")]
        if not hidden:
            continue
        rest = total - sum(c["n"] for c in tables[t].values() if not c.get("suppressed"))
        if rest == len(hidden):
            out += [f"{t}.{k}" for k in hidden if f"{t}.{k}" not in out]
    return out


def _corpus(n=13):
    """13 one-page files in 13 families: 6 usable real-bleed pages, 5 pseudo, 2 unverified inferred."""
    rows = []
    for i in range(n):
        fam = f"fam_{i:02d}"
        review = "include" if i < 6 else "exclude" if i < 11 else "unreviewed"
        page = {"page_index": 0}
        if i < 6:
            page.update(eligibility="usable", gt_source="real_bleedbox", split="dev" if i < 3 else "test",
                        edge_class={"top": "FULL", "right": "NO_INK" if i < 5 else "STOP",
                                    "bottom": "STOP", "left": "AMBIGUOUS" if i == 0 else "STOP"})
            page["art_past_trim"] = {e: c in M.PAST_TRIM for e, c in page["edge_class"].items()}
        elif i < 11:
            page.update(eligibility="no_real_bleed", gt_source="pseudo", split=None)
        else:
            page.update(eligibility="unverified_trim", gt_source="inferred_trim", split=None)
        rows.append({"manifest_version": M.VERSION, "sha256": f"{i:064d}", "family_id": fam,
                     "review": review, "pages": [page]})
    return rows


def test_no_suppressed_count_can_be_read_back_from_the_totals():
    s = M.summary(_corpus())
    validate_export(s)
    assert s["files"]["by_review"]["unreviewed"] == s["files"]["by_review"]["exclude"] == {"suppressed": True}
    assert s["edges_usable"]["AMBIGUOUS"] == s["edges_usable"]["NO_INK"] == {"suppressed": True}
    assert s["pages"]["by_eligibility"]["usable"] == {"n": 6, "n_families": 6}       # pinned: the splits add to it
    assert s["pages"]["by_gt_source"]["real_bleedbox"] == {"n": 6, "n_families": 6}  # pinned: it is the usable count
    assert s["pages"]["by_gt_source"]["pseudo"] == {"suppressed": True}
    assert "reviewed_in" not in s["files"] and "usable" not in s["pages"]
    assert _derivable(s) == []


def test_hidden_cells_cover_k_families_or_the_whole_table_is_hidden():
    # b alone would be total - a, and hiding a too hides every key: the partition goes, keys and all
    assert M._cells([("a", f"f{i}") for i in range(6)] + [("b", "f0")]) == {"suppressed": True}
    many = [("a", f"f{i}") for i in range(9)] + [("b", "g0"), ("c", "h0"), ("c", "h1"), ("c", "h2"), ("c", "h3"),
                                                 ("c", "h4"), ("c", "h5")]
    out = M._cells(many)
    assert out["a"] == {"n": 9, "n_families": 9} and out["b"] == out["c"] == {"suppressed": True}


def test_hidden_keys_of_one_item_each_take_the_partition_with_them():
    assert M._cells([(f"c{i}", f"f{i}") for i in range(6)]) == {"suppressed": True}     # 6 keys, total 6
    ones = [("a", f"f{i}") for i in range(9)] + [(f"c{i}", f"g{i}") for i in range(5)]
    assert M._cells(ones) == {"suppressed": True}               # the hidden sum 5 over 5 keys gives 1 each
    out = M._cells(ones + [("c0", "g9")])                       # 6 over 5 keys: none is pinned down
    assert out["a"] == {"n": 9, "n_families": 9} and out["c0"] == out["c4"] == {"suppressed": True}


def test_a_file_without_a_family_supports_no_cell():
    assert M._cells([("a", f"f{i}") for i in range(4)] + [("a", None)]) == {"suppressed": True}
    rows = _corpus()
    rows.append({"manifest_version": M.VERSION, "sha256": "f" * 64, "family_id": None, "review": "exclude",
                 "pages": []})
    s = M.summary(rows)
    assert s["files"]["total"] == 14 and s["files"]["n_families"] == s["pages"]["n_families"] == 13


def test_the_pages_block_needs_k_families_with_pages():
    rows = _corpus()
    for r in rows[4:]:
        r["pages"] = []                                         # 13 families, four of them with pages
    s = M.summary(rows)
    validate_export(s)
    assert s["files"]["n_families"] == 13 and s["pages"] == s["edges_usable"] == {"suppressed": True}
    assert _derivable(s) == []


def test_the_derivability_check_reads_positivity_and_whole_tables():
    c = lambda n: {"n": n, "n_families": 5}
    hidden = {"suppressed": True}
    s = {"files": {"total": 7, "by_review": {"include": c(5), "exclude": hidden, "unreviewed": hidden}},
         "pages": hidden, "edges_usable": hidden}
    assert sorted(_derivable(s)) == ["files.exclude", "files.unreviewed"]      # 7 - 5 over two keys
    s["files"]["total"] = 8
    assert _derivable(s) == []


def test_a_partition_suppressed_whole_adds_no_equation():
    rows = _corpus(15)                          # 2 usable, 10 no_real_bleed, 3 unverified_trim
    for i, r in enumerate(rows):
        p = r["pages"][0]
        if i >= 2:
            for k in ("edge_class", "art_past_trim"):
                p.pop(k, None)
            p.update(eligibility="no_real_bleed" if i < 12 else "unverified_trim",
                     gt_source="pseudo" if i < 12 else "inferred_trim", split=None)
    s = M.summary(rows)
    validate_export(s)
    assert s["splits"] == s["edges_usable"] == s["pages"]["by_eligibility"]["usable"] == {"suppressed": True}
    assert _derivable(s) == []                  # usable + unverified = 5 is all that is released


def test_the_exported_manifest_summary_hides_its_suppressed_counts():
    path = M.AGGREGATES / M.SUMMARY
    if not path.exists():
        pytest.skip("no exported summary")
    s = json.loads(path.read_text(encoding="utf-8"))
    validate_export(s)
    assert _derivable(s) == []


def test_rows_carry_per_edge_invalid_reasons_and_the_inferred_trim(state, monkeypatch):
    inv, _ = state
    pages, labels = M.probe.load(), M.LP.load()
    labels[0]["edges"][0]["invalid"] = ["V11"]
    before = M.sha(M.rows())
    labels[0]["edges"][0]["invalid"], labels[0]["edges"][2]["invalid"] = [], ["V11"]   # same union, other edge
    assert M.sha(M.rows()) != before
    assert M.rows()[0]["pages"][0]["invalid"] == {"top": [], "right": [], "bottom": ["V11"], "left": []}
    pages[1]["gt_candidate"] = labels[1]["gt_source"] = "inferred_trim"
    pages[1]["trim_in"] = [8.75, 11.25]                                  # the media, no TrimBox
    assert M.rows()[1]["pages"][0]["trim_in"] == [8.5, 11.0]
    assert M.rows()[0]["pages"][0]["trim_in"] == [8.5, 11.0]             # a real TrimBox is kept


def test_the_derivability_check_uses_the_split_and_edge_totals():
    c = lambda n: {"n": n, "n_families": 5}
    hidden = {"suppressed": True}
    s = {"files": {"total": 10, "by_review": {"include": c(10)}},
         "pages": {"total": 10, "by_gt_source": {"real_bleedbox": c(10)},
                   "by_eligibility": {"usable": c(10)}},
         "edges_usable": {"FULL": c(20), "STOP": c(19), "AMBIGUOUS": hidden},
         "splits": {"dev": c(4), "test": hidden}}
    assert sorted(_derivable(s)) == ["cls.AMBIGUOUS", "split.test"]      # 40 - 20 - 19; 10 - 4
