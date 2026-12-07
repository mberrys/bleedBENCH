"""The CLI wires the right modules, and `manifest build` runs its steps in the forced order."""
from bleedbench import __main__ as cli
from bleedbench import manifest as M


def test_power_prints_families_needed_and_the_holdout_line(capsys):
    assert cli.main(["power", "--effect", "1.0", "--sd", "0.8", "--families", "18"]) == 0
    out = capsys.readouterr().out
    assert "families needed for effect 1.0 at sd 0.8: 6" in out and "hold-out: 18 families" in out


def test_manifest_refresh_runs_families_labels_splits_then_manifest(monkeypatch):
    calls = []
    monkeypatch.setattr(M.F, "run", lambda: calls.append("families") or {"families": 3})
    old = {"page_key": "a:0", "edges": []}
    monkeypatch.setattr(M.LP, "load", lambda: [old])
    monkeypatch.setattr(M.LP, "run", lambda: calls.append("labels") or
                        [old, {"page_key": "b:0", "edges": []}, {"page_key": "c:0", "error": "X"}])
    monkeypatch.setattr(M.S, "build", lambda: calls.append("splits") or {"splits": {}})
    monkeypatch.setattr(M, "build", lambda: calls.append("manifest") or {"manifest_sha256": "0" * 64})
    r = M.refresh()
    assert calls == ["families", "labels", "splits", "manifest"]
    assert r["labelled"] == 1 and r["label_errors"] == 1


def test_score_rejects_a_filler_name_that_cannot_be_exported():
    import pytest
    with pytest.raises(ValueError):
        cli.main(["score", "--dev", "x", "--filler", "bad name=python f.py"])


def test_score_rejects_a_filler_name_given_twice():
    import pytest
    with pytest.raises(ValueError, match="more than once"):
        cli.main(["score", "--dev", "x", "--filler", "cand=python a.py", "--filler", "cand=python b.py"])


def test_a_pin_must_name_a_filler_and_a_path(tmp_path):
    import pytest
    with pytest.raises(ValueError, match="names no filler"):
        cli.main(["score", "--dev", "x", "--filler", "cand=python a.py", "--pin", f"other={tmp_path}"])
    with pytest.raises(ValueError, match="NAME=PATH"):
        cli.main(["score", "--dev", "x", "--filler", "cand=python a.py", "--pin", "cand"])


def test_score_dev_writes_an_exportable_summary(tmp_path, monkeypatch, capsys):
    from bleedbench import judge, store
    from test_judge import put_page
    split = {}
    for i in range(3):
        put_page(tmp_path, f"d{i}:0", seed=i)
        split[f"d{i}:0"] = {"family": f"fam_{i % 2}", "split": "dev", "gt_source": "real_bleedbox"}
    split["t0:0"] = {"family": "fam_t", "split": "test", "gt_source": "real_bleedbox"}   # never read
    private = lambda *p: (tmp_path.joinpath(*p).mkdir(parents=True, exist_ok=True), tmp_path.joinpath(*p))[1]
    monkeypatch.setattr(judge.S, "load", lambda: split)
    monkeypatch.setattr(judge, "private_dir", private)
    monkeypatch.setattr(store, "private_dir", private)
    assert cli.main(["score", "--dev", "dev1", "--filler", "stretch"]) == 0
    out = capsys.readouterr().out
    assert "stretch: mae suppressed  delta suppressed" in out          # 2 families < K
    rows = judge.read_rows(tmp_path / "runs" / "dev1" / "pages.csv")
    assert {r["page_key"] for r in rows} == {"d0:0", "d1:0", "d2:0"} and len(rows) == 6
    assert (tmp_path / "runs" / "dev1" / "summary.json").exists()
    seen = []
    monkeypatch.setattr(judge, "summarise", lambda rows, *a, **k: seen.append(rows) or {"methods": {}})
    monkeypatch.setattr(judge, "write_export", lambda *a: None)
    judge.dev("dev1", {}, limit=1)                       # the same run, one page, the incumbent only
    assert [(r["page_key"], r["method"]) for r in seen[0]] == [("d0:0", "edge_repeat")]


def test_a_dev_run_refuses_rows_from_another_split(tmp_path, monkeypatch):
    import pytest
    from bleedbench import judge, store
    from bleedbench.baselines.classical import PAGE_FILLERS
    from test_judge import put_page
    split = {}
    for i in range(2):
        put_page(tmp_path, f"d{i}:0", seed=i)
        split[f"d{i}:0"] = {"family": f"fam_{i}", "split": "dev", "gt_source": "real_bleedbox"}
    private = lambda *p: (tmp_path.joinpath(*p).mkdir(parents=True, exist_ok=True), tmp_path.joinpath(*p))[1]
    monkeypatch.setattr(store, "private_dir", private)
    root = tmp_path / "runs" / "dev1"
    judge.run("dev1", sorted(split), {"stretch": PAGE_FILLERS["stretch"]}, split, root=root)
    split["d1:0"] = {**split["d1:0"], "family": "fam_9"}         # a re-cluster moved the page
    with pytest.raises(judge.StaleRun, match="new run id"):
        judge.run("dev1", sorted(split), {"stretch": PAGE_FILLERS["stretch"]}, split, root=root)
