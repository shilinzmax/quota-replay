"""Command line."""

from __future__ import annotations

import argparse
import json
import random
import sys
from importlib import resources
from pathlib import Path

from . import __version__, demo, engine, logs, metrics, policy, report, reserve

MAX_POLICIES = 8


def _read(args) -> logs.Log:
    groups = logs.read_groups(args.groups) if args.groups else None
    return logs.read(args.log, groups, args.format)


def _compare(log: logs.Log, policies: list[policy.Policy], args) -> None:
    if len(policies) > MAX_POLICIES:
        raise policy.PolicyError(f"compare at most {MAX_POLICIES} policies at a time")
    summary = metrics.summarize(log, [engine.replay(log.requests, p) for p in policies], args.top,
                                round(args.slow * 1000))
    print(report.text(summary))
    if args.html:
        Path(args.html).write_text(report.html(summary, policies), encoding="utf-8")
        print(f"\nReport: {args.html}")
    if args.json:
        Path(args.json).write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
        print(f"Numbers: {args.json}")


def cmd_compare(args) -> None:
    log = _read(args)
    if log.format == "azure":
        raise logs.LogError("this trace has no users or running times, so it only works with `reserve`")
    _compare(log, policy.load(args.policies), args)


def cmd_reserve(args) -> None:
    result = reserve.from_log(_read(args), args.batch, args.target, args.max_top_ups, args.model)
    print(report.reserve_text(result))
    if args.json:
        Path(args.json).write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
        print(f"\nNumbers: {args.json}")


def cmd_inspect(args) -> None:
    print(report.inspect_text(metrics.inspect(_read(args))))


def cmd_scrub(args) -> None:
    log = _read(args)
    if Path(args.out).exists():
        raise logs.LogError(f"{args.out} already exists; choose another name")
    logs.write(args.out, logs.scrub(log.requests, random.SystemRandom().shuffle), log.notes)
    print(f"Wrote {len(log.requests):,} requests to {args.out}.")
    print("Users and keys are now random numbers and the date is gone. Group and model names, exact timing and token "
          "counts remain, which can still identify someone in a small group. Look at the file before sharing it.")


def cmd_demo(args) -> None:
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    log_path, policy_path = out / "synthetic-log.csv", out / "policies.toml"
    logs.write(log_path, demo.make(), [demo.NOTE])
    policy_path.write_text(
        resources.files("quota_replay").joinpath("policies/demo.toml").read_text(encoding="utf-8"), encoding="utf-8")
    args.html, args.json, args.top = str(out / "report.html"), str(out / "summary.json"), 10
    args.slow = 10
    _compare(logs.read(log_path), policy.load(policy_path), args)
    print(f"\nEdit {policy_path} and run:\n  quota-replay compare {log_path} {policy_path} --html {out / 'report.html'}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="quota-replay",
        description="Replay a shared LLM service's usage log under different quota rules. Runs offline.",
    )
    parser.add_argument("--version", action="version", version=__version__)
    sub = parser.add_subparsers(dest="command", required=True)

    def with_log(p):
        p.add_argument("log", help="usage log: CSV, JSON or JSON lines, optionally .gz")
        p.add_argument("--groups", metavar="CSV", help="file with the columns user,group")
        p.add_argument("--format", choices=sorted(logs.READERS), help="log format (default: detect)")

    p = sub.add_parser("demo", help="try it on made-up data")
    p.add_argument("--out", default="quota-replay-demo", help="folder to write to (default: %(default)s)")
    p.set_defaults(run=cmd_demo)

    p = sub.add_parser("inspect", help="show what is in a log")
    with_log(p)
    p.set_defaults(run=cmd_inspect)

    p = sub.add_parser("compare", help="replay a log under each policy in a file")
    with_log(p)
    p.add_argument("policies", help="policy file (TOML); the first policy is the point of comparison")
    p.add_argument("--html", metavar="FILE", help="write a report that opens in any browser")
    p.add_argument("--json", metavar="FILE", help="write all numbers as JSON")
    p.add_argument("--top", type=int, default=10, help="most affected users to list (default: %(default)s)")
    p.add_argument("--slow", type=float, default=10, metavar="SECONDS",
                   help="report the share of served requests that waited longer than this (default: %(default)s)")
    p.set_defaults(run=cmd_compare)

    p = sub.add_parser("reserve", help="how many output tokens to set aside per batch (needs scikit-learn)")
    with_log(p)
    p.add_argument("--batch", type=int, default=16, help="requests that share one reservation (default: %(default)s)")
    p.add_argument("--target", type=float, default=0.95,
                   help="share of batches the reservation should cover (default: %(default)s)")
    p.add_argument("--max-top-ups", type=float, metavar="SHARE",
                   help="share of batches that may need more tokens (default: 1 - target)")
    p.add_argument("--model", help="use only this model's requests")
    p.add_argument("--json", metavar="FILE", help="write all numbers as JSON")
    p.set_defaults(run=cmd_reserve)

    p = sub.add_parser("scrub", help="write a copy without user names or dates")
    with_log(p)
    p.add_argument("out", help="CSV file to create")
    p.set_defaults(run=cmd_scrub)

    args = parser.parse_args(argv)
    try:
        args.run(args)
    except BrokenPipeError:  # output piped into head or less
        sys.stderr.close()
        return 0
    except (logs.LogError, policy.PolicyError, OSError) as e:
        print(f"quota-replay: {e}", file=sys.stderr)
        return 2
    return 0
