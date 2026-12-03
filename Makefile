.PHONY: install seed health dry-run nightly test eval eval-live serve demo

install:
	uv sync

seed:
	uv run crmops seed

health:
	uv run crmops health

dry-run:
	uv run crmops nightly --dry-run

nightly:
	uv run crmops nightly --slack

test:
	uv run pytest -q

eval:            ## replay cached model answers; no API key needed
	uv run python -m evals.run_evals

eval-live:       ## call Drex and refresh evals/cache
	uv run python -m evals.run_evals --mode live

serve:
	uv run crmops serve --host 0.0.0.0

demo: seed nightly
	uv run crmops reply --file examples/smartlead_ooo_referral.json --no-slack
	uv run crmops runs
