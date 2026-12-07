# Local controller

The controller is the sole SQLite writer. Start one service per private state directory.
The store holds the database, attempt workspaces and immutable SHA-256 artifacts.
Clients use the Unix socket. A client can disconnect without interrupting dispatch.

## Run an offline campaign

From one terminal, create a private directory with a short path and start the service.

```sh
lab_dir=$(mktemp -d /tmp/challenge-lab.XXXXXX)
printf '%s\n' "$lab_dir"
uv run --locked challenge-lab serve --synthetic --state-dir "$lab_dir/state" --socket "$lab_dir/control.sock"
```

In a second terminal, set `lab_dir` to the printed path. Campaign `toy` starts paused.
The snapshot includes the current baseline hash under `score_provenance.hash`.

```sh
uv run --locked challenge-lab status --socket "$lab_dir/control.sock"
uv run --locked challenge-lab resume autonomous --socket "$lab_dir/control.sock"
uv run --locked challenge-lab page jobs --socket "$lab_dir/control.sock"
uv run --locked challenge-lab replay --socket "$lab_dir/control.sock" --after 0
```

Use `challenge-lab command ACTION PAYLOAD --socket PATH` for the full control
surface. For example, enqueue a synthetic experiment after setting `baseline_hash`
to the hash obtained from the snapshot.

```sh
uv run --locked challenge-lab command enqueue_experiment \
  "{\"parent_hash\":\"$baseline_hash\",\"hypothesis\":\"Compare the synthetic variant\",\"family_id\":\"parameters\",\"configuration\":{\"parameters\":{\"score\":5}}}" \
  --socket "$lab_dir/control.sock"
```

Use `receipt ID` to see the applied result of a command. Supply `--revision`
and `--request-id` together when resending a write after losing its response.
`pause` lets the active job finish. `drain` prevents new jobs from starting.
`stop --confirm` pauses and cancels the active job. Resume always requires
an explicit mode. `export --output NEW_DIRECTORY` writes verified source and
manifest files for the currently approved candidate.

Synthetic campaigns use a fixed subprocess with bounded time and output, stable
scoring, and no provider calls. The executor recognizes `score`, `delay_ms`
and `fail` as synthetic parameter inputs. Provider, scoring and runner
integration must establish verified availability before live dispatch.
`update_limits` rejects changes to worker CPU and memory values until an
executor can enforce them. The synthetic executor uses one fixed worker
process at a time. Newly launched jobs use current trial, wall-time, and output
limits within the bounds of their approved work.
Benchmark-only requires prior authorization for each local job and prevents
provider work even when its proposal has been approved.

## Socket protocol

Send one UTF-8 JSON object and a newline per connection. The controller responds
with one JSON object and a newline, then closes the connection. Each frame has a
64 KiB JSON limit. Include protocol `version` 1, a `request_id`, and an absolute UTC
`deadline` no more than one minute ahead. The receiver checks the deadline when
accepting a new request. An accepted command can still be applied after a process
restart.

Writes include `campaign_id`, `expected_revision`, `action` and `payload`.
An initial receipt records acceptance or rejection. Identical retries return
that receipt even when the control revision has changed. A request ID reused
with a different command or actor conflicts. An accepted command is
rechecked against the control revision during application. The receipt operation
returns its latest state, revision, effective time and result.

Reads use an `operation` field.

| Operation | Additional fields |
| --- | --- |
| `health`, `readiness` | None |
| `snapshot` | `campaign_id` |
| `receipt` | `campaign_id`, `command_id` |
| `events` | `campaign_id`, optional `after` sequence and `limit` |
| `page` | `campaign_id`, `collection`, optional `after` and `limit` |
| `export_chunk` | `campaign_id`, `export_id`, `part` of `source` or `manifest`, and byte `offset` |

Responses include `version`, `request_id` and either `result` or a structured
`error` with `code` and `message`. Command rejection reasons and resulting
revisions appear in the receipt. Continue a page with `next_cursor`. Collections
include jobs, candidates, experiments, notes, approvals, instructions, trials
and history. Only development trial records are included in the trials
collection. Result data uses null when a measurement is unavailable.

The service defaults to a controller-owned socket with mode 0600. For a dashboard
process running as a separate user, use a controller-owned directory traversable
by its group and set both `--dashboard-uid` and `--socket-gid` to create a 0660
socket. The controller authenticates both peers using kernel credentials.
The trusted dashboard service adds the `actor` field to write requests from its
authenticated session. The operator CLI identity comes from its kernel UID.

## Recovery and verification

On restart the controller opens the same state directory under an exclusive
supervisor lock. A lease inherited by an active synthetic worker prevents
another dispatch until that worker finishes. Verified results can be committed
from the durable workspace after a controller crash. The worker records completion
only after making its output durable within the lease, so an on-time result can
still be committed after expiry. The synthetic worker also records durable
proof of start before executing a trial. If recovery acquires the workspace lock
without that proof, it can reuse the prepared attempt after checking current
dispatch rules and budget. Older packets without start tracking retain their
reservation when launch is uncertain. A staged source artifact becomes a
candidate only when its trial and promotion decision commit together.
Provider attempts with ambiguous usage remain blocked for reconciliation.

Run `make setup`, `make check` and `make test` from the checkout. The tests
exercise local crash boundaries and IPC. On a host that restricts binding
Unix pathname sockets, protocol tests use authenticated Unix socket pairs.
Run the same suite on a regular Linux checkout to exercise pathname permissions,
CLI connectivity and stale-socket recovery.
