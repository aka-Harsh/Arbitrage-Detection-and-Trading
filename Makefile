PYTHON := $(if $(wildcard backend/.venv/Scripts/python.exe),$(abspath backend/.venv/Scripts/python.exe),$(if $(wildcard backend/.venv/bin/python),$(abspath backend/.venv/bin/python),python))

.PHONY: install lint format typecheck test test-live run replay frontend up down

install:
	$(PYTHON) -m pip install -e "backend/.[dev]"

lint:
	cd backend && $(PYTHON) -m ruff check src tests

format:
	cd backend && $(PYTHON) -m ruff format src tests

typecheck:
	cd backend && $(PYTHON) -m mypy

test:
	cd backend && $(PYTHON) -m pytest

test-live:
	cd backend && $(PYTHON) -m pytest -m live

run:
	cd backend && $(PYTHON) -m arbiter.cli run

replay:
	cd backend && $(PYTHON) -m arbiter.cli replay

frontend:
	cd frontend && npm ci && npm run lint && npm run build

up:
	docker compose -f deploy/docker-compose.yml up -d

down:
	docker compose -f deploy/docker-compose.yml down
