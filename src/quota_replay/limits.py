"""Counters behind each kind of limit.

All times are integer milliseconds and all amounts are integers, so a request
that is told to come back at time T is never refused at T by a rounding error.

Every windowed counter has the same small interface:

    has_room(now, need)   may a request that needs `need` go ahead?
    add(now, amount)      charge it; returns a handle for `adjust`
    adjust(handle, now, delta)   correct an earlier charge (reservation -> actual)
    next_free(now, need)  earliest time at which has_room could become true

`need=None` means "charge after the fact": there is room as long as the limit
has not been reached yet, which is how gateways that count tokens on completion
behave.
"""

from __future__ import annotations

from collections import deque


class FixedWindow:
    """A counter that starts with the first charge and resets `window` later.

    This is the common "INCR + EXPIRE" pattern. Windows are not aligned to the
    clock.
    """

    def __init__(self, limit: int, window: int, burst: int | None = None):
        self.limit, self.window = limit, window
        self.start: int | None = None
        self.used = 0

    def _roll(self, now: int) -> None:
        if self.start is not None and now >= self.start + self.window:
            self.start, self.used = None, 0

    def has_room(self, now, need):
        self._roll(now)
        return self.used < self.limit if need is None else self.used + need <= self.limit

    def add(self, now, amount):
        self._roll(now)
        if self.start is None:
            self.start = now
        self.used += amount
        return self.start

    def adjust(self, handle, now, delta):
        self._roll(now)
        if self.start == handle:
            self.used += delta

    def next_free(self, now, need):
        self._roll(now)
        return now if self.start is None else self.start + self.window


class SlidingWindow:
    """Exact rolling window: whatever was charged in the last `window` counts."""

    def __init__(self, limit: int, window: int, burst: int | None = None):
        self.limit, self.window = limit, window
        self.entries: deque[list] = deque()  # [time, amount, live]
        self.used = 0

    def _roll(self, now: int) -> None:
        while self.entries and self.entries[0][0] <= now - self.window:
            entry = self.entries.popleft()
            entry[2] = False
            self.used -= entry[1]

    def has_room(self, now, need):
        self._roll(now)
        return self.used < self.limit if need is None else self.used + need <= self.limit

    def add(self, now, amount):
        self._roll(now)
        entry = [now, amount, True]
        self.entries.append(entry)
        self.used += amount
        return entry

    def adjust(self, handle, now, delta):
        self._roll(now)
        if handle[2]:
            handle[1] += delta
            self.used += delta

    def next_free(self, now, need):
        self._roll(now)
        used = self.used
        for when, amount, _ in self.entries:
            used -= amount
            if used < self.limit if need is None else used + need <= self.limit:
                return when + self.window
        return now + self.window


class TokenBucket:
    """Refills continuously at `limit` per `window`, holding at most `burst`.

    The level is kept in units of 1/window of a token, which keeps the
    arithmetic in integers. It may go negative when the actual amount is only
    known after the fact.
    """

    def __init__(self, limit: int, window: int, burst: int | None = None):
        self.limit, self.window = limit, window
        self.cap = (burst or limit) * window
        self.level = self.cap
        self.at: int | None = None

    def _roll(self, now: int) -> None:
        if self.at is not None and now > self.at:
            self.level = min(self.cap, self.level + (now - self.at) * self.limit)
        self.at = now

    def has_room(self, now, need):
        self._roll(now)
        return self.level > 0 if need is None else self.level >= need * self.window

    def add(self, now, amount):
        self._roll(now)
        self.level -= amount * self.window

    def adjust(self, handle, now, delta):
        self._roll(now)
        self.level = min(self.cap, self.level - delta * self.window)

    def next_free(self, now, need):
        self._roll(now)
        target = 1 if need is None else need * self.window
        missing = target - self.level
        return now if missing <= 0 else now + -(-missing // self.limit)


COUNTERS = {"fixed": FixedWindow, "sliding": SlidingWindow, "bucket": TokenBucket}
