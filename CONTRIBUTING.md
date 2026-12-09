# Contributing to Retrieval Intelligence Platform

## How to contribute

1. Open an issue to discuss the change before writing code.
2. Fork the repo and create a branch from `main`.
3. Make your change, with tests.
4. Run the checks below.
5. Open a pull request against `main`.

## Development setup

```bash
git clone https://github.com/Aryan41211/Retrieval-Intelligence-Platform.git
cd rip
pip install -e ".[dev]"
python scripts/bootstrap_deployment.py
uvicorn backend.api:app --reload

cd frontend
npm install
npm run dev
```

## Checks

```bash
# Backend lint
ruff check backend/ scripts/
black --check backend/ scripts/

# Backend tests
pytest backend/tests/unit -m unit -q --cov=backend
pytest backend/tests/integration -m integration -q
pytest backend/tests/enterprise -m enterprise -q

# Frontend
cd frontend
npm ci
npm run lint
npm test
npm run build

# Security
pip-audit -r requirements-runtime.txt
bandit -r backend -x backend/tests -ll
```

## Commit style

Use Conventional Commits: `feat(area): description`, `fix(area): description`, `docs(area): description`, `chore(deps): description`.

## Before you submit

- No uncommitted `.env` files or secrets.
- The evaluation suite (`/evaluation/*`) and experiment tracking (`/experiments/*`) are scaffolded (return 501) — do not claim they are wired up.
- The stub LLM provider is rejected in production environments.