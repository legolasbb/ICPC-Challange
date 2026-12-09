UV ?= uv

.PHONY: setup test check verify demo icpc-demo icpc-audit build-cpp-runner test-runner

setup:
	$(UV) sync --locked

test:
	$(UV) run --locked python -m unittest discover -s tests -v

check:
	$(UV) run --locked ruff check .
	$(UV) run --locked ruff format --check .

verify: check test
	$(UV) run --locked python -m unittest tests/test_e2e_smoke.py -v

demo:
	$(UV) run --locked challenge-lab demo

icpc-demo:
	$(UV) run --locked python -m challenge_lab.icpc_live --demo

icpc-audit:
	$(UV) run --locked challenge-lab audit --suite stress --check-warnings --verify-scorer

CPP_RUNNER_IMAGE ?= challenge-lab-cpp-runner:v1
RUNNER_IMAGE ?= challenge-lab-runner:test
RUNNER_PLATFORM ?= linux/amd64

build-cpp-runner:
	docker build --platform "$(RUNNER_PLATFORM)" --tag "$(CPP_RUNNER_IMAGE)" - < deploy/cpp-runner.Dockerfile
	docker image inspect --format '{{.Os}}/{{.Architecture}} {{.Id}}' "$(CPP_RUNNER_IMAGE)"

test-runner:
	docker build --platform "$(RUNNER_PLATFORM)" --tag "$(RUNNER_IMAGE)" - < deploy/runner.Dockerfile
	test "$$(docker image inspect --format '{{.Os}}/{{.Architecture}}' "$(RUNNER_IMAGE)")" = "$(RUNNER_PLATFORM)"
	CHALLENGE_LAB_RUNNER_IMAGE="$$(docker image inspect --format '{{.Id}}' "$(RUNNER_IMAGE)")" \
		$(UV) run --locked python -m unittest discover -s tests/runner -v
