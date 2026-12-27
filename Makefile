.PHONY: lint fmt test ci \
       lint-python fmt-python test-python \
       help

CI := scripts/ci.sh

# --- Composite targets ---

lint:           ## Run all linters
	@$(CI) lint

fmt:            ## Run all formatters
	@$(CI) fmt

test:           ## Run pytest
	@$(CI) test-python

ci:             ## Full CI pipeline (lint + test)
	@$(CI) ci

# --- Python ---

lint-python:    ## Ruff check
	@$(CI) lint-python

fmt-python:     ## Ruff format + fix
	@$(CI) fmt-python

test-python:    ## Pytest
	@$(CI) test-python

# --- Help ---

help:           ## Show this help
	@grep -E '^[a-zA-Z_-]+:.*?## ' $(MAKEFILE_LIST) | sort | awk 'BEGIN {FS = ":.*?## "}; {printf "  \033[36m%-22s\033[0m %s\n", $$1, $$2}'
