# Antigravity worker

The toy command continues to use `MockProvider`. Provider unit tests and the pull request worker image use a standalone fake executable. The fake exercises the subprocess, response validation and accounting without accounts or network access.

## Controller integration

Create one `AntigravityWorker` for the reviewed executable, its isolated workspace and the controller's clock. Map each enabled `Role` to an exact `ModelBinding(model, pool, effort)` from the account preflight. Several models can share a pool. Effort is recorded as operator-supplied metadata. The adapter sends the configured model ID and accepts a successful response only when it reports the same ID.

Construct `ProviderBudget` using one `PoolPolicy(max_calls, reserve_calls)` per pool. Supply the controller's existing SQLite connection to `SQLiteBudgetStore(connection, account_slot)`. Use a stable label such as `primary` for the account slot and share that budget across campaigns. The adapter expects globally unique job IDs for dispatch attempts. The controller runs provider calls on the connection's owning thread and outside any open transaction. The store commits the reservation before the executable runs.

Pass the budget, current campaign mode callback, role mapping and a durable attempt recorder to `AntigravityProvider`. The recorder receives the bound result, result hash, model, effort, conversation ID, usage counters, latency, exit code and redacted stderr when available. It runs before a definitive attempt releases its reservation. An exception while recording leaves the reservation intact.

Call `refresh_usage()` to observe quota outside a model attempt. The returned redacted snapshot can be recorded in the controller's observation history. In paused and benchmark-only modes, the adapter blocks inference and usage observations. `run_attempt(job, reserve_approved=True)` spends reserve only when the controller has granted that approval. A known throttle gates the shared pool through its reset and until a fresh supported quota observation. An unknown throttle or an unrecognized quota output blocks inference in the affected pool. The adapter never runs an automatic inference retry. Recover an ambiguous launch by inspecting the recorded attempt and provider state before calling `budget.reconcile(job.job_id)`. Reconciliation keeps the existing charge and ID. Any eligible later attempt needs a new controller job ID.

## Prepare a Linux AMD64 worker

Run the following checks on the intended native Linux x86_64 host. Review the official executable and record its full version line and SHA-256 independently before using it. Place only the reviewed executable, named `agy`, in the executable context directory. The Dockerfile checks the hash and verifies the version and required help flags as UID 10002 with networking disabled. Keep the executable and application layers read-only for that UID.

```sh
test "$(uname -sm)" = "Linux x86_64"
docker build --platform linux/amd64 --file deploy/worker.Dockerfile \
  --build-context "worker_cli=$WORKER_CLI_DIR" \
  --build-arg "AGY_SHA256=$REVIEWED_AGY_SHA256" \
  --build-arg "AGY_VERSION=$REVIEWED_AGY_VERSION" \
  --tag challenge-worker:qualified .
docker image inspect --format '{{.Os}}/{{.Architecture}} {{.Id}}' challenge-worker:qualified
docker run --rm --network none --read-only --cap-drop ALL \
  --security-opt no-new-privileges challenge-worker:qualified verify-binary \
  --workspace /workspace --version "$REVIEWED_AGY_VERSION"
```

The authenticated runtime needs a dedicated persistent home, an unlocked Secret Service keyring and its D-Bus session at the same UID. Check OAuth under the actual worker identity, and verify headless access after disconnect and after a separately approved restart and reboot. Keep the credential home apart from the isolated workspace. Restrict network egress to the required service endpoints, and keep the controller data, Docker socket and evaluation orchestration outside the worker. Verify the effective configuration denies commands, file access and writes, external tools and extra Google AI credits. Complete the private OAuth and mode setup using the provider's [CLI installation instructions](https://antigravity.google/docs/cli/install/).

The watchdog stops the local executable's process group. For a containerized runtime, qualify a launch path that also stops an orphaned request inside the container on timeout or controller restart.

If the container cannot retain an unlocked keyring across restart, use the same reviewed binary natively under a dedicated Linux account with a persistent systemd user session. Set its private home, D-Bus address and runtime directory for the service identity. Use the same isolated workspace and deny policies. Keep evaluation in its separate container. A native worker that needs someone to sign in again after reboot remains unavailable for unattended use.

## Qualify the installed CLI

The separate operator command below verifies configured credits, the exact version, required help flags and model catalogue. Set `AGY_SETTINGS` to the verified effective settings file containing `"useG1Credits": false`. Use `--verified-tool-policy` only after independently checking the sandbox and deny policy on that worker. The subprocess inherits the account's home and keyring session variables from an allowlist and omits API keys and cloud credential variables.

```sh
uv run --locked python -m challenge_lab.provider_worker preflight \
  --executable "$REVIEWED_AGY" --workspace "$WORKER_WORKSPACE" \
  --version "$REVIEWED_AGY_VERSION" --settings "$AGY_SETTINGS" --verified-tool-policy
```

The catalogue fixture uses one model ID per line. The quota fixture only authorizes dispatch for an unambiguous row such as `shared: 50 calls remaining; resets at 2050-01-01T04:00:00Z`. The response fixture covers a final JSON envelope with `status: "SUCCESS"`, the selected `model`, an empty `tool_calls` array, and a `response` containing a bound `JobResult`. Retain redacted quota output and leave the account gate pending if the installed CLI uses a different format. Update the parser with reviewed, sanitized fixtures before enabling inference in a campaign.

The live smoke command requires explicit operator authorization for each invocation. It verifies preflight again and submits one bounded synthetic job to one selected model. It skips quota observation and prints only the status, model, readiness and whether reconciliation is needed. Use it once per approved check to verify actual entitlement and the response envelope. Treat unsupported output, a missing model or any observed tool activity as a failed gate.

```sh
uv run --locked python -m challenge_lab.provider_worker live-smoke \
  --executable "$REVIEWED_AGY" --workspace "$WORKER_WORKSPACE" \
  --version "$REVIEWED_AGY_VERSION" --settings "$AGY_SETTINGS" --verified-tool-policy \
  --model "$VERIFIED_MODEL_ID" --allow-one-live-call
```
