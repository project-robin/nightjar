---
title: Model replay cache only works if every request is built in a fixed order; HubSpot key here is read-only
author: Project-robin
date: 2026-12-03
branch: main
cost: { minutes: 43, tokens: 332381 }
id: l-3dafcb7f
scope: repo
status: active
src: agent
touches:
  - src/crm_hygiene/replies/router.py
  - Dockerfile
  - Makefile
  - README.md
  - architecture.mmd
  - deploy/crmops-nightly.service
  - deploy/crmops-nightly.timer
  - docker-compose.yml
  - docs/eval_report.md
  - docs/eval_results.json
---

## Decided
- Evals replay saved model answers (evals/cache/drex_cache.json) so anyone can rerun them without a key. The cache key is a hash of the full request, so any change to how a request is built (question wording, candidate lists, batch order) invalidates it. Live mode deletes and rebuilds the cache so it never carries stale entries.
- Phone normalization refuses ambiguous readings: a number without +country is parsed in the contact's region and as US; if both are valid and differ, it is left untouched. Guessing turned "(415) 478-6780" on a German contact into a +49 number, which is exactly the silent corruption this project exists to prevent.

## Tried and ruled out
- Feeding gray-zone duplicate pairs to the model straight from a Python set: set order changes between processes (hash randomization), so batches changed shape and replay missed the cache (3781 vs 3796 changes). Pairs are now sorted before batching.

## Watch out
- The HubSpot Developer PAK in .env only has read scopes (contacts/companies read). Writes return 403. Live writes need a Private App token with crm.objects.contacts.write, crm.objects.companies.write and crm.schemas.contacts.write. `crmops hubspot check` shows this.
- The .env has Slack app-config tokens only; SLACK_BOT_TOKEN and SLACK_CHANNEL_ID are empty, so Slack posting is a silent no-op until those are filled.

In the code: src/crm_hygiene/hygiene/dedupe.py (sorted(candidate_pairs)), src/crm_hygiene/hygiene/normalize.py (normalize_phone), evals/run_evals.py (make_drex), src/crm_hygiene/crm/hubspot.py
