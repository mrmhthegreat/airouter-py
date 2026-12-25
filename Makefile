.DEFAULT_GOAL := help
.PHONY: help install test cover lint fmt docs build clean ui-deps serve

help:  ## Show this help
	@grep -E '^[a-zA-Z_-]+:.*## ' $(MAKEFILE_LIST) | awk -F':.*## ' '{printf "  %-10s %s\n", $$1, $$2}'

install:  ## Editable install with every extra
	pip install -e ".[server,dev]"

ui-deps:  ## Install jsdom for the web UI smoke test
	npm install --prefix tests/ui --no-audit --no-fund

test:  ## Run the test suite
	pytest

cover:  ## Tests with a coverage report
	pytest --cov --cov-report=term-missing

lint:  ## Ruff
	ruff check airouter tests examples

fmt:  ## Apply ruff's safe fixes
	ruff check airouter tests examples --fix

docs:  ## Rebuild docs/index.html and docs/openapi.json from docs/openapi.yaml
	python docs/tools/build_docs.py

build:  ## Build sdist and wheel, then check them
	python -m build && python -m twine check dist/*

serve:  ## Run the server on :8080
	airouter serve -addr :8080

clean:
	rm -rf build dist *.egg-info .pytest_cache .ruff_cache .coverage coverage.xml
