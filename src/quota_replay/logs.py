"""Reading usage logs.

Only times, user, key, group, model, token counts and status are ever read.
Prompt and response columns, if a file has them, are ignored.
"""

from __future__ import annotations

import csv
import gzip
import io
import json
import math
import re
import sys
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

NO_GROUP = "(no group)"
NATIVE_COLUMNS = (
    "arrival", "user", "key", "group", "model",
    "prompt_tokens", "completion_tokens", "service_ms", "queue_ms", "status",
)


class LogError(ValueError):
    """The log cannot be used; the message says why."""


@dataclass(**({"slots": True} if sys.version_info >= (3, 10) else {}))  # saves memory on long logs
class Request:
    arrival_ms: int
    user: str
    group: str
    model: str
    prompt_tokens: int
    completion_tokens: int
    service_ms: int
    queue_ms: int | None = None  # wait recorded by the platform, if any
    key: str = ""
    status: str = ""


@dataclass
class Log:
    requests: list[Request]
    format: str
    notes: list[str] = field(default_factory=list)  # comment lines at the top of the file
    skipped: Counter = field(default_factory=Counter)  # reason -> rows
    warnings: list[str] = field(default_factory=list)


def _time_ms(value) -> int:
    """ISO 8601 (no zone = UTC), epoch seconds, or seconds from any origin."""
    if isinstance(value, (int, float)):
        return round(value * 1000)
    text = str(value).strip()
    try:
        return round(float(text) * 1000)
    except ValueError:
        # Before Python 3.11, fromisoformat takes neither "Z" nor fractions of odd length.
        text = re.sub(r"[Zz]$", "+00:00", text)
        text = re.sub(r"\.(\d+)", lambda m: "." + m[1][:6].ljust(6, "0"), text)
        when = datetime.fromisoformat(re.sub(r"([+-]\d\d)$", r"\1:00", text) if ":" in text else text)
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    return round(when.timestamp() * 1000)


def _count(value) -> int:
    if value in (None, ""):
        return 0
    n = float(value)
    if not math.isfinite(n) or n < 0:
        raise ValueError(value)
    return round(n)


def _maybe(value) -> int | None:
    return None if value in (None, "") else _count(value)


class _Skip(Exception):
    pass


NEVER_RAN = "never started on the platform"
REFUSED = {"rejected", "rate_limited", "429", "throttled"}


def _native(row) -> Request:
    if row.get("service_ms") in (None, ""):
        raise _Skip("no running time")
    return Request(
        arrival_ms=_time_ms(row["arrival"]),
        user=str(row["user"]),
        key=str(row.get("key") or ""),
        group=str(row.get("group") or ""),
        model=str(row.get("model") or "(unknown)"),
        prompt_tokens=_count(row.get("prompt_tokens")),
        completion_tokens=_count(row.get("completion_tokens")),
        service_ms=_count(row["service_ms"]),
        queue_ms=_maybe(row.get("queue_ms")),
        status=str(row.get("status") or ""),
    )


def _litellm(row) -> Request:
    if not row.get("startTime") or not row.get("endTime"):
        raise _Skip("no start or end time")
    start, end = _time_ms(row["startTime"]), _time_ms(row["endTime"])
    if end < start:
        raise _Skip("ends before it starts")
    key = str(row.get("api_key") or "")
    return Request(
        arrival_ms=start,
        user=str(row.get("user") or row.get("end_user") or key or "(unknown)"),
        key=key,
        group=str(row.get("team_id") or ""),
        model=str(row.get("model_group") or row.get("model") or "(unknown)"),
        prompt_tokens=_count(row.get("prompt_tokens")),
        completion_tokens=_count(row.get("completion_tokens")),
        service_ms=end - start,
        status=str(row.get("status") or ""),
    )


def _mindrouter(row) -> Request:
    # total_time_ms runs from queueing to completion, so it includes the wait.
    # Queueing time is stored in whole seconds, so it can read up to 1 s too long.
    # started_at, queue_delay_ms and user_group are not in every version's export.
    if row.get("total_time_ms") in (None, ""):
        raise _Skip("no running time")
    if row.get("status") == "failed" and not row.get("started_at") and not _count(row.get("completion_tokens")):
        raise _Skip(NEVER_RAN)
    queue = _maybe(row.get("queue_delay_ms"))
    return Request(
        arrival_ms=_time_ms(row["created_at"]),
        user=str(row["user_id"]),
        group=str(row.get("user_group") or ""),
        model=str(row.get("model") or "(unknown)"),
        prompt_tokens=_count(row.get("prompt_tokens")),
        completion_tokens=_count(row.get("completion_tokens")),
        service_ms=max(0, _count(row["total_time_ms"]) - (queue or 0)),
        queue_ms=queue,
        status=str(row.get("status") or ""),
    )


def _burstgpt(row) -> Request:
    # The public trace has no user column. A conversation ID stands in for one;
    # API rows carry no ID at all and become a single user.
    api = row.get("Log Type") == "API log"
    return Request(
        arrival_ms=_time_ms(row["Timestamp"]),
        user=row.get("Session ID") or ("api" if api else "(unknown)"),
        group="api" if api else "conversation",
        model=row["Model"],
        prompt_tokens=_count(row["Request tokens"]),
        completion_tokens=_count(row["Response tokens"]),
        service_ms=round(float(row["Elapsed time"]) * 1000),
    )


def _azure(row) -> Request:
    # No users, models or running times: enough for `reserve`, not for `compare`.
    return Request(
        arrival_ms=_time_ms(row["TIMESTAMP"]),
        user="(unknown)",
        group="(unknown)",
        model="(unknown)",
        prompt_tokens=_count(row["ContextTokens"]),
        completion_tokens=_count(row["GeneratedTokens"]),
        service_ms=0,
    )


# format -> (columns that identify it, row reader)
READERS = {
    "native": ({"arrival", "user", "service_ms"}, _native),
    "litellm": ({"startTime", "endTime", "completion_tokens"}, _litellm),
    "mindrouter": ({"created_at", "user_id", "total_time_ms"}, _mindrouter),
    "burstgpt": ({"Timestamp", "Elapsed time", "Log Type"}, _burstgpt),
    "azure": ({"TIMESTAMP", "ContextTokens", "GeneratedTokens"}, _azure),
}


def _open(path: Path) -> io.TextIOBase:
    if path.suffix == ".gz":
        return gzip.open(path, "rt", encoding="utf-8-sig", newline="")
    return open(path, encoding="utf-8-sig", newline="")


def _rows(path: Path, notes: list[str]):
    """Yield dict rows from CSV, a JSON array or JSON lines."""
    with _open(path) as f:
        first = f.readline()
        while first.startswith("#") or (first and not first.strip()):
            if first.strip():
                notes.append(first.lstrip("# ").strip())
            first = f.readline()
        if not first:
            raise LogError(f"{path} is empty")
        if first.lstrip().startswith("["):
            yield from json.loads(first + f.read())
        elif first.lstrip().startswith("{"):
            yield json.loads(first)
            for line in f:
                if line.strip():
                    yield json.loads(line)
        else:
            csv.field_size_limit(2**31 - 1)  # exports may carry long prompt columns
            header = next(csv.reader([first]))
            yield from csv.DictReader(f, fieldnames=header)


def read_groups(path: str | Path) -> dict[str, str]:
    """A CSV with the columns user,group."""
    with _open(Path(path)) as f:
        reader = csv.DictReader(f)
        if not {"user", "group"} <= set(reader.fieldnames or ()):
            raise LogError(f"{path} needs the columns user and group")
        return {row["user"]: row["group"] for row in reader}


def read(path: str | Path, groups: dict[str, str] | None = None, fmt: str | None = None) -> Log:
    path = Path(path)
    log = Log([], fmt or "")
    reader = None
    try:
        for row in _rows(path, log.notes):
            if reader is None:
                if not isinstance(row, dict):
                    raise LogError(f"{path}: expected one JSON object per request")
                if not log.format:
                    log.format = next((n for n, (need, _) in READERS.items() if need <= set(row)), "")
                if not log.format:
                    raise LogError(
                        f"{path}: unrecognised columns ({', '.join(str(c) for c in list(row)[:12])}). "
                        "See docs/log-formats.md; the native format needs at least arrival, user and service_ms."
                    )
                reader = READERS[log.format][1]
            try:
                req = reader(row)
            except _Skip as why:
                log.skipped[str(why)] += 1
                continue
            except (KeyError, TypeError, ValueError, OverflowError):
                log.skipped["unreadable value"] += 1
                continue
            if req.status.lower() in REFUSED:
                log.skipped["refused by the platform"] += 1
                continue
            if groups is not None:
                req.group = groups.get(req.user, req.group)
            req.group = req.group or NO_GROUP
            req.key = req.key or req.user
            log.requests.append(req)
    except json.JSONDecodeError as e:
        raise LogError(f"{path}: not valid JSON ({e})") from e
    except UnicodeDecodeError as e:
        raise LogError(f"{path}: not UTF-8 text ({e})") from e
    if not log.requests:
        why = "; ".join(f"{n} rows: {r}" for r, n in log.skipped.items()) or "no rows"
        raise LogError(f"{path}: no usable requests ({why})")
    if log.requests[0].arrival_ms > log.requests[-1].arrival_ms:
        log.requests.reverse()  # newest first: keep the order within one second right
    log.requests.sort(key=lambda r: r.arrival_ms)
    _warn(log)
    return log


def _warn(log: Log) -> None:
    refused = log.skipped.get("refused by the platform", 0)
    never_ran = log.skipped.get(NEVER_RAN, 0)
    other = sum(log.skipped.values()) - refused - never_ran
    if other:
        log.warnings.append(f"{other:,} of {sum(log.skipped.values()) + len(log.requests):,} rows were skipped as unusable.")
    if never_ran:
        log.warnings.append(
            f"{never_ran:,} requests failed in the log without a recorded start, for example after waiting too long. "
            "How long they would have run is unknown, so they are left out."
        )
    if refused:
        log.warnings.append(
            f"{refused:,} rows were refused by the platform when the log was made. They have no running time, "
            "so they cannot be replayed, and real demand was higher than what is shown here."
        )
    if log.format == "azure":
        log.warnings.append("This trace has no users, models or running times.")
    if any(r.group == NO_GROUP for r in log.requests):
        log.warnings.append("Some users have no group. Pass --groups users.csv (columns user,group) to add them.")
    unknown = sum(r.queue_ms is None for r in log.requests)
    if log.format == "mindrouter" and unknown:
        log.warnings.append(
            f"{unknown:,} requests have no recorded queue time. Any time they spent waiting is counted as running "
            "time, so models look slower and fuller than they were."
        )
    if log.format == "burstgpt":
        log.warnings.append(
            "This trace has no user column. Each conversation counts as one user and all API traffic as one more, "
            "so per-user limits hit the API group far harder than they would in reality."
        )


def write(path: str | Path, requests: list[Request], notes: list[str] = ()) -> None:
    """Write the native format. Arrival is in seconds from the first request."""
    base = min((r.arrival_ms for r in requests), default=0)
    with open(path, "w", encoding="utf-8", newline="") as f:
        for note in notes:
            f.write(f"# {note}\n")
        out = csv.writer(f, lineterminator="\n")
        out.writerow(NATIVE_COLUMNS)
        for r in requests:
            out.writerow([
                f"{(r.arrival_ms - base) / 1000:.3f}", r.user, "" if r.key == r.user else r.key, r.group, r.model,
                r.prompt_tokens, r.completion_tokens, r.service_ms,
                "" if r.queue_ms is None else r.queue_ms, r.status,
            ])


def scrub(requests: list[Request], shuffle) -> list[Request]:
    """Replace users and keys with random numbers and drop the calendar date.

    `shuffle` must be a cryptographically random in-place shuffle, so that the
    numbering carries no hint of the original order.
    """
    base = requests[0].arrival_ms

    def rename(names, prefix):
        names = sorted(set(names))
        shuffle(names)
        width = len(str(len(names)))
        return {name: f"{prefix}{i:0{width}d}" for i, name in enumerate(names, 1)}

    users = rename((r.user for r in requests), "u")
    keys = rename((r.key for r in requests if r.key != r.user), "k")
    return [
        Request(r.arrival_ms - base, users[r.user], r.group, r.model, r.prompt_tokens, r.completion_tokens,
                r.service_ms, r.queue_ms, keys.get(r.key, users[r.user]), r.status)
        for r in requests
    ]
