# Challenge Lab

This package provides an offline starting point for reproducible challenge experiments. It includes versioned job packets and results, a mock provider, and an exact solver for synthetic fixtures.

## Set up and check the package

Use Python 3.13, uv 0.13.7 and Make. A first install downloads the pinned development dependency if it is absent from the uv cache.

```sh
make setup
make check
make test
```

The pull request workflow runs these same checks on native Linux x86_64.

## Run a synthetic experiment

```sh
uv run --locked challenge-lab validate-config config/example.toml
uv run --locked challenge-lab toy --config config/example.toml --seed 42 --size 8 --count-limit 3
```

The toy task selects at most the given number of unique zero-based indices to maximize the sum of their positive values. The oracle enumerates combinations on inputs of up to 16 items and returns the lexicographically first optimum on a tie. The CLI reports the input, selection, score, and mock result as JSON. Synthetic case IDs use the reserved `toy:` prefix and derive from the case content. Reserve this prefix for synthetic campaigns.

The example TOML contains the supported mock provider and resource settings. CPU limits use millicores and memory limits use MiB. The loader rejects unknown keys, unsupported versions, or out-of-range values. The mock demo uses the configured job timeout and runs entirely in process.

## Job payloads

`challenge_lab.contracts.JobPacket` and `JobResult` serialize to bounded UTF-8 JSON with a schema version. Parse a worker result with `JobResult.from_json(message, job)` using the controller's original job packet. This checks the result against the job ID, parent, assigned role, evidence, and file allowlist. Treat the allowed paths as repository-relative POSIX paths and enforce filesystem confinement when opening files.

`MockProvider` accepts a `Clock`. Use `FixedClock` for deterministic deadline tests and `SystemClock` for the CLI.
