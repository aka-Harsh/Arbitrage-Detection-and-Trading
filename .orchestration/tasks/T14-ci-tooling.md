# T14: Continuous integration and developer tooling

**Worker:** GitHub Copilot CLI. **Branch:** `task/T14-ci`.

Read `AGENTS.md` first. Create exactly these files:

1. `.github/workflows/ci.yml`: GitHub Actions workflow on push and pull
   request to `main` with two jobs.
   * `backend` on `ubuntu-latest`: Python 3.12, cache pip, `cd backend`,
     `pip install -e ".[dev]"`, then `ruff check src tests`,
     `ruff format --check src tests`, `mypy`, and
     `pytest --cov=arbiter --cov-report=xml`. Upload `coverage.xml` as an artifact.
   * `frontend` on `ubuntu-latest`: Node 22, `cd frontend`, `npm ci`,
     `npm run lint`, `npm run build`. Skip the job when `frontend/package.json`
     does not exist (use `hashFiles`).
2. `.pre-commit-config.yaml`: ruff (lint with `--fix` and format) via
   `astral-sh/ruff-pre-commit` with `args` pointing at `backend/`,
   `end-of-file-fixer`, `trailing-whitespace`, `check-yaml`,
   `check-added-large-files` (500 KB), `detect-private-key`.
3. `Makefile` at the repo root with targets `install`, `lint`, `format`,
   `typecheck`, `test`, `test-live`, `run`, `replay`, `frontend`, `up`,
   `down`. Use `backend/.venv` when it exists. `run` executes
   `python -m arbiter.cli run`; `up`/`down` use `docker compose -f deploy/docker-compose.yml`.

Write `.orchestration/reports/T14.md` and commit everything on your branch
with Conventional Commit messages. Do not edit any other file.
