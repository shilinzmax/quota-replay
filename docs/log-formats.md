# Log formats

Files can be CSV, a JSON array or JSON lines, and may end in `.gz`. The format is
detected from the column names; `--format` overrides that. Lines starting with `#`
at the top of a file are shown in the report as notes.

Prompt and response columns are ignored if they are there.

## Native CSV

| Column | Required | Meaning |
|---|---|---|
| `arrival` | yes | ISO 8601 (no zone means UTC), or seconds from any starting point |
| `user` | yes | Any identifier |
| `service_ms` | yes | Time spent running, without waiting |
| `group` | | User group |
| `key` | | API key identifier, if limits apply per key |
| `model` | | Model name |
| `prompt_tokens`, `completion_tokens` | | Needed for token limits and weighted queues |
| `queue_ms` | | Recorded waiting time; turns on the check against the log |
| `status` | | `429`, `rejected`, `rate_limited` or `throttled` marks a refused request |

Refused requests have no running time, so they are counted and reported but not replayed.

## MindRouter

The audit export (`/admin/audit/export?format=csv`). Used columns: `created_at`,
`user_id`, `model`, `status`, `prompt_tokens`, `completion_tokens`, `total_time_ms`.

`started_at`, `queue_delay_ms` and `user_group` are used when present. As of
version 2.9.142 the export does not have them. Without them:

- groups have to come from `--groups`;
- waiting is counted as running time, because `total_time_ms` includes both.

Requests over a budget or a rate limit are refused before they are logged, so they
do not appear. `total_time_ms` can read up to one second long because the queueing
time is stored in whole seconds.

## LiteLLM

Rows of `LiteLLM_SpendLogs`. Used columns: `startTime`, `endTime`, `user`
(else `end_user`, else `api_key`), `api_key`, `team_id` as the group, `model_group`
(else `model`), `prompt_tokens`, `completion_tokens`, `status`.

This reader follows the published database schema and has only been tested on
hand-made rows. Time spent queueing behind the gateway is part of the running time.

## BurstGPT

The [public trace](https://github.com/HPMLL/BurstGPT) (CC BY 4.0) has no users. Each
conversation counts as one user, and all API traffic as one more. That is fine for
trying out queues, but it makes per-user limits look far harsher on API traffic than
they would be.

## Azure LLM inference traces

The public [2023 and 2024 traces](https://github.com/Azure/AzurePublicDataset) (CC BY 4.0) have
only `TIMESTAMP`, `ContextTokens` and `GeneratedTokens`. They work with `reserve`. `compare`
refuses them, because there are no users or running times.
