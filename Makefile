.PHONY: setup check lint format typecheck test test-docker

# The sandbox image, pinned by digest: the same as ci_agent.sandbox.IMAGE (a test checks it).
SANDBOX_IMAGE := python:3.12-slim@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016

setup:
	uv sync
	uv run pre-commit install

check: lint typecheck test

lint:
	uv run ruff check .
	uv run ruff format --check .

format:
	uv run ruff format .
	uv run ruff check --fix .

typecheck:
	uv run pyright

test:
	uv run pytest

test-docker:
	docker pull --quiet $(SANDBOX_IMAGE)
	uv run pytest -m docker
