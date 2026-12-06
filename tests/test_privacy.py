import pytest

from bleedbench.privacy import ExportViolation, hid, init_salt, validate_export


def test_export_rejects_small_cells_paths_and_names():
    validate_export({"p": 0.5, "n_families": 5, "ci95": [0.1, 0.9]})
    validate_export({"suppressed": True})
    validate_export({"texture": {"p": 0.1, "n_families": 5}, "typography": 1})   # whole-word key match only
    for bad in ({"n_families": 4, "p": 0.1}, {"x": "C:\\corpus\\a.pdf"}, {"client": "x"},
                {"x": "free text, with punctuation!"}, {"filename": "a"}, {"client_name": "a"}):
        with pytest.raises(ExportViolation):
            validate_export(bad)


def test_hid_stable_and_salted(tmp_path):
    s = init_salt(tmp_path / "salt")
    a = hid("family", "x", salt_path=s)
    assert a == hid("family", "x", salt_path=s) and a.startswith("fam_")
    s2 = init_salt(tmp_path / "salt2")
    assert hid("family", "x", salt_path=s2) != a


def test_check_no_private_blocks(tmp_path):
    import importlib.util, pathlib
    spec = importlib.util.spec_from_file_location("cnp", pathlib.Path(__file__).parent.parent / "tools" / "check_no_private.py")
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    errs = m.check(["_corpus/x.pdf", "_private/labels.jsonl", "bleedbench/a.png", "README.md"])
    assert len(errs) == 3


def test_export_rejects_a_path_like_key_and_a_plain_name_value():
    for bad in ({"a/b": 1}, {"method": "John Smith"}):
        with pytest.raises(ExportViolation):
            validate_export(bad)


def test_export_rejects_a_suppressed_cell_that_carries_data():
    with pytest.raises(ExportViolation):
        validate_export({"cells": {"x": {"suppressed": True, "n": 3}}})


def test_export_rejects_a_numeric_cell_without_n_families():
    """Issue #1: a cell that omits n_families used to skip the k-anonymity check."""
    for bad in ({"edge_class_counts": {"FULL": 1038, "STOP": 320}},
                {"hist": [1, 2, 3], "cell": {"n": 9}},
                {"nested": {"inner": {"p": 0.5}}}):
        with pytest.raises(ExportViolation, match="n_families"):
            validate_export(bad)
    validate_export({"method": {"bootstrap_draws": 2000}})            # method metadata is not a cell
    validate_export({"group": {"pages": 3, "cell": {"p": 0.5, "n_families": 6}}})   # groups carry totals


def test_a_cell_that_holds_an_interval_still_needs_its_families():
    from bleedbench.privacy import ExportViolation, validate_export
    with pytest.raises(ExportViolation):
        validate_export({"p": 0.5, "ci95": [0.1, 0.9]})
    with pytest.raises(ExportViolation):
        validate_export({"x": {"mean": 1.0, "ci95": [0.5, 1.5], "n_families": 3}})
    validate_export({"x": {"mean": 1.0, "ci95": [0.5, 1.5], "n_families": 5}})
    validate_export({"method": {"draws": 2000, "levels": [0.025, 0.975]}})          # describes the method


def test_marker_keys_cannot_name_a_method():
    from bleedbench.privacy import ExportViolation, check_key
    for k in ("suppressed", "n_families", "method"):
        with pytest.raises(ExportViolation, match="reserved"):
            check_key(k)
    assert check_key("medic_router") == "medic_router"
