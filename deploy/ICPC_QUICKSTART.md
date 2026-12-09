# ICPC Multi-Agent Collaboration Routing (C++) — EC2 Quickstart

Copy-paste commands to start optimizing `solution.cpp` on AWS EC2 `m7i-flex.large` as soon as the PRs are merged.

## 1. Build & Pin the Isolated C++ Docker Runner Image

```sh
make build-cpp-runner
export CPP_RUNNER_IMAGE="$(docker image inspect --format '{{.Id}}' challenge-lab-cpp-runner:v1)"
echo "$CPP_RUNNER_IMAGE"
```

## 2. Offline C++ End-to-End Dry Run (Zero Live Inference)

Compiles `problems/multi_agent_routing/baseline/solution.cpp`, runs fake `agy` editing `solution.cpp`, verifies compile-error protection, promotion, and `export_best`:

```sh
make icpc-demo
```

## 3. Launch the Live C++ Agent Loop in `tmux`

Window 1 — Live controller + Neon (plan) + Carbon (plan) + Implementer (accept-edits) + Docker C++ evaluator:

```sh
export LAB_ROOT="$HOME/.local/state/challenge-lab-icpc"
mkdir -p -m 700 "$LAB_ROOT/state" "$LAB_ROOT/run"
export LAB_SOCK="$LAB_ROOT/run/control.sock"
export AGY_SETTINGS="$HOME/.config/agy/settings.json"   # must contain {"useG1Credits": false}

# Replace model IDs with exact IDs from `agy models`
uv run --locked python -m challenge_lab.icpc_live \
  --state-dir "$LAB_ROOT/state" \
  --socket "$LAB_SOCK" \
  --campaign icpc-routing \
  --suite dev \
  --runner-image "$CPP_RUNNER_IMAGE" \
  --agy-settings "$AGY_SETTINGS" \
  --neon-model "<NEON_MODEL_ID>" \
  --carbon-model "<CARBON_MODEL_ID>" \
  --implementer-model "<IMPLEMENTER_MODEL_ID>" \
  --shared-calls 40 \
  --implementer-calls 40 \
  --reserve-calls 2
```

*(Pass `--cases-dir /path/to/official_inputs` to evaluate on custom `.in` files instead of the built-in `--suite dev` / `--suite full` benchmark.)*

Window 2 — Private loopback dashboard (optional, connect via `ssh -N -L 127.0.0.1:8787:127.0.0.1:8787 USER@EC2_HOST`):

```sh
uv run --locked python -m challenge_lab.dashboard \
  --socket "$LAB_SOCK" \
  --campaign icpc-routing \
  --host 127.0.0.1 \
  --port 8787
```

## 4. Start Supervised → Autonomous & Export Best `solution.cpp`

The campaign starts **paused** after establishing the baseline C++ score.

```sh
# Check baseline score & status:
uv run --locked challenge-lab status --campaign icpc-routing --socket "$LAB_SOCK"

# Run 1 supervised cycle (automatically pauses after 1 trial so you can inspect):
uv run --locked challenge-lab resume supervised --campaign icpc-routing --socket "$LAB_SOCK"

# Switch to autonomous mode once satisfied:
uv run --locked challenge-lab set-mode autonomous --campaign icpc-routing --socket "$LAB_SOCK"

# Steer anytime with a directive:
uv run --locked challenge-lab command instruct \
  '{"priority":"directive","text":"Focus on O(1) delta simulated annealing with 1-shift and block relocation moves."}' \
  --campaign icpc-routing --socket "$LAB_SOCK"

# Export the verified best solution.cpp for manual Codeforces submission:
uv run --locked challenge-lab export \
  --campaign icpc-routing --socket "$LAB_SOCK" \
  --output "$HOME/exports/icpc-best-$(date +%Y%m%d-%H%M%S)"
```

*(You can also click **Download Best Solution** directly in the dashboard at `http://127.0.0.1:8787`, submit on Codeforces, and enter the official score + first failed test in the **Codeforces Submission & Feedback** card to steer the next agent turn automatically.)*

## 5. LLM-Independent Compute: Parameter Fine-Tuning & Stress Auditing

When you hit your weekly LLM token limit (or want to use spare server CPUs between LLM turns), you can run **100% LLM-free** multi-core parameter tuning and randomized stress audits directly on exported `.cpp` files or on your live campaign `Store`.

### Discover & Fine-Tune Parameters

Annotate constants in `solution.cpp` with `// @tune(low, high)` (supports `int`, `log`, or `[v1, v2, v3]` choices), or let `tune-discover` auto-detect safe numeric constants:

```sh
# 1. Inspect tunable parameters in your campaign incumbent (or pass --source solution.cpp):
uv run --locked challenge-lab tune-discover \
  --state-dir "$LAB_ROOT/state" \
  --campaign icpc-routing \
  --out params.json

# 2. Run multi-core hybrid tuning with holdout generalization check & auto-promotion:
uv run --locked challenge-lab tune \
  --state-dir "$LAB_ROOT/state" \
  --campaign icpc-routing \
  --spec params.json \
  --suite dev \
  --holdout-random 20 --holdout-seed 9999 \
  --strategy hybrid \
  --max-evals 80 \
  --workers 4 \
  --runner-image "$CPP_RUNNER_IMAGE" \
  --output "$HOME/exports/tuned_solution.cpp" \
  --report "$HOME/exports/tune_report.json" \
  --promote
```

### Stress-Test All Implementations & Diagnose Weakest Areas

Run edge cases, adversarial stress families (`ultra_tight_budget`, `narrow_intervals`, `dense_dag`, `high_risk_traps`, `extreme_scale`), and fresh randomized instances across all stored candidates (or multiple `.cpp` files) to find bottlenecks and portfolio gaps:

```sh
# Audit all stored candidates in your campaign on the stress suite + 30 fresh random cases:
uv run --locked challenge-lab audit \
  --state-dir "$LAB_ROOT/state" \
  --campaign icpc-routing \
  --suite stress \
  --extra-random 30 --seed 2026 \
  --workers 4 \
  --check-warnings \
  --verify-scorer \
  --check-determinism 5 \
  --json-out "$HOME/exports/audit_report.json"
```


