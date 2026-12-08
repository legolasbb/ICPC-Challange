# AWS EC2 `m7i-flex.large` Runbook

Lean copy-paste instructions to verify and run `challenge-lab` on an AWS EC2 `m7i-flex.large` (`Linux x86_64`, Ubuntu 24.04 or Amazon Linux). `challenge-lab` delegates real coding tasks to the unmodified `agy` CLI (v1.5.25+) inside isolated candidate workspaces (`--sandbox --mode accept-edits` for coding, `--mode plan` for read-only planning), complying with Google Antigravity ToS Section 6. Never copy private planning docs or secrets onto the host, and keep all competition submissions manual.

---

## 1. Host & `agy` Preflight

SSH into your EC2 instance and confirm tools, resources, and `agy` CLI capabilities:

```sh
uname -sm && nproc && free -h && df -h /
python3 --version
docker --version
uv --version
agy --version
```

Confirm your user can talk to the local Docker daemon (re-login after `usermod -aG docker $USER` if needed):

```sh
docker info --format '{{.OSType}}/{{.Architecture}} seccomp={{.SecurityOptions}}'
```

Sign in to `agy` privately in your SSH session, verify available models and quota JSON, and confirm extra paid credits are disabled (`"useG1Credits": false` in your verified `AGY_SETTINGS` JSON file):

```sh
agy models
agy usage --json
```

Run the built-in worker preflight and an optional single read-only (`--mode plan`) smoke check:

```sh
# Replace paths/values with your installed agy binary, settings JSON, and discovered model ID
export AGY_BIN="$(command -v agy)"
export AGY_VERSION="$("$AGY_BIN" --version)"
export AGY_SETTINGS="$HOME/.config/agy/settings.json"
export WORKER_WORKSPACE="$HOME/.local/state/challenge-lab/worker-workspace"
mkdir -p -m 700 "$WORKER_WORKSPACE"

uv run --locked python -m challenge_lab.provider_worker preflight \
  --executable "$AGY_BIN" \
  --workspace "$WORKER_WORKSPACE" \
  --version "$AGY_VERSION" \
  --settings "$AGY_SETTINGS" \
  --verified-tool-policy

# Optional single live call (--mode plan) to confirm entitlement for a discovered model ID:
uv run --locked python -m challenge_lab.provider_worker live-smoke \
  --executable "$AGY_BIN" \
  --workspace "$WORKER_WORKSPACE" \
  --version "$AGY_VERSION" \
  --settings "$AGY_SETTINGS" \
  --verified-tool-policy \
  --model "<VERIFIED_MODEL_ID>" \
  --allow-one-live-call
```

---

## 2. Clone & Offline Verification (Zero Live Inference)

```sh
git clone https://github.com/legolasbb/ICPC-Challange.git
cd ICPC-Challange
make setup
make verify   # ruff check + format check + unit tests + E2E smoke (fake agy only)
make demo     # <1 min toy campaign: startup, directive, regression guard, promotion, export_best
```

Verify Docker candidate isolation on native Linux `x86_64`:

```sh
make test-runner
```

---

## 3. Run the Controller Persistently

### Option A: `tmux` (Fastest)

```sh
export LAB_ROOT="$HOME/.local/state/challenge-lab"
mkdir -p -m 700 "$LAB_ROOT/state" "$LAB_ROOT/run"
export LAB_SOCK="$LAB_ROOT/run/control.sock"

tmux new -s icpc
# Inside tmux:
cd "$HOME/ICPC-Challange"
uv run --locked challenge-lab serve \
  --synthetic \
  --campaign toy \
  --state-dir "$HOME/.local/state/challenge-lab/state" \
  --socket "$HOME/.local/state/challenge-lab/run/control.sock"
```

Detach anytime with `Ctrl-b` then `d`. Reattach with `tmux attach -t icpc`.

### Option B: Optional Single User-Level `systemd` Unit

Enable lingering once so the user service survives SSH logout and EC2 reboots:

```sh
sudo loginctl enable-linger "$USER"
mkdir -p -m 700 "$HOME/.config/systemd/user" "$HOME/.local/state/challenge-lab/state" "$HOME/.local/state/challenge-lab/run"

cat <<'EOF' > "$HOME/.config/systemd/user/challenge-lab.service"
[Unit]
Description=Challenge Lab Controller
After=network-online.target

[Service]
Type=simple
WorkingDirectory=%h/ICPC-Challange
ExecStart=/usr/bin/env uv run --locked challenge-lab serve --synthetic --campaign toy --state-dir %h/.local/state/challenge-lab/state --socket %h/.local/state/challenge-lab/run/control.sock
Restart=on-failure
RestartSec=5
UMask=0077

[Install]
WantedBy=default.target
EOF

systemctl --user daemon-reload
systemctl --user enable --now challenge-lab.service
systemctl --user status challenge-lab.service
journalctl --user -u challenge-lab.service -f
```

---

## 4. Operator CLI Cheat Sheet

Set `LAB_SOCK` and `CAMPAIGN` in any SSH shell (or second `tmux` window):

```sh
export LAB_SOCK="$HOME/.local/state/challenge-lab/run/control.sock"
export CAMPAIGN="toy"
```

| Goal | Command |
| --- | --- |
| Check health / readiness | `uv run --locked challenge-lab health --socket "$LAB_SOCK"` |
| View status, mode, score, budget | `uv run --locked challenge-lab status --campaign "$CAMPAIGN" --socket "$LAB_SOCK"` |
| Pause (finishes active job, stops dispatch) | `uv run --locked challenge-lab pause --campaign "$CAMPAIGN" --socket "$LAB_SOCK"` |
| Resume in an explicit mode | `uv run --locked challenge-lab resume supervised --campaign "$CAMPAIGN" --socket "$LAB_SOCK"` |
| Set mode directly (`paused`, `manual`, `supervised`, `autonomous`, `benchmark_only`) | `uv run --locked challenge-lab set-mode autonomous --campaign "$CAMPAIGN" --socket "$LAB_SOCK"` |
| Send an operator directive | `uv run --locked challenge-lab command instruct '{"priority":"directive","text":"Focus on greedy heuristics."}' --campaign "$CAMPAIGN" --socket "$LAB_SOCK"` |
| Update call/trial limits | `uv run --locked challenge-lab command update_limits '{"max_calls":20,"reserve_calls":2,"max_trials":50}' --campaign "$CAMPAIGN" --socket "$LAB_SOCK"` |
| Inspect candidates / experiments / trials | `uv run --locked challenge-lab page candidates --campaign "$CAMPAIGN" --socket "$LAB_SOCK"` |
| Replay audit events | `uv run --locked challenge-lab replay --after 0 --campaign "$CAMPAIGN" --socket "$LAB_SOCK"` |
| Drain queue cleanly | `uv run --locked challenge-lab drain --campaign "$CAMPAIGN" --socket "$LAB_SOCK"` |
| Hard stop (pause + cancel active job) | `uv run --locked challenge-lab stop --confirm --campaign "$CAMPAIGN" --socket "$LAB_SOCK"` |
| Export verified best candidate (`export_best`) | `uv run --locked challenge-lab export --campaign "$CAMPAIGN" --socket "$LAB_SOCK" --output "$HOME/exports/best-$(date +%Y%m%d-%H%M%S)"` |

`export` creates a new `0700` directory containing `source` and `manifest.json`, both SHA-256 verified against the controller's immutable artifact store.

---

## 5. Plugging In the Official ICPC Challenge Adapter

Once the official problem statement, input format, validator, and scorer are published:

1. **Build and pin the runner image**: update `deploy/runner.Dockerfile` if the challenge needs a compiler (e.g., `g++`) or runtime packages, build it on EC2, and record its immutable `sha256:...` image ID (`docker image inspect --format '{{.Id}}' <image>`).
2. **Implement a `CandidateEvaluator` adapter** (matching `challenge_lab.workflow.CandidateEvaluator` in `src/challenge_lab/workflow.py`):
   - Freeze development and protected validation suites (analogous to `FrozenSuite` in `src/challenge_lab/evaluation.py`) with exact input hashes and official scoring rules.
   - Compile/execute candidates inside `DockerRunner` (never on the host) and return `EvaluationResult` / `PairedEvaluation` with the official comparison rule.
3. **Seed the baseline, role prompts, and campaign**:
   - Store the verified spec hash and frozen evaluation manifest hash in `Store.create_campaign(..., synthetic=False)`.
   - Customize role instructions in `prompts/strategist.md` (Neon, `--mode plan`), `prompts/designer.md` (Carbon, `--mode plan`), and `prompts/implementer.md` (Implementer, `--mode accept-edits`) if needed for the problem domain.
   - Pass the problem summary and `entrypoint` (e.g., `solver.py` or `main.cpp`) into `CampaignWorkflow` and call `bootstrap_baseline(...)`.
   - Each iteration copies the incumbent into a fresh isolated directory, runs Neon (`--mode plan`) and optionally Carbon (`--mode plan` on `EXPLORE` or stall), then invokes unmodified `agy --print <task> --sandbox --mode accept-edits --settings <settings> --disable-slash-commands`, verifies workspace safety & source hash, and scores deterministically in Docker.
4. **Run supervised first, then autonomous**:
   - Start with `--campaign <official-id>` in `paused` mode, verify `status` and `provider_budget` limits (`update_limits`), run one cycle in `supervised` mode, confirm candidate promotion and budget accounting, then switch to `autonomous` (`set-mode autonomous`).
   - Use `export` (`export_best`) to extract the winning `source` + `manifest.json` and submit manually on Codeforces.
