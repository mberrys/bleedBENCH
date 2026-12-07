"""Inventory the raw corpus: hash every file, extract archives safely, mark exact duplicates.

Incremental: a file with the same size and mtime as its last record is not hashed again. A copy
that keeps both (a restore that resets the mtime) needs `build(rehash=True)` (`intake --rehash`),
which also extracts every archive member again over what is on disk.
The file is replaced in one step, so a stopped run never leaves a partial cache behind. Records
carry the cache version that wrote them; one from an older writer (which could stop half way)
is never reused, so the first run after an upgrade hashes and lists everything once.

Output: _private/inventory.jsonl, one record per file (including files extracted from zips).
"""
from __future__ import annotations

import hashlib
import json
import os
import tempfile
import unicodedata
import zipfile
from pathlib import Path, PurePosixPath

from ..config import CORPUS, private_dir

PRINT_EXT = {".pdf", ".png", ".jpg", ".jpeg"}
MAX_ZIP_DEPTH = 4
MAX_MEMBER_BYTES = 2 * 1024**3
CACHE = 2                     # records written in one step; older ones are hashed again


def sha256_file(p: Path) -> str:
    h = hashlib.sha256()
    with open(p, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def nfc(s: str) -> str:
    return unicodedata.normalize("NFC", s)


def _safe_member(name: str) -> PurePosixPath | None:
    p = PurePosixPath(name.replace("\\", "/"))
    if p.is_absolute() or ".." in p.parts or not p.name:
        return None
    return p


def extract_zip(zpath: Path, out_root: Path, depth: int = 0, overwrite: bool = False) -> list[tuple[Path, str]]:
    """Extract one archive (and nested archives) under out_root/<sha12>/. Returns (path, origin).
    A member already on disk is kept unless `overwrite`."""
    if depth > MAX_ZIP_DEPTH:
        return []
    zsha = sha256_file(zpath)
    dest = out_root / zsha[:12]
    found: list[tuple[Path, str]] = []
    with zipfile.ZipFile(zpath) as zf:
        for info in zf.infolist():
            if info.is_dir() or info.file_size > MAX_MEMBER_BYTES:
                continue
            rel = _safe_member(info.filename)
            if rel is None or rel.name.startswith("._") or "__MACOSX" in rel.parts:
                continue
            target = dest.joinpath(*rel.parts)
            if overwrite or not target.exists():
                target.parent.mkdir(parents=True, exist_ok=True)
                # a new file of its own, so it can be no other member; a stopped extraction keeps the old one
                fd, part = tempfile.mkstemp(dir=target.parent, prefix="." + target.name + ".", suffix=".part")
                try:
                    with zf.open(info) as src, os.fdopen(fd, "wb") as dst:
                        for chunk in iter(lambda: src.read(1 << 20), b""):
                            dst.write(chunk)
                    os.replace(part, target)
                except BaseException:
                    Path(part).unlink(missing_ok=True)
                    raise
            origin = f"zip:{zsha[:12]}"
            if target.suffix.lower() == ".zip":
                found.append((target, origin))
                found.extend(extract_zip(target, out_root, depth + 1, overwrite))
            else:
                found.append((target, origin))
    return found


def _stored() -> list[dict]:
    path = private_dir() / "inventory.jsonl"
    if not path.exists():
        return []
    out = []
    for line in path.read_text(encoding="utf-8").splitlines():
        try:
            out.append(json.loads(line))
        except json.JSONDecodeError:            # a torn line from an older writer: the rest is redone
            break
    return out


def _unchanged(prev: dict | None, st) -> bool:
    """Same size and modification time as when the file was last hashed, by this cache version."""
    return (prev is not None and prev.get("cache") == CACHE and prev.get("bytes") == st.st_size
            and prev.get("mtime_ns") == st.st_mtime_ns)


def _zip_members(zsha: str, by_origin: dict[str, list[dict]], depth: int = 0) -> list[tuple[Path, str]] | None:
    """The members an unchanged archive was extracted to, in extract_zip's order (a nested archive
    is followed by its own members), or None when any member is gone or a nested archive changed
    on disk (its stored member list would belong to its old hash)."""
    if depth > MAX_ZIP_DEPTH:
        return []
    out: list[tuple[Path, str]] = []
    for r in by_origin.get(f"zip:{zsha[:12]}", []):
        p = Path(r["abspath"])
        if not p.exists():
            return None
        out.append((p, r["origin"]))
        if r["ext"] == ".zip":
            if not _unchanged(r, p.stat()):
                return None
            nested = _zip_members(r["sha256"], by_origin, depth + 1)
            if nested is None:
                return None
            out.extend(nested)
    return out


def build(corpus: Path = CORPUS, rehash: bool = False) -> list[dict]:
    """Rewrite the inventory. A file whose size and mtime match its last record keeps its hash,
    and an unchanged archive keeps its extracted members, so a re-run hashes only what is new.
    `rehash` hashes and extracts everything again."""
    unz = private_dir("unzipped")
    rows = [] if rehash else _stored()
    stored = {(nfc(r["relpath"]), r["origin"]): r for r in rows}
    by_origin: dict[str, list[dict]] = {}
    seen: set[tuple[str, str]] = set()
    for r in rows:
        key = (nfc(r["relpath"]), r["origin"])
        if key not in seen:     # two copies of one archive extract to one folder: list it once
            seen.add(key)
            by_origin.setdefault(r["origin"], []).append(r)
    files: list[tuple[Path, str]] = []
    for p in sorted(corpus.rglob("*")):
        if not p.is_file():
            continue
        files.append((p, "corpus"))
        if p.suffix.lower() != ".zip":
            continue
        rel = nfc(p.relative_to(corpus).as_posix())
        prev = stored.get((rel, "corpus"))
        members = _zip_members(prev["sha256"], by_origin) if _unchanged(prev, p.stat()) else None
        files.extend(members if members is not None else extract_zip(p, unz, overwrite=rehash))
    records, first_by_sha = [], {}
    for p, origin in files:
        base = corpus if origin == "corpus" else unz
        rel = nfc(p.relative_to(base).as_posix())
        st = p.stat()
        prev = stored.get((rel, origin))
        sha = prev["sha256"] if _unchanged(prev, st) else sha256_file(p)
        rec = {
            "sha256": sha,
            "relpath": rel,
            "origin": origin,
            "ext": p.suffix.lower(),
            "bytes": st.st_size,
            "abspath": str(p),
            "dup_of": first_by_sha.get(sha),
            "mtime_ns": st.st_mtime_ns,
            "cache": CACHE,
        }
        first_by_sha.setdefault(sha, rel)
        records.append(rec)
    out = private_dir() / "inventory.jsonl"
    tmp = out.with_suffix(".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        for r in records:
            f.write(json.dumps(r, ensure_ascii=False) + "\n")
    os.replace(tmp, out)
    return records


def load() -> list[dict]:
    path = private_dir() / "inventory.jsonl"
    return [json.loads(l) for l in path.read_text(encoding="utf-8").splitlines() if l]
