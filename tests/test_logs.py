import contextlib
import io
import json
import random
import tempfile
import unittest
from importlib import resources
from pathlib import Path

from quota_replay import cli, demo, logs, metrics, policy
from quota_replay.engine import replay


class Files(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)

    def write(self, name, text):
        (self.dir / name).write_text(text, encoding="utf-8")
        return self.dir / name

    def test_native_round_trip(self):
        reqs = demo.make()[:500]
        logs.write(self.dir / "a.csv", reqs, ["SYNTHETIC"])
        log = logs.read(self.dir / "a.csv")
        base = reqs[0].arrival_ms
        self.assertEqual([r.arrival_ms - base for r in reqs], [r.arrival_ms for r in log.requests])
        self.assertEqual([(r.user, r.group, r.completion_tokens, r.service_ms) for r in reqs],
                         [(r.user, r.group, r.completion_tokens, r.service_ms) for r in log.requests])
        self.assertEqual(log.notes, ["SYNTHETIC"])

    def test_litellm_json_and_csv(self):
        row = {"startTime": "2026-12-01T10:00:00Z", "endTime": "2026-12-01T10:00:02.500Z", "user": "u", "api_key": "h",
               "team_id": "lab", "model": "x/y", "model_group": "y", "prompt_tokens": 3, "completion_tokens": 4,
               "messages": "secret"}
        a = self.write("a.json", json.dumps([row]))
        b = self.write("b.jsonl", json.dumps(row) + "\n" + json.dumps({**row, "endTime": None}) + "\n")
        c = self.write("c.csv", ",".join(row) + "\n" + ",".join(str(v) for v in row.values()) + "\n")
        for path in (a, b, c):
            log = logs.read(path)
            r = log.requests[0]
            self.assertEqual((log.format, r.user, r.key, r.group, r.model, r.service_ms, r.completion_tokens),
                             ("litellm", "u", "h", "lab", "y", 2500, 4))
        self.assertEqual(logs.read(b).skipped["no start or end time"], 1)

    def test_mindrouter(self):
        log = logs.read(Path(__file__).parent / "data/mindrouter-sample.csv")
        self.assertEqual((log.format, len(log.requests) + sum(log.skipped.values())), ("mindrouter", 240))
        r = next(r for r in log.requests if r.queue_ms == 13740)
        self.assertEqual((r.user, r.group, r.service_ms, r.completion_tokens), ("6", "students", 22813 - 13740, 245))
        self.assertEqual([r.arrival_ms for r in log.requests], sorted(r.arrival_ms for r in log.requests))

    def test_replay_reproduces_waits_recorded_in_a_log(self):
        """The sample was produced by a separate program: 4 slots per model, first come first served."""
        log = logs.read(Path(__file__).parent / "data/mindrouter-sample.csv")
        rules = policy.parse({"capacity": {"slots": {"*": 4}, "max_wait_s": 15}, "policy": [{"name": "in force"}]})
        summary = metrics.summarize(log, [replay(log.requests, rules[0])])
        for group, recorded in summary["recorded_waits"].items():
            replayed = summary["policies"][0]["groups"][group]
            self.assertGreater(recorded["wait_p95_ms"], 8000)
            self.assertAlmostEqual(replayed["wait_p95_ms"], recorded["wait_p95_ms"], delta=1500)

    def test_mindrouter_export_without_queue_columns(self):
        path = self.write("old.csv", "created_at,user_id,model,status,completion_tokens,total_time_ms\n"
                                     "2026-12-01T00:00:01,8,m,completed,5,900\n2026-12-01T00:00:00,9,m,completed,5,900\n"
                                     "2026-12-01T00:00:00,8,m,failed,0,15000\n")
        log = logs.read(path)
        self.assertEqual([(r.user, r.service_ms, r.queue_ms) for r in log.requests], [("9", 900, None), ("8", 900, None)])
        self.assertTrue(any("no recorded queue time" in w for w in log.warnings))

    def test_time_formats(self):
        want = 1_796_119_202_500  # 2026-12-01 10:00:02.5 UTC
        for text in ("2026-12-01T10:00:02.5Z", "2026-12-01 10:00:02.500", "2026-12-01T10:00:02.500000+00:00",
                     "2026-12-01 10:00:02.5+00", "2026-12-01T04:00:02.500-06:00", "1796119202.5", 1796119202.5):
            self.assertEqual(logs._time_ms(text), want, text)

    def test_burstgpt(self):
        path = self.write("b.csv", "Timestamp,Session ID,Elapsed time,Model,Request tokens,Response tokens,Total tokens,"
                                   "Log Type\n5,s1,43,GPT-4,906,446,1352,Conversation log\n6,,1,GPT-4,1,2,3,API log\n")
        a, b = logs.read(path).requests
        self.assertEqual((a.user, a.group, a.service_ms), ("s1", "conversation", 43_000))
        self.assertEqual((b.user, b.group), ("api", "api"))

    def test_refused_bad_rows_and_groups_file(self):
        path = self.write("a.csv", "arrival,user,service_ms,status\n0,a,5,\n1,b,5,429\n2,b,x,\n3,b,7,\n4,c,nan,\n")
        groups = logs.read_groups(self.write("g.csv", "user,group\na,lab\n"))
        log = logs.read(path, groups)
        self.assertEqual([(r.user, r.group) for r in log.requests], [("a", "lab"), ("b", logs.NO_GROUP)])
        self.assertEqual(dict(log.skipped), {"refused by the platform": 1, "unreadable value": 2})

    def test_unknown_columns_are_explained(self):
        with self.assertRaisesRegex(logs.LogError, "unrecognised columns"):
            logs.read(self.write("a.csv", "x,y\n1,2\n"))

    def test_scrub_hides_identity_and_keeps_results(self):
        reqs = [r for r in demo.make() if r.arrival_ms > 3 * demo.DAY][:5000]
        clean = logs.scrub(reqs, random.Random(3).shuffle)
        self.assertEqual(clean[0].arrival_ms, 0)
        self.assertFalse({r.user for r in reqs} & {r.user for r in clean})
        self.assertEqual(len({r.user for r in reqs}), len({r.user for r in clean}))
        demo_toml = resources.files("quota_replay").joinpath("policies/demo.toml")
        pol = policy.load(demo_toml)[1]
        self.assertEqual([(o.status, o.wait_ms) for o in replay(reqs, pol).outcomes],
                         [(o.status, o.wait_ms) for o in replay(clean, pol).outcomes])

    def test_shipped_policies_load(self):
        for path in resources.files("quota_replay").joinpath("policies").iterdir():
            self.assertTrue(policy.load(path), path)

    def test_command_line(self):
        def call(*args):
            out, err = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                code = cli.main([str(a) for a in args])
            return code, out.getvalue(), err.getvalue()

        code, out, _ = call("demo", "--out", self.dir / "d")
        self.assertEqual(code, 0)
        page = (self.dir / "d/report.html").read_text()
        self.assertIn("SYNTHETIC DATA", page)
        self.assertIn("SYNTHETIC DATA", out)
        self.assertNotIn("http", page)  # self-contained
        log = self.dir / "d/synthetic-log.csv"
        self.assertEqual(call("inspect", log)[0], 0)
        self.assertEqual(call("scrub", log, self.dir / "s.csv")[0], 0)
        self.assertNotIn("student-", (self.dir / "s.csv").read_text())
        self.assertEqual(call("scrub", log, self.dir / "s.csv")[0], 2)  # does not overwrite
        code, _, err = call("compare", log, self.write("bad.toml", "[[policy]]\n"))
        self.assertEqual((code, "needs a name" in err), (2, True))


class Numbers(unittest.TestCase):
    def test_percentile(self):
        self.assertEqual([metrics.percentile(list(range(1, 101)), q) for q in (0.5, 0.95, 1)], [50, 95, 100])
        self.assertIsNone(metrics.percentile([], 0.5))


if __name__ == "__main__":
    unittest.main()
