"""Discrete-event replay of one log under one policy.

What happens to each request:

1. It arrives at the time in the log. Every limit with on_exceed = "reject" is
   checked. If any is full the attempt is refused and nothing is charged; the
   client retries if [clients] says so.
2. Otherwise it joins the queue of its model. It starts when the model has a
   free slot, every on_exceed = "wait" limit has room, and the scheduler picks
   it. Within one user, requests to one model start in arrival order.
3. It runs for as long as it did in the log, then frees its slot.

The arrival times and running times never react to the policy. That is the
main simplification; docs/method.md spells out what it means.
"""

from __future__ import annotations

import heapq
from collections import defaultdict, deque
from dataclasses import dataclass, field

from .limits import COUNTERS
from .logs import Request
from .policy import Limit, Policy

OK, REJECTED, TIMEOUT = "ok", "rejected", "timeout"

# At equal times: finish first, so a slot freed at T can be used at T.
_FINISH, _TIMEOUT, _WAKE, _ARRIVE = range(4)


@dataclass
class Outcome:
    status: str
    wait_ms: int = 0  # first arrival -> start (or -> giving up)
    attempts: int = 1
    reason: str = ""  # which limit stopped it last
    start: int | None = None


@dataclass
class ModelUse:
    slots: int | None
    peak: int = 0
    busy_ms: int = 0


@dataclass
class Replay:
    policy: Policy
    outcomes: list[Outcome]
    refusals: dict[tuple[str, str], int]  # (limit name, group) -> refused attempts
    models: dict[str, ModelUse]
    span_ms: int


class _Job:
    __slots__ = ("i", "req", "attempt", "seq", "reject", "wait", "handles", "tag", "state")

    def __init__(self, i: int, req: Request):
        self.i, self.req = i, req
        self.attempt = 1
        self.seq = 0
        self.reject = self.wait = ()
        self.handles: list = []
        self.tag = 0.0
        self.state = "new"


@dataclass
class _Pool:
    """One model: its slots and its per-user queues."""

    slots: int | None
    queues: dict[str, deque] = field(default_factory=dict)
    waiting: int = 0
    running: int = 0
    turn: dict[str, int] = field(default_factory=dict)  # round robin: when last served
    finish_tag: dict[str, float] = field(default_factory=dict)  # weighted
    virtual: float = 0.0
    turns: int = 0
    wake_at: int | None = None

    def free(self) -> bool:
        return self.slots is None or self.running < self.slots


def _need(limit: Limit, req: Request) -> int | None:
    """Tokens or requests to charge at admission; None = after the fact."""
    if limit.type == "requests":
        return 1
    if limit.charge == "on_finish":
        return None
    prompt = req.prompt_tokens if limit.count != "output" else 0
    return prompt + (limit.reserve_output_tokens if limit.count != "input" else 0)


def _actual(limit: Limit, req: Request) -> int:
    return {
        "input": req.prompt_tokens,
        "output": req.completion_tokens,
        "total": req.prompt_tokens + req.completion_tokens,
    }[limit.count]


class Simulator:
    def __init__(self, requests: list[Request], policy: Policy):
        self.requests, self.policy = requests, policy
        self.events: list = []
        self.n = 0
        self.outcomes: list[Outcome | None] = [None] * len(requests)
        self.refusals: dict[tuple[str, str], int] = defaultdict(int)
        self.active: dict[tuple, int] = defaultdict(int)  # concurrency counts
        self.counters: dict[tuple, object] = {}
        self.pools: dict[str, _Pool] = {}
        self.use: dict[str, ModelUse] = {}
        self.limits_cache: dict[tuple[str, str], tuple] = {}
        self.has_wait_limits = any(l.on_exceed == "wait" for l in policy.limits)

    # -- limits ---------------------------------------------------------
    def _limits(self, req: Request) -> tuple:
        key = (req.group, req.model)
        if key not in self.limits_cache:
            mine = [l for l in self.policy.limits if l.applies(*key)]
            self.limits_cache[key] = (
                tuple(l for l in mine if l.on_exceed == "reject"),
                tuple(l for l in mine if l.on_exceed == "wait"),
            )
        return self.limits_cache[key]

    @staticmethod
    def _key(limit: Limit, req: Request) -> tuple:
        return (limit.name, *(getattr(req, s) for s in limit.per))

    def _counter(self, limit: Limit, req: Request):
        # Members of different groups can share a counter (per = ["model"]) and
        # still have different per_group values, so the value is set on use.
        key = self._key(limit, req)
        value = limit.value_for(req.group)
        counter = self.counters.get(key)
        if counter is None:
            counter = self.counters[key] = COUNTERS[limit.algorithm](value, limit.window_ms, limit.burst)
        elif limit.per_group and limit.algorithm != "bucket":
            counter.limit = value
        return counter

    def _has_room(self, limit: Limit, req: Request, now: int) -> bool:
        if limit.type == "concurrency":
            return self.active[self._key(limit, req)] < limit.value_for(req.group)
        return self._counter(limit, req).has_room(now, _need(limit, req))

    @staticmethod
    def _never_fits(limit: Limit, req: Request) -> bool:
        if limit.type == "concurrency":
            return False
        return (_need(limit, req) or 0) > (limit.burst or limit.value_for(req.group))

    def _charge(self, job: _Job, limits: tuple, now: int) -> None:
        for limit in limits:
            if limit.type == "concurrency":
                self.active[self._key(limit, job.req)] += 1
                continue
            need = _need(limit, job.req)
            if need is not None:
                counter = self._counter(limit, job.req)
                job.handles.append((limit, counter, counter.add(now, need), need))

    def _settle(self, job: _Job, now: int, served: bool) -> None:
        """Release concurrency and correct token charges to what was used."""
        held = job.reject + job.wait if served else job.reject
        for limit in held:
            if limit.type == "concurrency":
                self.active[self._key(limit, job.req)] -= 1
            elif limit.type == "tokens" and limit.charge == "on_finish" and served:
                self._counter(limit, job.req).add(now, _actual(limit, job.req))
        for limit, counter, handle, need in job.handles:
            if limit.type == "tokens":
                counter.adjust(handle, now, (_actual(limit, job.req) if served else 0) - need)
        job.handles = []

    # -- events ---------------------------------------------------------
    def _push(self, when: int, kind: int, payload) -> None:
        self.n += 1
        heapq.heappush(self.events, (when, kind, self.n, payload))

    def run(self) -> Replay:
        for i, req in enumerate(self.requests):
            self._push(req.arrival_ms, _ARRIVE, _Job(i, req))
        while self.events:
            now, kind, _, item = heapq.heappop(self.events)
            if kind == _ARRIVE:
                self._arrive(item, now)
            elif kind == _FINISH:
                self._finish(item, now)
            elif kind == _WAKE:
                pool = self.pools[item]
                if pool.wake_at == now:
                    pool.wake_at = None
                self._dispatch(item, now)
            elif item[0].state == "queued" and item[0].attempt == item[1]:
                self._expire(item[0], now)
        reqs = self.requests
        first = min((r.arrival_ms for r in reqs), default=0)
        last = max((r.arrival_ms + r.service_ms for r in reqs), default=0)
        return Replay(self.policy, self.outcomes, dict(self.refusals), self.use, max(1, last - first))

    def _pool(self, model: str) -> _Pool:
        if model not in self.pools:
            slots = self.policy.slots_for(model)
            self.pools[model] = _Pool(slots)
            self.use[model] = ModelUse(slots)
        return self.pools[model]

    def _arrive(self, job: _Job, now: int) -> None:
        req = job.req
        pool = self._pool(req.model)
        job.reject, job.wait = self._limits(req)
        blocked = next((l.name for l in job.reject if not self._has_room(l, req, now)), None)
        if blocked is None:
            blocked = next((l.name for l in job.wait if self._never_fits(l, req)), None)
        if blocked is None and self.policy.max_queue is not None:
            if pool.waiting >= self.policy.max_queue and not pool.free():
                blocked = "queue full"
        if blocked is not None:
            self._refuse(job, now, blocked, REJECTED)
            return
        self._charge(job, job.reject, now)
        self.n += 1
        job.seq, job.state = self.n, "queued"
        queue = pool.queues.get(req.user)
        if queue is None:
            queue = pool.queues[req.user] = deque()
        queue.append(job)
        if len(queue) == 1:
            self._tag(pool, job)
        pool.waiting += 1
        self._dispatch(req.model, now)
        if job.state == "queued" and self.policy.max_wait_ms is not None:
            self._push(now + self.policy.max_wait_ms, _TIMEOUT, (job, job.attempt))

    def _refuse(self, job: _Job, now: int, reason: str, status: str) -> None:
        self.refusals[reason, job.req.group] += 1
        if job.attempt <= self.policy.retries:
            delay = min(self.policy.backoff_ms * 2 ** (job.attempt - 1), self.policy.max_backoff_ms)
            job.attempt += 1
            job.state = "backoff"
            self._push(now + delay, _ARRIVE, job)
            return
        job.state = "failed"
        self.outcomes[job.i] = Outcome(status, now - job.req.arrival_ms, job.attempt, reason)

    def _expire(self, job: _Job, now: int) -> None:
        pool = self.pools[job.req.model]
        queue = pool.queues[job.req.user]
        was_head = queue[0] is job
        queue.remove(job)
        pool.waiting -= 1
        if not queue:
            del pool.queues[job.req.user]
        elif was_head:
            self._tag(pool, queue[0])
        self._settle(job, now, served=False)
        self._refuse(job, now, "queue timeout", TIMEOUT)
        self._dispatch(job.req.model, now)

    def _finish(self, job: _Job, now: int) -> None:
        self.pools[job.req.model].running -= 1
        self._settle(job, now, served=True)
        if self.has_wait_limits:  # a user-wide limit may unblock another model
            for model, pool in self.pools.items():
                if pool.waiting:
                    self._dispatch(model, now)
        else:
            self._dispatch(job.req.model, now)

    # -- scheduling -----------------------------------------------------
    def _tag(self, pool: _Pool, job: _Job) -> None:
        """Start tag for weighted sharing (start-time fair queueing)."""
        job.tag = max(pool.virtual, pool.finish_tag.get(job.req.user, 0.0))

    def _rank(self, pool: _Pool, job: _Job):
        if self.policy.scheduler == "round_robin":
            return (pool.turn.get(job.req.user, 0), job.seq)
        if self.policy.scheduler == "weighted":
            return (job.tag, job.seq)
        return (job.seq,)

    def _dispatch(self, model: str, now: int) -> None:
        pool = self.pools[model]
        while pool.waiting and pool.free():
            heads = (q[0] for q in pool.queues.values())
            if self.has_wait_limits:
                ready = []
                for job in heads:
                    full = [l for l in job.wait if not self._has_room(l, job.req, now)]
                    if not full:
                        ready.append(job)
                    elif all(l.type != "concurrency" for l in full):
                        when = max(
                            self._counter(l, job.req).next_free(now, _need(l, job.req)) for l in full
                        )
                        when = max(when, now + 1)
                        if pool.wake_at is None or when < pool.wake_at:
                            pool.wake_at = when
                            self._push(when, _WAKE, model)
                if not ready:
                    return
                heads = ready
            self._start(pool, min(heads, key=lambda j: self._rank(pool, j)), now)

    def _start(self, pool: _Pool, job: _Job, now: int) -> None:
        req = job.req
        queue = pool.queues[req.user]
        queue.popleft()
        pool.waiting -= 1
        pool.running += 1
        pool.turns += 1
        pool.turn[req.user] = pool.turns
        if self.policy.scheduler == "weighted":
            weight = self.policy.weights.get(req.group, 1)
            pool.virtual = job.tag
            pool.finish_tag[req.user] = job.tag + max(1, req.prompt_tokens + req.completion_tokens) / weight
        if queue:
            self._tag(pool, queue[0])
        else:
            del pool.queues[req.user]
        self._charge(job, job.wait, now)
        job.state = "running"
        use = self.use[req.model]
        use.peak = max(use.peak, pool.running)
        use.busy_ms += req.service_ms
        self.outcomes[job.i] = Outcome(OK, now - req.arrival_ms, job.attempt, "", now)
        self._push(now + req.service_ms, _FINISH, job)


def replay(requests: list[Request], policy: Policy) -> Replay:
    return Simulator(requests, policy).run()
