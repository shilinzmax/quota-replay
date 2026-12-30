# Method

## The model

Requests are replayed one event at a time, in milliseconds.

1. A request arrives when the log says it did. If any `reject` limit is full it is
   refused, and nothing is charged to any limit.
2. Otherwise it joins its model's queue. It starts once the model has a free slot and
   every `wait` limit has room. The scheduler decides who goes first. One user's requests
   to one model start in order.
3. It runs for as long as it did in the log.

**Not served** means refused or timed out on the last attempt. **Waiting time** runs
from the first attempt to the start, so it includes retry delays.

The weighted scheduler is start-time fair queueing using each request's real token
count, which a live scheduler would have to estimate. It stands in for schedulers such
as weighted deficit round robin; long-run shares are the same, the exact order is not.

## Simplifications that matter

- **Arrivals are fixed.** Real users wait for one answer before asking the next
  question, so a slower service would receive requests later than the log shows.
- **Running time is fixed.** Batching makes real models slower per request when busier.
- **Missing demand.** Most gateways do not log what they refuse.
- **Censored requests.** Requests that failed before starting are left out, because
  nobody knows how long they would have run.
- **Empty start.** All counters and queues start empty.

## How it was checked

- Mean waiting time on random traffic is within 5% of the Erlang C formula, which
  comes from queueing theory and not from a simulation.
- On random traffic, code that shares nothing with the engine recounts slots, windows and
  refusals and finds no limit exceeded and no wrong refusal.
- On a synthetic MindRouter log written by a separate program with known rules, the
  replayed 95th percentile wait of each group is within 1.5 s of the 8 to 12 s recorded.
- Hand-worked cases cover each kind of limit.

None of this shows that the simplifications hold on a real service. The best test is
your own log: put your current rules first and compare the waits in the report's "Check
against the log" section.

Speed: 5.3 million requests (the BurstGPT_3 trace) under four policies took five minutes
on one core.
