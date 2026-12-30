# Policy files

A policy file is TOML. The first `[[policy]]` is the one the others are compared
with. Up to 8 policies fit in one report.

## `[capacity]`

| Setting | Meaning |
|---|---|
| `slots` | Parallel requests per model: `{ "llama-70b" = 24, "*" = 8 }`. An exact name wins, then the first matching pattern. For vLLM, use `--max-num-seqs` times the number of replicas. A model without slots is never full. |
| `max_wait_s` | Give up on a request that has not started after this long |
| `max_queue` | Refuse new requests to a model when this many are already waiting |

A policy can set the same three names to override them, for example to see what one
more node would do.

## `[clients]`

What refused or timed-out clients do.

| Setting | Default | Meaning |
|---|---|---|
| `retries` | 0 | Extra attempts |
| `backoff_s` | 2 | Wait before the first retry; doubles each time |
| `max_backoff_s` | 60 | Longest wait between retries |

## `[[policy]]`

| Setting | Meaning |
|---|---|
| `name` | Required, unique |
| `description` | Shown in the report |
| `scheduler` | `fifo` (default): first come, first served. `round_robin`: users take turns. `weighted`: tokens are shared by weight. |
| `weights` | For `weighted`: `{ faculty = 3, student = 1 }`. Each user gets the weight of their group; other groups get 1. |

## `[[policy.limit]]`

| Setting | Default | Meaning |
|---|---|---|
| `name` | | Required; shown in the report |
| `type` | | `concurrency`, `requests` or `tokens` |
| `limit` | | The number allowed. 0 means no limit. |
| `per_group` | | Different numbers for some groups: `{ faculty = 20, staff = 0 }` |
| `per` | `["user"]` | What shares one counter: any of `user`, `key`, `group`, `model`. `["user", "model"]` counts each user separately on each model. `[]` is one counter for everyone. |
| `groups`, `models` | all | Only apply to these; `*` works as a wildcard |
| `on_exceed` | `reject` | `reject` refuses the request. `wait` keeps it in the queue until there is room. |

`concurrency` with `reject` counts queued and running requests. With `wait` it counts
running requests only.

For `requests` and `tokens`:

| Setting | Default | Meaning |
|---|---|---|
| `window_s` | 60 | Length of the window |
| `algorithm` | `fixed` | `fixed`: the window opens with the first request and then resets. `sliding`: always the last `window_s` seconds. `bucket`: refills steadily. |
| `burst` | = `limit` | For `bucket`: the most it can hold |

For `tokens`:

| Setting | Default | Meaning |
|---|---|---|
| `count` | `total` | `input`, `output` or `total` |
| `charge` | `on_finish` | `on_finish` counts tokens when a request completes, so many requests started together can overshoot. `reserve` sets tokens aside at the start and corrects the count at the end. |
| `reserve_output_tokens` | | For `reserve`: output tokens to set aside per request |

A monthly budget is a `tokens` limit with a long window, such as `window_s = 2_592_000`.
Counters start at zero, so use a log at least as long as the window.
