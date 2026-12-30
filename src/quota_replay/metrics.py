"""Turning replays into the numbers people ask about."""

from __future__ import annotations

import math
from collections import Counter, defaultdict

from .engine import OK, Replay
from .logs import Log, Request

LONGER_MS = 1000  # smaller changes in waiting are not counted as "waits longer"


def percentile(values: list[int], q: float) -> int | None:
    """Nearest-rank percentile of a sorted list."""
    if not values:
        return None
    return values[max(0, math.ceil(len(values) * q) - 1)]


def _group_stats(reqs: list[Request], outcomes, members, slow_ms: int) -> dict:
    waits, users, hit = [], set(), set()
    failed = retried = tokens = tokens_ok = 0
    for i in members:
        r, o = reqs[i], outcomes[i]
        users.add(r.user)
        tokens += r.completion_tokens
        if o.status == OK:
            waits.append(o.wait_ms)
            tokens_ok += r.completion_tokens
            retried += o.attempts > 1
        else:
            failed += 1
            hit.add(r.user)
    waits.sort()
    n = len(members)
    return {
        "requests": n,
        "users": len(users),
        "failed": failed,
        "failed_pct": 100 * failed / n,
        "users_with_failures": len(hit),
        "served_after_retry": retried,
        "wait_p50_ms": percentile(waits, 0.5),
        "wait_p95_ms": percentile(waits, 0.95),
        "wait_max_ms": waits[-1] if waits else None,
        "slow_pct": 100 * sum(w > slow_ms for w in waits) / len(waits) if waits else None,
        "output_tokens_served_pct": 100 * tokens_ok / tokens if tokens else None,
    }


def _changes(reqs, base, new, members) -> dict:
    c = Counter()
    for i in members:
        b, n = base[i], new[i]
        if b.status == OK and n.status != OK:
            c["newly_failed"] += 1
        elif b.status != OK and n.status == OK:
            c["newly_served"] += 1
        elif b.status == OK:
            if n.wait_ms - b.wait_ms >= LONGER_MS:
                c["waits_longer"] += 1
            elif b.wait_ms - n.wait_ms >= LONGER_MS:
                c["waits_less"] += 1
    return {k: c[k] for k in ("newly_failed", "newly_served", "waits_longer", "waits_less")}


def _worst_users(reqs, base, new, top) -> list[dict]:
    """Users who lose most against the first policy: failures first, then waiting."""
    by_user = defaultdict(lambda: [0, 0, 0])
    group = {}
    for i, r in enumerate(reqs):
        b, n = base[i], new[i]
        u = by_user[r.user]
        group[r.user] = r.group
        u[0] += 1
        u[1] += (n.status != OK) - (b.status != OK)
        if b.status == OK == n.status:
            u[2] += n.wait_ms - b.wait_ms
    rows = [(u, *v) for u, v in by_user.items() if v[1] > 0 or (v[1] == 0 and v[2] >= LONGER_MS)]
    rows.sort(key=lambda x: (-x[2], -x[3], x[0]))
    return [
        {"user": u, "group": group[u], "requests": n, "extra_failures": f, "extra_wait_ms": w}
        for u, n, f, w in rows[:top]
    ]


def summarize(log: Log, replays: list[Replay], top: int = 10, slow_ms: int = 10_000) -> dict:
    reqs = log.requests
    members = defaultdict(list)
    for i, r in enumerate(reqs):
        members[r.group].append(i)
    groups = sorted(members)
    everyone = range(len(reqs))
    base = replays[0].outcomes

    policies = []
    for n, rep in enumerate(replays):
        stats = {g: _group_stats(reqs, rep.outcomes, members[g], slow_ms) for g in groups}
        policies.append({
            "name": rep.policy.name,
            "description": rep.policy.description,
            "all": _group_stats(reqs, rep.outcomes, everyone, slow_ms),
            "groups": stats,
            "refused_attempts": [
                {"limit": lim, "group": g, "attempts": c}
                for (lim, g), c in sorted(rep.refusals.items(), key=lambda x: (-x[1], x[0]))
            ],
            "models": {
                m: {
                    "slots": u.slots,
                    "peak_running": u.peak,
                    "mean_running": u.busy_ms / rep.span_ms,
                }
                for m, u in sorted(rep.models.items())
            },
            "versus_first": None if n == 0 else {
                g: _changes(reqs, base, rep.outcomes, idx)
                for g, idx in [("all", everyone), *((g, members[g]) for g in groups)]
            },
            "most_affected_users": [] if n == 0 else _worst_users(reqs, base, rep.outcomes, top),
        })

    recorded = None
    if any(r.queue_ms is not None for r in reqs):
        recorded = {}
        for g in groups:
            waits = sorted(reqs[i].queue_ms for i in members[g] if reqs[i].queue_ms is not None)
            recorded[g] = {"requests": len(waits), "wait_p50_ms": percentile(waits, 0.5),
                           "wait_p95_ms": percentile(waits, 0.95)}

    warnings = list(log.warnings)
    unlimited = sorted({m for rep in replays for m, u in rep.models.items() if u.slots is None})
    if unlimited:
        warnings.append(
            f"No slots set for {', '.join(unlimited)}: these models are treated as never full, so time spent "
            "waiting for a GPU does not appear. Set [capacity] slots to include it."
        )
    span = max(r.arrival_ms for r in reqs) - reqs[0].arrival_ms
    if any(l.type != "concurrency" and l.window_ms > span for rep in replays for l in rep.policy.limits):
        warnings.append(
            "A limit's window is longer than the log. Every counter starts at zero, so that limit looks milder "
            "here than it is."
        )
    return {
        "notes": log.notes,
        "log": {"format": log.format, "requests": len(reqs), "users": len({r.user for r in reqs}),
                "groups": groups, "span_hours": span / 3_600_000,
                "refused_by_platform": log.skipped.get("refused by the platform", 0)},
        "warnings": warnings,
        "slow_ms": slow_ms,
        "recorded_waits": recorded,
        "policies": policies,
    }


def peak_running(reqs: list[Request]) -> dict[str, int]:
    """Most requests of each model running at once, as logged."""
    events = defaultdict(list)
    for r in reqs:
        start = r.arrival_ms + (r.queue_ms or 0)
        events[r.model] += [(start, 1), (start + r.service_ms, -1)]
    peaks = {}
    for model, ev in events.items():
        ev.sort()
        now = peaks[model] = 0
        for _, step in ev:
            now += step
            peaks[model] = max(peaks[model], now)
    return peaks


def inspect(log: Log) -> dict:
    reqs = log.requests
    peaks = peak_running(reqs)

    def table(attr):
        rows = defaultdict(lambda: [0, 0, set(), 0])
        for r in reqs:
            x = rows[getattr(r, attr)]
            x[0] += 1
            x[1] += r.completion_tokens
            x[2].add(r.user)
        return {k: {"requests": v[0], "output_tokens": v[1], "users": len(v[2])} for k, v in sorted(rows.items())}

    models = table("model")
    for m, row in models.items():
        row["peak_running"] = peaks[m]
        service = sorted(r.service_ms for r in reqs if r.model == m)
        row["service_p50_ms"], row["service_p95_ms"] = percentile(service, 0.5), percentile(service, 0.95)
    return {
        "format": log.format,
        "notes": log.notes,
        "requests": len(reqs),
        "span_hours": (reqs[-1].arrival_ms - reqs[0].arrival_ms) / 3_600_000,
        "skipped": dict(log.skipped),
        "warnings": log.warnings,
        "groups": table("group"),
        "models": models,
        "has_recorded_waits": any(r.queue_ms is not None for r in reqs),
    }
