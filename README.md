# Challenge Lab

Challenge Lab is a proof of concept for fully automating an ICPC Challenge competition. It orchestrates LLM agents through a **deterministic Python script** and backs the workflow with **deterministic testing**.

The entire codebase was built through agentic orchestration - a deliberate choice to get the most out of coding agents and rapidly prototype a working competition system rather than hand-crafting a long-term production codebase.

## How It Was Built

Development used a separate multi-agent orchestration workflow outside the repository. A coordinator managed the dependency graph and shared contracts, dispatching work across distinct agent roles: **implementation agents** wrote each module, **independent reviewer agents** (running in fresh sessions with no access to the author's context) audited the exact commit and reproduced edge cases, and **repair agents** fixed confirmed defects with regression tests.

The review gates were the most important part of making agent-written code reliable. Early pull requests went through multiple rounds of independent agent review alongside Linux CI (tested against a fake provider with no live LLM calls), catching subtle bugs in crash recovery, approvals, Docker cleanup, and secret handling. Once the core system was stable, the gate shifted to blocking only on critical issues - broken builds, data corruption, or security bugs - so the project could ship without getting stuck in endless polish. Every merge to `main` remained manual.

## Why Antigravity & a Python Controller?

The project runs agents through **Antigravity (`agy`)** instead of calling model APIs directly because it is readily available and affordable for students. A direct API integration would have been much simpler, but financially out of reach at competition scale.

That constraint also shaped the Python controller. With unlimited usage, a simple continuous agent loop would be enough. Under real usage limits and rate-limit cooldowns, a deterministic controller is needed to enforce call budgets, wait out quota resets, pause and resume without losing state, and gate candidate promotions on deterministic local scoring instead of letting an open-ended loop burn through quota.

## How the Loop Works

The optimization loop splits work across three specialized agent roles: a **strategist** that decides whether to refine the current best solution or explore a new direction, an **algorithm designer** that proposes new approaches when exploring, and an **implementer** that edits `solution.cpp` in an isolated workspace.

To support long-running campaigns without exhausting agent context windows, every candidate algorithm, evaluation result, and note is saved in **SQLite** rather than kept inside long-lived agent sessions. Each turn starts fresh with only the current incumbent and the relevant recent context pulled from the database.

Operators can also step in at any time - pausing the loop, switching between supervised and autonomous modes, injecting context or directives, or logging official Codeforces scores and failed tests - which are saved to the database and fed directly into the next turn to guide the agents.

```mermaid
flowchart TD
    Operator["Operator (CLI / Dashboard over SSH)"] <-->|Unix Socket| Controller["Python Controller"]
    Controller <--> Store[("SQLite Store (Algorithms, Scores, Notes)")]
    Controller -->|incumbent + recent context| Strategist["Strategist Agent (plan)"]
    Strategist -->|EXPLORE| Designer["Algorithm Designer (plan)"]
    Strategist -->|REFINE| Implementer["Implementer Agent (accept-edits)"]
    Designer --> Implementer
    Implementer -->|solution.cpp| Eval["Deterministic C++ Evaluator (Docker)"]
    Eval -->|verified score & promotion| Controller
    Tuner["Tuner & Stress Auditor (Parallel, LLM-Free)"] <--> Store
    Tuner --> Eval
```

## Deployment & Remote Dashboard

During the competition, the system ran on an **AWS EC2** instance, with C++ compilation and scoring isolated in Docker. A lightweight, loopback-only dashboard (`challenge_lab.dashboard`) accessed over an SSH tunnel provided remote monitoring, candidate downloads, and a way to send directives and Codeforces feedback to the agents.

## Running the Project

Requires Python 3.13, `uv` (0.13.7), `make`, and Docker (for C++ evaluation).

### Setup & Offline Dry Runs

```sh
make setup
make verify      # lint, unit tests, and e2e smoke test
make icpc-demo   # offline C++ dry run (no live LLM calls)
```

### Live Agent Loop & Dashboard

```sh
# 1. Build the isolated C++ runner image
make build-cpp-runner
export CPP_RUNNER_IMAGE="$(docker image inspect --format '{{.Id}}' challenge-lab-cpp-runner:v1)"

# 2. Start the live controller (starts paused after scoring the baseline)
uv run --locked python -m challenge_lab.icpc_live \
  --state-dir "$HOME/.local/state/challenge-lab-icpc/state" \
  --socket "$HOME/.local/state/challenge-lab-icpc/run/control.sock" \
  --campaign icpc-routing \
  --suite dev \
  --runner-image "$CPP_RUNNER_IMAGE" \
  --agy-settings "$HOME/.config/agy/settings.json" \
  --neon-model "<NEON_MODEL_ID>" \
  --carbon-model "<CARBON_MODEL_ID>" \
  --implementer-model "<IMPLEMENTER_MODEL_ID>"

# 3. Start the remote dashboard (forward port 8787 via SSH: ssh -N -L 8787:127.0.0.1:8787 USER@EC2_HOST)
uv run --locked python -m challenge_lab.dashboard \
  --socket "$HOME/.local/state/challenge-lab-icpc/run/control.sock" \
  --campaign icpc-routing --host 127.0.0.1 --port 8787
```

You can control the loop from the dashboard or the `challenge-lab` CLI (`status`, `resume supervised`, `set-mode autonomous`, `command instruct`, `export`).

### Fine-Tuning & Stress Testing (Parallel or LLM-Free)

Parameter fine-tuning and stress auditing run **in parallel with, or completely independently of, the LLMs** - great for using spare CPU cores or keeping optimization going without touching model quota:

```sh
# Discover tunable parameters and run multi-core fine-tuning
export STATE_DIR="$HOME/.local/state/challenge-lab-icpc/state"
uv run --locked challenge-lab tune-discover --state-dir "$STATE_DIR" --campaign icpc-routing --out params.json
uv run --locked challenge-lab tune --state-dir "$STATE_DIR" --campaign icpc-routing --spec params.json --suite dev --workers 4 --promote

# Stress-test and audit candidates (determinism, warnings, scorer checks)
make icpc-audit
```

## What to Improve in a Long-Term Version

- **Skip Docker for C++ evaluation on Linux.** Wrapping compilation and execution in Docker adds setup friction and per-run startup overhead that isn't really necessary on a dedicated EC2 host. Running `g++` directly (`LocalCppRunner`) with OS-level resource limits (`ulimit` / `systemd-run`) would be simpler and faster, especially during heavy tuning and auditing.
- **Replace the fragile `agy` CLI integration.** Driving agents through a CLI wrapper is inherently brittle - flags, output formats, and behavior can break across `agy` updates. A long-term version would use a stable API directly instead of wrapping a moving CLI.

## More Docs

- [EC2 Quickstart](deploy/ICPC_QUICKSTART.md) - full competition setup and commands
- [Operations Runbook](deploy/RUNBOOK.md) - `tmux`/`systemd` setup and CLI reference
- [Dashboard Guide](docs/dashboard.md) - remote dashboard and security model
