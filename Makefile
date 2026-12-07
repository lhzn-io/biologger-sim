# Makefile for biologger-sim
# Uses uv for environment management (.venv, locked by uv.lock)

VENV_DIR := .venv
RUN := uv run

.PHONY: help setup clean run test lint format docs

help:
	@echo "Biologger Sim - Development Commands"
	@echo "===================================="
	@echo "make setup   : Build .venv with uv sync --all-extras and install pre-commit"
	@echo "make run     : Run the simulation"
	@echo "make clean   : Remove the environment"
	@echo "make test    : Run tests"
	@echo "make lint    : Run linters (ruff, mypy)"
	@echo "make format  : Format code (ruff)"

setup:
	@./scripts/setup_env.sh

clean:
	@echo "Removing $(VENV_DIR)..."
	rm -rf $(VENV_DIR)

# Example run command (adjust path to data as needed)
run:
	$(RUN) python -m biologger_sim --config config/Swordfish-RED001_20220812_19A0564-postfacto.yaml

test:
	$(RUN) pytest tests/

lint:
	$(RUN) ruff check .
	$(RUN) mypy src/ tests/

format:
	$(RUN) ruff check --fix .
	$(RUN) ruff format .

docs:
	cd docs && $(RUN) sphinx-build -b html source build/html
