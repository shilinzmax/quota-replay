"""Policy files: parsing and validation.

A policy file is TOML with an optional [capacity] table, an optional [clients]
table and one or more [[policy]] tables. See docs/policies.md.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from fnmatch import fnmatchcase
from pathlib import Path

try:
    import tomllib
except ModuleNotFoundError:  # before Python 3.11
    import tomli as tomllib

SCOPES = ("user", "key", "group", "model")
TYPES = ("concurrency", "requests", "tokens")
SCHEDULERS = ("fifo", "round_robin", "weighted")


class PolicyError(ValueError):
    """The policy file is wrong; the message says where."""


@dataclass(frozen=True)
class Limit:
    name: str
    type: str
    limit: int = 0  # 0 = no limit
    per: tuple[str, ...] = ("user",)
    per_group: dict[str, int] = field(default_factory=dict)
    groups: tuple[str, ...] = ("*",)
    models: tuple[str, ...] = ("*",)
    on_exceed: str = "reject"
    window_ms: int = 60_000
    algorithm: str = "fixed"
    burst: int | None = None
    count: str = "total"
    charge: str = "on_finish"
    reserve_output_tokens: int = 0

    def value_for(self, group: str) -> int:
        return self.per_group.get(group, self.limit)

    def applies(self, group: str, model: str) -> bool:
        return (
            self.value_for(group) > 0
            and any(fnmatchcase(group, p) for p in self.groups)
            and any(fnmatchcase(model, p) for p in self.models)
        )


@dataclass(frozen=True)
class Policy:
    name: str
    limits: tuple[Limit, ...] = ()
    scheduler: str = "fifo"
    weights: dict[str, float] = field(default_factory=dict)
    slots: dict[str, int] = field(default_factory=dict)
    max_wait_ms: int | None = None
    max_queue: int | None = None
    retries: int = 0
    backoff_ms: int = 2000
    max_backoff_ms: int = 60_000
    description: str = ""

    def slots_for(self, model: str) -> int | None:
        """Parallel requests the model can serve; None = not modelled."""
        if model in self.slots:
            return self.slots[model]
        for pattern, n in self.slots.items():
            if fnmatchcase(model, pattern):
                return n
        return None


def _check_keys(table: dict, allowed: set[str], where: str) -> None:
    unknown = sorted(set(table) - allowed)
    if unknown:
        raise PolicyError(
            f"{where}: unknown setting {', '.join(map(repr, unknown))}. Allowed: {', '.join(sorted(allowed))}"
        )


def _int(table: dict, key: str, where: str, default=None, minimum=0):
    value = table.get(key, default)
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
        raise PolicyError(f"{where}: {key} must be a whole number of at least {minimum}, got {value!r}")
    return value


def _ms(table: dict, key: str, where: str, default=None, minimum=0.0):
    value = table.get(key, default)
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not minimum <= value < float("inf"):
        raise PolicyError(f"{where}: {key} must be a number of seconds, got {value!r}")
    return round(value * 1000)


def _choice(table: dict, key: str, where: str, options, default):
    value = table.get(key, default)
    if value not in options:
        raise PolicyError(f"{where}: {key} must be one of {', '.join(options)}, got {value!r}")
    return value


def _names(table: dict, key: str, where: str, default):
    value = table.get(key, default)
    if not isinstance(value, (list, tuple)) or not value or not all(isinstance(v, str) for v in value):
        raise PolicyError(f"{where}: {key} must be a non-empty list of names")
    return tuple(value)


def _table(table: dict, key: str, where: str) -> dict:
    value = table.get(key, {})
    if not isinstance(value, dict):
        raise PolicyError(f"{where}: {key} must be a table like {{ student = 1 }}")
    return value


def _slots(table: dict, where: str) -> dict[str, int]:
    raw = _table(table, "slots", where)
    return {name: _int(raw, name, f"{where}, slots", minimum=1) for name in raw}


LIMIT_KEYS = {
    "name", "type", "limit", "per", "per_group", "groups", "models", "on_exceed",
    "window_s", "algorithm", "burst", "count", "charge", "reserve_output_tokens",
}
WINDOW_KEYS = {"window_s", "algorithm", "burst"}
TOKEN_KEYS = {"count", "charge", "reserve_output_tokens"}


def _limit(raw: dict, where: str) -> Limit:
    if "name" not in raw or "type" not in raw:
        raise PolicyError(f"{where}: every limit needs a name and a type")
    name = str(raw["name"])
    where = f"{where}, limit {name!r}"
    kind = _choice(raw, "type", where, TYPES, None)
    allowed = set(LIMIT_KEYS)
    if kind == "concurrency":
        allowed -= WINDOW_KEYS
    if kind != "tokens":
        allowed -= TOKEN_KEYS
    _check_keys(raw, allowed, where)
    per = raw.get("per", ["user"])
    if not isinstance(per, list) or any(p not in SCOPES for p in per):
        raise PolicyError(f"{where}: per must be a list drawn from {', '.join(SCOPES)}; [] means one shared limit")
    per_group = _table(raw, "per_group", where)
    per_group = {g: _int(per_group, g, f"{where}, per_group") for g in per_group}
    if "limit" not in raw and not per_group:
        raise PolicyError(f"{where}: set limit, per_group or both")
    algorithm = _choice(raw, "algorithm", where, ("fixed", "sliding", "bucket"), "fixed")
    burst = _int(raw, "burst", where, minimum=1)
    if burst is not None and algorithm != "bucket":
        raise PolicyError(f'{where}: burst only applies to algorithm = "bucket"')
    if algorithm == "bucket" and per_group and not {"user", "key", "group"} & set(per):
        raise PolicyError(f"{where}: one bucket shared by all groups cannot refill at a different rate per group")
    charge = _choice(raw, "charge", where, ("on_finish", "reserve"), "on_finish")
    if charge != "reserve" and "reserve_output_tokens" in raw:
        raise PolicyError(f'{where}: reserve_output_tokens only applies to charge = "reserve"')
    count = _choice(raw, "count", where, ("input", "output", "total"), "total")
    if charge == "reserve" and count != "input" and "reserve_output_tokens" not in raw:
        raise PolicyError(f'{where}: charge = "reserve" needs reserve_output_tokens')
    return Limit(
        name=name,
        type=kind,
        limit=_int(raw, "limit", where, 0),
        per=tuple(per),
        per_group=per_group,
        groups=_names(raw, "groups", where, ("*",)),
        models=_names(raw, "models", where, ("*",)),
        on_exceed=_choice(raw, "on_exceed", where, ("reject", "wait"), "reject"),
        window_ms=_ms(raw, "window_s", where, 60, minimum=0.001),
        algorithm=algorithm,
        burst=burst,
        count=count,
        charge=charge,
        reserve_output_tokens=_int(raw, "reserve_output_tokens", where, 0),
    )


def parse(data: dict) -> list[Policy]:
    _check_keys(data, {"capacity", "clients", "policy"}, "policy file")
    capacity = _table(data, "capacity", "policy file")
    _check_keys(capacity, {"slots", "max_wait_s", "max_queue"}, "[capacity]")
    clients = _table(data, "clients", "policy file")
    _check_keys(clients, {"retries", "backoff_s", "max_backoff_s"}, "[clients]")
    raw_policies = data.get("policy")
    if not isinstance(raw_policies, list) or not raw_policies:
        raise PolicyError("policy file: add at least one [[policy]]")

    policies = []
    for i, raw in enumerate(raw_policies, 1):
        if not isinstance(raw.get("name"), str) or not raw["name"].strip():
            raise PolicyError(f"[[policy]] number {i} needs a name")
        where = f"policy {raw['name']!r}"
        _check_keys(
            raw,
            {"name", "description", "limit", "scheduler", "weights", "slots", "max_wait_s", "max_queue"},
            where,
        )
        raw_limits = raw.get("limit", [])
        if not isinstance(raw_limits, list):
            raise PolicyError(f"{where}: write limits as [[policy.limit]]")
        limits = tuple(_limit(r, where) for r in raw_limits)
        if len({l.name for l in limits}) != len(limits):
            raise PolicyError(f"{where}: two limits have the same name")
        weights = _table(raw, "weights", where)
        for g, w in weights.items():
            if isinstance(w, bool) or not isinstance(w, (int, float)) or w <= 0:
                raise PolicyError(f"{where}: weight for {g!r} must be above 0")
        scheduler = _choice(raw, "scheduler", where, SCHEDULERS, "fifo")
        if weights and scheduler != "weighted":
            raise PolicyError(f'{where}: weights only apply to scheduler = "weighted"')
        policies.append(
            Policy(
                name=raw["name"],
                description=str(raw.get("description", "")),
                limits=limits,
                scheduler=scheduler,
                weights=weights,
                slots={**_slots(capacity, "[capacity]"), **_slots(raw, where)},
                max_wait_ms=_ms(raw, "max_wait_s", where, capacity.get("max_wait_s")),
                max_queue=_int(raw, "max_queue", where, capacity.get("max_queue")),
                retries=_int(clients, "retries", "[clients]", 0),
                backoff_ms=_ms(clients, "backoff_s", "[clients]", 2, minimum=0.001),
                max_backoff_ms=_ms(clients, "max_backoff_s", "[clients]", 60, minimum=0.001),
            )
        )
    if len({p.name for p in policies}) != len(policies):
        raise PolicyError("two policies have the same name")
    return policies


def load(path: str | Path) -> list[Policy]:
    try:
        with open(path, "rb") as f:
            return parse(tomllib.load(f))
    except tomllib.TOMLDecodeError as e:
        raise PolicyError(f"{path} is not valid TOML: {e}") from e
