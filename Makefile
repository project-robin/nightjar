.PHONY: install seed health dry-run nightly test eval eval-live serve demo

install:
	uv sync

seed:
	uv run nightjar seed

health:
	uv run nightjar health

dry-run:
	uv run nightjar nightly --dry-run

nightly:
	uv run nightjar nightly --slack

test:
	uv run pytest -q

eval:            ## replay cached model answers; no API key needed
	uv run python -m evals.run_evals

eval-live:       ## call Drex and refresh evals/cache
	uv run python -m evals.run_evals --mode live

serve:
	uv run nightjar serve --host 0.0.0.0

demo: seed nightly
	uv run nightjar reply --file examples/smartlead_ooo_referral.json --no-slack
	uv run nightjar runs
