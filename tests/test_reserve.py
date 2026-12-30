import importlib.util
import math
import random
import unittest

from quota_replay import reserve
from quota_replay.logs import Log, LogError, Request

HAS_SKLEARN = importlib.util.find_spec("sklearn") is not None


def hold(predicted, margin):
    return max(0, math.ceil(predicted + margin))


class Margins(unittest.TestCase):
    def test_quantile_uses_rank_from_above(self):
        values = list(range(2560))
        random.Random(0).shuffle(values)
        self.assertEqual(reserve.quantile(values, 0.95), 2431)  # rank 2432
        self.assertEqual(reserve.quantile(values, 0.99), 2534)  # rank 2535, from 2534.4
        self.assertEqual(reserve.quantile([5], 0.5), 5)

    def test_threshold_is_the_last_margin_that_falls_short(self):
        # Predicted 99.2 and actual 105: a margin of 4.8 holds 104, one token too few.
        t = reserve.threshold(105, 99.2)
        self.assertAlmostEqual(t, 4.8)
        self.assertLess(hold(99.2, 4.8), 105)
        self.assertGreaterEqual(hold(99.2, 4.81), 105)
        self.assertEqual(reserve.threshold(0, 10), -math.inf)

    def test_changed_matches_a_direct_count(self):
        rng = random.Random(4)
        # Quarters are exact in binary, so ties at the threshold are really tested.
        batches = [(rng.randrange(0, 60), rng.randrange(0, 200) / 4) for _ in range(300)]
        limits = sorted(reserve.threshold(y, p) for y, p in batches)
        for _ in range(300):
            a, b = rng.randrange(-80, 80) / 4, rng.randrange(-80, 80) / 4
            direct = sum((y > hold(p, a)) != (y > hold(p, b)) for y, p in batches)
            self.assertEqual(reserve.changed(limits, a, b), direct)

    def test_split_keeps_whole_batches(self):
        cut = reserve.split(204_800, 16)
        self.assertEqual((cut.train, cut.calibrate, cut.end), (122_880, 163_840, 204_800))
        cut = reserve.split(1003, 16)
        self.assertEqual([v % 16 for v in (cut.train, cut.calibrate, cut.end)], [0, 0, 0])
        self.assertLessEqual(cut.end, 1003)


@unittest.skipUnless(HAS_SKLEARN, "scikit-learn is not installed")
class Rules(unittest.TestCase):
    def data(self, n=12_000, seed=1):
        rng = random.Random(seed)
        t, rows = 0.0, []
        for _ in range(n):
            t += rng.expovariate(5)
            prompt = int(rng.lognormvariate(6, 1))
            rows.append((t, prompt, int(rng.lognormvariate(4, 0.6) + prompt * 0.05)))
        return [list(c) for c in zip(*rows)]

    def test_batch_of_one_makes_the_error_rules_equal(self):
        rules = reserve.evaluate(*self.data(), batch=1)["rules"]
        self.assertEqual(rules["individual"], rules["ordered"])
        self.assertEqual(rules["individual"], rules["shuffled"])

    def test_rules_behave_on_stable_traffic(self):
        r = reserve.evaluate(*self.data(40_000), batch=16, target=0.9)
        rules = r["rules"]
        for rule in ("fixed", "ordered", "shuffled", "direct"):
            self.assertAlmostEqual(rules[rule]["top_up_pct"], 10, delta=4)
        self.assertLess(rules["ordered"]["excess_per_request"], rules["individual"]["excess_per_request"] / 2)
        self.assertLess(rules["individual"]["top_up_pct"], 1)
        # A bigger margin can only remove top-ups, so the counts differ by exactly the changed ones.
        self.assertEqual(abs(rules["ordered"]["top_ups"] - rules["shuffled"]["top_ups"]),
                         r["ordered_vs_shuffled_changed"])

    def test_test_outputs_never_influence_a_margin(self):
        seconds, prompts, outputs = self.data()
        a = reserve.evaluate(seconds, prompts, outputs)
        cut = reserve.split(len(outputs), 16)
        b = reserve.evaluate(seconds, prompts, outputs[:cut.calibrate] + [9999] * (len(outputs) - cut.calibrate))
        self.assertEqual((a["margins"], a["fixed_hold"]), (b["margins"], b["fixed_hold"]))
        self.assertEqual(a["rules"]["direct"]["mean_hold"], b["rules"]["direct"]["mean_hold"])

    def test_too_little_data_and_bad_settings_are_explained(self):
        log = Log([Request(i, "u", "g", "m", 1, 1, 1) for i in range(500)], "native")
        for kwargs, text in [({}, "too few"), ({"batch": 0}, "--batch"), ({"target": 1}, "--target"),
                             ({"model": "x"}, "the log has m")]:
            with self.assertRaisesRegex(LogError, text):
                reserve.from_log(log, **{"batch": 16, "target": 0.95, "max_top_ups": None, **kwargs})


if __name__ == "__main__":
    unittest.main()
