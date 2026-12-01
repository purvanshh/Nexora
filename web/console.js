// Nexora live console. Mounted into any element with [data-console].
//   live mode:   talks to the server (/api/sessions, /api/runs/*/events over SSE)
//   replay mode: no server reachable (static preview): plays a recorded real run
// The same module powers the landing page's app frame and app.html.

const $ = (sel, el = document) => el.querySelector(sel);
const h = (tag, attrs = {}, ...kids) => {
  const el = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs)) {
    if (v == null || v === false) continue;
    if (k === "class") el.className = v;
    else if (k.startsWith("on")) el.addEventListener(k.slice(2), v);
    else el.setAttribute(k, v === true ? "" : v);
  }
  for (const kid of kids.flat()) if (kid != null && kid !== false) el.append(kid);
  return el;
};
const short = (s, n = 140) => { s = String(s ?? ""); return s.length > n ? s.slice(0, n - 1) + "…" : s; };
const money = (x) => (x == null ? "n/a" : `$${Number(x).toFixed(4)}`);

function describeCall(e) {
  const a = e.args || {};
  if (e.tool === "api") return { verb: String(a.method || "GET").toUpperCase(), what: a.path + (a.params ? " " + new URLSearchParams(a.params) : "") };
  if (e.tool === "browser") return { verb: "Browser", what: `${a.action} ${a.url || a.selector || ""}` };
  if (e.tool === "remember") return { verb: "Remember", what: `${a.key} = ${typeof a.value === "object" ? JSON.stringify(a.value) : a.value}` };
  if (e.tool === "files") return { verb: "File", what: `${a.action} ${a.path || ""}` };
  return { verb: e.tool, what: short(JSON.stringify(a), 80) };
}

function describeObs(e) {
  if (!e.ok) return short(e.error || "Failed", 160);
  const d = e.data || {};
  if (d.truncated) return "Response received";
  if (d.status_code) {
    const body = d.body;
    const n = Array.isArray(body) ? `${body.length} records` : body && (body.invoice_id || body.id) ? `${body.invoice_id || body.id}` : "";
    return `HTTP ${d.status_code}${n ? " · " + n : ""}${d.idempotent_recover ? " · recovered" : ""}${d.idempotent_replay ? " · replayed" : ""}`;
  }
  if (d.title) return `Page: ${d.title}`;
  if (d.key) return "Stored";
  return "Done";
}

export function mountConsole(root) {
  if (root.dataset.cxMounted) return;
  root.dataset.cxMounted = "1";
  const full = root.dataset.console === "full";
  const state = { mode: "replay", session: null, run: null, es: null, presets: [], scenarios: [], cost: 0, tokens: 0, busy: false, replayTimer: null };

  // ---- skeleton -------------------------------------------------------------------------------
  const input = h("textarea", { class: "cx-input", rows: "3", maxlength: "500" });
  const scenario = h("select", { class: "cx-select" });
  const runBtn = h("button", { class: "ui-btn ui-btn--accent cx-btn cx-run", type: "button" }, "Run task");
  const keyInput = h("input", { class: "cx-key", type: "password", autocomplete: "off" });
  const list = h("ul", { class: "cx-presets", role: "list" });
  const modeNote = h("p", { class: "cx-note" });
  const listPane = h("div", { class: "app__pane app__pane--list cx-list" },
    h("div", { class: "cx-head" }, h("span", { class: "cx-title" }, "Tasks"), h("span", { class: "cx-chip", "data-mode": "" }, "")),
    h("div", { class: "cx-form" }, h("label", { class: "cx-label", for: "cx-task" }, "Task"), input, h("label", { class: "cx-label", for: "cx-scenario" }, "Company data"), h("div", { class: "cx-row" }, scenario, runBtn), full ? h("label", { class: "cx-label", for: "cx-key" }, "Your OpenAI key (optional)") : null, full ? keyInput : null, modeNote),
    list);
  input.id = "cx-task"; scenario.id = "cx-scenario"; keyInput.id = "cx-key";

  const head = h("div", { class: "cx-head" }, h("span", { class: "cx-title cx-runtitle" }, "Run"), h("span", { class: "cx-status", "data-status": "idle" }, "Idle"));
  const steps = h("ol", { class: "cx-steps", "aria-live": "polite" });
  const ask = h("div", { class: "cx-ask", hidden: true });
  const result = h("div", { class: "cx-result", hidden: true });
  const empty = h("p", { class: "cx-empty" }, "Pick a task on the left and run it. Each step appears here as the agent works; writes wait for your approval.");
  const meter = h("div", { class: "cx-meter" });
  const openPane = h("div", { class: "app__pane app__pane--open cx-open" }, head, h("div", { class: "cx-scroll" }, empty, steps, ask, result), meter);
  root.append(listPane, openPane);

  let company = null;
  if (full) {
    company = h("div", { class: "cx-company" });
    root.after(h("section", { class: "cx-company-wrap", "aria-label": "Company records" }, company));
  }

  const chip = $("[data-mode]", listPane);
  const setMode = (m) => {
    state.mode = m;
    chip.textContent = m === "live" ? "Live" : "Recorded run";
    chip.dataset.mode = m;
    modeNote.textContent = m === "live"
      ? "Runs in your own sandboxed copy of the company. Nothing leaves it."
      : "Showing a recorded real run. Start the server to run your own task.";
  };
  const setStatus = (s, label) => { const el = $(".cx-status", head); el.dataset.status = s; el.textContent = label; };

  // ---- rendering ------------------------------------------------------------------------------
  let lastStep = null;
  const reset = () => {
    empty.remove(); steps.replaceChildren(); ask.hidden = true; ask.replaceChildren(); result.hidden = true; result.replaceChildren();
    state.cost = 0; state.tokens = 0; meter.textContent = ""; lastStep = null;
  };
  const updateMeter = () => { meter.textContent = state.tokens ? `${state.tokens.toLocaleString()} tokens · ${money(state.cost)}` : ""; };
  const scrollDown = () => { const sc = $(".cx-scroll", openPane); sc.scrollTop = sc.scrollHeight; };

  function onEvent(e) {
    switch (e.type) {
      case "run_start": $(".cx-runtitle", head).textContent = short(e.task, 90); setStatus("running", "Running"); break;
      case "llm_call": state.tokens += (e.prompt_tokens || 0) + (e.completion_tokens || 0); state.cost += e.cost_usd || 0; updateMeter(); break;
      case "tool_call": {
        if (e.tool === "ask_user") break;
        const d = describeCall(e);
        lastStep = h("li", { class: "cx-step", "data-tool": e.tool, "data-state": "work" },
          h("span", { class: "cx-step__verb" }, d.verb), h("code", { class: "cx-step__what" }, short(d.what, 110)), h("span", { class: "cx-step__out" }, "…"));
        steps.append(lastStep); break;
      }
      case "observation": {
        // Approval / clarification prompts log their own observation; it belongs to the ask card.
        if (e.data && "question" in e.data && "answer" in e.data) break;
        if (!lastStep || lastStep.dataset.done) break;
        lastStep.dataset.done = "1";
        const blocked = e.data && e.data.policy_blocked;
        lastStep.dataset.state = blocked ? "blocked" : e.ok ? "ok" : "err";
        $(".cx-step__out", lastStep).textContent = describeObs(e);
        for (const src of e.screenshots || []) lastStep.append(h("a", { class: "cx-shot", href: src, target: "_blank", rel: "noopener" }, h("img", { src, alt: "Screenshot of the finance web app after the step", loading: "lazy" })));
        break;
      }
      case "model_escalation": steps.append(h("li", { class: "cx-step", "data-state": "note" }, h("span", { class: "cx-step__verb" }, "Model"), h("span", { class: "cx-step__what" }, `Switched to ${e.to_model}`))); break;
      case "ask": showAsk(e); break;
      case "answered": ask.hidden = true; ask.replaceChildren(); steps.append(h("li", { class: "cx-step", "data-state": "note" }, h("span", { class: "cx-step__verb" }, "You"), h("span", { class: "cx-step__what" }, short(e.answer, 100)))); break;
      case "ask_timeout": steps.append(h("li", { class: "cx-step", "data-state": "err" }, h("span", { class: "cx-step__verb" }, "Timeout"), h("span", { class: "cx-step__what" }, "No answer in 5 minutes; stopped safely."))); break;
      case "state_changed": if (company) refreshCompany(); break;
      case "done": showDone(e); break;
    }
    scrollDown();
  }

  function showAsk(e) {
    ask.hidden = false;
    const kindLabel = { approval: "Approval needed", clarify: "The agent has a question", escalation: "The agent is stuck" }[e.kind] || "Question";
    const body = [h("p", { class: "cx-ask__label" }, kindLabel)];
    const m = e.kind === "approval" && /^(.*?)Exact payload: (\{.*\})\.? Approve/s.exec(e.question);
    if (m) {
      body.push(h("p", { class: "cx-ask__q" }, m[1].replace("Write approval required before", "Write to").trim()));
      let pretty = m[2]; try { pretty = JSON.stringify(JSON.parse(m[2]), null, 2); } catch {}
      body.push(h("pre", { class: "cx-ask__payload" }, pretty));
    } else body.push(h("p", { class: "cx-ask__q" }, e.question));
    const send = (ans) => answer(ans);
    if (e.options && e.options.length) {
      body.push(h("div", { class: "cx-ask__opts" }, e.options.map((o, i) =>
        h("button", { type: "button", class: `ui-btn cx-btn ${i === 0 ? "ui-btn--accent" : "ui-btn--ghost"}`, onclick: () => send(o) }, o[0].toUpperCase() + o.slice(1)))));
    } else {
      const f = h("input", { class: "cx-ask__input", "aria-label": "Your answer to the agent", maxlength: "500" });
      body.push(h("form", { class: "cx-ask__form", onsubmit: (ev) => { ev.preventDefault(); if (f.value.trim()) send(f.value.trim()); } }, f, h("button", { class: "ui-btn ui-btn--accent cx-btn", type: "submit" }, "Send answer")));
      setTimeout(() => f.focus(), 50);
    }
    ask.replaceChildren(...body);
    if (state.mode === "replay" && e._auto) setTimeout(() => {}, 0);
  }

  function showDone(e) {
    state.busy = false; runBtn.disabled = false;
    const ok = e.status === "success";
    // Only rule-based checks earn "Verified": the LLM judge's false-pass rate is measured at ~40%.
    const source = e.verification && e.verification.details && e.verification.details.verdict_source;
    const okLabel = source === "judge" ? "Judge: pass" : "Verified";
    setStatus(ok ? "done" : e.status === "partial" ? "warn" : "err", { success: okLabel, partial: "Unverified", failed: "Stopped", cancelled: "Cancelled" }[e.status] || e.status);
    const checks = (e.verification && e.verification.checks) || [];
    result.hidden = false;
    result.replaceChildren(
      h("p", { class: "cx-result__label" }, ok ? (source === "judge" ? "Done; checked by the LLM judge only" : "Done and verified by rule checks") : "Finished"),
      h("p", { class: "cx-result__text" }, (e.summary || "").split("\n")[0]),
      checks.length ? h("ul", { class: "cx-checks" }, checks.slice(0, 7).map((c) => h("li", {}, short(c, 120)))) : null,
      e.usage ? h("p", { class: "cx-result__meta" }, `${e.steps} steps · ${e.usage.llm_calls} model calls · ${money(e.usage.cost_usd)} · ${(e.duration_ms / 1000).toFixed(1)} s`) : null,
    );
    if (company) refreshCompany();
  }

  // ---- live mode ------------------------------------------------------------------------------
  async function api(path, opts = {}) {
    const headers = { "content-type": "application/json", ...(opts.headers || {}) };
    if (full && keyInput.value.trim()) headers["x-openai-key"] = keyInput.value.trim();
    const r = await fetch(path, { ...opts, headers });
    const body = await r.json().catch(() => ({}));
    if (!r.ok) throw new Error(body.detail || `HTTP ${r.status}`);
    return body;
  }

  async function ensureSession(scen) {
    if (state.session && state.session.scenario === scen) return state.session;
    state.session = await api("/api/sessions", { method: "POST", body: JSON.stringify({ scenario: scen }) });
    return state.session;
  }

  async function startLive() {
    const task = input.value.trim();
    if (task.length < 3 || state.busy) return;
    state.busy = true; runBtn.disabled = true; reset(); setStatus("running", "Starting");
    $(".cx-runtitle", head).textContent = short(task, 90);
    try {
      const s = await ensureSession(scenario.value);
      const { run_id } = await api(`/api/sessions/${s.session_id}/runs`, { method: "POST", body: JSON.stringify({ task }) });
      state.run = run_id;
      if (state.es) state.es.close();
      state.es = new EventSource(`/api/runs/${run_id}/events?session=${encodeURIComponent(s.session_id)}`);
      state.es.onmessage = (m) => { const e = JSON.parse(m.data); onEvent(e); if (e.type === "done") state.es.close(); };
      state.es.onerror = () => { if (state.busy) setStatus("warn", "Reconnecting"); };
      if (company) refreshCompany();
    } catch (err) {
      state.busy = false; runBtn.disabled = false; setStatus("err", "Not started");
      result.hidden = false; result.replaceChildren(h("p", { class: "cx-result__text" }, String(err.message || err)));
    }
  }

  async function answer(ans) {
    if (state.mode === "replay") return;
    try {
      await api(`/api/runs/${state.run}/answer`, {
        method: "POST",
        body: JSON.stringify({ answer: ans }),
        headers: { "x-nexora-session": state.session.session_id },
      });
    }
    catch (err) { ask.append(h("p", { class: "cx-ask__err" }, String(err.message || err))); }
  }

  async function refreshCompany() {
    if (!company || !state.session) return;
    try {
      const st = await api(`/api/sessions/${state.session.session_id}/state`);
      const block = (title, rows, render) => h("div", { class: "cx-co" }, h("h3", { class: "cx-co__title" }, `${title} (${rows.length})`), h("ul", { class: "cx-co__rows" }, rows.slice(0, 8).map(render)));
      company.replaceChildren(
        block("Inbox", st.emails, (m) => h("li", {}, h("b", {}, m.sender), h("span", {}, short(m.subject, 60)))),
        block("Finance", st.invoices, (i) => h("li", {}, h("b", {}, i.invoice_id), h("span", {}, `${i.sender} · $${Number(i.amount).toLocaleString(undefined, { minimumFractionDigits: 2 })} · due ${i.due_date}`))),
        block("Leave", st.leave_requests, (l) => h("li", {}, h("b", {}, `Employee ${l.employee_id}`), h("span", {}, `${l.start_date} to ${l.end_date} · ${l.reason}`))),
        block("Sent mail", st.sent_mail, (s) => h("li", {}, h("b", {}, s.to), h("span", {}, short(s.subject, 60)))),
      );
    } catch {}
  }

  // ---- replay mode ----------------------------------------------------------------------------
  async function replay() {
    clearTimeout(state.replayTimer); reset();
    let events = [];
    try { events = await (await fetch("data/sample-run.json")).json(); } catch { return; }
    const play = (i) => {
      if (i >= events.length) return;
      const e = events[i];
      onEvent(e);
      const wait = e.type === "ask" ? 1600 : e.type === "tool_call" ? 450 : e.type === "observation" ? 350 : 60;
      state.replayTimer = setTimeout(() => play(i + 1), wait);
    };
    play(0);
  }

  // ---- presets & boot -------------------------------------------------------------------------
  function renderPresets(presets) {
    list.replaceChildren(...presets.map((p) => h("li", {},
      h("button", { type: "button", class: "cx-preset", onclick: () => { input.value = p.task; scenario.value = p.scenario; if (state.mode === "replay") replay(); else input.focus(); } },
        h("span", { class: "cx-preset__label" }, p.label),
        h("span", { class: "cx-preset__task" }, short(p.task, 70)),
        p.scenario !== "default" ? h("span", { class: "cx-preset__tag" }, "Injected data") : null))));
  }
  function renderScenarios(items) {
    scenario.replaceChildren(...items.map((s) => h("option", { value: s.id }, s.id === "default" ? "Normal company data" : s.label)));
  }

  runBtn.addEventListener("click", () => (state.mode === "live" ? startLive() : replay()));
  input.addEventListener("keydown", (ev) => { if (ev.key === "Enter" && (ev.metaKey || ev.ctrlKey)) runBtn.click(); });

  (async () => {
    let meta = null;
    try { const r = await fetch("/api/meta"); if (r.ok) meta = await r.json(); } catch {}
    if (!meta) { try { meta = await (await fetch("data/meta.json")).json(); } catch { meta = { presets: [], scenarios: [] }; } setMode("replay"); }
    else setMode("live");
    renderPresets(meta.presets); renderScenarios(meta.scenarios);
    if (meta.presets[0]) { input.value = meta.presets[0].task; scenario.value = meta.presets[0].scenario; }
    const asked = new URLSearchParams(location.search).get("task");
    if (asked) { input.value = asked.slice(0, 500); scenario.value = "default"; }
    runBtn.textContent = state.mode === "live" ? "Run task" : "Replay run";
    if (state.mode === "replay") {
      const io = new IntersectionObserver((ents) => { if (ents.some((x) => x.isIntersecting)) { io.disconnect(); replay(); } }, { threshold: 0.3 });
      io.observe(root);
    }
  })();
}

// Mounted by the kit's ui.js through assets/ui/app/fragment.js (data-ui="app").
