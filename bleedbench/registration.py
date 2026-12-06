"""Frozen pre-registration: the rule is fixed before the hold-out is scored, once per corpus state.

A registration names the corpus state (manifest and split digests), the hold-out, the methods,
the incumbent, the pass rule and the power calculation, and is hashed with its own hash field set
to null. `freeze` refuses a second registration for the same (manifest_sha256, holdout), so a
hold-out cannot be re-scored under a new rule after its numbers are seen. `judge.score` refuses a
tampered registration, a corpus that moved since, and a second pass. A new pass needs a new corpus
state or a new hold-out name.

Registrations live in _private/registrations/<registration_id>.json.
"""
from __future__ import annotations

import datetime
import hashlib
import json
import math
import re
from pathlib import Path

from . import power as P
from . import splits as S
from .baselines.classical import INCUMBENT, PAGE_FILLERS
from .config import private_dir
from .privacy import ExportViolation, check_key

VERSION = 1
NAME = re.compile(r"^[A-Za-z0-9_.-]{1,40}$")
METRICS = {"mae": "lower", "delta_e": "lower", "seam_step": "lower", "ssim": "higher"}
DEFAULT_RULE = {"kind": "paired_ci", "metric": "mae", "direction": "lower", "level": 0.95,
                "require_no_hard_fail": True}


class RegistrationError(RuntimeError):
    pass


class Tampered(RegistrationError):
    pass


class AlreadyRegistered(RegistrationError):
    pass


class AlreadyScored(RegistrationError):
    pass


class StaleState(RegistrationError):
    pass


def check_name(name: str) -> str:
    """Method names become keys in exported summaries: no spaces, no paths, and nothing the export
    validator refuses (a name with `text` or `file` in it would only fail after the hold-out ran)."""
    if not NAME.match(name):
        raise ValueError(f"method name {name!r} must match {NAME.pattern}")
    try:
        check_key(name)
    except ExportViolation as e:
        raise ValueError(f"method name {name!r} cannot be an export key: {e}") from None
    return name


def _dir(root: Path | None) -> Path:
    if root is None:
        return private_dir("registrations")
    root.mkdir(parents=True, exist_ok=True)
    return root


def _canonical(obj: dict) -> bytes:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def digest(reg: dict) -> str:
    return hashlib.sha256(_canonical({**reg, "frozen_sha256": None})).hexdigest()


def corpus_state() -> dict:
    """Digests of the manifest and splits on disk, refusing a manifest that no longer matches the
    private state it describes (`manifest build` brings it up to date)."""
    from . import manifest
    c = manifest.check()
    if not c["ok"]:
        raise StaleState(f"the manifest does not match the private state ({c}); run `bleedbench manifest build`")
    return {"manifest_sha256": c["manifest_sha256"], "splits_sha256": S.sha()}


def holdout_families(holdout: str) -> dict:
    """Families in a split, in all and with a scorable FULL edge (from labels only). Every pass-rule
    metric is a FULL-edge metric, so only the second count enters the paired difference."""
    full = {p["page_key"]: p["full"] for p in S.usable_pages()}
    rows = [(k, r) for k, r in S.load().items() if r["split"] == holdout]
    return {"all": len({r["family"] for _, r in rows}),
            "full": len({r["family"] for k, r in rows if full.get(k, 0) > 0})}


def _check_rule(rule: dict) -> dict:
    rule = {**DEFAULT_RULE, **rule}
    if rule["kind"] != "paired_ci":
        raise ValueError(f"unknown pass rule kind {rule['kind']!r}")
    if METRICS.get(rule["metric"]) != rule["direction"]:
        raise ValueError(f"metric {rule['metric']!r} needs direction {METRICS.get(rule['metric'])!r}")
    if not 0.5 < rule["level"] < 1:
        raise ValueError("level must be in (0.5, 1)")
    return rule


def freeze(methods: list[str], *, effect: float, sd_family_delta: float, holdout: str = S.HOLDOUT,
           incumbent: str = INCUMBENT, pass_rule: dict | None = None, seed: int = 0, n_boot: int = 2000,
           root: Path | None = None, state: dict | None = None, families_available: int | None = None) -> dict:
    """Write a frozen registration and return it."""
    for m in methods:
        check_name(m)
    if not methods or len(set(methods)) != len(methods) or incumbent in methods:
        raise ValueError("methods must be distinct, non-empty, and not the incumbent")
    if incumbent not in PAGE_FILLERS:
        raise ValueError(f"incumbent {incumbent!r} is not a classical filler")
    if holdout not in S.PARTS:
        raise ValueError(f"hold-out {holdout!r} is not a split ({sorted(S.PARTS)})")
    rule = _check_rule(pass_rule or {})
    state = state or corpus_state()
    d = _dir(root)
    for prev in all_registrations(d):
        if (prev["manifest_sha256"], prev["holdout"]) == (state["manifest_sha256"], holdout):
            raise AlreadyRegistered(f"{prev['registration_id']} already registers hold-out {holdout!r} "
                                    "on this corpus state")
    n = holdout_families(holdout)["full"] if families_available is None else families_available
    alpha = round(1 - rule["level"], 6)               # the one-sided test the verdict runs
    reg = {
        "version": VERSION,
        "created_utc": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "manifest_sha256": state["manifest_sha256"], "splits_sha256": state["splits_sha256"],
        "holdout": holdout, "methods": list(methods), "incumbent": incumbent, "pass_rule": rule,
        "power": {"metric": rule["metric"], "effect": effect, "sd_family_delta": sd_family_delta,
                  "alpha": alpha, "power": P.POWER,
                  "families_needed": P.families_needed(effect, sd_family_delta, alpha),
                  "families_available": n, "mde_available": _finite(P.mde(n, sd_family_delta, alpha))},
        "seed": seed, "n_boot": n_boot,
    }
    reg = {"registration_id": "reg_" + hashlib.sha256(_canonical(reg)).hexdigest()[:12], **reg,
           "frozen_sha256": None}
    reg["frozen_sha256"] = digest(reg)
    with open(d / f"{reg['registration_id']}.json", "x", encoding="utf-8") as f:
        f.write(json.dumps(reg, indent=1, sort_keys=True) + "\n")
    return reg


def _finite(x: float) -> float | None:
    return None if math.isinf(x) else round(x, 6)


def load(registration_id: str, root: Path | None = None) -> dict:
    if not NAME.match(registration_id):
        raise ValueError(f"bad registration id {registration_id!r}")
    reg = json.loads((_dir(root) / f"{registration_id}.json").read_text(encoding="utf-8"))
    if reg.get("frozen_sha256") != digest(reg) or reg.get("registration_id") != registration_id:
        raise Tampered(f"{registration_id} does not match its frozen hash")
    return reg


def all_registrations(root: Path | None = None) -> list[dict]:
    d = _dir(root)
    return [json.loads(p.read_text(encoding="utf-8")) for p in sorted(d.glob("reg_*.json"))]


def check_state(reg: dict, state: dict | None = None) -> None:
    """The manifest and splits on disk must be the ones the registration froze."""
    state = state or corpus_state()
    for k in ("manifest_sha256", "splits_sha256"):
        if state[k] != reg[k]:
            raise StaleState(f"{k} changed since {reg['registration_id']} was frozen")
