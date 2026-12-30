import math
import random
import unittest

from quota_replay.engine import OK, REJECTED, TIMEOUT, replay
from quota_replay.logs import Request
from quota_replay.policy import PolicyError, parse


def req(at, user="a", model="m", group="g", run=1000, out=0, prompt=0):
    return Request(at, user, group, model, prompt, out, run, key=user)


def policy(slots=None, retries=0, **kw):
    limits = kw.pop("limits", [])
    data = {"clients": {"retries": retries, "backoff_s": 1}, "policy": [{"name": "p", "limit": limits, **kw}]}
    if slots:
        data["capacity"] = {"slots": {"*": slots}}
    return parse(data)[0]


def run(reqs, pol):
    return replay(reqs, pol).outcomes


def statuses(outcomes):
    return "".join({OK: "o", REJECTED: "r", TIMEOUT: "t"}[o.status] for o in outcomes)


class Queueing(unittest.TestCase):
    def test_no_rules_means_no_waiting(self):
        self.assertEqual([o.wait_ms for o in run([req(0)] * 5, policy())], [0] * 5)

    def test_one_slot_serves_in_order(self):
        out = run([req(0), req(100, "b"), req(200, "c")], policy(slots=1))
        self.assertEqual([o.wait_ms for o in out], [0, 900, 1800])

    def test_slot_freed_and_wanted_at_the_same_instant(self):
        self.assertEqual([o.wait_ms for o in run([req(0), req(1000)], policy(slots=1))], [0, 0])

    def test_round_robin_lets_a_small_user_past_a_big_one(self):
        reqs = [req(0, "big") for _ in range(5)] + [req(10, "small")]
        self.assertEqual(run(reqs, policy(slots=1))[5].wait_ms, 4990)
        self.assertEqual(run(reqs, policy(slots=1, scheduler="round_robin"))[5].wait_ms, 990)

    def test_weights_split_service_in_proportion(self):
        reqs = [req(0, "f", group="faculty", out=100) for _ in range(400)]
        reqs += [req(0, "s", group="student", out=100) for _ in range(400)]
        out = run(reqs, policy(slots=1, scheduler="weighted", weights={"faculty": 3, "student": 1}))
        early = [r.user for r, o in zip(reqs, out) if o.wait_ms < 200_000]
        self.assertAlmostEqual(early.count("f") / len(early), 0.75, delta=0.02)

    def test_timeout(self):
        out = run([req(0, run=5000), req(0, "b"), req(4000, "c")], policy(slots=1, max_wait_s=2))
        self.assertEqual(statuses(out), "oto")
        self.assertEqual((out[1].wait_ms, out[1].reason, out[2].wait_ms), (2000, "queue timeout", 1000))

    def test_full_queue_refuses(self):
        self.assertEqual(statuses(run([req(0, u) for u in "abc"], policy(slots=1, max_queue=1))), "oor")

    def test_wait_matches_queueing_theory(self):
        """Random arrivals and run times on c slots: the mean wait has a known
        formula (Erlang C), derived without any simulation."""
        rng = random.Random(1)
        c, load, mean_run = 4, 0.8, 1000
        t, reqs = 0.0, []
        for i in range(300_000):
            t += rng.expovariate(c * load / mean_run)
            reqs.append(req(round(t), str(i), run=round(rng.expovariate(1 / mean_run))))
        got = sum(o.wait_ms for o in run(reqs, policy(slots=c))) / len(reqs)
        a = c * load
        top = a**c / math.factorial(c) / (1 - load)
        queued = top / (sum(a**k / math.factorial(k) for k in range(c)) + top)
        self.assertAlmostEqual(got / (queued * mean_run / (c - a)), 1, delta=0.05)


class Limits(unittest.TestCase):
    def limit(self, **kw):
        return {"name": "L", "type": "tokens", "count": "output", "limit": 100, **kw}

    def test_concurrency_counts_queued_and_running(self):
        lim = {"name": "L", "type": "concurrency", "limit": 2}
        reqs = [req(0), req(0), req(0), req(1000), req(0, "b")]
        self.assertEqual(statuses(run(sorted(reqs, key=lambda r: r.arrival_ms), policy(limits=[lim]))), "ooroo")
        self.assertEqual(statuses(run([req(0)] * 3, policy(slots=1, limits=[lim]))), "oor")

    def test_concurrency_wait(self):
        lim = {"name": "L", "type": "concurrency", "limit": 1, "on_exceed": "wait"}
        out = run([req(0), req(0), req(0, "b")], policy(limits=[lim]))
        self.assertEqual([o.wait_ms for o in out], [0, 1000, 0])

    def test_user_wide_wait_is_released_by_another_model(self):
        lim = {"name": "L", "type": "concurrency", "limit": 1, "on_exceed": "wait"}
        out = run([req(0, model="x"), req(0, model="y")], policy(limits=[lim]))
        self.assertEqual([o.wait_ms for o in out], [0, 1000])

    def test_fixed_window_starts_with_first_request(self):
        lim = {"name": "L", "type": "requests", "limit": 2}
        times = [50_000, 60_000, 109_999, 110_000]
        self.assertEqual(statuses(run([req(t) for t in times], policy(limits=[lim]))), "ooro")

    def test_sliding_window(self):
        lim = {"name": "L", "type": "requests", "limit": 2, "algorithm": "sliding"}
        times = [0, 50_000, 59_999, 60_000, 60_001]
        self.assertEqual(statuses(run([req(t) for t in times], policy(limits=[lim]))), "ooror")

    def test_bucket_burst_and_refill(self):
        lim = {"name": "L", "type": "requests", "limit": 60, "algorithm": "bucket", "burst": 3}
        times = [0, 0, 0, 0, 999, 1000, 1000]
        self.assertEqual(statuses(run([req(t) for t in times], policy(limits=[lim]))), "ooorror")

    def test_counting_on_finish_lets_a_burst_through(self):
        reqs = [req(0, out=100), req(10, out=100), req(2000, out=1)]
        self.assertEqual(statuses(run(reqs, policy(limits=[self.limit()]))), "oor")

    def test_reservation_blocks_the_burst_and_is_refunded(self):
        lim = self.limit(charge="reserve", reserve_output_tokens=60)
        reqs = [req(0, out=10), req(10, out=10), req(2000, out=10)]
        self.assertEqual(statuses(run(reqs, policy(limits=[lim]))), "oro")

    def test_reservation_larger_than_the_limit_never_runs(self):
        lim = self.limit(charge="reserve", reserve_output_tokens=101, on_exceed="wait")
        self.assertEqual(statuses(run([req(0)], policy(limits=[lim]))), "r")

    def test_waiting_for_tokens(self):
        for algorithm, expected in [("fixed", 59_000), ("sliding", 59_000), ("bucket", 59_001)]:
            lim = self.limit(algorithm=algorithm, on_exceed="wait")
            # Finishes at 1000 having used 200 of 100, so the bucket is 100 below empty.
            out = run([req(0, out=200), req(2000)], policy(limits=[lim]))
            self.assertEqual(out[1].wait_ms, expected, algorithm)

    def test_refused_request_charges_nothing(self):
        a = {"name": "A", "type": "requests", "limit": 2}
        b = {"name": "B", "type": "requests", "limit": 1, "per": ["user", "model"]}
        reqs = [req(0, model="x"), req(1, model="x"), req(2, model="y")]
        self.assertEqual(statuses(run(reqs, policy(limits=[a, b]))), "oro")

    def test_per_group_and_zero(self):
        lim = {"name": "L", "type": "requests", "limit": 1, "per_group": {"faculty": 2, "staff": 0}}
        for group, want in [("student", "orr"), ("faculty", "oor"), ("staff", "ooo")]:
            self.assertEqual(statuses(run([req(0, group=group)] * 3, policy(limits=[lim]))), want)

    def test_retry_backs_off_and_waits_from_first_try(self):
        lim = {"name": "L", "type": "concurrency", "limit": 1}
        out = run([req(0, run=2500), req(0)], policy(retries=2, limits=[lim]))
        self.assertEqual((out[1].status, out[1].wait_ms, out[1].attempts), (OK, 3000, 3))
        out = run([req(0, run=9000), req(0)], policy(retries=2, limits=[lim]))
        self.assertEqual((out[1].status, out[1].attempts, out[1].reason), (REJECTED, 3, "L"))


class RandomTraffic(unittest.TestCase):
    """Check outcomes on random traffic with code that shares nothing with the engine."""

    def traffic(self, seed):
        rng = random.Random(seed)
        reqs = [req(rng.randrange(400_000), rng.choice("abc"), rng.choice("xy"), run=rng.randrange(1, 20_000),
                    out=rng.randrange(200)) for _ in range(400)]
        return sorted(reqs, key=lambda r: r.arrival_ms)

    def test_slots_and_waiting_limits_are_never_exceeded(self):
        for seed in range(12):
            for scheduler in ("fifo", "round_robin", "weighted"):
                reqs = self.traffic(seed)
                pol = policy(slots=5, scheduler=scheduler, limits=[
                    {"name": "C", "type": "concurrency", "limit": 2, "on_exceed": "wait", "per": ["user"]},
                    {"name": "R", "type": "requests", "limit": 9, "on_exceed": "wait", "algorithm": "sliding"}])
                out = run(reqs, pol)
                self.assertEqual({o.status for o in out}, {OK})
                spans = [(o.start, o.start + r.service_ms, r) for r, o in zip(reqs, out)]
                for start, _, r in spans:
                    now = [s for s in spans if s[0] <= start < s[1]]
                    self.assertLessEqual(sum(s[2].model == r.model for s in now), 5)
                    self.assertLessEqual(sum(s[2].user == r.user for s in now), 2)
                    recent = [s for s in spans if start - 60_000 < s[0] <= start and s[2].user == r.user]
                    self.assertLessEqual(len(recent), 9)

    def test_sliding_token_refusals_match_a_recount(self):
        for seed in range(12):
            reqs = self.traffic(seed)
            lim = {"name": "T", "type": "tokens", "count": "output", "limit": 500, "algorithm": "sliding"}
            out = run(reqs, policy(limits=[lim]))
            self.assertIn(REJECTED, {o.status for o in out})
            for r, o in zip(reqs, out):
                used = sum(p.completion_tokens for p, q in zip(reqs, out)
                           if q.status == OK and p.user == r.user
                           and r.arrival_ms - 60_000 < q.start + p.service_ms <= r.arrival_ms)
                self.assertEqual(o.status == OK, used < 500)

    def test_every_request_gets_exactly_one_outcome(self):
        lim = [{"name": "C", "type": "concurrency", "limit": 3},
               {"name": "B", "type": "tokens", "limit": 900, "algorithm": "bucket", "charge": "reserve",
                "reserve_output_tokens": 100, "on_exceed": "wait"}]
        for seed in range(12):
            result = replay(self.traffic(seed), policy(slots=2, retries=2, max_wait_s=30, limits=lim))
            self.assertNotIn(None, result.outcomes)


class PolicyFiles(unittest.TestCase):
    def bad(self, text, **limit):
        with self.assertRaisesRegex(PolicyError, text):
            policy(limits=[{"name": "L", "type": "tokens", "limit": 1, **limit}])

    def test_mistakes_are_named(self):
        self.bad("unknown setting 'windows_s'", windows_s=1)
        self.bad("type must be one of", type="token")
        self.bad("whole number", limit=-1)
        self.bad("needs reserve_output_tokens", charge="reserve")
        self.bad("burst only applies", burst=5)
        self.bad("per must be a list", per="user")
        self.bad("different rate per group", per=["model"], algorithm="bucket", per_group={"a": 1})


if __name__ == "__main__":
    unittest.main()
