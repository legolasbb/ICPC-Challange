# AWS EC2 `m7i-flex.large` Runbook

Run the persistent offline toy campaign on an AWS EC2 `m7i-flex.large`
(`Linux x86_64`, Ubuntu or Amazon Linux). Use Python 3.13, uv, Make, Git,
Docker and tmux. Keep competition submissions manual.

## 1. Host checks and offline verification

Run these commands from the home directory of the EC2 user that will own the
controller and its state.

```sh
uname -sm && nproc && free -h && df -h /
python3 --version
uv --version
docker --version
docker info --format '{{.OSType}}/{{.Architecture}} seccomp={{.SecurityOptions}}'

cd "$HOME"
git clone https://github.com/legolasbb/ICPC-Challange.git
cd ICPC-Challange
make setup
make verify
make demo
make test-runner
```

`make demo` exercises the Unix socket, a regression, promotion, the five-call
campaign cap, and verified export. The fake workflow uses a deterministic
fixture evaluator. `make test-runner` exercises Docker isolation separately.

## 2. Optional real worker preflight

After `make setup`, use these checks from the checkout if an official
integration is being prepared. Sign in to the installed `agy` privately, then
verify that the settings JSON disables paid credits with
`"useG1Credits": false` and that the sandbox and tool policy are approved.

```sh
cd "$HOME/ICPC-Challange"
AGY_BIN="$(command -v agy)"
AGY_VERSION="$("$AGY_BIN" --version)"
AGY_SETTINGS="$HOME/.config/agy/settings.json"
WORKER_WORKSPACE="$HOME/.local/state/challenge-lab/worker-workspace"
mkdir -p -m 700 "$WORKER_WORKSPACE"

"$AGY_BIN" models
"$AGY_BIN" usage --json
uv run --locked python -m challenge_lab.provider_worker preflight \
  --executable "$AGY_BIN" \
  --workspace "$WORKER_WORKSPACE" \
  --version "$AGY_VERSION" \
  --settings "$AGY_SETTINGS" \
  --verified-tool-policy
```

Preflight verifies the worker and discovers model IDs. The persistent service
below uses fake inference exclusively.

## 3. Run the Controller Persistently

Use either service option with a private state directory. A new campaign starts
paused. Reuse the same directory and campaign ID to retain the incumbent,
budget usage, approvals, and selected mode across a restart.

### Option A: tmux

```sh
export LAB_ROOT="$HOME/.local/state/challenge-lab"
mkdir -p -m 700 "$LAB_ROOT/state" "$LAB_ROOT/run"
export LAB_SOCK="$LAB_ROOT/run/control.sock"

tmux new -s icpc
# Inside tmux:
cd "$HOME/ICPC-Challange"
uv run --locked challenge-lab serve \
  --fake-workflow \
  --campaign toy \
  --state-dir "$HOME/.local/state/challenge-lab/state" \
  --socket "$HOME/.local/state/challenge-lab/run/control.sock"
```

Detach anytime with `Ctrl-b` then `d`. Reattach with `tmux attach -t icpc`.

### Option B: user-level systemd

Enable lingering once so the user service survives SSH logout and EC2 reboots:

```sh
sudo loginctl enable-linger "$USER"
mkdir -p -m 700 "$HOME/.config/systemd/user" "$HOME/.local/state/challenge-lab/state" "$HOME/.local/state/challenge-lab/run"

LAB_UV="$(command -v uv)"
cat <<EOF > "$HOME/.config/systemd/user/challenge-lab.service"
[Unit]
Description=Challenge Lab Controller
After=network-online.target

[Service]
Type=simple
WorkingDirectory=%h/ICPC-Challange
ExecStart=$LAB_UV run --locked challenge-lab serve --fake-workflow --campaign toy --state-dir %h/.local/state/challenge-lab/state --socket %h/.local/state/challenge-lab/run/control.sock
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
mkdir -p -m 700 "$HOME/exports"
cd "$HOME/ICPC-Challange"
```

| Goal | Command |
| --- | --- |
| Check health / readiness | `uv run --locked challenge-lab readiness --socket "$LAB_SOCK"` |
| View status, mode, score, budget | `uv run --locked challenge-lab status --campaign "$CAMPAIGN" --socket "$LAB_SOCK"` |
| Pause further dispatch | `uv run --locked challenge-lab pause --campaign "$CAMPAIGN" --socket "$LAB_SOCK"` |
| Resume in an explicit mode | `uv run --locked challenge-lab resume supervised --campaign "$CAMPAIGN" --socket "$LAB_SOCK"` |
| Set mode directly (`paused`, `manual`, `supervised`, `autonomous`, `benchmark_only`) | `uv run --locked challenge-lab set-mode autonomous --campaign "$CAMPAIGN" --socket "$LAB_SOCK"` |
| Send an operator directive | `uv run --locked challenge-lab command instruct '{"priority":"directive","text":"Focus on greedy heuristics."}' --campaign "$CAMPAIGN" --socket "$LAB_SOCK"` |
| Update call/trial limits | `uv run --locked challenge-lab command update_limits '{"max_calls":5,"reserve_calls":1,"max_trials":10}' --campaign "$CAMPAIGN" --socket "$LAB_SOCK"` |
| Inspect candidates | `uv run --locked challenge-lab page candidates --campaign "$CAMPAIGN" --socket "$LAB_SOCK"` |
| Replay audit events | `uv run --locked challenge-lab replay --after 0 --campaign "$CAMPAIGN" --socket "$LAB_SOCK"` |
| Drain queue cleanly | `uv run --locked challenge-lab drain --campaign "$CAMPAIGN" --socket "$LAB_SOCK"` |
| Request hard stop | `uv run --locked challenge-lab stop --confirm --campaign "$CAMPAIGN" --socket "$LAB_SOCK"` |
| Export verified best candidate (`export_best`) | `uv run --locked challenge-lab export --campaign "$CAMPAIGN" --socket "$LAB_SOCK" --output "$HOME/exports/best-$(date +%Y%m%d-%H%M%S)"` |

In supervised mode, `status` exposes the pending proposal's `id` and `hash`.
Approve those exact values using the authenticated Unix socket.

```sh
uv run --locked challenge-lab command approve \
  '{"proposal_id":"<id from status>","proposal_hash":"<hash from status>"}' \
  --campaign "$CAMPAIGN" --socket "$LAB_SOCK"
```

After the fixture's second trial, `status` reports the promoted score and
`call_budget_exhausted`. `export` verifies the source and manifest by SHA-256
before writing them to a new private directory. Use the same state and socket
paths after a service restart. An interrupted, uncertain attempt requires
reconciliation before further inference.

## 5. Official ICPC Challenge integration

`serve --fake-workflow` runs the toy adapter. An official campaign requires a
separate integration before live inference can be enabled.

1. Implement a `CandidateEvaluator` using the official input format, validator,
   scorer, and comparison. Freeze the development and protected suites and
   pin the isolated `DockerRunner` image. Add any required compiler to
   `deploy/runner.Dockerfile`.
2. Wire the evaluator and preflight-verified provider into a controller runtime.
   Create its campaign with the official spec and evaluation hashes,
   `synthetic=False`, and the evaluated baseline. Configure the allowed source
   paths, model bindings, candidate entrypoint, and call limits.
3. Validate that wiring with fake inference, including promotion and export.
   After operator approval for live operation, start the official campaign
   paused, verify its limits, exercise supervised mode with scoped approvals,
   and then choose autonomous mode when ready. Export verified source for
   manual submission.
