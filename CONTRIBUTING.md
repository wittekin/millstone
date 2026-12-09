# Contributing

Thanks for contributing to millstone.

## Before You Start

- Search existing issues and pull requests to avoid duplicates.
- Open an issue first for substantial changes to align on scope.
- Be respectful and follow the [Code of Conduct](CODE_OF_CONDUCT.md).

## Development Setup

1. Fork and clone the repository.
2. Install the locked development dependencies with uv. It creates `.venv` automatically.

```bash
uv sync --locked --extra dev
```

Use Python 3.11 or later for development with Git hooks. Activate `.venv` before installing the hooks:

```bash
pre-commit install --hook-type pre-commit --hook-type pre-push
```

## Running Tests

Run the full test suite:

```bash
pytest
```

Run a single test:

```bash
pytest tests/test_orchestrator.py::test_function_name -v
```

Run with coverage:

```bash
pytest --cov=. --cov-report=term-missing
```

Run the local pre-push CI subset manually:

```bash
python -m millstone.devtools.local_ci
```

This mirrors the highest-signal required CI checks locally: quality gates, unit tests,
coverage, package build, docs build, and an isolated install smoke test.

Audit the locked dependencies, including optional extras, with uv 0.13.9 or later:

```bash
uv audit --locked
```

## Pull Request Guidelines

- Keep PRs focused and reviewable.
- Add or update tests for behavior changes.
- Update docs for user-facing changes.
- Call out breaking changes explicitly.
- Use clear, imperative commit messages.

## Review and Merge Standards

- Pull requests require maintainer review before merge.
- Required CI checks must pass.
- Use draft PRs while work is in progress.
- Resolve all review conversations before merge.
- Code ownership is defined in `.github/CODEOWNERS`.
- Maintainer responsibilities are documented in `docs/maintainer/maintainers.md`.

## Commit Message Examples

- `Add eval baseline regression guard`
- `Fix tasklist parser for empty context blocks`

## Reporting Bugs and Requesting Features

Use the issue templates:
- Bug report
- Feature request

Include expected behavior, actual behavior, reproduction details, and environment information.
