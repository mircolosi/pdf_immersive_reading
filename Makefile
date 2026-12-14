.PHONY: docker lint format check test install install-dev run env

PORT ?= 3320
DOCS ?= $(CURDIR)
PDF  ?=

# DOCS is always mounted read-only at /docs; PDF names a file inside it and
# expands to nothing when unset, so the same line covers both cases.
docker:
	docker build -t pdf-immersive-reading .
	docker run --rm -t -p $(PORT):$(PORT) -e PORT=$(PORT) -v "$(DOCS)":/docs:ro pdf-immersive-reading $(PDF:%=/docs/%)

lint:
	ruff check . --fix

format:
	ruff format .

check: lint format test

test:
	python tests/test_pipeline.py

install:
	pip install -e .
 
install-dev:
	pip install -e ".[dev]"

install-full:
	pip install -e ".[all]"

run:
	python app.py

env:
	python -m venv .venv