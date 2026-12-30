# quota-replay

**If we changed our quota rules, who would be refused and who would wait longer?**

quota-replay answers that for shared LLM services at universities and research
centers. It takes the usage log you already have, replays it offline under each
set of rules you want to compare, and shows the effect on each user group.

- **Nothing leaves your machine.** No network calls and no API keys.
- **It never needs prompts.** Only times, user, group, model and token counts are read.
- **It says when not to trust it.** If your log records real waiting times, the report puts them next to the replayed ones.

Status: early version. It has been run on synthetic data and on
public traces, not yet on a live service's log.

## Try it

```sh
git clone https://github.com/shilinzmax/quota-replay.git
cd quota-replay
python3 -m venv .venv
.venv/bin/pip install .
.venv/bin/quota-replay demo
```

Python 3.9 or newer is enough. From 3.11 on you can also run it without installing: `PYTHONPATH=src python3 -m quota_replay demo`

This makes up a week of campus traffic (475 users, 46,154 requests), replays it
under four policies and writes `quota-replay-demo/report.html`. Open that file in a browser.

![Top of the demo report: for each user group, the share of requests not served and the share that waited over 10 seconds, under four policies. Synthetic data.](docs/images/demo-report.png)

The same report is in [examples/demo-report-synthetic.html](examples/demo-report-synthetic.html); GitHub
shows its source, so download it to view it. **The data is
synthetic**, so the numbers show what the tool does, not how a real campus
behaves:

| Group | Policy | Not served | Waited over 10 s |
|---|---|---:|---:|
| student | Shared queue, no rules | 0.0% | 2.4% |
| | 10 requests at once per user | 0.0% | 0.0% |
| | 20k output tokens a minute per user | 0.0% | 1.9% |
| | Users take turns | 0.0% | <0.1% |
| research | Shared queue, no rules | 0.0% | 41.5% |
| | 10 requests at once per user | 43.4% | 20.2% |
| | 20k output tokens a minute per user | 9.3% | 36.2% |
| | Users take turns | 0.0% | 40.3% |

In this made-up week, taking turns protects students about as well as a cap on
parallel requests does, without refusing any research work.

## Use your own log

```sh
source .venv/bin/activate                                   # once per terminal
quota-replay inspect usage.csv                              # what is in it?
quota-replay compare usage.csv policies.toml --html report.html
```

These formats are recognised from their columns ([details](docs/log-formats.md)):

| Source | What to pass |
|---|---|
| [MindRouter](https://github.com/ui-insight/MindRouter) | The admin audit export, CSV or JSON |
| [LiteLLM](https://github.com/BerriAI/litellm) | The `LiteLLM_SpendLogs` table, CSV or JSON |
| [BurstGPT](https://github.com/HPMLL/BurstGPT) | The public trace, as downloaded |
| [Azure LLM traces](https://github.com/Azure/AzurePublicDataset) | The 2023 or 2024 CSV, for `reserve` only |
| Anything else | A CSV with `arrival`, `user`, `service_ms` and a few optional columns |

If the log has no groups, add `--groups users.csv` with the columns `user,group`.

Policies are written in TOML. The first one is what the others are compared
with, so make it your current rules:

```toml
[capacity]
slots = { "my-large-model" = 24 }   # parallel requests the model can serve

[[policy]]
name = "Current rules"

[[policy.limit]]
name = "10 at once per model"
type = "concurrency"
per = ["user", "model"]
limit = 10

[[policy]]
name = "Take turns instead"
scheduler = "round_robin"
```

[docs/policies.md](docs/policies.md) lists every setting. `published-examples.toml` in
[src/quota_replay/policies](src/quota_replay/policies) has rules modelled on what three
US services publish.

## How much should a reservation hold?

Some gateways set output tokens aside before a request runs and settle afterwards.
`reserve` compares five ways to choose the amount for a batch of requests, learning on
the first part of your log and scoring on the last part:

```sh
pip install '.[reserve]'       # adds scikit-learn
quota-replay reserve usage.csv --batch 16 --target 0.95
```

It shows how often each rule falls short and how much quota it leaves unused. See
[docs/reserve.md](docs/reserve.md). With `--batch 1`, the fixed rule's amount can be used as
`reserve_output_tokens` in a policy.

## Share a log safely

```sh
quota-replay scrub usage.csv shareable.csv
```

The copy has random numbers for users and keys, times counted from zero, and no
other columns. Replaying it gives the same result. Exact timing and token
counts remain and can still point to someone in a small group, so look at the
file and follow your own privacy rules before sending it to anyone.

## What it cannot tell you

- **Refused requests are usually not in the log.** Demand was higher than what you see, so loosening a rule is harder to predict than tightening one.
- **People do not react.** A real user who is refused may give up, retry differently or send less.
- **Models do not slow down.** Each request takes as long as it did in the log, however busy the replay is.
- **Slots are not GPUs.** The report shows how many slots were in use, not GPU utilization.

[docs/method.md](docs/method.md) describes the model and how it was checked.

## Related tools

[quotascope](https://github.com/hiyuuma/quotascope) replays one shared quota and
compares refusing at once with queueing. [quotagate-oss](https://github.com/233333hi/quotagate-oss)
replays several tenants against commercial API rate limits and spending caps.
quota-replay is about people sharing self-hosted models: user groups, turn-taking,
and logs from the gateways campuses run.

## Tests

```sh
PYTHONPATH=src python3 -m unittest discover -s tests
```

## License

Apache 2.0. See [LICENSE](LICENSE).
