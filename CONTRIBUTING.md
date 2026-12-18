# Contributing to Biologger Sim

Thank you for your interest in contributing to the Biologger Sim project! This document outlines the standards and workflows for contributing code to this repository.

## Development Environment

1. **Clone the repository**:

   ```bash
   git clone <repository-url>
   cd biologger-sim
   ```

2. **Set up the Environment**:

   The project uses [uv](https://docs.astral.sh/uv/). `uv sync` builds `.venv` on
   Python 3.12 (`.python-version`) from the committed `uv.lock`; `--all-extras` adds the
   development tools, the documentation build, `warp-lang`, `forcingkit-client` and, on
   macOS only, `mlx`.

   ```bash
   uv sync --all-extras
   source .venv/bin/activate
   pre-commit install
   ```

   After changing dependencies in `pyproject.toml`, run `uv lock` and commit `uv.lock`
   with the change.

3. **Install Pre-commit Hooks**:

   We use `pre-commit` to enforce code quality standards automatically:

   ```bash
   # (Already included in setup steps above)
   pre-commit install
   ```

   This runs code quality checks (linting, formatting, type checking, secrets) before each commit (~5-10 seconds).

## Code Quality Standards

We use a strict set of tools to maintain code quality. These are run automatically via pre-commit hooks, but you can also run them manually.

### Linting & Formatting (Ruff)

We use [Ruff](https://docs.astral.sh/ruff/) for both linting and formatting.

- **Linting**: Checks for bugs, style issues, and best practices.
- **Formatting**: Enforces a consistent code style (similar to Black).

To run manually:

```bash
ruff check .
ruff format .
```

### Type Checking (Mypy)

We use [Mypy](https://mypy-lang.org/) for static type checking.

- Currently configured with `ignore_errors = true` to allow for gradual adoption, but new code should strive to be type-safe.

To run manually:

```bash
mypy .
```

### Secret Scanning (Detect-secrets)

We use `detect-secrets` to prevent accidental commit of credentials.

- If you encounter a false positive, you can update the baseline:

  ```bash
  detect-secrets scan > .secrets.baseline
  ```

## Testing

We use `pytest`. CI runs the same tests on every pull request; run them locally before pushing.
The full protocol (the test layers, which ones each kind of pull request needs, golden exports,
and how to check a change against published tracks) is in the documentation's
[Testing and regression protocol](docs/source/testing.rst) page.

```bash
pytest tests/unit tests/integration      # what CI runs, in about a minute
pytest tests/unit -m "not slow"          # unit tests only, skipping the slow ones
```

- `tests/unit`: one module per component, on synthetic data with a known answer.
- `tests/integration/test_lab_baseline.py`: Lab Mode against the R script's output on the
  RED001 stable period (data in `tests/data`).
- `tests/integration/test_export_regression.py`: `export-track` against the golden bundles in
  `tests/data/golden_exports`. After a change meant to alter exports, regenerate them with
  `BIOLOGGER_UPDATE_GOLDEN=1 pytest tests/integration/test_export_regression.py` and commit
  them (`git add -f`, since `tests/data` matches an ignore rule) with the reason in the commit
  message.

Markers (`pytest.ini`): `slow`, and `requires_baseline` for tests that need the R baseline data.

## Pull Request Workflow

1. Create a new branch for your feature or fix. `main` is protected: changes reach it only
   through a pull request whose `Test & Lint` check passes.
2. Make your changes, with the tests the protocol asks for (for a bug fix, a test that fails
   without the fix).
3. Run the tests and `pre-commit run --all-files` locally.
4. Commit your changes. Pre-commit hooks run automatically (linting, formatting, type
   checking). If a hook changes files, stage them and commit again. Do not bypass the hooks.
5. Push your branch and open a pull request; the template lists the protocol's checks.
6. Address any CI failures before requesting review.

## Continuous Integration

Every pull request to `main` and every push to `main` runs two GitHub Actions jobs
([`.github/workflows/ci.yml`](.github/workflows/ci.yml)):

- **Test & Lint** (required): `ruff check .`, `mypy src/ tests/`, and
  `pytest tests/unit/ tests/integration/`, which includes the R parity and golden export tests.
- **Docs**: the Sphinx build with warnings as errors.

Checks that need the deployments' raw data (reproducing published tracks, variant trials) cannot
run in CI; the protocol page says when a pull request needs them and how to run them.

## Release Process

See [RELEASE_GUIDELINES.md](RELEASE_GUIDELINES.md) for details on the versioning and release process.
