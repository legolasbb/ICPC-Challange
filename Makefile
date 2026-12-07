UV ?= uv

.PHONY: setup test check

setup:
	$(UV) sync --locked

test:
	$(UV) run --locked python -m unittest discover -s tests -v

check:
	$(UV) run --locked ruff check .
	$(UV) run --locked ruff format --check .
