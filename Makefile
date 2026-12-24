.PHONY: install seed api web dev dashboard demo local test lint

PY := backend/.venv/bin

install:
	cd backend && python3 -m venv .venv && .venv/bin/pip install -q -e ".[dev]"
	cd web && pnpm install

seed:
	cd backend && .venv/bin/burnrate seed

api:
	cd backend && BURNRATE_COOKIE_SECURE=false .venv/bin/uvicorn burnrate.main:app --reload --port 8000  # plain-http dev: not every browser accepts Secure cookies on localhost

web:
	cd web && pnpm dev

dev:
	$(MAKE) -j2 api web

# The dashboard as plain files inside the Python package, so one process serves everything.
dashboard:
	cd web && BURNRATE_STATIC=1 NEXT_PUBLIC_API_URL=/ pnpm build
	rm -rf backend/src/burnrate/dashboard && cp -R web/out backend/src/burnrate/dashboard

demo: dashboard
	$(PY)/burnrate demo

local: dashboard  # your own Claude Code and Codex usage, with your monthly plan price: make local PLAN=25
	$(PY)/burnrate local $(if $(PLAN),--plan-price $(PLAN))

test:
	cd backend && .venv/bin/pytest -q
	cd sdk/python && ../../$(PY)/python -m pytest -q

lint:
	cd backend && .venv/bin/ruff check src tests
	cd web && pnpm lint
