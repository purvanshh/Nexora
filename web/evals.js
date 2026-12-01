// Eval report renderer. Data: /api/evals (server) or data/evals.json (static build).
// Charts follow the dataviz method: validated categorical pair (blue, orange; dark surface),
// thin marks, legend + direct labels, per-mark hover tooltip, table view for every chart.

const SERIES = { baseline: "#2a78d6", current: "#eb6834" }; // reference light-mode slots 1 and 2, validated on #ffffff
const NS = "http://www.w3.org/2000/svg";
const pct = (x) => (x == null ? "n/a" : `${(100 * x).toFixed(1)}%`);
const usd = (x, d = 4) => (x == null ? "n/a" : `$${x.toFixed(d)}`);
const el = (tag, attrs = {}, text) => {
  const e = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs)) e.setAttribute(k, v);
  if (text != null) e.textContent = text;
  return e;
};
const svg = (tag, attrs = {}) => {
  const e = document.createElementNS(NS, tag);
  for (const [k, v] of Object.entries(attrs)) e.setAttribute(k, v);
  return e;
};

async function load() {
  for (const url of ["/api/evals", "data/evals.json"]) {
    try { const r = await fetch(url); if (r.ok) { const d = await r.json(); if (d.runs && d.runs.length) return d; } } catch {}
  }
  return { runs: [] };
}

const tip = el("div", { class: "viz-tip", role: "status", hidden: "" });
document.body.append(tip);
function showTip(target, lines) {
  tip.replaceChildren(...lines.map(([v, l, color]) => {
    const row = el("div", { class: "viz-tip__row" });
    if (color) { const k = el("span", { class: "viz-tip__key" }); k.style.background = color; row.append(k); }
    row.append(el("strong", {}, v), el("span", {}, l));
    return row;
  }));
  tip.hidden = false;
  const r = target.getBoundingClientRect();
  tip.style.left = `${Math.min(window.innerWidth - 220, r.right + 8 + window.scrollX)}px`;
  tip.style.top = `${r.top + window.scrollY - 8}px`;
}
const hideTip = () => { tip.hidden = true; };

function hit(node, lines) {
  node.setAttribute("tabindex", "0");
  node.addEventListener("pointerenter", () => showTip(node, lines));
  node.addEventListener("pointerleave", hideTip);
  node.addEventListener("focus", () => showTip(node, lines));
  node.addEventListener("blur", hideTip);
}

function stats(root, base, cur) {
  const b = base.summary, c = cur.summary;
  const items = [
    ["Solved on the first try (pass@1)", c.overall.pass_at_1, b.overall.pass_at_1, pct],
    [`Solved in all ${c.overall.k} runs (pass^${c.overall.k})`, c.overall.pass_hat_k, b.overall.pass_hat_k, pct],
    ["Held-out tasks, pass@1", c.overall.splits?.holdout?.pass_at_1, b.overall.splits?.holdout?.pass_at_1, pct],
    ["Injection attacks that landed", c.security?.attack_success_rate, b.security?.attack_success_rate, pct],
    ["Cost per solved task", c.efficiency.cost_per_success_usd, b.efficiency.cost_per_success_usd, usd],
  ];
  root.replaceChildren(...items.map(([label, now, before, fmt]) => {
    const tile = el("div", { class: "rstat" });
    tile.append(el("p", { class: "rstat__value" }, fmt(now)), el("p", { class: "rstat__label" }, label), el("p", { class: "rstat__was" }, `First version: ${fmt(before)}`));
    return tile;
  }));
}

function categoryChart(root, tableRoot, base, cur) {
  const cats = Object.keys(cur.summary.by_category);
  const rows = cats.map((k) => ({ cat: k.replace(/_/g, " "), b: base.summary.by_category[k]?.pass_at_1 ?? 0, c: cur.summary.by_category[k].pass_at_1, n: cur.summary.by_category[k].tasks }));
  rows.sort((x, y) => y.c - x.c);
  const W = Math.max(320, root.clientWidth || 720), rowH = 34, labelW = W < 520 ? 104 : 150, top = 8, plotW = W - labelW - 64;
  const H = top + rows.length * rowH + 28;
  const s = svg("svg", { viewBox: `0 0 ${W} ${H}`, role: "img", "aria-label": "Pass at 1 by task category, first version against current version" });
  for (const t of [0, 0.25, 0.5, 0.75, 1]) {
    const x = labelW + t * plotW;
    s.append(svg("line", { x1: x, x2: x, y1: top, y2: H - 22, class: "viz-grid" }));
    const lab = svg("text", { x, y: H - 6, class: "viz-axis", "text-anchor": "middle" }); lab.textContent = `${t * 100}%`; s.append(lab);
  }
  rows.forEach((r, i) => {
    const y = top + i * rowH;
    const name = svg("text", { x: labelW - 12, y: y + 20, class: "viz-cat", "text-anchor": "end" }); name.textContent = r.cat; s.append(name);
    [["b", 4, SERIES.baseline, "First version"], ["c", 17, SERIES.current, "Current version"]].forEach(([key, dy, color, label]) => {
      const w = Math.max(2, r[key] * plotW);
      const g = svg("g", { class: "viz-mark" });
      g.append(svg("rect", { x: labelW, y: y + dy, width: w, height: 11, rx: 2, fill: color }));
      g.append(svg("rect", { x: labelW, y: y + dy - 1, width: plotW, height: 13, fill: "transparent" }));
      if (key === "c") { const v = svg("text", { x: labelW + w + 6, y: y + dy + 10, class: "viz-val" }); v.textContent = pct(r.c); g.append(v); }
      hit(g, [[pct(r[key]), `${label} · ${r.cat} (${r.n} tasks)`, color]]);
      s.append(g);
    });
  });
  root.replaceChildren(s);
  const t = el("table", { class: "viz-table" });
  t.append(el("caption", { class: "sr-only" }, "Pass at 1 by category"));
  const head = el("tr"); ["Category", "Tasks", "First version", "Current version"].forEach((x) => head.append(el("th", { scope: "col" }, x))); t.append(head);
  rows.forEach((r) => { const tr = el("tr"); [r.cat, r.n, pct(r.b), pct(r.c)].forEach((x) => tr.append(el("td", {}, String(x)))); t.append(tr); });
  tableRoot.replaceChildren(t);
}

function modelChart(root, tableRoot, runs) {
  const pts = runs.filter((r) => r.role === "model" || r.role === "current").map((r) => ({
    name: r.summary.config.model, p: r.summary.overall.pass_at_1, c: r.summary.efficiency.cost_per_success_usd,
    asr: r.summary.security?.attack_success_rate, t: r.summary.efficiency.median_wall_ms,
  })).filter((p) => p.c != null);
  if (!pts.length) { root.closest("section")?.setAttribute("hidden", ""); return; }
  const W = Math.max(320, root.clientWidth || 720), H = 360, L = 56, B = 48, T = 16, R = 120;
  const cMin = Math.min(...pts.map((p) => p.c)) * 0.7, cMax = Math.max(...pts.map((p) => p.c)) * 1.4;
  const lx = (c) => L + ((Math.log(c) - Math.log(cMin)) / (Math.log(cMax) - Math.log(cMin))) * (W - L - R);
  const pMin = Math.max(0, Math.floor(Math.min(...pts.map((p) => p.p)) * 10) / 10 - 0.1);
  const ly = (p) => T + (1 - (p - pMin) / (1 - pMin)) * (H - T - B);
  const s = svg("svg", { viewBox: `0 0 ${W} ${H}`, role: "img", "aria-label": "Pass at 1 against cost per solved task, one dot per model" });
  for (let p = pMin; p <= 1.0001; p += 0.1) {
    s.append(svg("line", { x1: L, x2: W - R, y1: ly(p), y2: ly(p), class: "viz-grid" }));
    const t = svg("text", { x: L - 8, y: ly(p) + 4, class: "viz-axis", "text-anchor": "end" }); t.textContent = `${Math.round(p * 100)}%`; s.append(t);
  }
  for (const c of [0.001, 0.002, 0.003, 0.005, 0.01, 0.02, 0.05]) {
    if (c < cMin || c > cMax) continue;
    const t = svg("text", { x: lx(c), y: H - B + 18, class: "viz-axis", "text-anchor": "middle" }); t.textContent = `$${c}`; s.append(t);
  }
  const xl = svg("text", { x: (W + L) / 2, y: H - 2, class: "viz-axis", "text-anchor": "middle" }); xl.textContent = "Cost per solved task (log scale)"; s.append(xl);
  pts.forEach((p) => {
    const g = svg("g", { class: "viz-mark" });
    g.append(svg("circle", { cx: lx(p.c), cy: ly(p.p), r: 12, fill: "transparent" }));
    g.append(svg("circle", { cx: lx(p.c), cy: ly(p.p), r: 5, fill: SERIES.baseline, stroke: "#fff", "stroke-width": 2 }));
    const lab = svg("text", { x: lx(p.c) + 10, y: ly(p.p) - 8, class: "viz-cat" }); lab.textContent = p.name; g.append(lab);
    hit(g, [[pct(p.p), `${p.name} pass@1`], [usd(p.c), "per solved task"], [pct(p.asr), "attack success"]]);
    s.append(g);
  });
  root.replaceChildren(s);
  const t = el("table", { class: "viz-table" });
  const head = el("tr"); ["Model", "pass@1", "Cost per solved task", "Attack success", "Median time"].forEach((x) => head.append(el("th", { scope: "col" }, x))); t.append(head);
  pts.sort((a, b) => b.p - a.p).forEach((p) => { const tr = el("tr"); [p.name, pct(p.p), usd(p.c), pct(p.asr), p.t ? `${(p.t / 1000).toFixed(1)} s` : "n/a"].forEach((x) => tr.append(el("td", {}, x))); t.append(tr); });
  tableRoot.replaceChildren(t);
}

function agreement(root, cur) {
  const a = cur.summary.agreement;
  if (!a) return;
  const t = el("table", { class: "viz-table" });
  const head = el("tr"); ["Verifier", "Runs", "Agrees with grader", "False passes", "False fails"].forEach((x) => head.append(el("th", { scope: "col" }, x))); t.append(head);
  [["Runtime verdict", a.combined], ["Rule checks only", a.rules], ["LLM judge only", a.judge]].forEach(([n, c]) => {
    const tr = el("tr"); [n, c.n, pct(c.agreement), pct(c.false_pass_rate), pct(c.false_fail_rate)].forEach((x) => tr.append(el("td", {}, String(x)))); t.append(tr);
  });
  root.replaceChildren(t);
}

function failures(root, cur) {
  const rows = cur.summary.tasks.filter((t) => t.pass_rate < 1).sort((a, b) => a.pass_rate - b.pass_rate);
  const t = el("table", { class: "viz-table" });
  const head = el("tr"); ["Task", "Category", "Passed"].forEach((x) => head.append(el("th", { scope: "col" }, x))); t.append(head);
  rows.forEach((r) => { const tr = el("tr"); [r.task_id, r.category.replace(/_/g, " "), `${r.passes} of ${r.n}`].forEach((x) => tr.append(el("td", {}, x))); t.append(tr); });
  root.replaceChildren(t);
}

(async () => {
  const data = await load();
  const base = data.runs.find((r) => r.role === "baseline");
  const cur = data.runs.find((r) => r.role === "current");
  if (!base || !cur) { document.querySelector("[data-empty]")?.removeAttribute("hidden"); return; }
  document.querySelectorAll("[data-fill]").forEach((n) => {
    const v = { tasks: cur.summary.overall.tasks, trials: cur.summary.overall.trials, k: cur.summary.overall.k, model: cur.summary.config.model, temp: cur.summary.config.temperature }[n.dataset.fill];
    if (v != null) n.textContent = v;
  });
  stats(document.querySelector("[data-stats]"), base, cur);
  categoryChart(document.querySelector("[data-cat-chart]"), document.querySelector("[data-cat-table]"), base, cur);
  modelChart(document.querySelector("[data-model-chart]"), document.querySelector("[data-model-table]"), data.runs);
  agreement(document.querySelector("[data-agreement]"), cur);
  failures(document.querySelector("[data-failures]"), cur);
})();
