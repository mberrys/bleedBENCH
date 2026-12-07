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


def test_a_deleted_corpus_copy_does_not_block_its_replacement(private):
    corpus = private / "corpus"
    (corpus / "old").mkdir(parents=True)
    (corpus / "old" / "job.pdf").write_bytes(b"%PDF-old")
    inventory.build(corpus)
    (corpus / "old" / "job.pdf").unlink()                       # inventoried, then deleted
    src = private / "incoming"
    src.mkdir()
    (src / "job.pdf").write_bytes(b"%PDF-old")
    assert intake.add([src / "job.pdf"], batch="old", corpus=corpus)["copied"] == 1
    assert (corpus / "old" / "job.pdf").read_bytes() == b"%PDF-old"


def test_a_renamed_target_that_is_taken_is_never_overwritten(private):
    import hashlib
    corpus = private / "corpus"
    (corpus / "b").mkdir(parents=True)
    new = b"%PDF-new"
    taken = corpus / "b" / f"job-{hashlib.sha256(new).hexdigest()[:8]}.pdf"
    (corpus / "b" / "job.pdf").write_bytes(b"%PDF-old")
    taken.write_bytes(b"%PDF-other")                            # the hash-suffixed name, different bytes
    src = private / "incoming"
    src.mkdir()
    (src / "job.pdf").write_bytes(new)
    c = intake.add([src / "job.pdf"], batch="b", corpus=corpus)
    assert c["copied"] == 1 and c["renamed"] == 1
    assert taken.read_bytes() == b"%PDF-other"
    assert sorted(p.read_bytes() for p in (corpus / "b").glob("job*.pdf")) == [b"%PDF-new", b"%PDF-old", b"%PDF-other"]
    assert intake.add([src / "job.pdf"], batch="b", corpus=corpus)["skipped_duplicate"] == 1


def test_rehash_sees_a_replacement_that_kept_size_and_mtime(private):
    import os
    corpus = private / "corpus"
    corpus.mkdir()
    f = corpus / "a.pdf"
    f.write_bytes(b"%PDF-a")
    first = inventory.build(corpus)[0]["sha256"]
    st = f.stat()
    f.write_bytes(b"%PDF-b")                                    # same length
    os.utime(f, ns=(st.st_atime_ns, st.st_mtime_ns))            # and the old mtime
    assert inventory.build(corpus)[0]["sha256"] == first        # the cache cannot tell
    assert inventory.build(corpus, rehash=True)[0]["sha256"] == inventory.sha256_file(f) != first
    assert not list((private / "_private").glob("*.tmp"))       # written in one step


def test_a_corpus_copy_changed_in_place_does_not_block_the_original(private):
    corpus = private / "corpus"
    (corpus / "old").mkdir(parents=True)
    (corpus / "old" / "job.pdf").write_bytes(b"%PDF-old")
    inventory.build(corpus)
    (corpus / "old" / "job.pdf").write_bytes(b"%PDF-edited")     # the inventory still has the old hash
    src = private / "incoming"
    src.mkdir()
    (src / "job.pdf").write_bytes(b"%PDF-old")
    c = intake.add([src / "job.pdf"], batch="old", corpus=corpus)
    assert c["copied"] == 1 and c["renamed"] == 1
    assert sorted(p.read_bytes() for p in (corpus / "old").glob("job*.pdf")) == [b"%PDF-edited", b"%PDF-old"]


def test_rehash_extracts_archive_members_again(private):
    corpus = private / "corpus"
    corpus.mkdir()
    (corpus / "pack.zip").write_bytes(_zip({"x.pdf": b"%PDF-x"}))
    member = next(r for r in inventory.build(corpus) if r["relpath"].endswith("x.pdf"))
    path = __import__("pathlib").Path(member["abspath"])
    path.write_bytes(b"%PDF-tampered")                          # the extracted copy drifts
    again = next(r for r in inventory.build(corpus, rehash=True) if r["relpath"].endswith("x.pdf"))
    assert path.read_bytes() == b"%PDF-x" and again["sha256"] == member["sha256"]


def test_a_stopped_re_extraction_keeps_the_old_member(private, monkeypatch):
    from pathlib import Path
    corpus = private / "corpus"
    corpus.mkdir()
    (corpus / "pack.zip").write_bytes(_zip({"x.pdf": b"%PDF-x"}))
    path = Path(next(r for r in inventory.build(corpus) if r["relpath"].endswith("x.pdf"))["abspath"])

    class Stopped(io.BytesIO):
        def read(self, n=-1):
            raise OSError("disk full")

    monkeypatch.setattr(zipfile.ZipFile, "open", lambda self, info, *a, **k: Stopped())
    with pytest.raises(OSError):
        inventory.build(corpus, rehash=True)
    assert path.read_bytes() == b"%PDF-x" and not list(path.parent.glob("*.part"))


def test_a_member_named_like_a_temporary_file_survives(private):
    from pathlib import Path
    corpus = private / "corpus"
    corpus.mkdir()
    (corpus / "pack.zip").write_bytes(_zip({"x.pdf.part": b"%PDF-part", "x.pdf": b"%PDF-x"}))
    rows = {Path(r["abspath"]).name: Path(r["abspath"]) for r in inventory.build(corpus) if "abspath" in r}
    assert rows["x.pdf.part"].read_bytes() == b"%PDF-part" and rows["x.pdf"].read_bytes() == b"%PDF-x"
    assert sorted(p.name for p in rows["x.pdf"].parent.iterdir()) == ["x.pdf", "x.pdf.part"]


def test_a_nested_archive_changed_on_disk_lists_its_live_members(private):
    corpus = private / "corpus"
    corpus.mkdir()
    (corpus / "outer.zip").write_bytes(_zip({"inner.zip": _zip({"a.pdf": b"%PDF-a"})}))
    first = inventory.build(corpus)
    inner = next(r for r in first if r["relpath"].endswith("inner.zip"))
    __import__("pathlib").Path(inner["abspath"]).write_bytes(_zip({"b.pdf": b"%PDF-bb", "c.pdf": b"%PDF-c"}))
    for _ in range(2):                                          # and it stays listed on the next build
        names = {r["relpath"].rsplit("/", 1)[-1] for r in inventory.build(corpus)}
        assert {"b.pdf", "c.pdf"} <= names


def test_a_cache_from_an_older_writer_is_not_reused(private):
    import json
    corpus = private / "corpus"
    corpus.mkdir()
    (corpus / "pack.zip").write_bytes(_zip({"x.pdf": b"%PDF-x", "y.pdf": b"%PDF-y"}))
    full = inventory.build(corpus)
    assert len(full) == 3
    # what a stopped run of the old writer could leave: the archive, one member, a torn line, no version
    legacy = [{k: v for k, v in r.items() if k != "cache"} for r in full[:2]]
    text = "".join(json.dumps(r) + "\n" for r in legacy) + '{"sha256": "ab'
    (private / "_private" / "inventory.jsonl").write_text(text, encoding="utf-8")
    rebuilt = inventory.build(corpus)
    assert sorted(r["relpath"] for r in rebuilt) == sorted(r["relpath"] for r in full)
    assert all(r["cache"] == inventory.CACHE for r in rebuilt)
