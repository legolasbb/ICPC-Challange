# ruff: noqa: E501
"""Self-contained local HTML/CSS/JS assets for the private loopback dashboard."""

INDEX_HTML = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Challenge Lab · Campaign Console</title>
<style>
:root {
  --bg: #0f172a; --panel: #1e293b; --border: #334155; --text: #f1f5f9;
  --muted: #94a3b8; --accent: #38bdf8; --ok: #22c55e; --warn: #f59e0b;
  --danger: #ef4444; --chip: #0b1220;
}
* { box-sizing: border-box; }
body {
  margin: 0; font-family: system-ui, -apple-system, sans-serif;
  background: var(--bg); color: var(--text); line-height: 1.45;
}
header {
  display: flex; flex-wrap: wrap; align-items: center; gap: 10px;
  justify-content: space-between; padding: 12px 16px;
  background: var(--panel); border-bottom: 1px solid var(--border);
  position: sticky; top: 0; z-index: 10;
}
.row { display: flex; flex-wrap: wrap; align-items: center; gap: 8px; }
.badge {
  display: inline-block; padding: 2px 8px; border-radius: 999px;
  font-size: 12px; font-weight: 600; background: var(--chip);
  border: 1px solid var(--border);
}
.badge.ok { border-color: var(--ok); color: var(--ok); }
.badge.warn { border-color: var(--warn); color: var(--warn); }
.badge.danger { border-color: var(--danger); color: var(--danger); }
main { max-width: 1280px; margin: 0 auto; padding: 16px; }
.grid { display: grid; grid-template-columns: 1.4fr 1fr; gap: 16px; }
@media (max-width: 860px) { .grid { grid-template-columns: 1fr; } }
.card {
  background: var(--panel); border: 1px solid var(--border);
  border-radius: 10px; padding: 14px; margin-bottom: 16px;
}
.card h2 { margin: 0 0 10px; font-size: 15px; color: var(--accent); }
button, select, input, textarea {
  font: inherit; color: var(--text); background: var(--chip);
  border: 1px solid var(--border); border-radius: 6px; padding: 6px 10px;
}
button { cursor: pointer; font-weight: 600; }
button:hover:not(:disabled) { border-color: var(--accent); }
button:focus-visible, input:focus-visible, select:focus-visible, textarea:focus-visible {
  outline: 2px solid var(--accent); outline-offset: 2px;
}
button:disabled { opacity: 0.45; cursor: not-allowed; }
button.warn { border-color: var(--warn); color: var(--warn); }
button.danger { border-color: var(--danger); color: var(--danger); }
button.ok { border-color: var(--ok); color: var(--ok); }
.kv { display: grid; grid-template-columns: repeat(auto-fit, minmax(150px, 1fr)); gap: 10px; }
.metric { background: var(--chip); padding: 10px; border-radius: 8px; border: 1px solid var(--border); }
.metric .label { font-size: 11px; color: var(--muted); text-transform: uppercase; }
.metric .val { font-size: 18px; font-weight: 700; margin-top: 2px; word-break: break-all; }
.small { font-size: 12px; color: var(--muted); }
.mono { font-family: ui-monospace, SFMono-Regular, monospace; font-size: 12px; }
table { width: 100%; border-collapse: collapse; font-size: 13px; }
th, td { text-align: left; padding: 6px 8px; border-bottom: 1px solid var(--border); vertical-align: top; }
th { color: var(--muted); font-weight: 600; }
.tabs { display: flex; flex-wrap: wrap; gap: 6px; margin-bottom: 10px; }
.tab.active { border-color: var(--accent); color: var(--accent); }
.hidden { display: none !important; }
.banner {
  padding: 10px 14px; border-radius: 8px; margin-bottom: 14px;
  border: 1px solid var(--warn); background: rgba(245, 158, 11, 0.12);
}
.login-box { max-width: 420px; margin: 72px auto; }
svg.chart { width: 100%; height: 180px; background: var(--chip); border-radius: 8px; border: 1px solid var(--border); }
</style>
</head>
<body>
<section id="login-view" class="card login-box hidden" aria-label="Sign in">
  <h2>Challenge Lab Private Console</h2>
  <p class="small">Loopback-only operator console. Enter your session token to connect.</p>
  <form id="login-form" class="row">
    <input id="token-input" type="password" autocomplete="current-password" placeholder="Dashboard token" required style="flex:1">
    <button type="submit" class="ok">Sign in</button>
  </form>
  <p id="login-error" class="small" style="color:var(--danger)"></p>
</section>

<div id="app-view" class="hidden">
  <header>
    <div class="row">
      <strong id="hdr-campaign">campaign</strong>
      <span id="hdr-env" class="badge">TOY</span>
      <span id="hdr-mode" class="badge">paused</span>
      <span id="hdr-freshness" class="badge ok">live</span>
      <span id="hdr-heartbeat" class="small mono"></span>
    </div>
    <div class="row">
      <button id="btn-download" class="ok" type="button">Download Best Solution</button>
      <button id="btn-pause" class="warn" type="button">Pause</button>
      <button id="btn-cancel" class="danger hidden" type="button">Cancel Job</button>
      <button id="btn-stop" class="danger" type="button">Hard Stop</button>
      <button id="btn-refresh" type="button">Refresh</button>
      <button id="btn-logout" type="button">Sign out</button>
    </div>
  </header>

  <main>
    <div id="stale-banner" class="banner hidden" role="status"></div>
    <div id="feedback-banner" class="banner hidden" role="status"></div>

    <div class="grid">
      <div>
        <section class="card">
          <h2>Progress &amp; Score</h2>
          <div class="kv" id="score-metrics"></div>
          <div style="margin-top:12px">
            <svg id="score-chart" class="chart" viewBox="0 0 600 180" role="img" aria-label="Development score progress chart"></svg>
          </div>
        </section>

        <section class="card">
          <h2>Current Work</h2>
          <div id="current-work" class="small">Idle</div>
        </section>

        <section class="card">
          <h2>Codeforces Submission &amp; Feedback</h2>
          <p class="small" style="margin:0 0 10px">Download the latest verified solution, submit on Codeforces, and record the official score and first failed test so the agents prioritize fixing it.</p>
          <form id="cf-feedback-form">
            <div class="row" style="margin-bottom:8px">
              <input id="cf-candidate" type="text" class="mono" placeholder="incumbent hash" style="width:130px" aria-label="Candidate hash">
              <input id="cf-score" type="number" step="any" min="0" max="100000" placeholder="CF score (e.g. 1423.5)" required style="width:170px" aria-label="Codeforces score">
              <input id="cf-failed-test" type="text" placeholder="First failed test (e.g. Test 7 or none)" style="flex:1;min-width:170px" aria-label="First failed test">
              <select id="cf-verdict" aria-label="Verdict">
                <option value="All passed">All passed</option>
                <option value="WA / Invalid">WA / Invalid</option>
                <option value="TLE">TLE</option>
                <option value="MLE">MLE</option>
                <option value="RE">RE</option>
                <option value="Budget exceeded">Budget exceeded</option>
                <option value="Other">Other</option>
              </select>
            </div>
            <div class="row" style="margin-bottom:8px">
              <input id="cf-notes" type="text" placeholder="Optional details (runtime, memory, failing case pattern)..." style="flex:1" aria-label="Codeforces feedback notes">
            </div>
            <div class="row" style="justify-content:space-between">
              <label class="row small"><input id="cf-send-directive" type="checkbox" checked> Send as active Strategist directive</label>
              <button type="submit" class="ok">Record CF Feedback</button>
            </div>
          </form>
        </section>
      </div>

      <div>
        <section class="card">
          <h2>Mode &amp; Steering</h2>
          <div class="row" style="margin-bottom:10px">
            <label for="mode-select" class="small">Mode:</label>
            <select id="mode-select">
              <option value="paused">paused</option>
              <option value="manual">manual</option>
              <option value="supervised">supervised</option>
              <option value="autonomous">autonomous</option>
              <option value="benchmark_only">benchmark_only</option>
            </select>
            <button id="btn-set-mode" class="ok" type="button">Apply Mode</button>
            <button id="btn-drain" type="button">Drain</button>
          </div>
          <form id="instruct-form">
            <div class="row" style="margin-bottom:6px">
              <select id="instruct-priority">
                <option value="directive">directive</option>
                <option value="suggestion">suggestion</option>
                <option value="immediate">immediate (pauses &amp; cancels active)</option>
              </select>
              <button type="submit" class="ok">Send Instruction</button>
            </div>
            <textarea id="instruct-text" rows="2" style="width:100%" placeholder="Operator directive or guidance for next strategist turn..." required></textarea>
          </form>
        </section>

        <section class="card">
          <h2>Resources &amp; Quota</h2>
          <div class="kv" id="resource-metrics"></div>
          <p id="provider-obs" class="small mono" style="margin-top:8px"></p>
        </section>

        <section class="card">
          <h2>Pending Approvals &amp; Families</h2>
          <div id="approvals-box" class="small">No pending approvals.</div>
          <div id="families-box" class="row" style="margin-top:10px"></div>
        </section>
      </div>
    </div>

    <section class="card">
      <div class="tabs" role="tablist">
        <button class="tab active" data-tab="candidates" type="button">Candidates</button>
        <button class="tab" data-tab="experiments" type="button">Experiments</button>
        <button class="tab" data-tab="instructions" type="button">Instructions</button>
        <button class="tab" data-tab="notes" type="button">Notes</button>
        <button class="tab" data-tab="history" type="button">Timeline</button>
      </div>
      <div id="tab-candidates"></div>
      <div id="tab-experiments" class="hidden"></div>
      <div id="tab-instructions" class="hidden"></div>
      <div id="tab-notes" class="hidden">
        <form id="note-form" class="row" style="margin-bottom:10px">
          <input id="note-text" type="text" placeholder="Add research note..." style="flex:1" required>
          <button type="submit">Add Note</button>
        </form>
        <div id="notes-table"></div>
      </div>
      <div id="tab-history" class="hidden"></div>
    </section>
  </main>
</div>

<script src="/app.js"></script>
</body>
</html>
"""

APP_JS = """(() => {
  let csrfToken = null;
  let lastState = null;
  let activeTab = "candidates";
  let pollTimer = null;
  let lastAutoCandidateHash = "";

  const $ = (id) => document.getElementById(id);

  function show(el, visible) {
    el.classList.toggle("hidden", !visible);
  }

  function clear(el) {
    while (el.firstChild) el.removeChild(el.firstChild);
  }

  function makeEl(tag, text, cls) {
    const el = document.createElement(tag);
    if (text !== undefined && text !== null) el.textContent = String(text);
    if (cls) el.className = cls;
    return el;
  }

  function setFeedback(msg, isError) {
    const box = $("feedback-banner");
    if (!msg) { show(box, false); return; }
    box.textContent = msg;
    box.style.borderColor = isError ? "var(--danger)" : "var(--ok)";
    show(box, true);
  }

  function setWriteEnabled(enabled) {
    for (const id of ["btn-download", "btn-pause", "btn-cancel", "btn-stop", "btn-set-mode", "btn-drain"]) {
      $(id).disabled = !enabled;
    }
    for (const btn of document.querySelectorAll("#instruct-form button, #note-form button, #cf-feedback-form button, .mut-btn")) {
      btn.disabled = !enabled;
    }
  }

  async function api(path, options = {}) {
    const headers = Object.assign({}, options.headers || {});
    if (options.method && options.method !== "GET") {
      headers["Content-Type"] = "application/json";
      if (csrfToken) headers["X-CSRF-Token"] = csrfToken;
    }
    const resp = await fetch(path, Object.assign({}, options, { headers, credentials: "same-origin" }));
    if (resp.status === 401) {
      show($("app-view"), false);
      show($("login-view"), true);
      if (pollTimer) { clearInterval(pollTimer); pollTimer = null; }
      return null;
    }
    const data = await resp.json();
    if (!resp.ok) throw new Error(data.error || ("HTTP " + resp.status));
    return data;
  }

  async function downloadSolution(candidateHash) {
    try {
      const headers = { "Content-Type": "application/json" };
      if (csrfToken) headers["X-CSRF-Token"] = csrfToken;
      const resp = await fetch("/api/export", {
        method: "POST",
        headers,
        credentials: "same-origin",
        body: JSON.stringify(candidateHash ? { candidate_hash: candidateHash } : {}),
      });
      if (resp.status === 401) {
        show($("app-view"), false);
        show($("login-view"), true);
        if (pollTimer) { clearInterval(pollTimer); pollTimer = null; }
        return;
      }
      if (!resp.ok) {
        let msg = "HTTP " + resp.status;
        try {
          const errData = await resp.json();
          if (errData && errData.error) msg = errData.error;
        } catch (_) {}
        throw new Error(msg);
      }
      const disp = resp.headers.get("Content-Disposition") || "";
      const match = /filename="([^"]+)"/.exec(disp);
      const filename = match ? match[1] : "solution.cpp";
      const sourceHash = resp.headers.get("X-Source-Hash") || "";
      const blob = await resp.blob();
      const url = URL.createObjectURL(blob);
      const link = document.createElement("a");
      link.href = url;
      link.download = filename;
      document.body.appendChild(link);
      link.click();
      link.remove();
      setTimeout(() => URL.revokeObjectURL(url), 1000);
      setFeedback("Downloaded " + filename + (sourceHash ? " (sha256 " + sourceHash.slice(0, 12) + ")" : ""), false);
    } catch (err) {
      setFeedback("Download failed: " + err.message, true);
    }
  }

  async function submitAction(action, payload) {
    if (!lastState || !lastState.snapshot) return;
    try {
      const res = await api("/api/action", {
        method: "POST",
        body: JSON.stringify({
          action,
          payload,
          expected_revision: lastState.snapshot.revision,
        }),
      });
      if (!res) return;
      const receipt = res.receipt || {};
      const state = receipt.state || "submitted";
      const reason = receipt.reason ? (" (" + receipt.reason + ")") : "";
      setFeedback("Action " + action + ": " + state + reason, state === "rejected" || state === "failed");
      await refresh();
    } catch (err) {
      setFeedback("Action failed: " + err.message, true);
    }
  }

  function renderMetrics(container, items) {
    clear(container);
    for (const [label, val] of items) {
      const box = makeEl("div", null, "metric");
      box.appendChild(makeEl("div", label, "label"));
      box.appendChild(makeEl("div", val, "val"));
      container.appendChild(box);
    }
  }

  function renderChart(candidates) {
    const svg = $("score-chart");
    clear(svg);
    const ns = "http://www.w3.org/2000/svg";
    const valid = candidates.filter((c) => c.validated && typeof c.raw_score === "number");
    if (!valid.length) {
      const txt = document.createElementNS(ns, "text");
      txt.setAttribute("x", "300"); txt.setAttribute("y", "95");
      txt.setAttribute("text-anchor", "middle"); txt.setAttribute("fill", "#94a3b8");
      txt.textContent = "No validated scores yet";
      svg.appendChild(txt);
      return;
    }
    const scores = valid.map((c) => c.raw_score);
    const minS = Math.min(...scores);
    const maxS = Math.max(...scores);
    const span = Math.max(1, maxS - minS);
    const pad = 28;
    const W = 600, H = 180;
    const xFor = (i) => valid.length === 1 ? W / 2 : pad + (i * (W - 2 * pad)) / (valid.length - 1);
    const yFor = (s) => H - pad - ((s - minS) * (H - 2 * pad)) / span;

    let best = -Infinity;
    const bestPts = [];
    valid.forEach((c, i) => {
      best = Math.max(best, c.raw_score);
      bestPts.push(xFor(i).toFixed(1) + "," + yFor(best).toFixed(1));
    });
    const line = document.createElementNS(ns, "polyline");
    line.setAttribute("fill", "none"); line.setAttribute("stroke", "#22c55e");
    line.setAttribute("stroke-width", "2.5"); line.setAttribute("points", bestPts.join(" "));
    svg.appendChild(line);

    valid.forEach((c, i) => {
      const dot = document.createElementNS(ns, "circle");
      dot.setAttribute("cx", xFor(i).toFixed(1));
      dot.setAttribute("cy", yFor(c.raw_score).toFixed(1));
      dot.setAttribute("r", c.approved ? "5" : "3.5");
      dot.setAttribute("fill", c.approved ? "#38bdf8" : "#94a3b8");
      svg.appendChild(dot);
    });
  }

  function renderTable(container, headers, rows) {
    clear(container);
    if (!rows.length) {
      container.appendChild(makeEl("p", "No entries yet.", "small"));
      return;
    }
    const table = document.createElement("table");
    const thead = document.createElement("thead");
    const hr = document.createElement("tr");
    headers.forEach((h) => hr.appendChild(makeEl("th", h)));
    thead.appendChild(hr);
    table.appendChild(thead);
    const tbody = document.createElement("tbody");
    rows.forEach((cells) => {
      const tr = document.createElement("tr");
      cells.forEach((cell) => {
        const td = document.createElement("td");
        if (cell instanceof Node) td.appendChild(cell);
        else td.textContent = cell === null || cell === undefined ? "-" : String(cell);
        tr.appendChild(td);
      });
      tbody.appendChild(tr);
    });
    table.appendChild(tbody);
    container.appendChild(table);
  }

  function renderState(data) {
    lastState = data;
    const staleBanner = $("stale-banner");
    if (!data.connected) {
      $("hdr-freshness").textContent = "disconnected";
      $("hdr-freshness").className = "badge danger";
      staleBanner.textContent = "Disconnected from controller socket (" + (data.error || "unreachable") + "). Last snapshot is stale; writes disabled. The controller may still be running on the host.";
      show(staleBanner, true);
      setWriteEnabled(false);
      return;
    }

    const s = data.snapshot;
    $("hdr-campaign").textContent = s.campaign_id;
    $("hdr-env").textContent = s.synthetic ? "TOY" : "LIVE";
    $("hdr-env").className = "badge " + (s.synthetic ? "warn" : "ok");
    $("hdr-mode").textContent = s.draining ? (s.mode + " (draining)") : s.mode;
    $("hdr-heartbeat").textContent = "rev " + s.revision + " · hb " + (s.heartbeat || "-");
    $("mode-select").value = s.mode;

    if (data.stale) {
      $("hdr-freshness").textContent = "stale";
      $("hdr-freshness").className = "badge warn";
      staleBanner.textContent = "Controller heartbeat is stale. Writes remain cautious until fresh heartbeat arrives.";
      show(staleBanner, true);
    } else {
      $("hdr-freshness").textContent = "live";
      $("hdr-freshness").className = "badge ok";
      show(staleBanner, false);
    }
    setWriteEnabled(true);

    const inc = s.score_provenance;
    const incShort = inc && inc.hash ? inc.hash.slice(0, 12) : "";
    const cfCand = $("cf-candidate");
    if (cfCand && document.activeElement !== cfCand && (!cfCand.value || cfCand.value === lastAutoCandidateHash)) {
      cfCand.value = incShort;
      lastAutoCandidateHash = incShort;
    }
    renderMetrics($("score-metrics"), [
      ["Incumbent Score", inc && inc.raw_score !== null ? inc.raw_score : "none"],
      ["Incumbent Hash", inc ? inc.hash.slice(0, 12) : "none"],
      ["Blocking Reason", s.blocking_reason || "none"],
      ["Next Decision", s.next_decision ? s.next_decision.action : "idle"],
    ]);

    const work = $("current-work");
    clear(work);
    if (s.current_job) {
      const j = s.current_job;
      let elapsedText = "";
      if (j.started_at) {
        const secs = Math.max(0, Math.floor((Date.now() - Date.parse(j.started_at)) / 1000));
        if (!Number.isNaN(secs)) elapsedText = " · " + secs + "s";
      }
      work.appendChild(makeEl("div", j.role + " (" + j.kind + ") · " + j.state + (j.model_id ? " · " + j.model_id : "") + elapsedText));
      if (j.purpose) work.appendChild(makeEl("div", j.purpose, "small"));
      const isLiveProgress = typeof j.id === "string" && j.id.startsWith("icpc:live:");
      show($("btn-cancel"), !isLiveProgress);
      if (!isLiveProgress) $("btn-cancel").onclick = () => submitAction("cancel", { job_id: j.id });
    } else {
      work.appendChild(makeEl("div", s.recovery_action || "No active job running."));
      show($("btn-cancel"), false);
    }

    const u = s.usage || {};
    const lim = s.limits || {};
    const hm = s.host_metrics || {};
    const freeGib = typeof hm.disk_free_bytes === "number" ? (hm.disk_free_bytes / (1024 ** 3)).toFixed(1) + " GiB" : "-";
    const memGib = typeof hm.memory_available_bytes === "number" ? (hm.memory_available_bytes / (1024 ** 3)).toFixed(1) + " GiB" : "-";
    renderMetrics($("resource-metrics"), [
      ["Trials", (u.trials ?? 0) + " / " + (lim.max_trials ?? "-")],
      ["Provider Calls", (u.calls ?? 0) + " / " + (lim.max_calls ?? "-")],
      ["Reserve Calls", lim.reserve_calls ?? 0],
      ["RAM / Disk Free", memGib + " / " + freeGib],
    ]);
    const obs = s.provider_observation;
    $("provider-obs").textContent = obs
      ? ("Provider: " + obs.status + " (" + obs.source + " @ " + obs.observed_at + (obs.reset_at ? ", reset " + obs.reset_at : "") + ")")
      : "Provider: no observation recorded yet.";

    const approvalsBox = $("approvals-box");
    clear(approvalsBox);
    if (!s.approvals || !s.approvals.length) {
      approvalsBox.textContent = "No pending approvals.";
    } else {
      s.approvals.forEach((a) => {
        const row = makeEl("div", null, "row");
        row.style.marginBottom = "6px";
        row.appendChild(makeEl("span", a.id.slice(0, 10) + " (" + a.bound_scope.family_id + "/" + a.bound_scope.kind + ")", "mono"));
        const okBtn = makeEl("button", "Approve", "ok mut-btn");
        okBtn.type = "button";
        okBtn.onclick = () => submitAction("approve", { proposal_id: a.id, proposal_hash: a.hash });
        const rejBtn = makeEl("button", "Reject", "danger mut-btn");
        rejBtn.type = "button";
        rejBtn.onclick = () => submitAction("reject", { proposal_id: a.id, proposal_hash: a.hash });
        row.appendChild(okBtn);
        row.appendChild(rejBtn);
        approvalsBox.appendChild(row);
      });
    }

    const famBox = $("families-box");
    clear(famBox);
    (s.families || []).forEach((f) => {
      const btn = makeEl("button", f.id + (f.enabled ? " ✓" : " ✕"), "mut-btn " + (f.enabled ? "ok" : "warn"));
      btn.type = "button";
      btn.onclick = () => submitAction(f.enabled ? "disable_family" : "enable_family", { family_id: f.id });
      famBox.appendChild(btn);
    });

    const pages = data.pages || {};
    const cands = (pages.candidates && pages.candidates.items) || [];
    renderChart(cands);
    renderTable($("tab-candidates"), ["Hash", "Score", "Valid", "Approved", "Parents", "Action"], cands.map((c) => {
      const dl = c.approved
        ? (() => { const b = makeEl("button", "Download", "mut-btn ok"); b.type = "button"; b.onclick = () => downloadSolution(c.hash); return b; })()
        : "-";
      return [
        makeEl("span", c.hash.slice(0, 12), "mono"),
        c.raw_score,
        c.validated ? "yes" : "no",
        c.approved ? "yes" : "no",
        (c.parents || []).map((p) => p.slice(0, 8)).join(", ") || "baseline",
        dl,
      ];
    }));

    const exps = (pages.experiments && pages.experiments.items) || [];
    renderTable($("tab-experiments"), ["ID", "Kind", "Family", "State", "Reason", "Hypothesis"], exps.map((e) => [
      makeEl("span", e.id.slice(0, 12), "mono"), e.kind, e.family_id, e.state, e.reason, e.hypothesis,
    ]));

    const insts = (pages.instructions && pages.instructions.items) || [];
    renderTable($("tab-instructions"), ["Priority", "State", "Text", "Action"], insts.map((i) => {
      const rev = (i.state !== "revoked" && i.state !== "expired")
        ? (() => { const b = makeEl("button", "Revoke", "mut-btn"); b.type = "button"; b.onclick = () => submitAction("revoke", { instruction_id: i.id }); return b; })()
        : "-";
      return [i.priority, i.state, i.text, rev];
    }));

    const notes = (pages.notes && pages.notes.items) || [];
    renderTable($("notes-table"), ["Status", "Actor", "Text"], notes.map((n) => [n.status, n.actor, n.text]));

    const hist = (pages.history && pages.history.items) || [];
    renderTable($("tab-history"), ["Seq", "Action", "Actor", "Reason", "Time"], hist.slice().reverse().map((h) => [
      h.sequence, h.action, h.actor, h.reason, h.timestamp,
    ]));
  }

  async function refresh() {
    try {
      const data = await api("/api/state");
      if (data) renderState(data);
    } catch (err) {
      setFeedback("Refresh error: " + err.message, true);
    }
  }

  async function startSession() {
    const tok = await api("/api/csrf");
    if (!tok) return;
    csrfToken = tok.csrf_token;
    show($("login-view"), false);
    show($("app-view"), true);
    await refresh();
    if (!pollTimer) pollTimer = setInterval(refresh, 3000);
  }

  $("login-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    $("login-error").textContent = "";
    try {
      const resp = await fetch("/api/login", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        credentials: "same-origin",
        body: JSON.stringify({ token: $("token-input").value }),
      });
      const data = await resp.json();
      if (!resp.ok) throw new Error(data.error || "Sign in failed");
      csrfToken = data.csrf_token;
      $("token-input").value = "";
      await startSession();
    } catch (err) {
      $("login-error").textContent = err.message;
    }
  });

  $("btn-download").onclick = () => downloadSolution(null);
  $("btn-pause").onclick = () => submitAction("set_mode", { mode: "paused" });
  $("btn-set-mode").onclick = () => submitAction("set_mode", { mode: $("mode-select").value });
  $("btn-drain").onclick = () => submitAction("drain", {});
  $("btn-stop").onclick = () => {
    if (window.confirm("Hard stop will pause the campaign and cancel the active job. Continue?")) {
      submitAction("hard_stop", { confirmation: true });
    }
  };
  $("btn-refresh").onclick = () => refresh();
  $("btn-logout").onclick = async () => {
    try { await api("/api/logout", { method: "POST", body: "{}" }); } catch (_) {}
    csrfToken = null;
    if (pollTimer) { clearInterval(pollTimer); pollTimer = null; }
    show($("app-view"), false);
    show($("login-view"), true);
  };

  $("cf-feedback-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    const rawScore = $("cf-score").value.trim();
    const score = Number.parseFloat(rawScore);
    if (!Number.isFinite(score)) {
      setFeedback("Codeforces score must be a valid number.", true);
      return;
    }
    try {
      const res = await api("/api/cf-feedback", {
        method: "POST",
        body: JSON.stringify({
          candidate_hash: $("cf-candidate").value.trim() || null,
          score,
          first_failed_test: $("cf-failed-test").value.trim(),
          verdict: $("cf-verdict").value,
          notes: $("cf-notes").value.trim(),
          send_directive: $("cf-send-directive").checked,
        }),
      });
      if (!res) return;
      setFeedback("Recorded Codeforces feedback: " + (res.summary || "ok"), false);
      $("cf-score").value = "";
      $("cf-failed-test").value = "";
      $("cf-notes").value = "";
      await refresh();
    } catch (err) {
      setFeedback("Codeforces feedback failed: " + err.message, true);
    }
  });

  $("instruct-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    const priority = $("instruct-priority").value;
    const text = $("instruct-text").value.trim();
    if (!text) return;
    const payload = { priority, text };
    if (priority === "immediate") {
      if (!window.confirm("Immediate instruction will pause and cancel the active job. Continue?")) return;
      payload.confirmation = true;
    }
    await submitAction("instruct", payload);
    $("instruct-text").value = "";
  });

  $("note-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    const text = $("note-text").value.trim();
    if (!text) return;
    await submitAction("add_note", { text });
    $("note-text").value = "";
  });

  for (const btn of document.querySelectorAll(".tab")) {
    btn.addEventListener("click", () => {
      activeTab = btn.dataset.tab;
      for (const b of document.querySelectorAll(".tab")) {
        b.classList.toggle("active", b.dataset.tab === activeTab);
      }
      for (const name of ["candidates", "experiments", "instructions", "notes", "history"]) {
        show($("tab-" + name), name === activeTab);
      }
    });
  }

  startSession();
})();
"""
