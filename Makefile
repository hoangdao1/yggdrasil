# Always use the project venv's pinned tools (ruff is pinned in
# [project.optional-dependencies].dev) — global installs drift.
.PHONY: test test-fast coverage-html typecheck lint check

# Full suite with the coverage gate (fail_under in [tool.coverage.report]).
test:
	.venv/bin/python -m pytest --cov --cov-report=term-missing

# Same tests, no coverage — quickest local loop.
test-fast:
	.venv/bin/python -m pytest

coverage-html:
	.venv/bin/python -m pytest --cov --cov-report=html
	@echo "open htmlcov/index.html"

typecheck:
	.venv/bin/python -m mypy

lint:
	.venv/bin/ruff check .

check: lint typecheck test
