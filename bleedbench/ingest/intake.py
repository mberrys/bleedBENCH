"""Grow the corpus: copy new print jobs in, then hash, probe and refresh the review sheet.

`add` copies only files whose type the judge can use (and archives, which may hold them) under
<corpus>/<batch>/, keeping each path relative to the folder it was given in. A file whose content
the corpus already holds (a copy the inventory saw is still there with that hash) is skipped; a
different file with a name already taken gets its hash appended, and a taken name is never
overwritten. `run` then rebuilds the inventory (incremental, or every file hashed and extracted
again with `rehash`), probes every page, and refreshes the private contact sheet. Counts only,
never file names.
"""
from __future__ import annotations

import csv
import datetime
import shutil
from pathlib import Path

from ..config import CORPUS, private_dir
from . import inventory, probe, review


def _candidate(p: Path) -> bool:
    suffix = p.suffix.lower()
    return suffix in inventory.PRINT_EXT or suffix == ".zip"


def _walk(path: Path):
    if path.is_dir():
        yield from (p for p in sorted(path.rglob("*")) if p.is_file())
    elif path.is_file():
        yield path
    else:
        raise FileNotFoundError(f"nothing to add at {path}")


def _inventoried() -> dict[str, list[Path]]:
    """Where the inventory last saw each hash."""
    out: dict[str, list[Path]] = {}
    try:
        for r in inventory.load():
            out.setdefault(r["sha256"], []).append(Path(r["abspath"]))
    except FileNotFoundError:
        pass
    return out


def _held(sha: str, where: dict[str, list[Path]]) -> bool:
    """The corpus still holds this content: a copy the inventory saw is there and still hashes to
    it (one deleted or changed since does not count)."""
    return any(p.exists() and inventory.sha256_file(p) == sha for p in where.get(sha, ()))


def _target(path: Path, sha: str) -> tuple[Path, bool]:
    """Where a file with this hash goes: an identical copy already there (it exists), else the
    first free name, its hash appended (and a counter after that) on a clash."""
    renamed = False
    for i in range(1000):
        cand = path if i == 0 else path.with_name(
            f"{path.stem}-{sha[:8]}{'' if i == 1 else f'-{i}'}{path.suffix}")
        if not cand.exists() or inventory.sha256_file(cand) == sha:
            return cand, renamed
        renamed = True
    raise FileExistsError(f"no free name for {path.name}")


def add(paths, batch: str | None = None, corpus: Path | None = None) -> dict:
    """Copy print files under <corpus>/<batch>/. Returns counts."""
    batch = batch or datetime.date.today().isoformat()
    corpus = Path(corpus) if corpus is not None else CORPUS
    where = _inventoried()
    counts = {"batch": batch, "copied": 0, "skipped_duplicate": 0, "skipped_type": 0, "renamed": 0}
    for given in map(Path, paths):
        root = given if given.is_dir() else given.parent
        for p in _walk(given):
            if not _candidate(p):
                counts["skipped_type"] += 1
                continue
            sha = inventory.sha256_file(p)
            if _held(sha, where):
                counts["skipped_duplicate"] += 1
                continue
            target, renamed = _target(corpus / batch / p.relative_to(root), sha)
            where[sha] = [target]
            if target.exists():
                counts["skipped_duplicate"] += 1
                continue
            counts["renamed"] += renamed
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(p, target)
            counts["copied"] += 1
    return counts


def awaiting_review() -> int:
    path = private_dir("review") / "pii_queue.csv"
    if not path.exists():
        return 0
    with open(path, encoding="utf-8-sig") as f:
        return sum(1 for r in csv.DictReader(f) if not r.get("decision", "").strip())


def run(paths=(), batch: str | None = None, rehash: bool = False) -> dict:
    """add, rebuild the inventory, probe every page, refresh the contact sheet."""
    summary = add(paths, batch=batch) if paths else {}
    summary["files"] = len(inventory.build(rehash=rehash))
    summary["pages"] = len(probe.run())
    review.contact_sheet()
    summary["awaiting_review"] = awaiting_review()
    return summary
