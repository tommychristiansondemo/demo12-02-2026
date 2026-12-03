// Change Risk Advisor SPA - no build step, no third-party code.
// Talks to Cognito's public JSON API directly and to the same-origin /api/*.
"use strict";

const $ = (s, el = document) => el.querySelector(s);
const $$ = (s, el = document) => [...el.querySelectorAll(s)];
const esc = (v) => String(v ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
const pct = (p, d = 1) => (p * 100).toFixed(d) + "%";

// Show start-up failures next to the sign-in button instead of letting the form reload the page.
window.addEventListener("error", (e) => {
  const m = document.getElementById("authMsg");
  if (m) m.textContent = `This page could not start in your browser (${e.message}). Please tell your instructor.`;
});
// sessionStorage throws "Access is denied" when the browser blocks site data (common with
// managed Edge/Chrome policies). Fall back to memory: sign-in then lasts until the tab reloads.
const store = (() => {
  try {
    const s = window.sessionStorage;
    s.setItem("__probe", "1"); s.removeItem("__probe");
    return s;
  } catch {
    const m = new Map();
    return { getItem: (k) => (m.has(k) ? m.get(k) : null), setItem: (k, v) => m.set(k, String(v)), removeItem: (k) => m.delete(k) };
  }
})();
let CFG = null;
let session = JSON.parse(store.getItem("cra.session") || "null");
let lastPrediction = null;

// ------------------------------------------------------------------ Cognito
async function cognito(target, body) {
  const r = await fetch(`https://cognito-idp.${CFG.region}.amazonaws.com/`, {
    method: "POST",
    headers: { "Content-Type": "application/x-amz-json-1.1", "X-Amz-Target": `AWSCognitoIdentityProviderService.${target}` },
    body: JSON.stringify(body),
  });
  const j = await r.json().catch(() => ({}));
  if (!r.ok) throw new Error(j.message || j.__type || `Cognito error ${r.status}`);
  return j;
}

function decode(jwt) {
  const b = jwt.split(".")[1].replace(/-/g, "+").replace(/_/g, "/");
  return JSON.parse(decodeURIComponent(escape(atob(b))));
}

function saveSession(auth) {
  const claims = decode(auth.IdToken);
  session = {
    idToken: auth.IdToken,
    refreshToken: auth.RefreshToken || session?.refreshToken,
    exp: claims.exp,
    username: claims["cognito:username"],
    groups: claims["cognito:groups"] || [],
  };
  store.setItem("cra.session", JSON.stringify(session));
}

async function signIn(username, password) {
  const r = await cognito("InitiateAuth", {
    AuthFlow: "USER_PASSWORD_AUTH", ClientId: CFG.clientId,
    AuthParameters: { USERNAME: username, PASSWORD: password },
  });
  saveSession(r.AuthenticationResult);
}

async function register(username, password, role) {
  await cognito("SignUp", {
    ClientId: CFG.clientId, Username: username, Password: password,
    UserAttributes: [{ Name: "custom:role", Value: role }],
  });
  await signIn(username, password); // auto-confirmed by the pre-sign-up trigger
}

async function idToken() {
  if (!session) throw new Error("not signed in");
  if (Date.now() / 1000 > session.exp - 60) {
    const r = await cognito("InitiateAuth", {
      AuthFlow: "REFRESH_TOKEN_AUTH", ClientId: CFG.clientId,
      AuthParameters: { REFRESH_TOKEN: session.refreshToken },
    });
    saveSession(r.AuthenticationResult);
  }
  return session.idToken;
}

function signOut() {
  store.removeItem("cra.session");
  session = null;
  render();
}

// ------------------------------------------------------------------ API
async function api(path, { method = "GET", body } = {}) {
  const r = await fetch(`/api${path}`, {
    method,
    headers: { Authorization: await idToken(), ...(body ? { "Content-Type": "application/json" } : {}) },
    body: body ? JSON.stringify(body) : undefined,
  });
  const j = await r.json().catch(() => ({}));
  if (r.status === 401) { signOut(); throw new Error("Session expired. Please sign in again."); }
  if (!r.ok) throw new Error((j.message || `HTTP ${r.status}`) + (j.detail ? `: ${j.detail}` : ""));
  return j;
}

const isAdmin = () => session?.groups?.includes("admin");

// ------------------------------------------------------------------ layout
function render() {
  const signedIn = !!session;
  $("#auth").hidden = signedIn;
  $("#nav").hidden = !signedIn;
  $$(".admin-only").forEach((b) => (b.hidden = !isAdmin()));
  $("#who").innerHTML = signedIn
    ? `<span>${esc(session.username)} · <b>${isAdmin() ? "admin" : "user"}</b></span><button id="signOut" type="button">Sign out</button>`
    : "";
  // Class Insights: same Cognito pool, so hand the session over in the URL fragment
  // (fragments are never sent to servers; the Insights page strips it immediately).
  const handoff = signedIn ? "#handoff=" + btoa(JSON.stringify({ id: session.idToken, refresh: session.refreshToken })) : "";
  $("#insightsLink").href = "https://demo-insights.awsteach.com/" + handoff;
  if (signedIn) {
    $("#signOut").onclick = signOut;
    showTab("assess");
    api("/llm").then((st) => { llmState = st; $("#llmNow").textContent = `Model: ${st.activeModelName}`; }).catch(() => {});
  } else {
    $$(".tab").forEach((t) => (t.hidden = true));
  }
}

function showTab(name) {
  $$("#nav button").forEach((b) => b.classList.toggle("active", b.dataset.tab === name));
  $$(".tab").forEach((t) => (t.hidden = t.id !== `tab-${name}`));
  llmTab(name === "llm");
  ({ history: loadHistory, models: loadModels, admin: loadAdmin }[name] || (() => {}))();
}

// ------------------------------------------------------------------ auth UI
let mode = "signin";
function setMode(m) {
  mode = m;
  $("#modeSignin").classList.toggle("active", m === "signin");
  $("#modeRegister").classList.toggle("active", m === "register");
  $("#roleField").hidden = m !== "register";
  $("#authBtn").textContent = m === "register" ? "Register & sign in" : "Sign in";
  $("#password").autocomplete = m === "register" ? "new-password" : "current-password";
  $("#authMsg").textContent = "";
}

async function onAuth(e) {
  e.preventDefault();
  const btn = $("#authBtn"), msg = $("#authMsg");
  btn.disabled = true; msg.textContent = "";
  try {
    const u = $("#username").value.trim(), p = $("#password").value;
    if (mode === "register") await register(u, p, $("input[name=role]:checked").value);
    else await signIn(u, p);
    render();
  } catch (err) {
    msg.textContent = err.message.replace("User already exists", "That username is taken. Try another one.");
  } finally { btn.disabled = false; }
}

// ------------------------------------------------------------------ assess
const PRESETS = {
  routine: { service_tier: 3, change_type: "config", lines_changed: 6, files_changed: 1, test_coverage_delta: 0, has_rollback_plan: true, deploy_window: "business", author_tenure_months: 40, recent_incidents_30d: 0 },
  risky: { service_tier: 1, change_type: "schema", lines_changed: 900, files_changed: 22, test_coverage_delta: -3.5, has_rollback_plan: false, deploy_window: "freeze_exception", author_tenure_months: 14, recent_incidents_30d: 3 },
  big: { service_tier: 2, change_type: "code", lines_changed: 4200, files_changed: 85, test_coverage_delta: -1.2, has_rollback_plan: true, deploy_window: "off_hours", author_tenure_months: 2, recent_incidents_30d: 1 },
};

function readForm() {
  const f = $("#changeForm");
  const v = (n) => f.elements[n].value;
  return {
    service_tier: +v("service_tier"), change_type: v("change_type"),
    lines_changed: +v("lines_changed"), files_changed: +v("files_changed"),
    test_coverage_delta: +v("test_coverage_delta"), has_rollback_plan: f.elements.has_rollback_plan.checked,
    deploy_window: v("deploy_window"), author_tenure_months: +v("author_tenure_months"),
    recent_incidents_30d: +v("recent_incidents_30d"),
  };
}

function fillForm(p) {
  const f = $("#changeForm");
  for (const [k, val] of Object.entries(p)) {
    if (k === "has_rollback_plan") f.elements[k].checked = val; else f.elements[k].value = val;
  }
}

async function onAssess(e) {
  e.preventDefault();
  const btn = $("#assessBtn"), msg = $("#assessMsg");
  btn.disabled = true; msg.textContent = "";
  try {
    lastPrediction = await api("/predict", { method: "POST", body: readForm() });
    showResult(lastPrediction);
  } catch (err) { msg.textContent = err.message; } finally { btn.disabled = false; }
}

function fmtValue(v) { return typeof v === "boolean" ? (v ? "yes" : "no") : String(v).replace(/_/g, " "); }

function showResult(r) {
  $("#result").hidden = false;
  const color = { LOW: "var(--low)", MEDIUM: "var(--med)", HIGH: "var(--high)" }[r.risk_band];
  const g = $("#gauge");
  g.style.setProperty("--p", Math.min(100, r.probability * 100));
  g.style.setProperty("--c", color);
  $("#prob").textContent = pct(r.probability);
  $("#band").textContent = `${r.risk_band} RISK`;
  $("#band").className = `band ${r.risk_band}`;
  $("#baseline").textContent = `The average change has a ${pct(r.base_probability)} risk.`;
  $("#meta").textContent = `Model ${r.model_version} · scored in ${r.latency_ms} ms · id ${r.prediction_id.slice(0, 8)}`;
  const max = Math.max(...r.factors.map((f) => Math.abs(f.contribution)), 0.01);
  $("#factors").innerHTML = r.factors.map((f) => {
    const w = (Math.abs(f.contribution) / max) * 50;
    const pos = f.contribution > 0;
    return `<div class="factor"><span><b>${esc(f.label)}</b>: ${esc(fmtValue(f.value))}</span>
      <span class="bar" title="${esc(f.direction)} risk"><i style="${pos ? "left:50%" : `left:${50 - w}%`};width:${w}%;background:${pos ? "var(--up)" : "var(--down)"}"></i></span>
      <span class="small">${pos ? "▲" : "▼"} ×${esc(f.odds_multiplier)} odds</span></div>`;
  }).join("");
  $("#mitigations").innerHTML = r.mitigations.length
    ? r.mitigations.map((m) => `<li>${esc(m.action)} → <span class="delta">${pct(m.new_probability)}</span> <span class="muted small">(−${pct(m.reduction)}; ${esc(m.basis)})</span></li>`).join("")
    : `<li class="muted">No mitigation lowers the risk much. This change already looks low-risk.</li>`;
  $("#summary").hidden = true;
  $("#fbMsg").textContent = "";
}

async function onSummary() {
  if (!lastPrediction) return;
  const btn = $("#summaryBtn"), box = $("#summary");
  btn.disabled = true; box.hidden = false; box.textContent = "Writing summary…";
  try {
    const s = await api(`/predictions/${lastPrediction.prediction_id}/summary`, { method: "POST" });
    box.textContent = s.summary;
    const by = s.model ? `generated by ${esc(s.model.name)} (${esc(s.model.vendor)}) on Amazon Bedrock` : "generated by Amazon Bedrock";
    box.insertAdjacentHTML("beforeend", ` <span class="muted small">(${s.source === "bedrock" ? by : "template; Bedrock unavailable"})</span>`);
  } catch (err) { box.textContent = err.message; } finally { btn.disabled = false; }
}

async function recordOutcome(id, incident, msgEl) {
  try {
    await api(`/predictions/${id}/outcome`, { method: "POST", body: { incident } });
    msgEl.textContent = "Recorded. Thank you.";
    msgEl.className = "msg ok";
  } catch (err) { msgEl.textContent = err.message; msgEl.className = "msg"; }
}

// ------------------------------------------------------------------ history
async function loadHistory() {
  const tb = $("#historyRows");
  tb.innerHTML = `<tr><td colspan="5" class="muted">Loading…</td></tr>`;
  try {
    const { items } = await api("/predictions");
    tb.innerHTML = items.length ? items.map((i) => `<tr>
      <td>${esc(new Date(i.ts).toLocaleString())}</td>
      <td>${esc(`T${i.inputs.service_tier} ${i.inputs.change_type}, ${i.inputs.lines_changed} lines, ${fmtValue(i.inputs.deploy_window)}`)}</td>
      <td><b>${pct(i.probability)}</b> ${esc(i.risk_band)}</td><td>${esc(i.model_version)}</td>
      <td>${i.outcome === undefined || i.outcome === null
        ? `<button data-id="${esc(i.id)}" data-o="true">Incident</button> <button data-id="${esc(i.id)}" data-o="false">No incident</button> <span class="msg"></span>`
        : i.outcome ? "⚠ incident" : "✓ no incident"}</td></tr>`).join("")
      : `<tr><td colspan="5" class="muted">No predictions yet.</td></tr>`;
    $$("button[data-id]", tb).forEach((b) => (b.onclick = () =>
      recordOutcome(b.dataset.id, b.dataset.o === "true", b.parentElement.querySelector(".msg"))));
  } catch (err) { tb.innerHTML = `<tr><td colspan="5" class="msg">${esc(err.message)}</td></tr>`; }
}

// ------------------------------------------------------------------ models
function md(src) { // tiny, escape-first Markdown renderer for model cards
  const lines = esc(src).split("\n");
  let html = "", inTable = false, inList = false;
  const inline = (s) => s.replace(/\*\*(.+?)\*\*/g, "<b>$1</b>").replace(/`(.+?)`/g, "<code>$1</code>");
  for (const l of lines) {
    if (/^\|/.test(l)) {
      if (/^\|[-| ]+\|$/.test(l)) continue;
      if (!inTable) { html += "<table>"; inTable = true; }
      html += "<tr>" + l.slice(1, -1).split("|").map((c) => `<td>${inline(c.trim())}</td>`).join("") + "</tr>";
      continue;
    } else if (inTable) { html += "</table>"; inTable = false; }
    if (/^- /.test(l)) { if (!inList) { html += "<ul>"; inList = true; } html += `<li>${inline(l.slice(2))}</li>`; continue; }
    else if (inList) { html += "</ul>"; inList = false; }
    const h = l.match(/^(#{1,3}) (.*)/);
    if (h) html += `<h${h[1].length + 1}>${inline(h[2])}</h${h[1].length + 1}>`;
    else if (/^&gt; /.test(l)) html += `<p class="muted">${inline(l.slice(5))}</p>`;
    else if (l.trim()) html += `<p>${inline(l)}</p>`;
  }
  return html + (inTable ? "</table>" : "") + (inList ? "</ul>" : "");
}

async function loadModels() {
  const tb = $("#modelRows");
  tb.innerHTML = `<tr><td colspan="9" class="muted">Loading…</td></tr>`;
  try {
    const { models } = await api("/models");
    tb.innerHTML = models.map((m) => {
      const x = m.metrics || {};
      const actions = [`<button data-card="${esc(m.version)}">Model card</button>`];
      if (isAdmin() && m.status === "PENDING_APPROVAL") {
        actions.push(`<button class="primary" data-approve="${esc(m.version)}">Approve</button>`,
          `<button data-reject="${esc(m.version)}">Reject</button>`);
      }
      return `<tr><td><b>${esc(m.version)}</b><div class="muted small">by ${esc(m.requestedByName || "")}</div></td>
        <td class="status ${esc(m.status)}">${esc(m.status)}${m.approvedBy ? `<div class="muted small">approved by ${esc(m.approvedBy)}</div>` : ""}</td>
        <td>${esc((m.algorithm || "").replace("_", " "))}<div class="muted small">${m.rows ? esc(Number(m.rows).toLocaleString()) + " rows, seed " + esc(m.seed) : ""}${m.feedbackRows ? ", +" + esc(m.feedbackRows) + " feedback" : ""}</div></td>
        <td>${x.roc_auc ?? "–"}</td><td>${x.pr_auc ?? "–"}</td><td>${x.brier ?? "–"}</td><td>${x.ece ?? "–"}</td>
        <td class="small">${esc((m.gateReasons || []).join("; ") || m.failure || "")}</td>
        <td>${actions.join(" ")}<div class="msg small"></div></td></tr>`;
    }).join("") || `<tr><td colspan="9" class="muted">No models yet.</td></tr>`;
    $$("button[data-card]", tb).forEach((b) => (b.onclick = () => showCard(b.dataset.card)));
    $$("button[data-approve]", tb).forEach((b) => (b.onclick = () => decide(b, "approve")));
    $$("button[data-reject]", tb).forEach((b) => (b.onclick = () => decide(b, "reject")));
  } catch (err) { tb.innerHTML = `<tr><td colspan="9" class="msg">${esc(err.message)}</td></tr>`; }
}

async function decide(btn, action) {
  const v = btn.dataset[action], msg = btn.parentElement.querySelector(".msg");
  btn.disabled = true;
  try {
    const body = action === "reject" ? { reason: prompt("Reason for rejection?") || "" } : undefined;
    await api(`/models/${encodeURIComponent(v)}/${action}`, { method: "POST", body });
    loadModels();
  } catch (err) { msg.textContent = err.message; btn.disabled = false; }
}

async function showCard(v) {
  const el = $("#card");
  el.hidden = false; el.textContent = "Loading…";
  try {
    const d = await api(`/models/${encodeURIComponent(v)}`);
    el.innerHTML = d.card_markdown ? md(d.card_markdown) : `<p class="muted">No model card yet (status ${esc(d.model.status)}).</p>`;
    const rel = d.metrics?.candidate?.reliability;
    if (rel) {
      el.insertAdjacentHTML("beforeend", `<h3>Reliability (calibration) — predicted vs observed</h3><table><tr><th>Mean predicted</th>${rel.map((r) => `<td>${pct(r.mean_predicted)}</td>`).join("")}</tr><tr><th>Observed rate</th>${rel.map((r) => `<td>${pct(r.observed_rate)}</td>`).join("")}</tr></table>`);
    }
    el.scrollIntoView({ behavior: "smooth" });
  } catch (err) { el.textContent = err.message; }
}

// ------------------------------------------------------------------ admin
async function loadAdmin() { loadRuns(); loadDrift(); }

async function loadRuns() {
  const tb = $("#runRows");
  try {
    const { runs } = await api("/admin/runs");
    tb.innerHTML = runs.map((r) => `<tr><td class="small">${esc(r.name.slice(0, 13))}…</td><td class="status ${r.status === "SUCCEEDED" ? "PRODUCTION" : r.status === "RUNNING" ? "TRAINING" : "FAILED"}">${esc(r.status)}</td><td>${esc(new Date(r.start).toLocaleTimeString())}</td></tr>`).join("")
      || `<tr><td colspan="3" class="muted">No runs yet.</td></tr>`;
  } catch (err) { tb.innerHTML = `<tr><td colspan="3" class="msg">${esc(err.message)}</td></tr>`; }
}

async function loadDrift() {
  const el = $("#drift");
  try {
    const { drift } = await api("/admin/drift");
    if (!drift) { el.innerHTML = `<p class="muted">The drift job hasn't run yet.</p>`; return; }
    const rows = Object.entries(drift.psi || {}).sort((a, b) => b[1] - a[1]);
    const cls = (v) => (v > 0.25 ? "psi-high" : v > 0.1 ? "psi-mod" : "psi-ok");
    el.innerHTML = `<p class="small muted">Computed ${esc(new Date(drift.computedAt).toLocaleString())} for model ${esc(drift.modelVersion)} over ${esc(drift.samples)} requests.</p>` +
      (rows.length ? `<table><tr><th>Feature</th><th>PSI</th></tr>${rows.map(([k, v]) => `<tr><td>${esc(k)}</td><td class="${cls(v)}">${v.toFixed(3)}</td></tr>`).join("")}</table>`
        : `<p class="muted">Not enough requests yet (${esc(drift.samples)} of 30).</p>`);
  } catch (err) { el.innerHTML = `<p class="msg">${esc(err.message)}</p>`; }
}

const rnd = (a, b) => a + Math.random() * (b - a);
const pick = (arr) => arr[Math.floor(Math.random() * arr.length)];
function typicalChange() {
  const ct = pick(["config", "code", "code", "code", "schema", "infra", "dependency"]);
  const lines = Math.max(1, Math.round(Math.exp(rnd(1.5, 6))));
  return { service_tier: pick([1, 2, 2, 3, 3, 3, 4]), change_type: ct, lines_changed: lines, files_changed: Math.max(1, Math.round(lines ** 0.5 * rnd(0.3, 1))),
    test_coverage_delta: +rnd(-4, 4).toFixed(1), has_rollback_plan: Math.random() < 0.78, deploy_window: pick(["business", "business", "business", "off_hours", "weekend"]),
    author_tenure_months: Math.round(rnd(1, 90)), recent_incidents_30d: pick([0, 0, 0, 1, 1, 2]) };
}
function driftedChange() { // e.g. a re-org: big infra changes, new joiners, freeze exceptions
  return { ...typicalChange(), change_type: pick(["infra", "infra", "schema"]), lines_changed: Math.round(rnd(2000, 9000)), files_changed: Math.round(rnd(40, 200)),
    author_tenure_months: Math.round(rnd(0, 4)), deploy_window: pick(["freeze_exception", "weekend"]), recent_incidents_30d: pick([2, 3, 4, 5]) };
}

async function simulate(gen, label) {
  const msg = $("#simMsg");
  msg.className = "msg ok"; msg.textContent = `Sending 40 ${label} changes…`;
  let ok = 0;
  for (let i = 0; i < 40; i += 8) {
    const res = await Promise.allSettled(Array.from({ length: 8 }, () => api("/predict", { method: "POST", body: gen() })));
    ok += res.filter((r) => r.status === "fulfilled").length;
  }
  msg.textContent = `Sent ${ok} of 40 ${label} changes. Click “Run drift job now”, then refresh in a few seconds.`;
}

async function onRetrain() {
  const msg = $("#retrainMsg");
  $("#retrainBtn").disabled = true;
  try {
    await api("/admin/retrain", { method: "POST", body: { seed: +$("#seed").value, rows: +$("#rows").value, include_feedback: $("#includeFeedback").checked } });
    msg.className = "msg ok";
    msg.textContent = "Training started. Watch progress here and on the Models tab. Another admin must approve the result.";
    loadRuns();
  } catch (err) { msg.className = "msg"; msg.textContent = err.message; } finally { $("#retrainBtn").disabled = false; }
}

// ------------------------------------------------------------------ LLM selection (AWS AppConfig)
const CRIT = ["quality", "cost", "latency"];
let llmState = null, W = { quality: 50, cost: 25, latency: 25 }, wDirty = false, llmTimer = null;
const cap = (k) => k[0].toUpperCase() + k.slice(1);
const wText = (w) => `quality ${w.quality}% · cost ${w.cost}% · latency ${w.latency}%`;
const sameW = (a, b) => CRIT.every((k) => a[k] === b[k]);

function setWeight(key, value) { // keep the three weights summing to exactly 100
  value = Math.max(0, Math.min(100, Math.round(value)));
  const others = CRIT.filter((k) => k !== key);
  const rest = 100 - value, a = W[others[0]], b = W[others[1]];
  let na = a + b === 0 ? Math.round(rest / 2) : Math.round((rest * a) / (a + b));
  na = Math.max(0, Math.min(rest, na));
  W = { ...W, [key]: value, [others[0]]: na, [others[1]]: rest - na };
}

function showWeights() {
  CRIT.forEach((k) => { $(`#w${cap(k)}`).value = W[k]; $(`#o${cap(k)}`).textContent = `${W[k]}%`; });
  $("#wTotal").textContent = `${CRIT.reduce((s, k) => s + W[k], 0)}%`;
}

function rankRows(rows, w) { // same formula as the API: weighted sum of the 0-100 sub-scores
  return rows.map((r) => ({ ...r, score: Math.round(CRIT.reduce((s, k) => s + w[k] * r.subscores[k], 0) / 10) / 10 }))
    .sort((a, b) => (a.available === b.available ? b.score - a.score : a.available ? -1 : 1));
}

function renderLlm() {
  const st = llmState; if (!st) return;
  if (!wDirty) W = { ...st.weights };
  showWeights();
  $("#llmMargin").textContent = st.switchMargin;
  const active = st.ranking.find((r) => r.key === st.activeModel) || {};
  $("#llmActive").innerHTML = `<div class="muted small">Live model for “Explain in plain English”</div>
    <div class="name">${esc(st.activeModelName || st.activeModel)}</div>
    <div>${esc(active.vendor || "")} · <code>${esc(st.activeModelId || "")}</code></div>
    <p class="small">Configured weights: <b>${wText(st.weights)}</b><br>
    Last changed by <b>${esc(st.updatedBy || "?")}</b> at ${esc((st.updatedAt || "").replace("T", " ").replace("+00:00", " UTC"))}</p>
    <p class="muted small">The API reads this from AppConfig through the AppConfig Data API (polled every 15 s), so a change reaches every Lambda instance within about 15 seconds.</p>`;
  const preview = !sameW(W, st.weights);
  const rows = rankRows(st.ranking, W);
  const top = rows[0]?.score || 1;
  $("#llmRankTitle").textContent = preview ? "Preview ranking with your sliders (not saved yet)" : "Ranking for the configured weights";
  $("#llmRankNote").innerHTML = preview
    ? `Configured: ${wText(st.weights)}. Your sliders: <b>${wText(W)}</b>. Click <b>Evaluate and apply</b> to re-measure the models and save.`
    : `Weights: <b>${wText(st.weights)}</b>. ${st.lastEvaluation ? `Latency and cost were measured live at ${esc(st.lastEvaluation.at)}.` : "Latency is estimated until the first evaluation; after that it is measured live."}`;
  $("#llmRows").innerHTML = rows.map((r, i) => {
    const tags = (r.key === st.activeModel ? `<span class="tag live">LIVE</span>` : "")
      + (i === 0 && r.available ? `<span class="tag best">best fit</span>` : "")
      + (!r.available ? `<span class="tag down" title="${esc(r.error || "")}">unavailable</span>` : "");
    return `<tr class="${r.key === st.activeModel ? "is-active" : ""} ${r.available ? "" : "is-down"}">
      <td>${i + 1}</td>
      <td><div class="mname">${esc(r.name)}${tags}</div><div class="vendor">${esc(r.vendor)} · <code>${esc(r.modelId)}</code></div><div class="strength">${esc(r.strengths)}</div></td>
      <td><div class="scorebar"><i style="width:${Math.max(2, (r.score / Math.max(top, 1)) * 80)}px"></i><b>${r.score.toFixed(1)}</b></div></td>
      <td>${r.subscores.quality.toFixed(0)} <span class="muted small">(index ${r.qualityIndex})</span></td>
      <td>${r.subscores.cost.toFixed(0)}</td><td>${r.subscores.latency.toFixed(0)}</td>
      <td>$${r.costPerCallUsd.toFixed(r.costPerCallUsd < 0.001 ? 6 : 4)}</td>
      <td>${r.latencyMs.toLocaleString()} <span class="muted small">${r.measured ? "measured" : "est."}</span></td></tr>`;
  }).join("");
  const src = st.sources || {};
  $("#llmSources").innerHTML = `Sub-scores are 0-100 within these eight (cost and latency on a log scale, lower is better).
    <b>Quality:</b> ${esc(src.qualitySource || "")} <b>Prices:</b> ${esc(src.pricingSource || "")} <b>Latency:</b> ${esc(src.latencySource || "")}`;
  const ev = st.lastEvaluation;
  $("#llmDecision").innerHTML = ev && ev.decision
    ? `<div class="decision ${ev.decision.switch ? "switched" : ""}"><b>${esc(ev.by)}</b> at ${esc(ev.at)} set ${wText(ev.weights)}:
       ${ev.decision.switch ? `switched <b>${esc(ev.decision.fromName)}</b> → <b>${esc(ev.decision.toName)}</b>.` : `kept <b>${esc(ev.decision.toName)}</b>.`}
       <div class="muted small">${esc(ev.decision.reason)}${ev.appconfig ? ` · AppConfig version ${esc(ev.appconfig.configurationVersion)}, deployment #${esc(ev.appconfig.deploymentNumber)} (${esc(ev.appconfig.state)})` : ""}</div></div>`
    : `<p class="muted">No evaluation yet. The app is using the model it launched with.</p>`;
  $("#llmNow").textContent = `Model: ${st.activeModelName || st.activeModel}`;
}

async function loadLlm() {
  try { llmState = await api("/llm"); renderLlm(); }
  catch (err) { $("#llmMsg").textContent = err.message; }
}

async function onLlmEvaluate() {
  const btn = $("#llmEvalBtn"), msg = $("#llmMsg");
  btn.disabled = true; msg.className = "msg ok";
  msg.textContent = `Saving ${wText(W)} and probing all 8 models through Bedrock…`;
  try {
    const st = await api("/llm/evaluate", { method: "POST", body: { weights: W } });
    llmState = st; wDirty = false;
    const d = st.evaluation.decision;
    msg.textContent = (d.switch ? `Switched the live app from ${d.fromName} to ${d.toName}. ` : `Kept ${d.toName}. `) + d.reason
      + ` (${(st.evaluation.durationMs / 1000).toFixed(1)} s)`;
    renderLlm();
  } catch (err) { msg.className = "msg"; msg.textContent = err.message; }
  finally { btn.disabled = false; }
}

function llmTab(active) {
  clearInterval(llmTimer);
  if (active) { loadLlm(); llmTimer = setInterval(() => !document.hidden && loadLlm(), 20000); }
}

// ------------------------------------------------------------------ boot
async function boot() {
  CFG = await (await fetch("/config.json", { cache: "no-store" })).json();
  $("#modeSignin").onclick = () => setMode("signin");
  $("#modeRegister").onclick = () => setMode("register");
  $("#authForm").onsubmit = onAuth;
  $$("#nav button").forEach((b) => (b.onclick = () => showTab(b.dataset.tab)));
  $("#changeForm").onsubmit = onAssess;
  $$("[data-preset]").forEach((b) => (b.onclick = () => fillForm(PRESETS[b.dataset.preset])));
  $("#summaryBtn").onclick = onSummary;
  $$("[data-outcome]").forEach((b) => (b.onclick = () => lastPrediction && recordOutcome(lastPrediction.prediction_id, b.dataset.outcome === "true", $("#fbMsg"))));
  $("#retrainBtn").onclick = onRetrain;
  $("#simNormal").onclick = () => simulate(typicalChange, "typical");
  $("#simDrift").onclick = () => simulate(driftedChange, "drifted");
  $("#driftRun").onclick = async () => {
    try { await api("/admin/drift/run", { method: "POST" }); $("#simMsg").textContent = "The drift job has started. Refreshing in 6 s…"; setTimeout(loadDrift, 6000); }
    catch (err) { $("#simMsg").textContent = err.message; }
  };
  CRIT.forEach((k) => ($(`#w${cap(k)}`).oninput = (e) => { wDirty = true; setWeight(k, +e.target.value); renderLlm(); showWeights(); }));
  $("#llmEvalBtn").onclick = onLlmEvaluate;
  $("#llmResetBtn").onclick = () => { wDirty = false; renderLlm(); };
  showWeights();
  render();
}
boot();
