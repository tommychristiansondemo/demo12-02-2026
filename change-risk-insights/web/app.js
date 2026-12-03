// Class Insights SPA - no build step, no third-party code.
"use strict";
const $ = (s, el = document) => el.querySelector(s);
const $$ = (s, el = document) => [...el.querySelectorAll(s)];
const esc = (v) => String(v ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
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
let CFG, session = JSON.parse(store.getItem("insights.session") || "null");
const chat = [];

const SUGGESTIONS = [
  "Where does the training data come from?",
  "How many different types of AWS resources are in use?",
  "Which LLM is used, and where?",
  "Show me the latest LLM reasoning traces",
  "Show recent errors in the advisor API logs",
  "How does the model approval gate work?",
  "What did the most recent training run produce?",
  "How is Class Insights built, and how does it get my login?",
];

// ------------------------------------------------------------------ auth
async function cognito(target, body) {
  const r = await fetch(`https://cognito-idp.${CFG.region}.amazonaws.com/`, {
    method: "POST", headers: { "Content-Type": "application/x-amz-json-1.1", "X-Amz-Target": `AWSCognitoIdentityProviderService.${target}` },
    body: JSON.stringify(body) });
  const j = await r.json().catch(() => ({}));
  if (!r.ok) throw new Error(j.message || `Cognito error ${r.status}`);
  return j;
}
function claims(jwt) { return JSON.parse(decodeURIComponent(escape(atob(jwt.split(".")[1].replace(/-/g, "+").replace(/_/g, "/"))))); }
function setSession(id, refresh) {
  const c = claims(id);
  session = { id, refresh: refresh || session?.refresh, exp: c.exp, username: c["cognito:username"], groups: c["cognito:groups"] || [] };
  store.setItem("insights.session", JSON.stringify(session));
}
function takeHandoff() { // token handed over from the main app via URL fragment (never sent to a server)
  const m = location.hash.match(/handoff=([^&]+)/);
  if (!m) return;
  window.history.replaceState(null, "", location.pathname + location.search);
  try { const h = JSON.parse(atob(decodeURIComponent(m[1]))); setSession(h.id, h.refresh); } catch { /* ignore bad handoff */ }
}
async function token() {
  if (Date.now() / 1000 > session.exp - 60) {
    if (!session.refresh) throw new Error("expired");
    const r = await cognito("InitiateAuth", { AuthFlow: "REFRESH_TOKEN_AUTH", ClientId: CFG.clientId, AuthParameters: { REFRESH_TOKEN: session.refresh } });
    setSession(r.AuthenticationResult.IdToken, session.refresh);
  }
  return session.id;
}
function signOut() { store.removeItem("insights.session"); session = null; render(); }

async function api(path, opts = {}) {
  let tok;
  try { tok = await token(); } catch { signOut(); throw new Error("Session expired. Please sign in again."); }
  const r = await fetch(`/api${path}`, { method: opts.method || "GET",
    headers: { Authorization: tok, ...(opts.body ? { "Content-Type": "application/json" } : {}) },
    body: opts.body ? JSON.stringify(opts.body) : undefined });
  const j = await r.json().catch(() => ({}));
  if (r.status === 401) { signOut(); throw new Error("Session expired. Please sign in again."); }
  if (!r.ok) throw new Error(j.message || `HTTP ${r.status}${r.status === 504 ? " (timed out; try a narrower question)" : ""}`);
  return j;
}

// ------------------------------------------------------------------ markdown (escape-first)
function md(src) {
  const out = []; let inCode = false, code = [], inTable = false, inList = false;
  const inline = (s) => s.replace(/`([^`]+)`/g, "<code>$1</code>").replace(/\*\*(.+?)\*\*/g, "<b>$1</b>")
    .replace(/(^|[^*])\*([^*\s][^*]*)\*/g, "$1<i>$2</i>")
    .replace(/\[([^\]]+)\]\((https?:\/\/[^)\s]+)\)/g, '<a href="$2" target="_blank" rel="noopener">$1</a>');
  const close = () => { if (inTable) { out.push("</table>"); inTable = false; } if (inList) { out.push("</ul>"); inList = false; } };
  for (const raw of String(src).split("\n")) {
    if (raw.startsWith("```")) { if (inCode) { out.push(`<pre><code>${esc(code.join("\n"))}</code></pre>`); code = []; inCode = false; } else { close(); inCode = true; } continue; }
    if (inCode) { code.push(raw); continue; }
    const l = esc(raw);
    if (/^\s*\|/.test(l)) {
      if (/^\s*\|[\s:|-]+\|\s*$/.test(l)) continue;
      if (inList) { out.push("</ul>"); inList = false; }
      if (!inTable) { out.push("<table>"); inTable = true; }
      out.push("<tr>" + l.trim().slice(1, -1).split("|").map((c) => `<td>${inline(c.trim())}</td>`).join("") + "</tr>");
      continue;
    }
    if (/^\s*([-*]|\d+\.) /.test(l)) { if (inTable) { out.push("</table>"); inTable = false; } if (!inList) { out.push("<ul>"); inList = true; } out.push(`<li>${inline(l.replace(/^\s*([-*]|\d+\.) /, ""))}</li>`); continue; }
    close();
    const h = l.match(/^(#{1,4}) (.*)/);
    if (h) out.push(`<h${h[1].length}>${inline(h[2])}</h${h[1].length}>`);
    else if (/^&gt; ?/.test(l)) out.push(`<p class="muted">${inline(l.replace(/^&gt; ?/, ""))}</p>`);
    else if (/^---+$/.test(l.trim())) out.push("<hr>");
    else if (l.trim()) out.push(`<p>${inline(l)}</p>`);
  }
  if (inCode) out.push(`<pre><code>${esc(code.join("\n"))}</code></pre>`);
  close();
  return out.join("");
}

function rowsTable(rows, cols) {
  if (!rows || !rows.length) return `<p class="muted">No rows.</p>`;
  cols = cols || Object.keys(rows[0]);
  return `<table><tr>${cols.map((c) => `<th>${esc(c)}</th>`).join("")}</tr>${rows.map((r) => `<tr>${cols.map((c) =>
    `<td class="${c === "@message" ? "msgcell" : ""}">${esc(typeof r[c] === "object" ? JSON.stringify(r[c]) : r[c])}</td>`).join("")}</tr>`).join("")}</table>`;
}

// ------------------------------------------------------------------ layout
function render() {
  const ok = !!session;
  $("#auth").hidden = ok; $("#nav").hidden = !ok;
  $("#who").innerHTML = ok ? `<span>${esc(session.username)} · ${esc(session.groups.join(", ") || "user")}</span><button id="so" type="button">Sign out</button>` : "";
  if (ok) { $("#so").onclick = signOut; show("chat"); } else $$(".tab").forEach((t) => (t.hidden = true));
}
const loaded = {};
function show(tab) {
  $$("#nav button").forEach((b) => b.classList.toggle("active", b.dataset.tab === tab));
  $$(".tab").forEach((t) => (t.hidden = t.id !== `tab-${tab}`));
  const loaders = { knowledge: loadKnowledge, logs: loadSources, reasoning: loadReasoning, inventory: loadInventory };
  if (loaders[tab] && !loaded[tab]) { loaded[tab] = true; loaders[tab](); }
}

// ------------------------------------------------------------------ chat
function addMsg(role, html) {
  const row = document.createElement("div");
  row.className = `msgrow ${role}`;
  row.innerHTML = `<div class="bubble">${html}</div>`;
  $("#messages").appendChild(row);
  $("#messages").scrollTop = $("#messages").scrollHeight;
  return row;
}
async function ask(q) {
  q = q.trim(); if (!q) return;
  addMsg("user", esc(q).replace(/\n/g, "<br>"));
  chat.push({ role: "user", content: q });
  const pending = addMsg("bot", `<span class="typing">Thinking… (it may query logs or AWS)</span>`);
  $("#sendBtn").disabled = true;
  try {
    const r = await api("/chat", { method: "POST", body: { messages: chat.slice(-12) } });
    chat.push({ role: "assistant", content: r.answer });
    const tools = r.tool_calls.map((t) => `<details><summary>tool: <b>${esc(t.name)}</b> ${esc(JSON.stringify(t.input))}</summary>${
      Array.isArray(t.result?.rows) ? rowsTable(t.result.rows) : `<pre>${esc(JSON.stringify(t.result, null, 2).slice(0, 20000))}</pre>`}</details>`).join("");
    const reasoning = r.reasoning.filter(Boolean).map((x, i) => `<details><summary>reasoning (model call ${i + 1})</summary><pre>${esc(x)}</pre></details>`).join("");
    pending.querySelector(".bubble").innerHTML = md(r.answer) + tools + reasoning +
      `<div class="muted small">${esc(r.model)} · ${(r.elapsed_ms / 1000).toFixed(1)} s</div>`;
  } catch (e) {
    chat.pop();
    pending.querySelector(".bubble").innerHTML = `<span class="msg">${esc(e.message)}</span>`;
  } finally { $("#sendBtn").disabled = false; }
}

// ------------------------------------------------------------------ other tabs
async function loadKnowledge() {
  $("#kb").innerHTML = `<p class="muted">Loading…</p>`;
  try { const k = await api("/knowledge"); $("#kb").innerHTML = md(k.markdown); $("#kbUpdated").textContent = `updated ${new Date(k.updated).toLocaleString()}`; }
  catch (e) { $("#kb").innerHTML = `<p class="msg">${esc(e.message)}</p>`; }
}
let SOURCES = {};
async function loadSources() {
  try {
    SOURCES = (await api("/log-sources")).sources;
    $("#logSource").innerHTML = Object.keys(SOURCES).map((k) => `<option ${k === "advisor-api-lambda" ? "selected" : ""}>${esc(k)}</option>`).join("");
    describeSource(); fetchLogs();
  } catch (e) { $("#logRows").innerHTML = `<p class="msg">${esc(e.message)}</p>`; }
}
function describeSource() { const s = SOURCES[$("#logSource").value]; $("#logDesc").textContent = s ? `${s.description} · log group ${s.log_group}` : ""; }
async function fetchLogs() {
  $("#logRows").innerHTML = `<p class="muted">Querying CloudWatch Logs Insights…</p>`;
  const q = new URLSearchParams({ source: $("#logSource").value, minutes: $("#logMinutes").value, filter: $("#logFilter").value, limit: 50 });
  try { const r = await api(`/logs?${q}`); $("#logRows").innerHTML = r.error ? `<p class="msg">${esc(r.error)}</p>` : rowsTable(r.rows, ["@timestamp", "@message"]); }
  catch (e) { $("#logRows").innerHTML = `<p class="msg">${esc(e.message)}</p>`; }
}
async function loadReasoning() {
  $("#rList").innerHTML = `<p class="muted">Querying…</p>`;
  try {
    const { rows } = await api(`/reasoning?app=${$("#rApp").value}&limit=15`);
    $("#rList").innerHTML = rows.length ? rows.map((r) => `<div class="trace">
      <div class="meta"><b>${esc(r.app)}</b> · ${esc(r.feature || "")} · ${esc(r["@timestamp"])} · user ${esc(r.user)} · ${esc(r.model)} · in ${esc(r.input_tokens)} / out ${esc(r.output_tokens)} tokens · ${esc(r.latency_ms)} ms</div>
      <div class="lbl">Prompt</div><pre>${esc(r.prompt)}</pre>
      <div class="lbl">Reasoning (extended thinking)</div><pre>${esc(r.reasoning || "(none)")}</pre>
      <div class="lbl">Response</div><pre>${esc(r.response)}</pre></div>`).join("")
      : `<p class="muted">No LLM calls in the last 7 days yet. Click "Explain in plain English" in the main app, or ask the chatbot something.</p>`;
  } catch (e) { $("#rList").innerHTML = `<p class="msg">${esc(e.message)}</p>`; }
}
async function loadInventory() {
  $("#inv").innerHTML = `<p class="muted">Loading…</p>`;
  try {
    const v = await api("/inventory");
    $("#inv").innerHTML = `<div><span class="stat"><b>${v.total_resources}</b>resources</span><span class="stat"><b>${v.distinct_resource_types}</b>distinct resource types</span><span class="stat"><b>${v.distinct_aws_resource_types}</b>native AWS:: types</span><span class="stat"><b>${v.aws_services.length}</b>AWS services</span></div>
      <p class="small muted">Services: ${esc(v.aws_services.join(", "))}</p>
      <h3>Stacks</h3>${rowsTable(v.stacks.map((s) => ({ stack: s.stack, region: s.region, status: s.status, resources: s.resource_count, last_updated: s.last_updated })))}
      <h3>Resources by type</h3>${rowsTable(Object.entries(v.resource_types).map(([type, count]) => ({ type, count })))}`;
  } catch (e) { $("#inv").innerHTML = `<p class="msg">${esc(e.message)}</p>`; }
}

// ------------------------------------------------------------------ boot
async function boot() {
  CFG = await (await fetch("/config.json", { cache: "no-store" })).json();
  $("#mainLink").href = CFG.mainUrl; $("#registerLink").href = CFG.mainUrl;
  takeHandoff();
  $("#authForm").onsubmit = async (e) => {
    e.preventDefault(); $("#authMsg").textContent = "";
    try {
      const r = await cognito("InitiateAuth", { AuthFlow: "USER_PASSWORD_AUTH", ClientId: CFG.clientId, AuthParameters: { USERNAME: $("#username").value.trim(), PASSWORD: $("#password").value } });
      setSession(r.AuthenticationResult.IdToken, r.AuthenticationResult.RefreshToken); render();
    } catch (err) { $("#authMsg").textContent = err.message; }
  };
  $$("#nav button").forEach((b) => (b.onclick = () => show(b.dataset.tab)));
  $("#chips").innerHTML = SUGGESTIONS.map((s) => `<button type="button">${esc(s)}</button>`).join("");
  $$("#chips button").forEach((b) => (b.onclick = () => ask(b.textContent)));
  $("#chatForm").onsubmit = (e) => { e.preventDefault(); const q = $("#question").value; $("#question").value = ""; ask(q); };
  $("#question").onkeydown = (e) => { if (e.key === "Enter" && !e.shiftKey) { e.preventDefault(); $("#chatForm").requestSubmit(); } };
  $("#kbRefresh").onclick = async () => { try { await api("/knowledge/refresh", { method: "POST" }); $("#kbUpdated").textContent = "rebuilding… reload in ~20 s"; setTimeout(loadKnowledge, 20000); } catch (e) { $("#kbUpdated").textContent = e.message; } };
  $("#logSource").onchange = describeSource; $("#logGo").onclick = fetchLogs;
  $("#rGo").onclick = loadReasoning;
  render();
}
boot();
