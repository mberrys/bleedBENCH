"""The judge: hand a filler the trim, score the bled page against the real bleed.

The contract is medic's fill signature, fill(page, trim, bleed_px) -> bled page. `page` is an
(H, W, 3) uint8 array holding the trim content only, `trim` is a TrimBox inside it, and the result
is (th + 2b, tw + 2b, 3) with the trim bit-identical at offset (b, b). Every call runs inside
`sealed()`, which makes the label store refuse to open. That is a tripwire for in-process
fillers, not a sandbox; `SubprocessFiller` runs a filler in its own process and hands it files.

A page is scored on three things, per edge strip (top and bottom strips own the corners, so the
four strips partition the ring): the trim is untouched, NO_INK edges stay paper, and the error
inside the real bleed ring on FULL edges (AMBIGUOUS reported apart, STOP counted only). The
fourth, intervals over whole families paired against the incumbent on the same pages, is
`summarise`. `run` writes one row per (page, method) and resumes; `score` is the one registered
pass on the hold-out.
"""
from __future__ import annotations

import csv
import functools
import hashlib
import inspect
import json
import os
import shlex
import shutil
import subprocess
import tempfile
import time
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

import numpy as np
from PIL import Image
from scipy import ndimage

from . import registration as REG
from . import splits as S
from .baselines.classical import INCUMBENT, PAGE_FILLERS
from .colour import de2000, srgb_to_lab
from .config import private_dir
from .content import label_content_class
from .geometry import EDGES, Geometry, TrimBox, canvas_masks
from .harness import metrics as M
from .harness import stats
from .harness.learned import sealed
from .privacy import K_ANON_FAMILIES, validate_export, write_export
from .store import InputStore, LabelStore, artifacts_sha, band

# Trim context beside each strip. The seam pairs read 1 px, prepare() keeps 8, and the content
# class reads a 64 px known band, so the window carries 64 and the metrics are unchanged by it.
CONTEXT_PX = 64
SCORED_CLASSES = {"FULL": "FULL", "AMBIGUOUS": None, "NO_INK": None}   # label class -> metrics edge class
INK_DE = 2.0           # a ring pixel is ink when it is more than 2 dE00 from paper
_PAPER_LAB = srgb_to_lab(np.array(M.PAPER, np.float64))
HARD_FAIL = ("trim", "contract", "error")
REGISTERED_RUNS = "registered_runs"     # _private/registered_runs/<registration_id>/, apart from dev runs

FIELDS = ["page_key", "family", "split", "method", "status", "fail", "fail_reason", "trim_violations",
          "n_full", "n_ambiguous", "n_no_ink", "n_stop", "n_unscored",
          "full_px", "mae", "delta_e", "ssim", "seam_step", "a6_fail",
          "ambiguous_px", "ambiguous_mae",
          "no_ink_px", "no_ink_false_ink", "no_ink_blob_px", "no_ink_accept",
          "severe", "elapsed_ms"]
_INT = {"fail", "trim_violations", "n_full", "n_ambiguous", "n_no_ink", "n_stop", "n_unscored", "full_px",
        "a6_fail", "ambiguous_px", "no_ink_px", "no_ink_blob_px", "no_ink_accept", "severe"}
_FLOAT = {"mae", "delta_e", "ssim", "seam_step", "ambiguous_mae", "no_ink_false_ink", "elapsed_ms"}


class Filler(Protocol):
    def __call__(self, page: np.ndarray, trim: TrimBox, bleed_px: int) -> np.ndarray: ...


class ContractViolation(ValueError):
    """The filler returned something that is not a bled page of the right shape."""

    def __init__(self, kind: str, message: str):
        super().__init__(message)
        self.kind = kind


def check_output(page: np.ndarray, trim: TrimBox, bleed_px: int, out) -> int:
    """Raise on a wrong type, shape or dtype; return how many trim pixels the filler changed."""
    b = bleed_px
    want = (trim.height + 2 * b, trim.width + 2 * b, page.shape[2])
    if not isinstance(out, np.ndarray) or out.shape != want:
        raise ContractViolation("shape", f"expected {want}, got {getattr(out, 'shape', type(out).__name__)}")
    if out.dtype != np.uint8:
        raise ContractViolation("dtype", f"expected uint8, got {out.dtype}")
    inner = out[b:b + trim.height, b:b + trim.width]
    return int(np.count_nonzero((inner != trim.crop(page)).any(-1)))


# --- fillers -------------------------------------------------------------------------------------
def split_command(command: str) -> list[str]:
    """Split a command line. On Windows keep backslashes and drop the surrounding quotes."""
    if os.name == "nt":
        return [t[1:-1] if len(t) > 1 and t[0] == t[-1] == '"' else t for t in shlex.split(command, posix=False)]
    return shlex.split(command)


class SubprocessFiller:
    """A filler in its own process. `command <dir>` reads dir/page.png and dir/args.json
    ({"trim": [x0, y0, x1, y1], "bleed_px": b}) and writes dir/out.png. Nothing of bleedBENCH
    runs in that process, and it inherits BLEEDBENCH_INFERENCE=1 from sealed(). It is not a
    sandbox: the command has the judge's filesystem permissions."""

    def __init__(self, command: str | list[str], timeout_s: float = 600, pins: list[str | Path] = ()):
        self.command = split_command(command) if isinstance(command, str) else [str(c) for c in command]
        self.timeout_s = timeout_s
        self.pins = [Path(p) for p in pins]

    def identity(self) -> str:
        """The command, the content of every file it names (the program found on PATH), and every
        pinned file or folder, so a script or a model replaced at the same path is another
        filler. What the program loads on its own and nobody pinned (imports, weights) is not
        seen: pin it."""
        h = hashlib.sha256()
        for i, tok in enumerate(self.command):
            p = Path((shutil.which(tok) if i == 0 else None) or tok)
            h.update(tok.encode("utf-8") + b"|")
            if p.is_file():
                h.update(_file_sha(p))
        return "command:" + h.hexdigest() + _pins_sha(self.pins)

    def __call__(self, page: np.ndarray, trim: TrimBox, bleed_px: int) -> np.ndarray:
        with tempfile.TemporaryDirectory(prefix="bleedbench-fill-") as tmp:
            d = Path(tmp)
            Image.fromarray(np.ascontiguousarray(page, np.uint8)).save(d / "page.png")
            args = {"trim": [trim.x0, trim.y0, trim.x1, trim.y1], "bleed_px": int(bleed_px)}
            (d / "args.json").write_text(json.dumps(args), encoding="utf-8")
            subprocess.run([*self.command, str(d)], check=True, timeout=self.timeout_s)
            if not (d / "out.png").exists():
                raise ContractViolation("missing", "the filler wrote no out.png")
            with Image.open(d / "out.png") as im:
                return np.asarray(im.convert("RGB")).copy()


def filler(spec: str, pins: list[str | Path] = ()) -> tuple[str, Filler]:
    """`name` for a classical filler, or `name=command` for a filler run out of process, with
    the files or folders it loads on its own (`pins`) bound into its identity."""
    name, eq, command = spec.partition("=")
    name = name.strip()
    REG.check_name(name)
    if eq:
        if name in PAGE_FILLERS:        # the built-in would be scored in its place
            raise ValueError(f"{name!r} is a classical filler; give the external filler another name")
        return name, SubprocessFiller(command.strip(), pins=pins)
    if pins:
        raise ValueError(f"{name!r} is a classical filler; pins are for external fillers")
    if name not in PAGE_FILLERS:
        raise ValueError(f"unknown filler {name!r}; classical: {sorted(PAGE_FILLERS)}; external: name=command")
    return name, PAGE_FILLERS[name]


def _file_sha(p: Path) -> bytes:
    h = hashlib.sha256()
    with open(p, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.digest()


def _pins_sha(pins) -> str:
    """'' with no pins; else ':pins:' and a digest over each pinned file, or every file under a
    pinned folder by its relative name. A missing pin is an error, not an empty digest."""
    if not pins:
        return ""
    h = hashlib.sha256()
    for pin in pins:
        pin = Path(pin)
        if not pin.exists():
            raise FileNotFoundError(f"pinned path {pin} does not exist")
        files = [pin] if pin.is_file() else sorted(p for p in pin.rglob("*") if p.is_file())
        h.update(f"{pin.name}|".encode("utf-8"))
        for p in files:
            h.update(p.relative_to(pin).as_posix().encode("utf-8") + b"|" if p != pin else b"|")
            h.update(_file_sha(p))
    return ":pins:" + h.hexdigest()


def _unwrap(fn):
    """A Python filler under its partials: each partial's [args, keywords] from the outside in,
    the callable they wrap, and what carries its settings (the instance a method is bound to,
    else the callable itself)."""
    args = []
    while isinstance(fn, functools.partial):
        args.append([fn.args, fn.keywords])
        fn = fn.func
    bound = inspect.ismethod(fn) and not inspect.isclass(fn.__self__)
    return args, fn, fn.__self__ if bound else fn


def _source_sha(fn) -> str:
    """A digest of the source file that defines a Python filler (through partials and wrappers)."""
    target = inspect.unwrap(_unwrap(fn)[1])
    try:
        src = inspect.getsourcefile(target if inspect.isroutine(target) else type(target))
    except TypeError:
        src = None
    return _file_sha(Path(src)).hex()[:16] if src and Path(src).is_file() else "nosource"


def _stable(v, depth: int = 0) -> str:
    """A process-independent text for a configuration value: arrays by content, containers by
    their items, functions and classes by name, other objects by type and attributes."""
    if depth > 6:
        return type(v).__qualname__
    if isinstance(v, np.ndarray):
        return f"ndarray{v.shape}{v.dtype}:" + hashlib.sha256(np.ascontiguousarray(v).tobytes()).hexdigest()
    if v is None or isinstance(v, (str, bytes, int, float, bool, Path)):
        return repr(v)
    if isinstance(v, dict):
        items = sorted(v.items(), key=lambda kv: repr(kv[0]))
        return "{" + ",".join(f"{_stable(k, depth + 1)}:{_stable(x, depth + 1)}" for k, x in items) + "}"
    if isinstance(v, (set, frozenset)):
        return "{" + ",".join(sorted(_stable(x, depth + 1) for x in v)) + "}"
    if isinstance(v, (list, tuple)):
        return "[" + ",".join(_stable(x, depth + 1) for x in v) + "]"
    if inspect.isroutine(v) or inspect.isclass(v):
        return f"{getattr(v, '__module__', '?')}.{getattr(v, '__qualname__', type(v).__qualname__)}"
    if hasattr(v, "__dict__"):
        return type(v).__qualname__ + _stable(vars(v), depth + 1)
    return repr(v)


def _config(fn) -> str:
    """A Python filler's configuration. A `version` on the filler itself wins. Otherwise it is
    every partial's arguments plus, for what the partials wrap, its `version` (or its instance's,
    for a bound method) or else the attributes of the callable object or bound instance. A plain
    function or a closure has no attributes that can be read safely, so give it a `version` when
    it carries settings."""
    v = getattr(fn, "version", None)
    if v is not None:
        return "version:" + str(v)
    args, inner, owner = _unwrap(fn)
    v = getattr(owner, "version", None)
    if v is not None and not args:
        return "version:" + str(v)
    parts = [_stable(a) for a in args]
    if v is not None:
        parts.append("version:" + str(v))
    elif owner is not inner or not inspect.isroutine(inner):
        parts.append(_stable(owner))
    return "config:" + hashlib.sha256("|".join(parts).encode("utf-8")).hexdigest()[:16] if parts else ""


def _code_at(code) -> str:
    """Where a code object starts in its file: its first line and, on that line, the column of
    its first expression (a zero-width position is the interpreter's own), so two lambdas on one
    line stay apart. Columns are source positions, the same in every Python version."""
    cols = [c for line, _, c, end in code.co_positions()
            if line == code.co_firstlineno and c is not None and (c, end) != (0, 0)]
    return f"@{code.co_firstlineno}" + (f":{min(cols)}" if cols else "")


def _where(fn) -> str:
    """The module, qualified name and start of the code under a filler's partials and
    wrappers, so two functions wrapped alike, or two lambdas of one scope, stay apart."""
    inner = inspect.unwrap(_unwrap(fn)[1])
    obj = inner if inspect.isroutine(inner) else type(inner)
    code = getattr(inner, "__code__", None)
    return f"{getattr(obj, '__module__', '?')}.{getattr(obj, '__qualname__', '?')}" + \
        (_code_at(code) if code is not None else "")


def identity(name: str, fn: Filler) -> str:
    """What a run records for each method, so it never resumes rows from another implementation:
    an external filler by its command, the files it names and its pins; a Python filler by its
    name, the source file that defines it, its configuration (`version`, or a partial's
    arguments and an object's attributes) and its `pins` attribute (or, under partials, that of
    the callable or bound instance they wrap) if it has one. Code it imports from elsewhere is
    only seen when pinned."""
    if isinstance(fn, SubprocessFiller):
        return fn.identity()
    kind = f"classical:{name}" if PAGE_FILLERS.get(name) is fn else f"python:{_where(fn)}"
    cfg = _config(fn)
    pins = getattr(fn, "pins", None)
    if pins is None:
        pins = getattr(_unwrap(fn)[2], "pins", None)
    return f"{kind}:{_source_sha(fn)}" + (f":{cfg}" if cfg else "") + _pins_sha(pins or ())


class StaleRun(RuntimeError):
    """A run folder whose saved rows came from another filler or another split."""


# --- one page --------------------------------------------------------------------------------------
@dataclass
class Strip:
    edge: str
    label_class: str
    win: tuple[slice, slice]       # canvas window: the strip plus CONTEXT_PX
    unknown: np.ndarray            # in the window
    ctx: M.GTContext
    paper: np.ndarray | None = None   # NO_INK only: scored pixels where the real bleed is paper


@dataclass
class Page:
    key: str
    inp: np.ndarray                # canvas, zero outside the trim
    gt: np.ndarray                 # canvas with the real ring
    B: int
    b: int
    W: int
    H: int
    strips: list[Strip]
    counts: dict[str, int]

    @property
    def trim(self) -> np.ndarray:
        return self.inp[self.B:self.B + self.H, self.B:self.B + self.W]


def _region(edge: str, shape: tuple[int, int], B: int, W: int, H: int) -> tuple[slice, slice]:
    """The part of the canvas a strip owns. Top and bottom take the corner squares."""
    rows, cols = shape
    return {"top": (slice(0, B), slice(0, cols)),
            "bottom": (slice(B + H, rows), slice(0, cols)),
            "left": (slice(B, B + H), slice(0, B)),
            "right": (slice(B, B + H), slice(B + W, cols))}[edge]


def load_page(key: str, inputs: InputStore, labels: LabelStore) -> Page:
    """Read one page and do the GT-only work once: strip windows, content class, metric context."""
    inp, meta = inputs.get(key)
    W, H, B = meta["W"], meta["H"], meta["B"]
    b, a = band(meta)
    gt = labels.gt(key)
    lab = labels.labels(key)
    padded = labels.padded(key, gt.shape[:2])
    unknown, scored = canvas_masks(W, H, Geometry(dpi=meta["dpi"], b=b, a=a), sides=lab["scored_px"])
    scored &= ~padded
    counts = dict.fromkeys(("n_full", "n_ambiguous", "n_no_ink", "n_stop", "n_unscored"), 0)
    strips = []
    for e in lab["edges"]:
        region = _region(e["edge"], gt.shape[:2], B, W, H)
        mask = np.zeros_like(scored)
        mask[region] = scored[region]
        if e["invalid"] or not mask.any():
            counts["n_unscored"] += 1
            continue
        if e["class"] not in SCORED_CLASSES:
            counts["n_stop"] += 1            # no ground truth for a bleed the art never had
            continue
        counts["n_" + e["class"].lower()] += 1
        ys, xs = np.nonzero(mask)
        win = (slice(max(0, ys.min() - CONTEXT_PX), ys.max() + 1 + CONTEXT_PX),
               slice(max(0, xs.min() - CONTEXT_PX), xs.max() + 1 + CONTEXT_PX))
        g, unk, sc = gt[win], unknown[win], mask[win]
        ctx = M.prepare(g, unk, sc, label_content_class(g, unk, sc), SCORED_CLASSES[e["class"]])
        paper = sc & ~M.dilate(_ink(g), 1) if e["class"] == "NO_INK" else None
        strips.append(Strip(e["edge"], e["class"], win, unk, ctx, paper))
    strips.sort(key=lambda s: EDGES.index(s.edge))
    return Page(key, inp, gt, B, b, W, H, strips, counts)


def _ink(rgb: np.ndarray) -> np.ndarray:
    return de2000(srgb_to_lab(rgb), np.broadcast_to(_PAPER_LAB, rgb.shape)) > INK_DE


def _false_ink(raw_win: np.ndarray, paper: np.ndarray) -> tuple[int, int]:
    """(ink pixels, largest 8-connected blob) the filler put where the real bleed is paper."""
    ink = np.zeros_like(paper)
    ink[paper] = _ink(raw_win[paper])
    if not ink.any():
        return 0, 0
    lbl, _ = ndimage.label(ink, structure=np.ones((3, 3)))
    return int(ink.sum()), int(np.bincount(lbl.ravel())[1:].max())


def _weighted(items: list[tuple[float, int]]) -> float | None:
    n = sum(w for _, w in items)
    return None if n == 0 else round(sum(v * w for v, w in items) / n, 6)


def score_output(page: Page, out: np.ndarray) -> dict:
    """Ring metrics of a bled page that already passed `check_output`.

    The filler returns b px; the canvas band is B = b + a. The apron beyond the output is taken
    from GT, so SSIM windows at the outer edge of the ring see neutral context, not black.
    """
    raw = page.gt.copy()
    o = page.B - page.b
    raw[o:o + out.shape[0], o:o + out.shape[1]] = out
    by_cls: dict[str, list[tuple[Strip, dict]]] = defaultdict(list)
    for s in page.strips:
        by_cls[s.label_class].append((s, M.score(raw[s.win], page.inp[s.win], s.unknown, s.ctx)))
    full, amb, paper = by_cls["FULL"], by_cls["AMBIGUOUS"], by_cls["NO_INK"]
    r: dict = {"full_px": sum(s.ctx.nU for s, _ in full)}
    for k in ("mae", "delta_e", "ssim"):
        r[k] = _weighted([(m[k], s.ctx.nU) for s, m in full])
    r["seam_step"] = _weighted([(m["seam_step"], s.ctx.p_idx.size) for s, m in full if m["seam_step"] is not None])
    a6 = [set(m["abs_fail_reason"].split("+")) - {"", "trim"} for _, m in full]
    r["a6_fail"] = int(any(a6)) if full else None
    r["ambiguous_px"] = sum(s.ctx.nU for s, _ in amb)
    r["ambiguous_mae"] = _weighted([(m["mae"], s.ctx.nU) for s, m in amb])
    # Paper edges stay paper: ink the filler adds where the real bleed is paper (1 px clear of
    # the real bleed's own ink, so anti-aliasing is not a failure). The real bleed passes by
    # construction; on live pages a NO_INK edge can still carry a small inked feature, and the
    # top and bottom strips own corners next to FULL sides.
    false = [(_false_ink(raw[s.win], s.paper), int(s.paper.sum())) for s, _ in paper]
    r["no_ink_px"] = sum(n for _, n in false)
    r["no_ink_false_ink"] = (round(sum(c for (c, _), _ in false) / r["no_ink_px"], 6)
                             if r["no_ink_px"] else None)
    r["no_ink_blob_px"] = max((blob for (_, blob), _ in false), default=None)
    r["no_ink_accept"] = None if not paper else int(r["no_ink_blob_px"] == 0)
    return r


def judge_one(page: Page, fn: Filler) -> dict:
    """Call a filler on one page under the seal, check the contract, score the ring."""
    t0 = time.perf_counter()
    trim = page.trim.copy()
    box = TrimBox.of(trim)
    try:
        with sealed():
            out = fn(trim.copy(), box, page.b)
        changed = check_output(trim, box, page.b, out)
    except ContractViolation as e:
        return {"status": "contract", "fail": 1, "fail_reason": f"contract:{e.kind}", **page.counts,
                "elapsed_ms": _ms(t0)}
    except Exception as e:          # a filler that raises fails the page; the run goes on
        return {"status": "error", "fail": 1, "fail_reason": f"error:{type(e).__name__}", **page.counts,
                "elapsed_ms": _ms(t0)}
    elapsed = _ms(t0)
    r = score_output(page, out)
    reasons = (["trim"] if changed else []) + (["no_ink_ink"] if r["no_ink_accept"] == 0 else [])
    return {"status": "ok", "fail": int(bool(reasons)), "fail_reason": "+".join(reasons),
            "trim_violations": changed, **page.counts, **r, "elapsed_ms": elapsed}


def _ms(t0: float) -> float:
    return round((time.perf_counter() - t0) * 1000, 1)


# --- a run -----------------------------------------------------------------------------------------
def _typed(row: dict) -> dict:
    out = {}
    for k in FIELDS:
        v = row.get(k)
        if v in (None, ""):
            out[k] = None
        elif k in _INT:
            out[k] = int(float(v))
        elif k in _FLOAT:
            out[k] = float(v)
        else:
            out[k] = v
    return out


def read_rows(path: Path) -> list[dict]:
    """Complete rows of a run CSV, typed. A hard kill can leave a torn last line; it is dropped
    and its (page, method) is redone on resume."""
    if not path.exists():
        return []
    text = path.read_text(encoding="utf-8")
    if not text.endswith("\n"):
        text = text[:text.rfind("\n") + 1]
    rows = [r for r in csv.DictReader(text.splitlines()) if None not in r.values() and None not in r]
    return [_typed(r) for r in rows]


def _write_rows(path: Path, rows: list[dict]) -> None:
    tmp = path.with_suffix(".tmp")
    with open(tmp, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, FIELDS)
        w.writeheader()
        w.writerows(rows)
    os.replace(tmp, path)


def run(run_id: str, page_keys: list[str], fillers: dict[str, Filler], split: dict[str, dict], *,
        inputs: InputStore | None = None, labels: LabelStore | None = None, root: Path | None = None,
        incumbent: str = INCUMBENT) -> list[dict]:
    """Score every filler, and the incumbent, on every page, and return the rows of these pages
    and methods. Rows go to <root>/pages.csv, one page at a time; a second call with the same root
    does only the missing (page, method) pairs. It refuses to reuse a row scored on another split
    or family, or by another implementation of its method (<root>/fillers.json records each one):
    a changed filler or a rebuilt split needs a new run ID."""
    root = Path(root) if root is not None else private_dir("runs", run_id)
    root.mkdir(parents=True, exist_ok=True)
    path = root / "pages.csv"
    methods: dict[str, Filler] = {incumbent: PAGE_FILLERS[incumbent]}
    methods.update({k: v for k, v in fillers.items() if k != incumbent})
    rows = read_rows(path)
    moved = {r["page_key"] for r in rows if r["page_key"] not in split
             or (split[r["page_key"]]["split"], split[r["page_key"]]["family"]) != (r["split"], r["family"])}
    if moved:
        raise StaleRun(f"run {run_id} was scored on another split ({len(moved)} pages moved); use a new run id")
    wanted = set(page_keys)
    ids_path = root / "fillers.json"
    known = json.loads(ids_path.read_text(encoding="utf-8")) if ids_path.exists() else {}
    ids = {m: identity(m, fn) for m, fn in methods.items()}
    held = {r["method"] for r in rows if r["method"] in methods}   # every row kept, not only these pages'
    changed = sorted(m for m in held if known.get(m) != ids[m])
    if changed:
        raise StaleRun(f"run {run_id} holds rows of {changed} from another implementation (or none was "
                       "recorded); use a new run id")
    tmp = ids_path.with_suffix(".tmp")
    tmp.write_text(json.dumps({**known, **ids}, indent=1, sort_keys=True) + "\n", encoding="utf-8")
    os.replace(tmp, ids_path)                 # recorded before the first new row
    _write_rows(path, rows)                   # drops a torn tail before appending
    done = {(r["page_key"], r["method"]): r for r in rows}
    inputs = inputs or InputStore()
    labels = labels or LabelStore()          # opened before any filler runs under the seal
    with open(path, "a", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, FIELDS)
        for key in page_keys:
            todo = [m for m in methods if (key, m) not in done]
            if not todo:
                continue
            page = load_page(key, inputs, labels)
            inc = done.get((key, incumbent))
            block = []
            for name in todo:
                row = {"page_key": key, "family": split[key]["family"], "split": split[key]["split"],
                       "method": name, **judge_one(page, methods[name])}
                if name == incumbent:
                    inc = row
                block.append(row)
            for row in block:
                if row.get("mae") is not None and inc and inc.get("mae") is not None:
                    row["severe"] = M.severe(row["mae"], inc["mae"])
                w.writerow(row)
                done[(key, row["method"])] = row
            fh.flush()
    return [r for r in read_rows(path) if r["page_key"] in wanted and r["method"] in methods]


# --- summary ---------------------------------------------------------------------------------------
def _cell(values, families, seed: int, n_boot: int) -> dict:
    if len(set(families)) < K_ANON_FAMILIES:
        return {"suppressed": True}
    c = stats.cluster_bootstrap(np.asarray(values, float), np.asarray(families), n_boot, seed)
    return {**c, "n_pages": len(values)}


def _events(rows: list[dict], flag) -> dict:
    fams = {r["family"] for r in rows}
    if len(fams) < K_ANON_FAMILIES:
        return {"suppressed": True}
    hit = [r for r in rows if flag(r)]
    hit_fams = {r["family"] for r in hit}
    return {"n_pages": len(rows), "events": len(hit), "rate": len(hit) / len(rows),
            "families_with_event": len(hit_fams), "n_families": len(fams),
            "cp_upper_families": stats.cp_upper(len(hit_fams), len(fams))}


def paired(rows: list[dict], method: str, incumbent: str, metric: str = "mae", direction: str = "lower",
           level: float = 0.95, seed: int = 0, n_boot: int = 2000) -> dict | None:
    """Method minus incumbent on the pages where both have the metric, families resampled with the
    seed the method's own cell uses. `bound` is the one-sided `level` bound on the side the rule
    needs: the upper bound when lower is better. Not suppressed: the caller decides."""
    by = {(r["page_key"], r["method"]): r for r in rows}
    pairs = [(by[(k, method)], by[(k, incumbent)]) for k, m in by if m == method and (k, incumbent) in by]
    pairs = [(a, b) for a, b in pairs if a[metric] is not None and b[metric] is not None]
    if not pairs:
        return None
    d = np.array([a[metric] - b[metric] for a, b in pairs])
    fam = np.array([a["family"] for a, _ in pairs])
    mean, bs, k = stats.cluster_bootstrap_means(d, fam, n_boot, seed)
    side = "upper" if direction == "lower" else "lower"
    bound = float(np.percentile(bs, 100 * level if side == "upper" else 100 * (1 - level)))
    per_fam = [d[fam == f].mean() for f in np.unique(fam)]
    lo, hi = np.percentile(bs, [2.5, 97.5])
    return {"mean": mean, "ci95": [float(lo), float(hi)], "bound": bound, "bound_side": side, "level": level,
            "sd_family": float(np.std(per_fam, ddof=1)) if k > 1 else None,
            "n_pages": len(d), "n_families": k, "few_cluster": bool(k < stats.FEW_CLUSTERS)}


def summarise(rows: list[dict], incumbent: str = INCUMBENT, seed: int = 0, n_boot: int = 2000) -> dict:
    """Exportable summary of a run: per method, cells over families (suppressed under K)."""
    out = {"protocol": "bleedbench-v3-judge", "incumbent": incumbent, "seed": seed, "n_boot": n_boot,
           "unit": "page", "resampled": "family", "methods": {}}
    by_method: dict[str, list[dict]] = defaultdict(list)
    for r in rows:
        by_method[r["method"]].append(r)
    for name, rs in sorted(by_method.items()):
        k = len({r["family"] for r in rs})
        m = {"pages": {"n": len(rs), "n_families": k} if k >= K_ANON_FAMILIES else {"suppressed": True},
             "hard_fail":_events(rs, lambda r: r["status"] != "ok" or (r["trim_violations"] or 0) > 0),
             "trim_fail": _events([r for r in rs if r["status"] == "ok"], lambda r: r["trim_violations"] > 0)}
        for k in ("mae", "delta_e", "ssim", "seam_step", "ambiguous_mae", "no_ink_false_ink"):
            have = [r for r in rs if r[k] is not None]
            m[k] = _cell([r[k] for r in have], [r["family"] for r in have], seed, n_boot)
        have = [r for r in rs if r["no_ink_accept"] is not None]
        m["no_ink_accept"] = _cell([r["no_ink_accept"] for r in have], [r["family"] for r in have], seed, n_boot)
        m["a6_fail"] = _events([r for r in rs if r["a6_fail"] is not None], lambda r: r["a6_fail"] == 1)
        m["severe"] = _events([r for r in rs if r["severe"] is not None], lambda r: r["severe"] == 1)
        if name != incumbent:
            p = paired(rows, name, incumbent, seed=seed, n_boot=n_boot)
            m["delta_mae"] = p if p and p["n_families"] >= K_ANON_FAMILIES else {"suppressed": True}
        out["methods"][name] = m
    validate_export(out)
    return out


# --- passes ----------------------------------------------------------------------------------------
def dev(run_id: str, fillers: dict[str, Filler], *, limit: int | None = None, **kw) -> dict:
    """An unregistered run on the dev split. The hold-out (always `test`, see `registration.freeze`)
    is only scored through a registration. The summary covers this call's pages and methods."""
    split = S.load()
    keys = sorted(k for k, r in split.items() if r["split"] != S.HOLDOUT)[:limit]
    root = private_dir("runs", run_id)
    rows = run(run_id, keys, fillers, split, root=root, **kw)
    s = summarise(rows, kw.get("incumbent", INCUMBENT))
    write_export(s, root / "summary.json")
    return s


def verdict(rows: list[dict], method: str, reg: dict) -> dict:
    """The frozen pass rule on one method: the paired difference rests on at least the rule's
    `min_families` families, its one-sided bound is on the right side of zero, and (when the rule
    asks) no page failed the trim or the contract. The paired cell it used is returned beside it,
    suppressed under K families."""
    rule = reg["pass_rule"]
    p = paired(rows, method, reg["incumbent"], rule["metric"], rule["direction"], rule["level"],
               reg["seed"], reg["n_boot"])
    enough = p is not None and p["n_families"] >= rule.get("min_families", K_ANON_FAMILIES)
    bound_ok = enough and (p["bound"] < 0 if rule["direction"] == "lower" else p["bound"] > 0)
    hard = [r for r in rows if r["method"] == method
            and (r["status"] != "ok" or (r["trim_violations"] or 0) > 0)]
    hard_ok = not hard or not rule.get("require_no_hard_fail", True)
    why = [] if bound_ok else ["paired_bound" if enough else "few_families"]
    why += [] if hard_ok else ["hard_fail"]
    cell = p if p is not None and p["n_families"] >= K_ANON_FAMILIES else {"suppressed": True}
    return {"pass": bound_ok and hard_ok, "reason": "+".join(why) or "met", f"paired_{rule['metric']}": cell}


class PreflightFailed(RuntimeError):
    pass


def preflight(fillers: dict[str, Filler], split: dict[str, dict], holdout: str, inputs: InputStore,
              labels: LabelStore) -> None:
    """Run every filler on one dev page before the hold-out pass. A filler that cannot produce a
    bled page (a mistyped command, a crash) would otherwise fail every hold-out page and spend
    the registration."""
    key = min((k for k, r in split.items() if r["split"] not in (holdout, S.HOLDOUT)), default=None)
    if key is None:
        raise PreflightFailed("no page outside the hold-out to check the fillers on; the hold-out was not touched")
    page = load_page(key, inputs, labels)
    for name, fn in fillers.items():
        r = judge_one(page, fn)
        if r["status"] != "ok" or (r["trim_violations"] or 0) > 0:     # a hard failure on the hold-out
            why = r["fail_reason"] if r["status"] != "ok" else f"changed {r['trim_violations']} trim pixels"
            raise PreflightFailed(f"{name} failed on a dev page ({why}); the hold-out was not touched")


def score(registration_id: str, fillers: dict[str, Filler], *, inputs: InputStore | None = None,
          labels: LabelStore | None = None, root: Path | None = None, reg_root: Path | None = None,
          check_first: bool = True) -> dict:
    """The one scoring pass of a registration on its hold-out.

    Refuses a tampered registration, a corpus, split or hold-out file that moved since it was
    frozen, a filler set that is not the registered one, a filler that fails a dev page first, a
    registration that already has a result, and a second process while one holds the pass. The
    pass runs in _private/registered_runs/<id>/, apart from dev runs, and that folder names its
    registration. A crashed pass resumes from its pages.csv (with the same filler implementations);
    only the hold-out pages and the registered methods enter the verdict; the result is written
    last, in one step.
    """
    reg = REG.load(registration_id, reg_root)
    if reg["holdout"] != S.HOLDOUT:
        raise REG.RegistrationError(f"{registration_id} holds out {reg['holdout']!r}; dev runs read every "
                                    f"split but {S.HOLDOUT!r}")
    if set(fillers) != set(reg["methods"]):
        raise REG.RegistrationError(f"registered methods {reg['methods']}, given {sorted(fillers)}")
    root = Path(root) if root is not None else private_dir(REGISTERED_RUNS, registration_id)
    root.mkdir(parents=True, exist_ok=True)
    with REG.exclusive(root / ".pass.lock"):
        result_path = root / "result.json"
        if result_path.exists():
            raise REG.AlreadyScored(f"{registration_id} already has a result; a new pass needs a new registration")
        owner = {"registration_id": registration_id, "frozen_sha256": reg["frozen_sha256"]}
        owner_path = root / "registration.json"
        if (root / "pages.csv").exists() and (
                not owner_path.exists() or json.loads(owner_path.read_text(encoding="utf-8")) != owner):
            raise REG.RegistrationError(f"{root} holds rows that are not from {registration_id}'s pass")
        split = S.load()
        REG.check_state(reg)                    # after the load, so the split read is the frozen one
        keys = sorted(k for k, r in split.items() if r["split"] == reg["holdout"])
        inputs = inputs or InputStore()
        labels = labels or LabelStore()
        snap = root / "snapshot"
        held_in, held_lab = _snapshot(keys, inputs, labels, snap)
        REG.check_artifacts(reg, artifacts_sha(keys, held_in, held_lab))   # what the pass reads, checked
        wanted, allowed = set(keys), {*reg["methods"], reg["incumbent"]}
        started = any(r["page_key"] in wanted and r["method"] in allowed for r in read_rows(root / "pages.csv"))
        if check_first and not started:
            preflight(fillers, split, reg["holdout"], inputs, labels)
        owner_path.write_text(json.dumps(owner, sort_keys=True) + "\n", encoding="utf-8")
        rows = run(registration_id, keys, fillers, split, inputs=held_in, labels=held_lab, root=root,
                   incumbent=reg["incumbent"])
        result = {"registration_id": registration_id, "manifest_sha256": reg["manifest_sha256"],
                  "splits_sha256": reg["splits_sha256"], "holdout": reg["holdout"],
                  "test": "one_sided_family_bootstrap",
                  "verdict": {m: verdict(rows, m, reg) for m in reg["methods"]},
                  "summary": summarise(rows, reg["incumbent"], reg["seed"], reg["n_boot"])}
        validate_export(result)
        tmp = result_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(result, indent=1, sort_keys=True) + "\n", encoding="utf-8")
        os.replace(tmp, result_path)
        shutil.rmtree(snap, ignore_errors=True)
    return result


def _snapshot(keys, inputs: InputStore, labels: LabelStore, root: Path) -> tuple[InputStore, LabelStore]:
    """Copies of the hold-out's input and label files for the pass to read, so a store writer
    cannot change a page between the digest check and its scoring. A file missing from the
    store stays missing, and the digest records it so."""
    shutil.rmtree(root, ignore_errors=True)
    out = InputStore(root / "input"), LabelStore(root / "label")
    for src, dst in zip((inputs, labels), out):
        dst.root.mkdir(parents=True, exist_ok=True)
        for key in keys:
            for p in src.files(key):
                try:
                    shutil.copyfile(p, dst.root / p.name)
                except FileNotFoundError:
                    pass
    return out
