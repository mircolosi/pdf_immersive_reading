.PHONY: docker lint format check test install install-dev install-full run env

PORT ?= 3320
DOCS ?= $(CURDIR)
PDF  ?=

# DOCS is always mounted read-only at /docs; PDF names a file inside it and
# expands to nothing when unset, so the same line covers both cases.
docker:
	docker build -t pdf-immersive-reading .
	docker run --rm -t -p $(PORT):$(PORT) -e PORT=$(PORT) -v "$(DOCS)":/docs:ro pdf-immersive-reading $(PDF:%=/docs/%)

lint:
	uv run ruff check . --fix

format:
	uv run ruff format .

check: lint format test

test:
	uv run tests/test_pipeline.py

install:
	uv sync

install-dev:
	uv sync --extra dev

install-full:
	uv sync --extra all

run:
	uv run app.py

env:
	uv venv
