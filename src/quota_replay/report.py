"""Text and HTML output."""

from __future__ import annotations

from html import escape

from .policy import Policy


def secs(ms: int | None) -> str:
    if ms is None:
        return "-"
    if ms < 59_950:
        return f"{ms / 1000:.1f} s"
    if ms < 3_570_000:
        return f"{ms / 60_000:.1f} min"
    return f"{ms / 3_600_000:.1f} h"


def pct(x: float | None) -> str:
    if x is None:
        return "-"
    if 0 < x < 0.05:
        return "<0.1%"
    if 99.95 <= x < 100:
        return ">99.9%"
    return f"{x:.1f}%"


def describe_limit(limit) -> str:
    per = " and ".join(limit.per) or "everyone together"
    unit = {"concurrency": "requests at once", "requests": "requests", "tokens": f"{limit.count} tokens"}[limit.type]
    if limit.type == "tokens" and limit.count == "total":
        unit = "tokens (input + output)"
    amount = f"{limit.limit:,} {unit}" if limit.limit else ("" if limit.per_group else "no limit")
    if limit.per_group:
        by = ", ".join(f"{g} {v:,}" if v else f"{g} unlimited" for g, v in limit.per_group.items())
        amount = f"{amount} ({by})" if amount else f"{unit}: {by}; other groups unlimited"
    if limit.type != "concurrency":
        amount += f" per {secs(limit.window_ms) if limit.window_ms != 86_400_000 else 'day'}, {limit.algorithm} window"
        amount = amount.replace("bucket window", "token bucket" + (f" holding {limit.burst:,}" if limit.burst else ""))
    if limit.type == "tokens":
        amount += ", counted when a request finishes" if limit.charge == "on_finish" else (
            f", reserving {limit.reserve_output_tokens:,} output tokens up front" if limit.count != "input"
            else ", counted at admission")
    where = "" if limit.models == ("*",) else f" on {', '.join(limit.models)}"
    who = "" if limit.groups == ("*",) else f" for {', '.join(limit.groups)}"
    then = "rejected" if limit.on_exceed == "reject" else "made to wait"
    return f"{limit.name}: {amount}, per {per}{who}{where}; excess is {then}"


def _table(head: list[str], rows: list[list[str]]) -> str:
    widths = [max(len(str(r[i])) for r in [head, *rows]) for i in range(len(head))]

    def line(r):
        return "  ".join(str(c).ljust(w) if i == 0 else str(c).rjust(w) for i, (c, w) in enumerate(zip(r, widths)))

    return "\n".join([line(head), "  ".join("-" * w for w in widths), *map(line, rows)])


def inspect_text(d: dict) -> str:
    out = [*d["notes"], f"{d['requests']:,} requests over {d['span_hours']:,.1f} hours ({d['format']} format)", ""]
    out += [_table(["group", "users", "requests", "output tokens"], [
        [g, f"{v['users']:,}", f"{v['requests']:,}", f"{v['output_tokens']:,}"] for g, v in d["groups"].items()]), ""]
    out += [_table(["model", "users", "requests", "median run", "p95 run", "peak running"], [
        [m, f"{v['users']:,}", f"{v['requests']:,}", secs(v["service_p50_ms"]), secs(v["service_p95_ms"]),
         f"{v['peak_running']:,}"] for m, v in d["models"].items()]), ""]
    out += [f"Skipped {n:,} rows: {why}" for why, n in d["skipped"].items()]
    out += [f"Note: {w}" for w in d["warnings"]]
    return "\n".join(out).rstrip()


def text(s: dict) -> str:
    log = s["log"]
    out = [*s["notes"], f"{log['requests']:,} requests, {log['users']:,} users, {log['span_hours']:,.1f} hours", ""]
    rows = []
    for g in ["all", *log["groups"]]:
        for p in s["policies"]:
            v = p["all"] if g == "all" else p["groups"][g]
            rows.append([g if p is s["policies"][0] else "", p["name"], f"{v['requests']:,}", pct(v["failed_pct"]),
                         f"{v['users_with_failures']:,}/{v['users']:,}", pct(v["slow_pct"]),
                         secs(v["wait_p95_ms"]), secs(v["wait_max_ms"])])
    slow = f"wait >{s['slow_ms'] / 1000:g} s"
    head = ["group", "policy", "requests", "not served", "users hit", slow, "wait p95", "wait max"]
    widths = [max(len(r[i]) for r in [head, *rows]) for i in range(8)]
    fmt = lambda r: "  ".join(c.ljust(w) if i < 2 else c.rjust(w) for i, (c, w) in enumerate(zip(r, widths)))
    out += [fmt(head), "  ".join("-" * w for w in widths), *map(fmt, rows), ""]
    for p in s["policies"][1:]:
        c = p["versus_first"]["all"]
        out.append(f"{p['name']} vs {s['policies'][0]['name']}: {c['newly_failed']:,} newly not served, "
                   f"{c['newly_served']:,} newly served, {c['waits_longer']:,} wait longer, {c['waits_less']:,} wait less")
    out += ["", *(f"Note: {w}" for w in s["warnings"])]
    return "\n".join(out).rstrip()


def reserve_text(r: dict) -> str:
    n = r["requests"]
    out = [
        *r["notes"],
        f"Batches of {r['batch']}, aiming to cover {100 * r['target']:g}% of them"
        + (f", model {r['model']}" if r["model"] else ""),
        f"Learned on {n['train']:,} requests, calibrated on the next {n['calibrate']:,}, "
        f"tested on the last {n['test']:,} ({r['test_batches']:,} batches)",
        "",
        _table(["rule", "top-ups", "share", f"within {r['most_top_ups_allowed']:,}", "unused/request", "short/batch"], [
            [rule, f"{v['top_ups']:,}", f"{v['top_up_pct']:.2f}%", "yes" if v["passes"] else "no",
             f"{v['excess_per_request']:,.2f}", f"{v['gap_per_batch']:,.2f}"] for rule, v in r["rules"].items()]),
        "",
        "A top-up means the reservation was too small. Unused and short are output tokens, averaged over everything.",
    ]
    best = r["least_excess_that_passes"]
    if best is None:
        out.append("No rule stayed within the allowed top-ups. Try a higher --target with the same --max-top-ups.")
    else:
        out.append(f"Least unused quota within the allowed top-ups: {best}. Check it on another period before relying on it.")
    out.append(f"The fixed rule sets aside {r['fixed_hold']:,} tokens for every batch.")
    changed = r["ordered_vs_shuffled_changed"]
    out.append(f"Keeping arrival order during calibration moves the margin from {r['margins']['shuffled']:,.1f} to "
               f"{r['margins']['ordered']:,.1f} tokens and changes the result of {changed:,} "
               f"{'batch' if changed == 1 else 'batches'}.")
    out += ["", *(f"Note: {w}" for w in r["warnings"])]
    return "\n".join(out).rstrip()


CSS = """
:root{color-scheme:light;--page:#f7f7f5;--card:#fff;--ink:#191919;--ink2:#5f5f5f;--line:#e3e3e0;--track:#f0f0ee;
--warn-bg:#fff6df;--warn-line:#e4c77a;
--c0:#257de0;--c1:#f47230;--c2:#00b894;--c3:#f2a600;--c4:#ee7fac;--c5:#008a17;--c6:#6a4ce2;--c7:#ec4647}
@media (prefers-color-scheme:dark){:root{color-scheme:dark;--page:#121212;--card:#191919;--ink:#efefef;--ink2:#a5a5a5;
--line:#333;--track:#262626;--warn-bg:#2d2610;--warn-line:#6b5820;
--c0:#338ced;--c1:#e76624;--c2:#00a888;--c3:#d28e05;--c4:#e24d8b;--c5:#0aac23;--c6:#9887ef;--c7:#eb6263}}
*{box-sizing:border-box}
body{margin:0;background:var(--page);color:var(--ink);font:15px/1.5 system-ui,-apple-system,"Segoe UI",sans-serif}
main{max-width:1120px;margin:0 auto;padding:32px 20px 64px}
h1{font-size:26px;line-height:1.25;margin:0 0 4px}h2{font-size:18px;margin:36px 0 4px}
p{margin:4px 0 12px;max-width:72ch}.sub{color:var(--ink2)}
.banner{background:var(--warn-bg);border:1px solid var(--warn-line);border-radius:8px;padding:10px 14px;margin:16px 0;
font-weight:600}
.legend{display:flex;flex-wrap:wrap;gap:6px 18px;margin:12px 0}
.legend span{display:flex;align-items:center;gap:7px}.key{width:11px;height:11px;border-radius:3px;flex:none}
.charts{display:grid;grid-template-columns:repeat(auto-fit,minmax(min(100%,400px),1fr));gap:16px}
.card{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:16px;min-width:0}
.card h3{font-size:15px;margin:0 0 2px}.card>p{font-size:13px;margin:0 0 10px}
.g{padding:9px 0;border-top:1px solid var(--line)}.g>b{display:block;font-size:13px;margin-bottom:4px}
.bar{display:grid;grid-template-columns:1fr 66px;gap:8px;align-items:center;height:18px}
.track{height:12px;border-radius:0 4px 4px 0;background:var(--track)}
.fill{height:12px;border-radius:0 4px 4px 0;min-width:2px}.fill.z{min-width:0}
.bar span{font-size:12.5px;font-variant-numeric:tabular-nums;text-align:right}
.scroll{overflow-x:auto;background:var(--card);border:1px solid var(--line);border-radius:10px;margin:10px 0}
table{border-collapse:collapse;width:100%;font-size:13.5px}
th,td{padding:7px 10px;text-align:right;white-space:nowrap;border-top:1px solid var(--line);
font-variant-numeric:tabular-nums}
thead th{border-top:0;color:var(--ink2);font-weight:600}th:first-child,td:first-child,.l{text-align:left}
tr.first td{border-top-color:var(--ink2)}
ul{padding-left:20px;margin:6px 0;max-width:80ch}li{margin:3px 0}
@media print{body{background:#fff}.card,.scroll{break-inside:avoid}*{print-color-adjust:exact}}
"""


def _html_table(head: list[str], rows: list[list[str]], left: int = 1, breaks: int = 0) -> str:
    def cells(r, tag):
        return "".join(f"<{tag}{' class=l' if i < left else ''}>{escape(str(c))}</{tag}>" for i, c in enumerate(r))

    body = "".join(
        f"<tr{' class=first' if breaks and i and i % breaks == 0 else ''}>{cells(r, 'td')}</tr>"
        for i, r in enumerate(rows)
    )
    return f"<div class=scroll><table><thead><tr>{cells(head, 'th')}</tr></thead><tbody>{body}</tbody></table></div>"


def _bars(s: dict, title: str, sub: str, key: str, show, top: float) -> str:
    out = [f"<section class=card><h3>{escape(title)}</h3><p class=sub>{escape(sub)}</p>"]
    for g in s["log"]["groups"]:
        out.append(f"<div class=g><b>{escape(g)}</b>")
        for i, p in enumerate(s["policies"]):
            v = p["groups"][g][key]
            width = 100 * (v or 0) / top if top else 0
            out.append(
                f"<div class=bar title=\"{escape(g)}, {escape(p['name'])}: {show(v)}\"><div class=track>"
                f"<div class=\"fill{'' if v else ' z'}\" style=\"width:{width:.2f}%;background:var(--c{i})\"></div>"
                f"</div><span>{show(v)}</span></div>"
            )
        out.append("</div>")
    return "".join(out) + "</section>"


def html(s: dict, policies: list[Policy]) -> str:
    log, pols = s["log"], s["policies"]
    first = pols[0]["name"]
    out = [
        "<!DOCTYPE html><html lang=en><head><meta charset=utf-8>",
        "<meta name=viewport content='width=device-width,initial-scale=1'><title>Quota replay report</title>",
        f"<style>{CSS}</style></head><body><main><h1>Who gets rejected, and who waits?</h1>",
        f"<p class=sub>{log['requests']:,} requests from {log['users']:,} users over {log['span_hours']:,.1f} hours, "
        f"replayed under {len(pols)} {'policy' if len(pols) == 1 else 'policies'}. Estimates, not measurements.</p>",
    ]
    out += [f"<div class=banner>{escape(n)}</div>" for n in s["notes"]]
    out.append("<div class=legend>" + "".join(
        f"<span><i class=key style='background:var(--c{i})'></i>{escape(p['name'])}</span>" for i, p in enumerate(pols)
    ) + "</div><div class=charts>")
    fail_top = max((p["groups"][g]["failed_pct"] for p in pols for g in log["groups"]), default=0)
    slow = f"{s['slow_ms'] / 1000:g} seconds"
    wait_top = max((p["groups"][g]["slow_pct"] or 0 for p in pols for g in log["groups"]), default=0)
    out.append(_bars(s, "Requests not served", "Share of each group's requests that were refused or timed out",
                     "failed_pct", pct, fail_top))
    out.append(_bars(s, f"Served, but waited over {slow}",
                     "Share of each group's served requests, from first try to start",
                     "slow_pct", pct, wait_top))
    out.append("</div><p class=sub>Bars are scaled to the largest value in each chart. Read both together: a policy that refuses more work leaves shorter waits "
               "for the rest.</p>")

    rows = []
    for g in ["all", *log["groups"]]:
        for i, p in enumerate(pols):
            v = p["all"] if g == "all" else p["groups"][g]
            rows.append([("Everyone" if g == "all" else g) if i == 0 else "", p["name"], f"{v['requests']:,}",
                         f"{v['failed']:,}", pct(v["failed_pct"]), f"{v['users_with_failures']:,} of {v['users']:,}",
                         pct(v["slow_pct"]), secs(v["wait_p50_ms"]), secs(v["wait_p95_ms"]),
                         secs(v["wait_max_ms"]),
                         pct(v["output_tokens_served_pct"])])
    out.append("<h2>All numbers</h2>" + _html_table(
        ["Group", "Policy", "Requests", "Not served", "Share", "Users affected", f"Waited over {slow}", "Wait p50", "Wait p95", "Wait max",
         "Tokens served"], rows, left=2, breaks=len(pols)))

    if len(pols) > 1:
        rows = []
        for g in ["all", *log["groups"]]:
            for i, p in enumerate(pols[1:]):
                c = p["versus_first"][g]
                rows.append([("Everyone" if g == "all" else g) if i == 0 else "", p["name"], *(
                    f"{c[k]:,}" for k in ("newly_failed", "newly_served", "waits_longer", "waits_less"))])
        out.append(f"<h2>What changes compared with {escape(first)}</h2><p class=sub>The same request is compared under "
                   "both policies. Waits count as changed from 1 second.</p>" + _html_table(
                       ["Group", "Policy", "Newly not served", "Newly served", "Waits longer", "Waits less"],
                       rows, left=2, breaks=len(pols) - 1))
        rows = [[p["name"] if i == 0 else "", u["user"], u["group"], f"{u['requests']:,}", f"{u['extra_failures']:,}",
                 ("-" if u["extra_wait_ms"] < 0 else "+") + secs(abs(u["extra_wait_ms"]))]
                for p in pols[1:] for i, u in enumerate(p["most_affected_users"])]
        if rows:
            out.append(f"<h2>Users who lose most compared with {escape(first)}</h2><p class=sub>Sorted by requests "
                       "no longer served, then by extra waiting on the requests served under both.</p>" + _html_table(
                ["Policy", "User", "Group", "Requests", "Extra not served", "Change in total wait"], rows, left=3))

    rows = [[p["name"] if i == 0 else "", r["limit"], r["group"], f"{r['attempts']:,}"]
            for p in pols for i, r in enumerate(p["refused_attempts"])]
    if rows:
        out.append("<h2>Which limit did the refusing</h2><p class=sub>Counts every refused attempt, including ones "
                   "that succeeded on a retry.</p>" + _html_table(
                       ["Policy", "Limit", "Group", "Refused attempts"], rows, left=3))

    rows = [[p["name"] if i == 0 else "", m, "not set" if u["slots"] is None else f"{u['slots']:,}",
             f"{u['peak_running']:,}", f"{u['mean_running']:.2f}",
             "-" if u["slots"] is None else pct(100 * u["mean_running"] / u["slots"])]
            for p in pols for i, (m, u) in enumerate(p["models"].items())]
    out.append("<h2>How full the models were</h2><p class=sub>Slots in use, averaged over the whole log. This is not GPU "
               "utilization.</p>" + _html_table(
                   ["Policy", "Model", "Slots", "Peak running", "Mean running", "Slots in use"], rows, left=2))

    if s["recorded_waits"]:
        rows = [[g, f"{r['requests']:,}", secs(r["wait_p50_ms"]), secs(pols[0]["groups"][g]["wait_p50_ms"]),
                 secs(r["wait_p95_ms"]), secs(pols[0]["groups"][g]["wait_p95_ms"])]
                for g, r in s["recorded_waits"].items()]
        out.append(f"<h2>Check against the log</h2><p>The log records how long requests really waited. If {escape(first)} "
                   "describes the rules that were in force, the two sides should be close. If they are not, do not trust "
                   "the other policies' numbers yet.</p>" + _html_table(
                       ["Group", "Requests with a recorded wait", "p50 logged", "p50 replayed", "p95 logged",
                        "p95 replayed"], rows))

    out.append("<h2>Policies compared</h2>")
    for p in policies:
        bits = [describe_limit(l) for l in p.limits] or ["No limits"]
        queue = {"fifo": "Queue: first come, first served", "round_robin": "Queue: users take turns",
                 "weighted": "Queue: shared by weight " + ", ".join(f"{g} {w:g}" for g, w in p.weights.items())
                 + " (others 1)"}[p.scheduler]
        if p.max_wait_ms is not None:
            queue += f"; gives up after {secs(p.max_wait_ms)}"
        if p.max_queue is not None:
            queue += f"; at most {p.max_queue:,} waiting per model"
        if p.retries:
            queue += f"; clients retry up to {p.retries} times"
        out.append(f"<p><b>{escape(p.name)}</b>{'. ' + escape(p.description) if p.description else ''}</p><ul>"
                   + "".join(f"<li>{escape(b)}</li>" for b in [*bits, queue]) + "</ul>")

    out.append("<h2>Limits of this estimate</h2><ul>" + "".join(f"<li>{escape(w)}</li>" for w in [
        *s["warnings"],
        "Requests the platform refused before logging them are missing, so loosening a rule is harder to predict than "
        "tightening it.",
        "People do not react here. In reality a refused user may retry, give up or send less.",
        "Each request runs exactly as long as it did in the log. Real models slow down when busier.",
    ]) + "</ul></main></body></html>")
    return "".join(out)
