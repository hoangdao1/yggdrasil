# Contributing

This project is easiest to work on when we keep the layering clear:

- beginner-facing APIs and docs should optimize for time-to-first-success
- core runtime code should stay explicit and debuggable
- advanced/platform features should build on the core runtime instead of leaking into every example
- the graph should remain the control surface for systems that change over time
- behavior should remain explainable from graph state plus runtime traces

## Start Here

Read these in order:

1. [README.md](README.md)
2. [Start Here](docs/start-here.md)
3. [Architecture](docs/architecture.md)
4. [Repo Map](docs/repo-map.md)

## Repo Map

- `yggdrasil/app.py`: beginner-friendly builder/helpers
- `yggdrasil/core/`: execution engine, nodes, edges, store
- `yggdrasil/backends/`: model backends
- `yggdrasil/tools/`: built-in tool modules and registry
- `yggdrasil/exporters/`: trace export
- `docs/`: tutorials, architecture, operations
- `tests/`: behavior-driven test coverage

## Design Rules

- Keep the low-level graph primitives stable.
- Prefer additive changes over breaking renames on the top-level API.
- When adding a new feature, decide whether it belongs in:
  - beginner API
  - core runtime
  - platform/admin layer
- Ask whether the feature improves one of these:
  - control-plane management of changing systems
  - explainability of runtime behavior
  - safe evolution over time
- Add at least one focused test and one documentation touchpoint for user-facing features.

## Code Style: Declarative by Default

Enforced by automated gates — `make check` fails on violations; nothing here is
optional or review-dependent. Two rules anchor the style:

### 1. Prefer declarations over imperative step-by-step code

Write *what* you want, not a manual recipe for producing it. Concretely (each
item is a ruff rule, active in `[tool.ruff.lint]`):

- Comprehensions over accumulator loops: `rows = [fmt(m) for m in results]`,
  not `rows = []` + `for m in results: rows.append(...)` (`PERF401`)
- `any()` / `all()` over flag loops that scan for a condition (`PERF` family)
- Dict/set comprehensions and `dict(...)` over manual key-by-key building
  (`C4`, `PERF403`); `dict.fromkeys(...)` over `{x: 0 for x in xs}` (`C420`)
- `contextlib.suppress(SpecificError)` over `try/except/pass` (`SIM105`)
- Simple ternaries and flattened control flow over nested if/else pyramids (`SIM`)

Data-driven dispatch beats long `match`/`if` chains: when a function's branches
map inputs to independent behaviours, put the behaviours in a dict of small
functions (see `_RULE_COMPARATORS` in `core/executor.py` or `_EVENT_RENDERERS`
in `trace_ui.py`).

### 2. No monster functions

Every function must fit the budgets below. They describe a function a reader
can hold in their head; extract a focused, well-named private helper when a
budget is exceeded — prefer many small helpers over one magical one.

| Budget | Limit | Enforced by |
|---|---|---|
| Body lines | 80 (docstring excluded) | `tests/test_code_quality.py` (AST gate) |
| Statements | 50 | ruff `PLR0915` |
| Branches | 12 | ruff `PLR0912` |
| Return statements | 6 | ruff `PLR0911` |
| Arguments | 8 (public APIs with a justified wider surface may carry a scoped `# noqa: PLR0913` + reason) | ruff `PLR0913` |
| Cyclomatic complexity | 10 | ruff `C901` |

Magic values in comparisons are banned (`PLR2004`): name them
(`_LOW_CONFIDENCE_THRESHOLD = 0.7`) so the number carries its meaning.

### The gates and how to run them

```bash
make lint        # ruff: declarative-style + function-quality rules
make typecheck   # mypy --strict
make test        # behaviour tests + AST gates + coverage gate (fail_under)
make test-fast   # same tests, no coverage — quickest local loop
make coverage-html  # HTML report in htmlcov/
make check       # lint + typecheck + test
```

**Coverage gate.** `make test` and CI fail if line coverage of `yggdrasil_lm`
drops below `fail_under` in `[tool.coverage.report]` (pyproject.toml). It is a
ratchet: when your PR raises coverage, bump the number; never lower it to get a
PR through — add tests instead. New modules should arrive with tests.

Commit-time: `pre-commit run --all-files` (ruff). CI runs the full
`make check` on every PR — a new monster function or imperative accumulator
loop will fail the build.

## Guidance For LLM Coding Tools

LLM agents do better in this repo when changes stay local and explicit.

- Prefer adding a small helper over making `GraphExecutor` more magical.
- Reuse existing node/edge helpers instead of open-coding graph mutations.
- Put importable built-in tools in `yggdrasil/tools/*.py`, not only in the registry.
- Keep docs example-first; reference docs should explain, not teach.

## Common Tasks

### Add a built-in tool

1. Add an importable module in `yggdrasil/tools/`
2. Register it in `yggdrasil/tools/registry.py`
3. Add or update tests
4. Update the relevant tutorial or README example

### Add a new runtime capability

1. Prefer the smallest layer that can own it
2. Add tests around the user-visible behavior
3. Update `docs/architecture.md` if it changes subsystem boundaries
4. Add a short usage example when possible

### Add a new backend

1. Implement the `LLMBackend` contract
2. Add a targeted test for chat + message extension behavior
3. Document backend setup in `docs/choose-backend.md`

## Verification

Typical local verification:

```bash
make check                    # ruff + mypy --strict + pytest (quality + coverage gates)
python3 -m pytest tests -q    # behaviour tests + tests/test_code_quality.py
python3 -m mypy               # strict; config in pyproject.toml [tool.mypy]
```

The package is type-checked with `mypy --strict`. New code needs full
annotations; prefer narrowing (`isinstance`, `is None`) over `cast` or
`# type: ignore`, and give any ignore a specific error code.

For a narrower pass during iteration:

```bash
python3 -m pytest tests/test_devex.py tests/test_executor.py -q
```
