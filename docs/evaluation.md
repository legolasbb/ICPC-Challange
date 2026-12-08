# Synthetic evaluation

`challenge_lab.evaluation` implements the toy challenge. It ranks the sum of valid toy scores and keeps the incumbent on a tie. Invalid challenger output blocks the comparison from counting as an improvement. Infrastructure failures leave the comparison inconclusive. The official score is always unavailable.

The candidate receives one UTF-8 JSON object on stdin with `values` and `count_limit`. It returns one JSON array of unique, zero-based indices on stdout. Allowed selections contain at most `count_limit` indices. The trusted evaluator computes the score; stderr is diagnostic only.

```python
from challenge_lab.evaluation import ToyFixture, default_toy_suite, evaluate_pair

suite = default_toy_suite()
result = evaluate_pair(suite, ToyFixture.BASELINE, ToyFixture.CHALLENGER)
print(result.comparison.agent_summary())
```

Only those built-in fixtures run in process. To evaluate other Python sources, pass each `CandidateSource` to `DockerRunner.build` and pass both successful `BuiltCandidate` objects and the same runner to `evaluate_pair`. The launcher compiles and executes in separate disposable containers using the approved, local immutable image ID. It uses no source, dataset, or host mounts. It passes the selected input over stdin. Pin the image before building candidates, and retain the source and artifact hashes with the run. The controller owns persistent storage and incumbent decisions.

`FrozenSuite.private_manifest()` includes ordered inputs' hashes, generator and validation versions, seeds and resource limits. Save it within controller-only storage. `FrozenSuite.replay()` verifies exact regeneration. Generate qualification and confirmation suites privately and use `agent_summary()` for outward serialization. The built-in suite contains public smoke and development inputs. A protected candidate necessarily receives the current input and can disclose it to the trusted runner in stdout or stderr. Keep those bytes and their hashes out of agent-facing reports.

## Run the Docker checks

On a native Linux x86_64 host with Docker and the project dependencies installed:

```sh
make test-runner
```

The target builds the pinned image with an empty build context and verifies the image architecture. It runs the startup, isolation, output-limit, timeout, failure, and cleanup tests against the local image ID. For an explicit local Unix socket, set `CHALLENGE_LAB_RUNNER_SOCKET` and select the same daemon for the Docker CLI used by Make. On Apple silicon, `make test-runner RUNNER_PLATFORM=linux/arm64` checks an ARM64 development image. Runner timings are observations and do not affect toy rankings.

Container creation and readiness have a startup budget of up to ten seconds or the configured job timeout, whichever is smaller. The trusted wrapper signals readiness before candidate work starts. A startup failure or a lost attachment to a container that has already exited makes the evaluation inconclusive. The image's watchdog bounds the candidate's lifetime if the controller dies during a run.

The runner records each container name before issuing Docker create. The records live under `~/.local/state/challenge-lab/runner`, grouped by daemon ID. The controller can pass a persistent, private `state_directory` to `DockerRunner`. Keep that directory across controller restarts. On the next dispatch, the runner reconciles the recorded names before making another create request. If an unacknowledged create still has no removable container, dispatch stays blocked. For a record that remains blocked, stop dispatch and verify that the original daemon can no longer complete the request, such as after a confirmed daemon restart. Check the exact recorded name for a container carrying `challenge-lab.runner=v1`, remove it if present, and then clear the record.
