"""Intake copies only new print files; the inventory re-hashes only what changed."""
import io
import zipfile

import pytest

from bleedbench.ingest import intake, inventory


@pytest.fixture
def private(tmp_path, monkeypatch):
    monkeypatch.setattr(inventory, "private_dir", lambda *p: tmp_path.joinpath("_private", *p))
    (tmp_path / "_private").mkdir()
    return tmp_path


def _zip(members: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        for name, data in members.items():
            z.writestr(name, data)
    return buf.getvalue()


def test_add_copies_new_print_files_only(private):
    src = private / "incoming"
    (src / "sub").mkdir(parents=True)
    (src / "a.pdf").write_bytes(b"%PDF-a")
    (src / "sub" / "b.png").write_bytes(b"png-b")
    (src / "notes.txt").write_bytes(b"text")
    (src / "copy.pdf").write_bytes(b"%PDF-a")                   # same content as a.pdf
    corpus = private / "corpus"
    c = intake.add([src], batch="b1", corpus=corpus)
    assert c == {"batch": "b1", "copied": 2, "skipped_duplicate": 1, "skipped_type": 1, "renamed": 0}
    assert (corpus / "b1" / "a.pdf").exists() and (corpus / "b1" / "sub" / "b.png").exists()


def test_add_skips_files_already_in_the_inventory_and_renames_a_name_clash(private):
    corpus = private / "corpus"
    (corpus / "old").mkdir(parents=True)
    (corpus / "old" / "job.pdf").write_bytes(b"%PDF-old")
    inventory.build(corpus)
    src = private / "incoming"
    src.mkdir()
    (src / "job.pdf").write_bytes(b"%PDF-old")
    assert intake.add([src / "job.pdf"], batch="old", corpus=corpus)["skipped_duplicate"] == 1
    (src / "job.pdf").write_bytes(b"%PDF-new")
    c = intake.add([src / "job.pdf"], batch="old", corpus=corpus)
    assert c["copied"] == 1 and c["renamed"] == 1
    assert (corpus / "old" / "job.pdf").read_bytes() == b"%PDF-old"
    assert len(list((corpus / "old").glob("job-*.pdf"))) == 1
    with pytest.raises(FileNotFoundError):
        intake.add([src / "missing.pdf"], corpus=corpus)


def test_inventory_rebuild_hashes_only_what_changed(private, monkeypatch):
    corpus = private / "corpus"
    corpus.mkdir()
    (corpus / "a.pdf").write_bytes(b"%PDF-a")
    inner = _zip({"x.pdf": b"%PDF-x", "y.png": b"png-y"})
    (corpus / "pack.zip").write_bytes(_zip({"one.pdf": b"%PDF-1", "inner.zip": inner, "two.pdf": b"%PDF-2"}))
    (corpus / "pack2.zip").write_bytes((corpus / "pack.zip").read_bytes())    # same archive twice
    first = inventory.build(corpus)
    hashed = []
    real = inventory.sha256_file
    monkeypatch.setattr(inventory, "sha256_file", lambda p: hashed.append(p) or real(p))
    second = inventory.build(corpus)
    assert hashed == []
    assert second == first                        # same records, same order, same duplicates
    assert [r["relpath"].rsplit("/", 1)[-1] for r in first if r["origin"] != "corpus"][:5] == \
        ["one.pdf", "inner.zip", "x.pdf", "y.png", "two.pdf"]
    (corpus / "a.pdf").write_bytes(b"%PDF-changed")
    third = inventory.build(corpus)
    assert [str(p) for p in hashed] == [str(corpus / "a.pdf")]
    assert third[0]["sha256"] != first[0]["sha256"]
