# Reservations for batches

`quota-replay reserve` is for gateways that set aside output tokens for a batch of
requests before the output lengths are known, then settle when the batch finishes.
Unused reservations tie up quota. Reservations that are too small need a **top-up**.

It needs scikit-learn: `pip install '.[reserve]'`.

## What it does

1. Sorts the log by arrival and splits it 60 / 20 / 20 into training, calibration and
   test. Batches are consecutive requests; leftovers at the end of a part are dropped.
2. Trains a gradient-boosted tree model to predict output tokens from what is known on
   arrival: input length, time since the previous request, and the mean input length of
   the 16 requests before it.
3. Uses the calibration part to choose how much to add, under five rules.
4. Scores each rule on the test part. Test outputs are never used to choose an amount.

With `P` the predicted total of a batch, the first three rules hold `max(0, ceil(P + q))`:

| Rule | Amount |
|---|---|
| `individual` | `q` = batch size times the 95% quantile of single-request errors |
| `ordered` | `q` = 95% quantile of error sums over consecutive requests |
| `shuffled` | The same over random groups; median `q` of 30 shuffles |
| `fixed` | The 95% quantile of batch totals, the same for every batch |
| `direct` | A model of the batch total's 95% quantile, plus a calibration correction |

95% is `--target`. A quantile is the value at rank `ceil(n * target)`.

## Reading the result

- **within N**: whether top-ups stayed inside the allowed number (`--max-top-ups`,
  by default 1 - target).
- **unused/request**: tokens reserved but not used, per request.
- **short/batch**: tokens missing, per batch, counting covered batches as zero.

Compare unused quota only between rules that both stay within the limit: a rule can
always look cheaper by falling short more often.

The last line says how many batches change between covered and short when calibration
keeps arrival order. A margin can move by many tokens and change nothing, because only
batches whose own switching point lies between the two margins are affected.

## Example

On the first 204,800 requests of the public
[Azure 2024 traces](https://github.com/Azure/AzurePublicDataset), with batches of 16 and a
95% target (at most 128 top-ups in 2,560 batches):

| Trace | Rule | Top-ups | Within 128 | Unused per request |
|---|---|---:|---|---:|
| Conversation | fixed | 127 | yes | 82.51 |
| | individual | 0 | yes | 301.00 |
| | shuffled | 135 | no | 67.78 |
| | ordered | 135 | no | 67.95 |
| | direct | 132 | no | 69.46 |
| Code | fixed | 156 | no | 35.12 |
| | individual | 40 | yes | 65.47 |
| | shuffled | 153 | no | 35.41 |
| | ordered | 155 | no | 34.87 |
| | direct | 145 | no | 37.48 |

No rule wins everywhere, and a fixed amount is hard to beat. To repeat this, keep the
header and the first 204,800 rows of each file:

```sh
head -204801 AzureLLMInferenceTrace_conv_1week.csv > conv.csv
quota-replay reserve conv.csv
```

These numbers are from scikit-learn 1.7.2. Other versions, and differences as small as
rounding arrival times, move the model-based rules by a few top-ups.

## Limits

- A target of 95% is not a guarantee. If traffic changes, more batches fall short.
- Picking the best rule from one test period favours lucky ones. Check the choice on
  another period.
- The model is trained once and assumes earlier outputs are known by the time it is used.
- It does not show whether less unused quota lets more work through.
