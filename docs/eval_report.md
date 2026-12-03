# Eval report

Generated 2026-12-03T18:13:04 · mode `replay` · model `drex-max-v1.2`

## Nightly hygiene (1,000 seeded records, scored against hidden ground truth)

| Metric | Before | After |
|---|---|---|
| Duplicate rate (true) | 18.0% | 0.1% |
| Persona-mapped contacts | 25% | 100% |
| CRM health score | 44.3 | 97.9 |

| Dedupe | |
|---|---|
| Injected duplicates | 180 |
| Merged | 179 |
| Recall | 99.4% |
| Precision | 100.0% (0 wrong merges) |
| Sent to human review | 1 pairs |

| Other | |
|---|---|
| Persona accuracy (all mapped) | 98.7% |
| Persona accuracy (model-mapped odd titles) | 94.6% of 37 |
| Lead-to-account attach accuracy | 100.0% of 227 |
| Field changes written (all audited) | 3796 |
| Nightly runtime | 12.78s |
| Rollback | 3796 fields restored in 8.06s, 0 conflicts, byte-identical: **True** |

## Reply intelligence (45 labeled replies)

| Metric | System-1 model | Keyword rules baseline |
|---|---|---|
| Bucket accuracy | **97.8%** | 68.9% |
| OOO / follow-up date exact | 15/15 | 14/15 |
| Referral email exact | 9/9 | 7/9 |
| Referral name exact | 9/9 | 7/9 |
| False referrals | 0 | 0 |
| Model latency p50 / p95 | 484.3 / 709.5 ms | – |

Per bucket (model): interested 7/7, meeting_requested 7/7, not_now 7/7, ooo 10/10, referral 5/6, unclear 1/1, unsubscribe 7/7

Confusions (model): {'referral->unclear': 1}

### End to end (webhook payload → CRM writes → tasks)

| Check | Result |
|---|---|
| Referred contact created at the sender's account, linked via `referred_by` | 9/9 |
| OOO follow-up task due the business day after the return date | 10/10 |
| Reply triage time, webhook to CRM writes (model + router) p50 / max | 514.5 / 1500.7 ms |
| of which router + CRM writes (p50) | 28.3 ms |
| Rolling back a reply run deletes the referral contact it created | True |
