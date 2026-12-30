"""How many output tokens to set aside for a batch before its length is known.

A gateway that reserves tokens has to pick an amount. Too much ties up quota;
too little means asking for more when the batch settles (a "top-up"). This
module learns five rules on the first part of a log and scores them on the
last part.

For a batch of B requests with predicted total P, the error-based rules hold

    max(0, ceil(P + q))

and differ only in the margin q, a high quantile of past prediction errors:

    individual   B times the quantile of single-request errors
    shuffled     quantile of error sums over random groups of B requests
                 (median margin of 30 shuffles)
    ordered      quantile of error sums over groups of B consecutive requests

Two rules do not use the per-request predictor:

    fixed        quantile of past batch totals, the same amount every time
    direct       a model that predicts a high quantile of the batch total
"""

from __future__ import annotations

import math
from bisect import bisect_left
from dataclasses import dataclass

from .logs import Log, LogError

RULES = ("fixed", "individual", "shuffled", "ordered", "direct")
SHUFFLE_SEEDS = range(42, 72)
HISTORY = 16  # requests behind the "recent input length" feature
MIN_BATCHES = 20  # in calibration and in test; fewer says nothing about a 95% target


def quantile(values, target: float) -> float:
    """The value at ascending rank ceil(n * target)."""
    ordered = sorted(values)
    # The small step back keeps 0.95 * 2560 from landing on 2432.0000000000005.
    rank = math.ceil(len(ordered) * target - 1e-9)
    return float(ordered[min(len(ordered), max(1, rank)) - 1])


def threshold(actual: int, predicted: float) -> float:
    """The largest margin that still leaves this batch short.

    A batch needs a top-up exactly when margin <= threshold. Between two
    margins, only batches whose threshold lies in between change their result.
    """
    return actual - 1 - predicted if actual > 0 else -math.inf


def changed(thresholds: list[float], a: float, b: float) -> int:
    """Batches whose top-up decision differs between margins a and b.

    `thresholds` must be sorted.
    """
    low, high = min(a, b), max(a, b)
    return bisect_left(thresholds, high) - bisect_left(thresholds, low)


@dataclass
class Split:
    """Row numbers: [0, train) trains, [train, calibrate) calibrates, the rest tests."""

    train: int
    calibrate: int
    end: int


def split(n: int, batch: int, train: float = 0.6, calibrate: float = 0.2) -> Split:
    a = int(n * train) // batch * batch
    b = a + int(n * calibrate) // batch * batch
    return Split(a, b, b + (n - b) // batch * batch)


def _numeric():
    try:
        import numpy
        from sklearn.ensemble import HistGradientBoostingRegressor
    except ImportError as e:
        raise LogError(
            "`reserve` needs scikit-learn. Install it with: pip install '.[reserve]' (from the quota-replay folder)"
        ) from e
    return numpy, HistGradientBoostingRegressor


def request_features(np, seconds, prompts):
    """What a gateway knows when a request arrives. Never uses output lengths."""
    n = len(prompts)
    gap = np.diff(seconds, prepend=seconds[:1])
    total = np.concatenate([[0.0], np.cumsum(prompts)])
    i = np.arange(n)
    first = np.maximum(0, i - HISTORY)
    recent = (total[i] - total[first]) / np.maximum(1, i - first)
    return np.column_stack([np.log1p(prompts), np.log1p(gap), np.log1p(recent)])


def batch_features(np, seconds, prompts, batch: int):
    p, s = prompts.reshape(-1, batch), seconds.reshape(-1, batch)
    return np.column_stack([p.mean(1), p.max(1), p.std(1), s[:, -1] - s[:, 0]])


def evaluate(seconds, prompts, outputs, batch: int = 16, target: float = 0.95, max_top_ups: float | None = None) -> dict:
    """Score every rule on the last fifth of the requests.

    The inputs are equal-length sequences in arrival order. A rule passes when
    at most `max_top_ups` (default 1 - target) of the test batches need more.
    """
    np, Trees = _numeric()
    seconds, prompts = np.asarray(seconds, float), np.asarray(prompts, float)
    outputs = np.asarray(outputs, float)
    cut = split(len(outputs), batch)
    if min(cut.calibrate - cut.train, cut.end - cut.calibrate) < MIN_BATCHES * batch:
        raise LogError(
            f"{len(outputs):,} requests are too few for batches of {batch}: calibration and test need at least "
            f"{MIN_BATCHES} batches each, so about {MIN_BATCHES * batch * 5 + 5 * batch:,} requests"
        )
    train, cal, test = slice(0, cut.train), slice(cut.train, cut.calibrate), slice(cut.calibrate, cut.end)
    settings = {"max_iter": 80, "max_leaf_nodes": 15, "learning_rate": 0.08, "early_stopping": False,
                "random_state": 42}

    x = request_features(np, seconds, prompts)
    predicted = Trees(**settings).fit(x[train], outputs[train]).predict(x).clip(min=0)
    errors = (outputs - predicted)[cal]

    def sums(values):
        return values.reshape(-1, batch).sum(1)

    margins = {
        "individual": batch * quantile(errors, target),
        "ordered": quantile(sums(errors), target),
    }
    shuffles = sorted(
        quantile(sums(np.random.default_rng(seed).permutation(errors)), target) for seed in SHUFFLE_SEEDS
    )
    middle = len(shuffles) // 2
    margins["shuffled"] = (shuffles[middle - 1] + shuffles[middle]) / 2

    actual, base = sums(outputs[test]), sums(predicted[test])
    holds = {rule: base + q for rule, q in margins.items()}
    fixed = quantile(sums(outputs[cal]), target)
    holds["fixed"] = np.full(len(actual), fixed)

    def batches(part):
        return batch_features(np, seconds[part], prompts[part], batch)

    model = Trees(loss="quantile", quantile=target, **settings).fit(batches(train), sums(outputs[train]))
    correction = quantile(sums(outputs[cal]) - model.predict(batches(cal)), target)
    holds["direct"] = model.predict(batches(test)) + correction

    n = len(actual)
    allowed = max_top_ups if max_top_ups is not None else 1 - target
    most = math.floor(n * allowed + 1e-9)
    rows = {}
    for rule in RULES:
        spare = np.maximum(0, np.ceil(holds[rule])) - actual
        short = int((spare < 0).sum())
        rows[rule] = {
            "top_ups": short,
            "top_up_pct": 100 * short / n,
            "passes": short <= most,
            "excess_per_request": float(spare.clip(min=0).sum() / (n * batch)),
            "gap_per_batch": float((-spare).clip(min=0).sum() / n),
            "mean_hold": float(np.maximum(0, np.ceil(holds[rule])).mean()),
        }
    passing = [r for r in RULES if rows[r]["passes"]]
    limits = sorted(threshold(a, p) for a, p in zip(actual.tolist(), base.tolist()))
    return {
        "batch": batch,
        "target": target,
        "requests": {"train": cut.train, "calibrate": cut.calibrate - cut.train, "test": cut.end - cut.calibrate},
        "test_batches": n,
        "most_top_ups_allowed": most,
        "rules": rows,
        "least_excess_that_passes": min(passing, key=lambda r: rows[r]["excess_per_request"]) if passing else None,
        "fixed_hold": math.ceil(fixed),
        "margins": margins,
        "shuffled_margin_range": [shuffles[0], shuffles[-1]],
        "ordered_vs_shuffled_changed": changed(limits, margins["ordered"], margins["shuffled"]),
    }


def from_log(log: Log, batch: int, target: float, max_top_ups: float | None, model: str | None = None) -> dict:
    if batch < 1:
        raise LogError("--batch must be at least 1")
    if not 0.5 <= target < 1:
        raise LogError("--target must be at least 0.5 and below 1")
    if max_top_ups is not None and not 0 <= max_top_ups <= 1:
        raise LogError("--max-top-ups must be between 0 and 1")
    reqs = [r for r in log.requests if model is None or r.model == model]
    if not reqs:
        raise LogError(f"no requests for model {model!r}; the log has {', '.join(sorted({r.model for r in log.requests}))}")
    if not any(r.completion_tokens for r in reqs):
        raise LogError("the log has no output token counts")
    start = reqs[0].arrival_ms
    result = evaluate([(r.arrival_ms - start) / 1000 for r in reqs], [r.prompt_tokens for r in reqs],
                      [r.completion_tokens for r in reqs], batch, target, max_top_ups)
    warnings = list(log.warnings)
    if len({r.model for r in reqs}) > 1:
        warnings.append("Batches mix requests to different models. Use --model to look at one.")
    return {"notes": log.notes, "model": model, "warnings": warnings, **result}
