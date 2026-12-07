"""bleedbench CLI. Each subcommand prints only aggregate counts, never file names or text.

  init-salt                       create the private HMAC salt
  intake [PATH ...] [--batch B] [--rehash]   copy new print files in, re-inventory, probe, refresh the review sheet
  review [--accept-suggested]     rebuild the contact sheet; report review progress
  manifest build|check            families, labels, splits and manifest; or check the manifest is current
  power --effect E --sd S         families needed for an effect, and what the hold-out can detect
  register --method M ...         freeze a pre-registration for one pass on the hold-out
  score --registration R | --dev RUN   run fillers (NAME, or NAME=COMMAND for an external filler;
                                       --pin NAME=PATH for the code and weights it loads itself)
"""
from __future__ import annotations

import argparse
import sys


def _init_salt(args) -> None:
    from .privacy import init_salt
    print("salt at", init_salt())


def _intake(args) -> None:
    from .ingest import intake
    s = intake.run(args.paths, batch=args.batch, rehash=args.rehash)
    print("  ".join(f"{k} {v}" for k, v in s.items()))


def _review(args) -> None:
    from .ingest import review
    if args.accept_suggested:
        print("filled", review.accept_suggested(), "empty decisions from suggestions")
    page = review.contact_sheet()
    print("contact sheet written to _private/review/" + page.name, "| reviewed rows:", len(review.decisions()))


def _manifest(args) -> int:
    from . import manifest, registration, splits
    if args.action == "check":
        c = manifest.check()
        print("manifest current" if c["ok"] else f"manifest stale: {c}")
        return 0 if c["ok"] else 1
    r = manifest.refresh()
    s = r["summary"]
    print(f"families {r['families']}  newly labelled {r['labelled']}  label errors {r['label_errors']}")
    sp = r["splits"]
    print("splits", sp["splits"], "| families held in dev:", sp["held_in_dev"])
    if sp["cap_breached"]:
        print(f"warning: {sp['cap_breached']} hold-out families each hold more than "
              f"{splits.CAP:.0%} of the hold-out pages")
    print(f"manifest {s['manifest_sha256'][:12]}  summary -> aggregates/{manifest.SUMMARY}")
    _power_line(registration.holdout_families(splits.HOLDOUT))
    return 0


def _power_line(fams: dict, sd: float | None = None) -> None:
    from . import power
    from .harness.stats import cp_upper
    print(f"hold-out: {fams['all']} families, {fams['full']} with a scorable FULL edge; zero failures bound "
          f"the family failure rate at {cp_upper(0, fams['all']):.3f} (one-sided 95% Clopper-Pearson)")
    if sd is not None:
        print(f"the {fams['full']} FULL families detect a per-family mean difference of "
              f"{power.mde(fams['full'], sd):.3f} at 80% power, one-sided alpha 0.05")


def _power(args) -> None:
    from . import power, registration
    fams = ({"all": args.families, "full": args.families} if args.families is not None
            else registration.holdout_families(args.holdout))
    print(f"families needed for effect {args.effect} at sd {args.sd}: {power.families_needed(args.effect, args.sd)}")
    _power_line(fams, args.sd)


def _register(args) -> None:
    from . import registration
    reg = registration.freeze(args.method, effect=args.effect, sd_family_delta=args.sd, holdout=args.holdout,
                              pass_rule={"metric": args.metric, "direction": registration.METRICS[args.metric]})
    p = reg["power"]
    print(f"{reg['registration_id']} frozen: hold-out {reg['holdout']}, methods {reg['methods']}, "
          f"manifest {reg['manifest_sha256'][:12]}")
    print(f"families needed {p['families_needed']}, available {p['families_available']}")


def _score(args) -> int:
    from . import judge
    pins: dict[str, list[str]] = {}
    for spec in args.pin or []:
        name, eq, path = spec.partition("=")
        if not eq or not path.strip():
            raise ValueError(f"--pin {spec!r}: expected NAME=PATH")
        pins.setdefault(name.strip(), []).append(path.strip())
    names = [s.partition("=")[0].strip() for s in args.filler]
    twice = sorted({n for n in names if names.count(n) > 1})
    if twice:
        raise ValueError(f"filler names given more than once: {twice}")
    if set(pins) - set(names):
        raise ValueError(f"--pin names no filler: {sorted(set(pins) - set(names))}")
    fillers = dict(judge.filler(s, pins.get(n, ())) for s, n in zip(args.filler, names))
    if args.registration:
        res = judge.score(args.registration, fillers)
        for m, v in res["verdict"].items():
            print(f"{m}: {'PASS' if v['pass'] else 'FAIL'} ({v['reason']})")
        print(f"result -> _private/{judge.REGISTERED_RUNS}/{args.registration}/result.json")
        return 0 if all(v["pass"] for v in res["verdict"].values()) else 1
    s = judge.dev(args.dev, fillers, limit=args.limit)
    for m, c in s["methods"].items():
        line = f"{m}: mae {_fmt(c['mae'])}"
        if "delta_mae" in c:
            d = c["delta_mae"]
            line += f"  delta {_fmt(d)}" + ("" if d.get("suppressed") else f"  sd_family {d['sd_family']:.3f}")
        print(line)
    print(f"summary -> _private/runs/{args.dev}/summary.json")
    return 0


def _fmt(c: dict) -> str:
    if c.get("suppressed"):
        return "suppressed"
    return f"{c['mean']:.3f} [{c['ci95'][0]:.3f}, {c['ci95'][1]:.3f}] over {c['n_families']} families"


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="bleedbench", description=__doc__.split("\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("init-salt", help="create the private HMAC salt").set_defaults(fn=_init_salt)
    sp = sub.add_parser("intake", help="copy new print files in, re-inventory, probe, refresh the review sheet")
    sp.add_argument("paths", nargs="*")
    sp.add_argument("--batch", help="corpus subfolder for the new files (default: today's date)")
    sp.add_argument("--rehash", action="store_true",
                    help="hash every file again (after a restore that kept sizes and mtimes)")
    sp.set_defaults(fn=_intake)
    sp = sub.add_parser("review", help="build the private contact sheet; report review progress")
    sp.add_argument("--accept-suggested", action="store_true",
                    help="after looking at the sheet: copy suggestions into empty decisions")
    sp.set_defaults(fn=_review)
    sp = sub.add_parser("manifest", help="build: families, labels, splits, manifest; check: is it current")
    sp.add_argument("action", choices=("build", "check"))
    sp.set_defaults(fn=_manifest)
    sp = sub.add_parser("power", help="families needed for an effect, and what the hold-out can detect")
    sp.add_argument("--effect", type=float, required=True)
    sp.add_argument("--sd", type=float, required=True, help="sd of per-family mean differences (dev run)")
    sp.add_argument("--holdout", default="test")
    sp.add_argument("--families", type=int, help="family count to use instead of the hold-out's")
    sp.set_defaults(fn=_power)
    sp = sub.add_parser("register", help="freeze a pre-registration for one pass on the hold-out")
    sp.add_argument("--method", action="append", required=True)
    sp.add_argument("--effect", type=float, required=True)
    sp.add_argument("--sd", type=float, required=True)
    sp.add_argument("--metric", default="mae", choices=("mae", "delta_e", "seam_step", "ssim"))
    sp.add_argument("--holdout", default="test")
    sp.set_defaults(fn=_register)
    sp = sub.add_parser("score", help="run fillers: the registered hold-out pass, or a dev run")
    g = sp.add_mutually_exclusive_group(required=True)
    g.add_argument("--registration")
    g.add_argument("--dev", metavar="RUN_ID")
    sp.add_argument("--filler", action="append", required=True, help="NAME or NAME=COMMAND")
    sp.add_argument("--pin", action="append", metavar="NAME=PATH",
                    help="a file or folder an external filler loads on its own (code, weights, config); "
                         "its content becomes part of the filler's identity")
    sp.add_argument("--limit", type=int, help="dev run only: first N pages")
    sp.set_defaults(fn=_score)
    args = ap.parse_args(argv)
    rc = args.fn(args)
    return 0 if rc is None else rc


if __name__ == "__main__":
    sys.exit(main())
