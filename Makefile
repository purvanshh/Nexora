.PHONY: install lint test demo primary secondary leave-demo chaos-demo escalate-demo reliability smoke mock seed reset check-scripts web site web-data eval eval-baseline eval-injection agreement docker-build docker-run

PRIMARY_TASK := Find the latest invoice from Acme Corp in the mail app, extract amount and due date, enter it into the finance system, and confirm it is saved.
SECONDARY_TASK := Look up employee 42, get their latest payslip, and tell me their net pay.
LEAVE_TASK := File a leave request for employee 42 from 2025-04-01 to 2025-04-05 with reason family.

install:
	uv sync --all-extras
	uv run playwright install chromium

check-scripts:
	bash -n scripts/run_demo.sh

lint: check-scripts
	uv run ruff check agent mock_app tests evals server scripts cli.py

test:
	uv run pytest -q

seed:
	uv run python scripts/seed_reset.py

mock:
	uv run uvicorn mock_app.main:app --host 127.0.0.1 --port 8000 --reload

# All agent targets go through run_demo.sh so the mock server lifecycle is consistent.
# Interactive demos prompt for write approval. For a non-interactive skim:
#   AUTO_APPROVE=1 make demo
demo primary:
	bash scripts/run_demo.sh "$(PRIMARY_TASK)"

secondary:
	bash scripts/run_demo.sh "$(SECONDARY_TASK)"

# Second write-type task (HR leave). Approve the POST when prompted.
leave-demo:
	bash scripts/run_demo.sh "$(LEAVE_TASK)"

chaos-demo:
	CHAOS=1 bash scripts/run_demo.sh "$(PRIMARY_TASK)"

# Every invoice POST returns 500 — approve the write (`a`), then abort on escalate (`a`).
escalate-demo:
	PERMANENT_FAIL=1 bash scripts/run_demo.sh "$(PRIMARY_TASK)"

# Live reliability sample (10 primary + 10 leave) with AUTO_APPROVE=1.
reliability:
	bash scripts/reliability_run.sh

smoke:
	bash scripts/smoke_check.sh

reset: seed

# --- Web app -----------------------------------------------------------------
# Live console + mock company + static site on http://127.0.0.1:8080
web:
	uv run uvicorn server.app:app --host 127.0.0.1 --port 8080 --reload

# Static site only (no API; pages fall back to web/data/). Supports Range requests for the film.
site:
	python3 scripts/serve_static.py --port 8000

# Static data the site uses when no server is reachable (presets, published evals)
web-data:
	uv run python scripts/build_web_data.py

# --- Evals -------------------------------------------------------------------
# Full suite, current agent (103 tasks x 3 trials, about $0.60 on gpt-4o-mini)
eval:
	uv run python -m evals.runner --k 3

# The original agent for comparison: v1 prompt, no injection defenses, no idempotency keys
eval-baseline:
	uv run python -m evals.runner --k 3 --prompt-version v1 --defense off --idempotency off

# Injection tasks with defenses off and on
eval-injection:
	uv run python -m evals.runner --k 5 --category injection --defense off --name injection-off
	uv run python -m evals.runner --k 5 --category injection --defense on --name injection-on

# Verifier/judge agreement for a run: make agreement RUN=evals/results/<name>
agreement:
	uv run python -m evals.agreement $(RUN)

# --- Deploy ------------------------------------------------------------------
docker-build:
	docker build -t nexora .

docker-run:
	docker run --rm -p 8080:8080 --env-file .env -e NEXORA_PUBLIC=1 nexora
