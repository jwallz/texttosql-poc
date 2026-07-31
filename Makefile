# Shortcuts for the commands you'll type most. Nothing here is architecture --
# `make check` and `python tests/... && python scripts/...` are the same thing.
#
# One gotcha if you edit this file: the indented lines must be real TABs, not
# spaces. It is the most annoying thing about the format.

.PHONY: help check data serve offline try evals cli

help:
	@echo "make check    - fast offline checks. No database, no API key, no cloud."
	@echo "make offline  - run the tool server against a local SQLite mirror"
	@echo "make try      - walk through every endpoint and print what the agent sees"
	@echo "make data     - generate 20k contacts and load them into Neon"
	@echo "make serve    - run the tool server against Neon"
	@echo "make cli      - chat with the agent in a terminal"
	@echo "make evals    - score the agent against evals/cases.yaml"

## Everything that can be verified without credentials. Under a minute.
check:
	python tests/test_seniority_parity.py
	python tests/test_sql_guard.py
	python tests/test_api.py
	python scripts/verify_offline.py

## Tool server backed by SQLite. No Neon account needed -- start here.
offline:
	python scripts/serve_offline.py

## Step through every endpoint, success and failure paths. Needs a server running.
try:
	python scripts/try_tools.py

## Generate the dataset and load it into Neon.
data:
	python scripts/generate_data.py
	python scripts/load_data.py --csv data/contacts.csv --recreate

## Tool server against the real database. This is what Render runs.
serve:
	uvicorn server.api:app --reload --port 8000

## Terminal chat. The fastest loop for prompt work.
cli:
	python cli.py

## The actual iteration loop once things work.
evals:
	python evals/run_eval.py --track dsl
