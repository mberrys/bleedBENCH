"""Pre-registration: freeze, tamper, one registration per corpus state, one pass per registration."""
import json

import pytest

from bleedbench import judge
from bleedbench import registration as R
from bleedbench.baselines.classical import PAGE_FILLERS
from bleedbench.privacy import validate_export

from test_judge import gt_filler, put_page

STATE = {"manifest_sha256": "a" * 64, "splits_sha256": "b" * 64}


def _freeze(tmp_path, **kw):
    args = {"effect": 1.0, "sd_family_delta": 0.8, "root": tmp_path / "reg", "state": STATE,
            "families_available": 7, **kw}
    return R.freeze(kw.pop("methods", ["medic_router"]), **{k: v for k, v in args.items() if k != "methods"})


def test_freeze_writes_a_hashed_registration(tmp_path):
    reg = _freeze(tmp_path)
    assert reg["registration_id"].startswith("reg_") and len(reg["registration_id"]) == 16
    assert reg["frozen_sha256"] == R.digest(reg)
    assert reg["pass_rule"] == R.DEFAULT_RULE and reg["incumbent"] == "edge_repeat"
    assert reg["power"]["families_needed"] == 6 and reg["power"]["families_available"] == 7
    assert R.load(reg["registration_id"], tmp_path / "reg") == reg


def test_a_tampered_registration_is_refused(tmp_path):
    reg = _freeze(tmp_path)
    path = tmp_path / "reg" / f"{reg['registration_id']}.json"
    d = json.loads(path.read_text())
    d["pass_rule"]["level"] = 0.8
    path.write_text(json.dumps(d))
    with pytest.raises(R.Tampered):
        R.load(reg["registration_id"], tmp_path / "reg")


def test_one_registration_per_corpus_state_and_holdout(tmp_path):
    _freeze(tmp_path)
    with pytest.raises(R.AlreadyRegistered):
        _freeze(tmp_path, methods=["other"], effect=2.0)
    _freeze(tmp_path, state={**STATE, "manifest_sha256": "c" * 64})      # a new corpus state may register


@pytest.mark.parametrize("kw", [{"methods": []}, {"methods": ["edge_repeat"]}, {"methods": ["a b"]},
                                {"methods": ["text_fill"]}, {"methods": ["file_v2"]},
                                {"methods": ["x", "x"]}, {"holdout": "train"},
                                {"pass_rule": {"metric": "ssim", "direction": "lower"}},
                                {"pass_rule": {"level": 1.0}}])
def test_freeze_rejects_bad_input(tmp_path, kw):
    with pytest.raises(ValueError):
        _freeze(tmp_path, **kw)


@pytest.fixture
def holdout(tmp_path, monkeypatch):
    """Six hold-out pages in six families, the registration state pinned."""
    keys, split, gts = [], {}, {}
    for i in range(6):
        key = f"h{i}:0"
        ins, lab, gts[key] = put_page(tmp_path, key, seed=10 + i)
        keys.append(key)
        split[key] = {"family": f"fam_{i}", "split": "test", "gt_source": "real_bleedbox"}
    ins, lab, gts["d0:0"] = put_page(tmp_path, "d0:0", seed=99)      # the preflight page
    split["d0:0"] = {"family": "fam_d", "split": "dev", "gt_source": "real_bleedbox"}
    monkeypatch.setattr(R, "corpus_state", lambda: dict(STATE))
    monkeypatch.setattr(judge.S, "load", lambda: split)

    def real_bleed(page, trim, bleed_px):           # looks up the page by its trim pixels
        for g in gts.values():
            if (g[48:48 + page.shape[0], 48:48 + page.shape[1]] == page).all():
                return gt_filler(g)(page, trim, bleed_px)
        raise KeyError

    return {"ins": ins, "lab": lab, "root": tmp_path, "real_bleed": real_bleed}


def _score(h, reg, fillers, root="run"):
    return judge.score(reg["registration_id"], fillers, inputs=h["ins"], labels=h["lab"],
                       root=h["root"] / root, reg_root=h["root"] / "reg")


def test_one_pass_scores_the_holdout_and_writes_the_verdict(holdout, tmp_path):
    reg = _freeze(tmp_path, methods=["real", "plain"])
    res = _score(holdout, reg, {"real": holdout["real_bleed"], "plain": PAGE_FILLERS["edge_repeat"]})
    validate_export(res)
    v = res["verdict"]
    assert (v["real"]["pass"], v["real"]["reason"]) == (True, "met")
    assert (v["plain"]["pass"], v["plain"]["reason"]) == (False, "paired_bound")    # no better than itself
    assert v["real"]["paired_mae"]["bound"] < 0 and v["real"]["paired_mae"]["n_families"] == 6
    assert res["summary"]["methods"]["real"]["pages"] == {"n": 6, "n_families": 6}   # dev page not scored
    assert (tmp_path / "run" / "result.json").exists()
    with pytest.raises(R.AlreadyScored):
        _score(holdout, reg, {"real": holdout["real_bleed"], "plain": PAGE_FILLERS["edge_repeat"]})


def test_a_hard_failure_fails_the_rule(holdout, tmp_path):
    reg = _freeze(tmp_path, methods=["real"])
    calls = []

    def flaky(page, trim, bleed_px):
        calls.append(1)
        if len(calls) == 2:                     # the first hold-out page, after the preflight
            raise RuntimeError
        return holdout["real_bleed"](page, trim, bleed_px)

    res = _score(holdout, reg, {"real": flaky})
    assert (res["verdict"]["real"]["pass"], res["verdict"]["real"]["reason"]) == (False, "hard_fail")
    assert calls and len(calls) == 1 + 6                                  # the preflight page, then six


def test_a_non_mae_rule_writes_its_own_numbers(holdout, tmp_path):
    reg = _freeze(tmp_path, methods=["real"], pass_rule={"metric": "ssim", "direction": "higher"})
    res = _score(holdout, reg, {"real": holdout["real_bleed"]})
    v = res["verdict"]["real"]
    assert v["pass"] and v["paired_ssim"]["bound_side"] == "lower" and v["paired_ssim"]["bound"] > 0


def test_a_broken_filler_stops_before_the_holdout(holdout, tmp_path):
    reg = _freeze(tmp_path, methods=["real"])

    def broken(page, trim, bleed_px):
        raise OSError("command not found")

    with pytest.raises(judge.PreflightFailed):
        _score(holdout, reg, {"real": broken})
    assert not (tmp_path / "run" / "pages.csv").exists()


def test_score_refuses_moved_state_and_wrong_methods(holdout, tmp_path, monkeypatch):
    reg = _freeze(tmp_path)
    with pytest.raises(R.RegistrationError):
        _score(holdout, reg, {"something_else": PAGE_FILLERS["stretch"]})
    monkeypatch.setattr(R, "corpus_state", lambda: {**STATE, "splits_sha256": "d" * 64})
    with pytest.raises(R.StaleState):
        _score(holdout, reg, {"medic_router": PAGE_FILLERS["stretch"]})


def test_power_is_calculated_at_the_frozen_level(tmp_path):
    from bleedbench import power as P
    reg = _freeze(tmp_path, pass_rule={"level": 0.99})
    assert reg["power"]["alpha"] == 0.01
    assert reg["power"]["families_needed"] == P.families_needed(1.0, 0.8, 0.01) > P.families_needed(1.0, 0.8)


def test_a_filler_that_changes_the_trim_stops_before_the_holdout(holdout, tmp_path):
    reg = _freeze(tmp_path, methods=["real"])

    def nudge(page, trim, bleed_px):
        out = holdout["real_bleed"](page, trim, bleed_px).copy()
        out[bleed_px, bleed_px] ^= 1                               # one trim pixel
        return out

    with pytest.raises(judge.PreflightFailed, match="trim pixels"):
        _score(holdout, reg, {"real": nudge})
    assert not (tmp_path / "run" / "pages.csv").exists()


def test_rows_from_elsewhere_never_reach_the_verdict(holdout, tmp_path):
    reg = _freeze(tmp_path, methods=["real"])
    run = tmp_path / "run"
    run.mkdir()
    foreign = {"page_key": "d0:0", "family": "fam_d", "split": "dev", "method": "real", "status": "ok",
               "fail": 1, "fail_reason": "trim", "trim_violations": 5}
    judge._write_rows(run / "pages.csv", [foreign])
    with pytest.raises(R.RegistrationError, match="not from"):              # a folder it did not start
        _score(holdout, reg, {"real": holdout["real_bleed"]})
    (run / "registration.json").write_text(json.dumps(
        {"registration_id": reg["registration_id"], "frozen_sha256": reg["frozen_sha256"]}))
    res = _score(holdout, reg, {"real": holdout["real_bleed"]})             # its own partial pass resumes
    assert (res["verdict"]["real"]["pass"], res["verdict"]["real"]["reason"]) == (True, "met")
    assert res["summary"]["methods"]["real"]["pages"] == {"n": 6, "n_families": 6}
