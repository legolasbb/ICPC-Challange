UV ?= uv

.PHONY: setup test check

setup:
	$(UV) sync --locked

test:
	$(UV) run --locked python -m unittest discover -s tests -v

check:
	$(UV) run --locked ruff check .
	$(UV) run --locked ruff format --check .

RUNNER_IMAGE ?= challenge-lab-runner:test
RUNNER_PLATFORM ?= linux/amd64

.PHONY: test-runner
test-runner:
	docker build --platform "$(RUNNER_PLATFORM)" --tag "$(RUNNER_IMAGE)" - < deploy/runner.Dockerfile
	test "$$(docker image inspect --format '{{.Os}}/{{.Architecture}}' "$(RUNNER_IMAGE)")" = "$(RUNNER_PLATFORM)"
	CHALLENGE_LAB_RUNNER_IMAGE="$$(docker image inspect --format '{{.Id}}' "$(RUNNER_IMAGE)")" \
		$(UV) run --locked python -m unittest discover -s tests/runner -v
