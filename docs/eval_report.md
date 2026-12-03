# Eval report

Generated 2026-12-03T17:55:10 · mode `live` · model `drex-max-v1.2`

## Nightly hygiene (1,000 seeded records, scored against hidden ground truth)

| Metric | Before | After |
|---|---|---|
| Duplicate rate (true) | 18.0% | 0.2% |
| Persona-mapped contacts | 25% | 100% |
| CRM health score | 44.3 | 97.7 |

| Dedupe | |
|---|---|
| Injected duplicates | 180 |
| Merged | 178 |
| Recall | 98.9% |
| Precision | 100.0% (0 wrong merges) |
| Sent to human review | 2 pairs |

| Other | |
|---|---|
| Persona accuracy (all mapped) | 98.7% |
| Persona accuracy (model-mapped odd titles) | 94.6% of 37 |
| Lead-to-account attach accuracy | 100.0% of 227 |
| Field changes written (all audited) | 3774 |
| Nightly runtime | 20.03s |
| Rollback | 3774 fields restored in 7.59s, 0 conflicts, byte-identical: **True** |

## Reply intelligence (45 labeled replies)

| Metric | Drex (System One) | Keyword rules baseline |
|---|---|---|
| Bucket accuracy | **97.8%** | 68.9% |
| OOO / follow-up date exact | 15/15 | 14/15 |
| Referral email exact | 9/9 | 7/9 |
| Referral name exact | 9/9 | 7/9 |
| False referrals | 0 | 0 |
| Model latency p50 / p95 | 516.1 / 686.7 ms | – |

Per bucket (Drex): interested 7/7, meeting_requested 7/7, not_now 7/7, ooo 10/10, referral 5/6, unclear 1/1, unsubscribe 7/7

Confusions (Drex): {'referral->unclear': 1}

### End to end (webhook payload → CRM writes → tasks)

| Check | Result |
|---|---|
| Referred contact created at the sender's account, linked via `referred_by` | 9/9 |
| OOO follow-up task due the business day after the return date | 10/10 |
| Reply triage time, webhook to CRM writes (model + router) p50 / max | 547.8 / 794.5 ms |
| of which router + CRM writes (p50) | 27.5 ms |
| Rolling back a reply run deletes the referral contact it created | True |
