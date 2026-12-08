# Private Dashboard

Lightweight, zero-dependency, loopback-only web console for observing and steering a running `challenge-lab` controller over SSH.

## Security model
- Binds **only** to loopback (`127.0.0.1`, `::1`, or `localhost`). Never open port `8787` in AWS Security Groups.
- Talks **only** to the controller's local Unix socket (`--socket`). Stopping or restarting the dashboard never interrupts the controller or active jobs.
- Requires sign-in with an operator token (`--token-file` with mode `0600`, `CHALLENGE_LAB_DASHBOARD_TOKEN`, or a generated one-time token printed to stderr).
- Uses `HttpOnly; SameSite=Strict` session cookies, same-origin `Host`/`Origin` checks, `X-CSRF-Token` validation on all mutations (`POST` only), CSP headers, and safe `textContent` DOM rendering (no `innerHTML` with untrusted content, no external CDNs).

## Run on EC2 and connect over SSH tunnel

On the EC2 host (in a second `tmux` window alongside `challenge-lab serve`):

```sh
export LAB_SOCK="$HOME/.local/state/challenge-lab/run/control.sock"
# Optional persistent private token:
# openssl rand -base64 24 > ~/.local/state/challenge-lab/dashboard.token
# chmod 600 ~/.local/state/challenge-lab/dashboard.token

uv run --locked python -m challenge_lab.dashboard \
  --socket "$LAB_SOCK" \
  --campaign toy \
  --host 127.0.0.1 \
  --port 8787
```

From your laptop, forward port `8787` privately over SSH:

```sh
ssh -N -L 127.0.0.1:8787:127.0.0.1:8787 <USER>@<EC2_HOST>
```

Then open `http://127.0.0.1:8787` locally and paste your token.

## Contest workflow from the dashboard
- Click **Download Best Solution** (or **Download** on any approved candidate) to fetch the SHA-256 verified `solution-<hash>.cpp` directly via `POST /api/export` for manual Codeforces submission.
- Use the **Codeforces Submission & Feedback** panel (`POST /api/cf-feedback`) to log the official Codeforces score, verdict, and first failed test; it records a confirmed `[CF]` research note and sends an active `directive` to the next Strategist/Designer/Implementer turn.

