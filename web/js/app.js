/* Outreach — front-end app (vanilla JS, no frameworks).
   Hash-based views over the local JSON API. All rendering is client-side
   template literals; state is fetched fresh per view. */

"use strict";

/* ---------------- utilities ---------------- */

const $ = (sel, el = document) => el.querySelector(sel);
const $$ = (sel, el = document) => [...el.querySelectorAll(sel)];
const esc = (s) => String(s ?? "").replace(/[&<>"']/g,
  (c) => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]));

// Shimmer placeholder shown while a view's data loads, instead of a bare
// "Loading…". Generic page shape: a header, a couple of stat tiles, and a
// list — close enough to most views to avoid a jarring swap when they render.
function skeletonHTML() {
  const line = (w) => `<div class="sk sk-line" style="width:${w}"></div>`;
  const tile = `<div class="sk sk-tile"></div>`;
  const row = `<div class="sk-row"><div class="sk sk-av"></div>
    <div class="sk-row-txt">${line("60%")}${line("40%")}</div></div>`;
  return `<div class="sk-wrap" aria-busy="true" aria-label="Loading">
    <div class="sk-head">${line("38%")}${line("22%")}</div>
    <div class="sk-tiles">${tile}${tile}${tile}</div>
    <div class="sk-panel">${row}${row}${row}${row}</div>
  </div>`;
}

async function api(path, opts = {}) {
  // Guard every request with a timeout. Without it, a hung fetch (serverless
  // cold start, dropped connection) leaves the view stuck on "Loading…"
  // forever; with it, the request aborts and the view shows an error instead.
  const ctl = (typeof AbortController !== "undefined") ? new AbortController() : null;
  const ms = opts.timeout || 30000;
  const timer = ctl ? setTimeout(() => ctl.abort(), ms) : null;
  let res, data = {};
  try {
    res = await fetch(path, {
      headers: opts.body ? {"Content-Type": "application/json"} : {},
      method: opts.method || (opts.body ? "POST" : "GET"),
      body: opts.body ? JSON.stringify(opts.body) : undefined,
      signal: ctl ? ctl.signal : undefined,
    });
    const raw = await res.text();
    try { data = raw ? JSON.parse(raw) : {}; } catch {
      throw new Error(`Server returned an invalid response (${res.status}). Reload to check whether your change completed.`);
    }
  } catch (e) {
    if (ctl && e && e.name === "AbortError")
      throw new Error("The request timed out. Reload the campaign to check whether it completed before trying again.");
    if (res && e && e.message.startsWith("Server returned")) throw e;
    throw new Error("Connection interrupted. Reload the campaign to check whether your change completed before trying again.");
  } finally {
    if (timer) clearTimeout(timer);
  }
  if (!res.ok) {
    // Session expired/absent: bounce to the login view. Auth endpoints
    // themselves report their own errors instead.
    if (res.status === 401 && !path.startsWith("/api/auth")) {
      ME = null;
      if (location.hash !== "#/login") location.hash = "#/login";
    }
    const msg = data.error || `Request failed (${res.status})`;
    throw Object.assign(new Error(msg), { status: res.status, code: data.code });
  }
  return data;
}

/* Signed-in member (null until /api/auth/me succeeds). */
let ME = null;
let AI_DRAFTING = false;  // true when THIS member has saved their own API key
let AI_AVAILABLE = false; // server can store keys (encryption configured)
const AI_DEFAULT_MODEL = {
  anthropic: "claude-sonnet-5-6",
  openrouter: "meta-llama/llama-3.3-70b-instruct:free",
  openai: "gpt-4o-mini",
  groq: "llama-3.3-70b-versatile",
  google: "gemini-2.0-flash",
  deepseek: "deepseek-chat",
  xai: "grok-3-mini",
};
const AI_PROVIDER_LABEL = {
  anthropic: "Anthropic / Claude (pay per use)",
  openrouter: "OpenRouter (free models available)",
  openai: "OpenAI / ChatGPT (pay per use)",
  groq: "Groq (free tier, fast)",
  google: "Google Gemini (free tier)",
  deepseek: "DeepSeek (low cost)",
  xai: "xAI / Grok (pay per use)",
};
// Common models per provider for the dropdown (first = default). Editable via
// the "Custom…" option, since model ids change over time.
const AI_MODELS = {
  anthropic: ["claude-sonnet-5-6", "claude-opus-5-6", "claude-haiku-5-5"],
  openrouter: ["meta-llama/llama-3.3-70b-instruct:free",
               "google/gemini-2.0-flash-exp:free",
               "deepseek/deepseek-chat:free"],
  openai: ["gpt-4o-mini", "gpt-4o", "gpt-4.1-mini"],
  groq: ["llama-3.3-70b-versatile", "llama-3.1-8b-instant",
         "mixtral-8x7b-32768"],
  google: ["gemini-2.0-flash", "gemini-2.0-flash-lite", "gemini-1.5-flash"],
  deepseek: ["deepseek-chat", "deepseek-reasoner"],
  xai: ["grok-3-mini", "grok-3", "grok-2-1212"],
};
function aiModelOptions(provider, current) {
  const list = AI_MODELS[provider] || [];
  const opts = list.map((m) =>
    `<option value="${esc(m)}"${m === current ? " selected" : ""}>${esc(m)}</option>`).join("");
  const customSel = (current && !list.includes(current)) ? " selected" : "";
  return opts + `<option value="__custom__"${customSel}>Custom…</option>`;
}
const AI_PROVIDER_HINT = {
  anthropic: `Get a key from the <a href="https://console.anthropic.com/settings/keys" target="_blank" rel="noopener noreferrer">Anthropic Console ↗</a>. Billed by Anthropic.`,
  openrouter: `Free key at <a href="https://openrouter.ai/keys" target="_blank" rel="noopener noreferrer">OpenRouter ↗</a>; pick a model ending in <code>:free</code> (<a href="https://openrouter.ai/models?max_price=0" target="_blank" rel="noopener noreferrer">free models ↗</a>). No cost on free models.`,
  openai: `Key from <a href="https://platform.openai.com/api-keys" target="_blank" rel="noopener noreferrer">OpenAI ↗</a>. Billed by OpenAI.`,
  groq: `Free key at <a href="https://console.groq.com/keys" target="_blank" rel="noopener noreferrer">Groq ↗</a> — generous free tier.`,
  google: `Free key at <a href="https://aistudio.google.com/apikey" target="_blank" rel="noopener noreferrer">Google AI Studio ↗</a> — free tier for Gemini.`,
  deepseek: `Key from <a href="https://platform.deepseek.com/api_keys" target="_blank" rel="noopener noreferrer">DeepSeek ↗</a> — low cost.`,
  xai: `Key from <a href="https://console.x.ai" target="_blank" rel="noopener noreferrer">xAI Console ↗</a>. Billed by xAI; a Grok/X subscription is separate and does not grant API access.`,
};
let LIVE = false;         // set from /api/meta on boot; when true, drop "simulation" labels
let MX_VERIFY = false;    // set from /api/meta on boot; true when DNS/MX checks are live

function toast(msg, kind = "") {
  const el = document.createElement("div");
  el.className = `toast ${kind}`;
  el.textContent = msg;
  $("#toasts").appendChild(el);
  setTimeout(() => el.remove(), 4200);
}

/* modal */
function openModal(title, bodyHtml) {
  $("#modalTitle").textContent = title;
  $("#modalBody").innerHTML = bodyHtml;
  $("#modal").hidden = false;
  const first = $("#modalBody input, #modalBody select, #modalBody textarea, #modalBody .btn");
  if (first) first.focus();
}
function closeModal() { $("#modal").hidden = true; $("#modalBody").innerHTML = ""; }
$("#modalClose").addEventListener("click", closeModal);
$("#modal").addEventListener("click", (e) => { if (e.target === $("#modal")) closeModal(); });

/* Custom confirm dialog (replaces window.confirm). Returns a Promise<boolean>.
   Any dismissal — Cancel, the X, backdrop click, or Esc — resolves false,
   detected by watching the modal's `hidden` attribute so the promise can never
   hang. `message` may contain newlines. */
function confirmDialog(message, opts = {}) {
  const title = opts.title || "Please confirm";
  const okLabel = opts.confirmLabel || "Confirm";
  const cancelLabel = opts.cancelLabel || "Cancel";
  const danger = !!opts.danger;
  return new Promise((resolve) => {
    openModal(title, `
      <p style="margin:0 0 4px;line-height:1.5">${esc(String(message)).replace(/\n/g, "<br>")}</p>
      <div class="modal-actions">
        <button class="btn" id="cd_cancel">${esc(cancelLabel)}</button>
        <button class="btn ${danger ? "danger" : "primary"}" id="cd_ok">${esc(okLabel)}</button>
      </div>`);
    const modal = $("#modal");
    let done = false;
    const obs = new MutationObserver(() => { if (modal.hidden) finish(false); });
    function finish(val) {
      if (done) return;
      done = true;
      obs.disconnect();
      closeModal();
      resolve(val);
    }
    obs.observe(modal, { attributes: true, attributeFilter: ["hidden"] });
    $("#cd_ok").addEventListener("click", () => finish(true));
    $("#cd_cancel").addEventListener("click", () => finish(false));
  });
}
document.addEventListener("keydown", (e) => { if (e.key === "Escape") closeModal(); });

// "2026-12-23 11:46:00", as the database stores it, is UTC but doesn't say so.
function asDate(v) {
  return new Date(/^\d{4}-\d\d-\d\d \d\d:\d\d(:\d\d)?$/.test(v) ? v.replace(" ", "T") + "Z" : v);
}
function fmtWhen(iso) {
  if (!iso) return "";
  const d = asDate(iso);
  if (isNaN(d)) return iso;
  return d.toLocaleString(undefined, {month:"short", day:"numeric", hour:"numeric", minute:"2-digit"});
}
// With the year, for looking back: "Dec 23, 2026", or with the time as well.
function fmtDate(iso, time) {
  if (!iso) return "";
  const d = asDate(iso);
  if (isNaN(d)) return iso;
  return d.toLocaleString(undefined, {year:"numeric", month:"short", day:"numeric",
    ...(time ? {hour:"numeric", minute:"2-digit"} : {})});
}
function fmtDay(iso) {
  const d = new Date(iso + "T00:00:00");
  return isNaN(d) ? iso.slice(5) : d.toLocaleDateString(undefined, {month:"short", day:"numeric"});
}

/* status chips */
const EMAIL_CHIP = {
  valid:     '<span class="chip ok" title="Passed syntax checks. Deliverability NOT verified (no network in this build).">valid*</span>',
  risky:     '<span class="chip warn" title="Role account or disposable domain (heuristic). Deliverability NOT verified.">risky*</span>',
  invalid:   '<span class="chip bad" title="Fails syntax checks.">invalid</span>',
  unverified:'<span class="chip dim" title="Not checked yet.">unverified</span>',
};
const MSG_CHIP = {
  pending_approval:'<span class="chip accent">needs approval</span>',
  approved:'<span class="chip dim">approved</span>',
  scheduled:'<span class="chip purple">scheduled</span>',
  get sent(){ return LIVE
    ? '<span class="chip ok" title="Dispatched over SMTP.">sent</span>'
    : '<span class="chip ok" title="Simulated dispatch — no email left this machine.">sent*</span>'; },
  replied:'<span class="chip ok">replied</span>',
  bounced:'<span class="chip bad">bounced</span>',
  skipped:'<span class="chip dim">skipped</span>',
};
const CAMPAIGN_CHIP = {
  draft:'<span class="chip dim">draft</span>',
  active:'<span class="chip ok">active</span>',
  paused:'<span class="chip warn">paused</span>',
  completed:'<span class="chip ok">completed</span>',
};

/* ---------------- routing ---------------- */

const views = {};
const NAV_ALIAS = {company: "companies", contact: "contacts", campaign: "campaigns"};
window.__navigate = navigate;
let NAV_SEQ = 0;      // bumped on every navigate(): the newest page wins
let NAV_PAINTED = ""; // address of the page on screen, once it has finished loading
function navigate() {
  const storedMode = (window.OutreachUI && window.OutreachUI.mode)
    ? window.OutreachUI.mode() : "legacy";
  const hash = location.hash || (storedMode === "new" ? "#/home" : "#/dashboard");
  // Derive the route name/arg from the PATH only — strip the leading "#" and any
  // ?query, or a route like "#/contacts?list_id=3" resolves to the not-found
  // page. Views still read the raw query via location.hash themselves.
  const [_, name, arg] = hash.replace(/^#/, "").split("?")[0].replace(/^\/?/, "/").split("/");
  // The new view renders every route itself (never flips the whole page to the
  // Legacy look). Legacy is only shown when the person explicitly chose it.
  // The pre-auth login screen always uses the legacy form + its own styling.
  const isLogin = (name === "login");
  const renderMode = isLogin ? "legacy" : storedMode;
  document.body.dataset.ui = renderMode;
  if (window.OutreachUI && window.OutreachUI.syncChrome) {
    window.OutreachUI.syncChrome(renderMode, storedMode);
  }
  renderWorkspaceSwitcher();
  window.paintUpdatesBadge?.();
  // Login is a standalone screen: hide the app chrome (sidebar + top-bar
  // actions) whenever we're on it or not yet signed in.
  document.body.classList.toggle("auth-only", name === "login" || !ME);
  window.BgFx?.sync(name);
  // Membership gate: everything except the login view needs a signed-in
  // member. The data endpoints enforce this too (401 -> api() bounces here).
  if (!ME && name !== "login") {
    if (hash !== "#/login") { location.hash = "#/login"; return; }
  }
  if (ME && name === "login") {
    location.hash = (storedMode === "new") ? "#/home" : "#/dashboard";
    return;
  }
  // Resolve the renderer. New view: NV[name], then its nav alias, then an
  // in-theme "not here" page — never the legacy renderer. Legacy view: views[].
  let view = null;
  if (isLogin) view = views.login;
  else if (renderMode === "new" && window.NV) {
    view = window.NV[name] || window.NV[NAV_ALIAS[name]] || window.NV.__notfound || window.NV.home;
  }
  if (!view) view = views[name] || views.dashboard;
  closeModal();
  const activeName = NAV_ALIAS[name] || name;
  $$(".nav-item").forEach((a) => a.classList.toggle("active", a.dataset.view === activeName));
  // Views are async, so a slow page can finish after a newer one was opened.
  // Each render gets its own element: once a newer page replaces it, the old one
  // paints into thin air. It must never restart a page that is still loading:
  // two overlapping pages would then restart each other forever.
  const myNav = ++NAV_SEQ;
  NAV_PAINTED = "";
  const page = document.createElement("div");
  page.className = "page";
  page.innerHTML = skeletonHTML();
  $("#main").replaceChildren(page);
  const finished = (error) => {
    if (myNav === NAV_SEQ) {
      NAV_PAINTED = hash;
      if (!error) return;
      page.innerHTML = `<div class="notice warn"><div><strong>Could not load this page.</strong><br>${esc(error.message)}<br>
        <button type="button" class="btn sm" style="margin-top:10px">Try again</button></div></div>`;
      page.querySelector("button").addEventListener("click", navigate);
    } else if (NAV_PAINTED === hash && $("#modal").hidden) {
      // An older load of this same page finished late, and may have wired its
      // buttons a second time. Paint once more so each button acts once, but
      // never under an open dialog: that would close it and lose what was typed.
      navigate();
    }
  };
  Promise.resolve(view(page, arg)).then(() => finished(), finished);
  if (window.innerWidth <= 760) setNavDrawer(false);
  window.scrollTo(0, 0);
}
window.addEventListener("hashchange", navigate);

// The sidebar is a slide-in drawer on phones. Keep a body class in sync so the
// dimming scrim shows and the floating Nova launcher hides while it's open.
function setNavDrawer(open) {
  $("#sidenav").classList.toggle("open", open);
  document.body.classList.toggle("nav-drawer-open", open);
  $("#navToggle").setAttribute("aria-expanded", String(open));
}
$("#navToggle").addEventListener("click", (e) => {
  e.stopPropagation();
  setNavDrawer(!$("#sidenav").classList.contains("open"));
});
// A tap on the dimmed page (anywhere outside the drawer) closes it.
document.addEventListener("click", (e) => {
  if (!document.body.classList.contains("nav-drawer-open")) return;
  if ($("#sidenav").contains(e.target) || $("#navToggle").contains(e.target)) return;
  setNavDrawer(false);
});

/* ---------------- dashboard ---------------- */

views.dashboard = async (el) => {
  const d = await api("/api/dashboard");
  const m = d.metrics;
  const f = m.funnel;
  const maxF = Math.max(1, f.pending_approval, f.approved, f.scheduled, f.sent, f.replied);
  const funnel = [
    ["Needs approval", f.pending_approval, "var(--accent)"],
    ["Approved", f.approved, "var(--purple)"],
    ["Scheduled", f.scheduled, "var(--purple)"],
    ["Sent*", f.sent, "var(--ok)"],
    ["Replied", f.replied, "var(--ok)"],
  ].map(([label, n, color]) => `
    <div class="funnel-row">
      <div class="funnel-label">${esc(label)}</div>
      <div class="funnel-track"><div class="funnel-fill" style="width:${Math.round(100*n/maxF)}%;background:${color}"></div></div>
      <div class="funnel-num">${n}</div>
    </div>`).join("");

  // 14-day simulated-send bars (local event log)
  const days = [];
  const today = new Date();
  for (let i = 13; i >= 0; i--) {
    const dt = new Date(today); dt.setDate(dt.getDate() - i);
    days.push(dt.toISOString().slice(0, 10));
  }
  const byDay = m.sent_by_day || {};
  const maxDay = Math.max(1, ...days.map((k) => byDay[k] || 0));
  const bars = days.map((k) =>
    `<div class="bar" style="height:${Math.round(100*(byDay[k]||0)/maxDay)}%" title="${esc(fmtDay(k))}: ${byDay[k]||0} ${LIVE?"":"simulated "}send(s)"></div>`).join("");
  const axis = days.map((k, i) => (i % 2 === 0 ? `<span>${esc(fmtDay(k))}</span>` : "<span></span>")).join("");

  const events = (d.events || []).map((e) => `
    <li><span class="dot" style="background:${eventColor(e.type)}"></span>
      <span>${esc(e.summary || prettyEvent(e.type))}${
        e.actor ? ` <span class="t" style="font-style:italic">· ${esc(e.actor)}</span>` : ""}</span>
      <span class="t">${esc(fmtWhen(e.created_at))}</span>
    </li>`).join("") || '<li class="empty">No activity yet.</li>';

  const meetings = (d.upcoming_meetings || []).map((mt) => `
    <tr><td><span class="cell-main">${esc(mt.title || "Meeting")}</span>
      <div class="cell-sub">${esc([mt.first_name, mt.last_name].filter(Boolean).join(" ") || "")}</div></td>
    <td><span class="chip dim">${esc(mt.company_name || "—")}</span></td>
    <td class="num">${esc(fmtWhen(mt.scheduled_at))}</td></tr>`).join("")
    || '<tr><td colspan="3" class="empty">No upcoming meetings.</td></tr>';

  el.innerHTML = `
    <div class="page-head">
      <div class="grow">
        <h1>Dashboard</h1>
        <p class="page-sub">Your local outreach workspace — synthetic sample data included.</p>
      </div>
      <a class="btn primary" href="#/review">
        Review queue (${d.review_queue_count})
      </a>
    </div>

    <div class="notice">
      <svg viewBox="0 0 24 24" class="ic"><circle cx="12" cy="12" r="9"/><path d="M12 8v5m0 3h.01"/></svg>
      ${LIVE
        ? `<div><strong>What the numbers mean.</strong> Metrics reflect activity in this workspace.
           “Sent” counts are messages dispatched over SMTP.</div>`
        : `<div><strong>What the numbers mean.</strong> Everything here reflects data stored locally in this workspace.
           “Sent*” counts are <strong>simulated dispatches</strong> — no email is transmitted. Metrics are not
           comparable to real campaign results.</div>`}
    </div>

    <div class="metrics">
      <div class="metric"><div class="m-label">Companies</div><div class="m-value">${m.companies}</div>
        <div class="m-extra">${m.contacts} contacts · ${m.verified_contacts} syntax-valid*</div></div>
      <div class="metric"><div class="m-label">Needs approval</div>
        <div class="m-value ${f.pending_approval ? "tone-warn" : ""}">${f.pending_approval}</div>
        <div class="m-extra">drafts awaiting review</div></div>
      <div class="metric"><div class="m-label">Sent${LIVE?"":"*"}</div><div class="m-value">${f.sent}</div>
        <div class="m-extra">${LIVE?"dispatched over SMTP":"simulated dispatches"}</div></div>
      <div class="metric"><div class="m-label">Replies</div><div class="m-value">${f.replied}</div>
        <div class="m-extra">${m.reply_rate}% of ${LIVE?"":"simulated "}sends</div></div>
      <div class="metric"><div class="m-label">Bounces</div><div class="m-value ${f.bounced ? "tone-bad" : ""}">${f.bounced}</div>
        <div class="m-extra">${m.bounce_rate}% · auto-suppressed</div></div>
      <div class="metric"><div class="m-label">Meetings</div><div class="m-value tone-accent">${m.meetings_upcoming}</div>
        <div class="m-extra">upcoming · ${m.suppressed} suppressed</div></div>
    </div>

    <div class="grid-2">
      <div>
        <div class="card">
          <div class="card-head">
            <div class="grow"><h2>Message pipeline</h2>
              <p class="card-sub">Local message counts by approval stage${LIVE?"":" — nothing is transmitted"}.</p></div>
          </div>
          <div class="funnel">${funnel}</div>
        </div>
        <div class="card">
          <div class="card-head">
            <div class="grow"><h2>${LIVE?"Sends":"Simulated sends"} — last 14 days</h2>
              <p class="card-sub">From the local event log. Hover a bar for detail.</p></div>
          </div>
          <div class="bars">${bars}</div>
          <div class="bar-axis">${axis}</div>
        </div>
        <div class="card">
          <div class="card-head"><div class="grow"><h2>Upcoming meetings</h2></div>
            <button class="btn sm" id="dashAddMeeting">+ Add meeting</button></div>
          <div class="table-wrap"><table class="tbl">
            <thead><tr><th>Meeting</th><th>Company</th><th class="num">When</th></tr></thead>
            <tbody>${meetings}</tbody></table></div>
        </div>
      </div>
      <div>
        <div class="card">
          <div class="card-head"><div class="grow"><h2>Recent activity</h2></div></div>
          <ul class="feed">${events}</ul>
        </div>
        <div class="card" id="readinessCard">
          <div class="card-head"><div class="grow"><h2>Live-sending readiness</h2>
            <p class="card-sub">Checks that must pass before real email can go out.</p></div></div>
          <div id="readinessBody" class="empty">Loading…</div>
        </div>
      </div>
    </div>`;
  $("#dashAddMeeting").addEventListener("click", () => meetingForm(el));
  loadReadiness();
  refreshReviewBadge();
};

/* ---------------- live-sending readiness ---------------- */

const READINESS_LABEL = {
  smtp: "SMTP connection",
  domain_auth: "SPF / DKIM / DMARC",
  webhook: "Delivery webhook verification",
};
const READINESS_PILL = {
  ready: ["Ready", "ok"],
  needs_setup: ["Needs setup", "warn"],
  unchecked: ["Unchecked", "dim"],
};

function readinessHtml(r) {
  const rows = ["smtp", "domain_auth", "webhook"].map((k) => {
    const c = (r.checks && r.checks[k]) || { status: "unchecked", detail: "" };
    const [label, tone] = READINESS_PILL[c.status] || READINESS_PILL.unchecked;
    return `<div class="rdy-row">
        <div class="rdy-cap">${esc(READINESS_LABEL[k] || k)}
          <span class="chip ${tone}">${esc(label)}</span></div>
        <div class="rdy-detail t">${esc(c.detail || "")}</div>
      </div>`;
  }).join("");
  return `
    <div class="notice ${r.live_sending ? "warn" : ""}" style="margin-bottom:10px"><div>
      Live sending is <strong>${r.live_sending ? "ON" : "OFF"}</strong>. These checks
      must pass before real email goes out.</div></div>
    <div class="rdy-list">${rows}</div>
    <div style="margin-top:12px">
      <button class="btn sm" id="readinessSmtpBtn">Run SMTP check</button>
      <span class="t" style="margin-left:8px">Connects and logs in — never sends a message.</span>
    </div>`;
}

function renderReadiness(r) {
  const body = document.getElementById("readinessBody");
  if (!body) return;
  body.innerHTML = readinessHtml(r);
  const btn = document.getElementById("readinessSmtpBtn");
  if (btn) btn.addEventListener("click", async () => {
    btn.disabled = true; btn.textContent = "Checking…";
    try {
      renderReadiness(await api("/api/readiness/smtp-check", { body: {} }));
    } catch (e) {
      toast(e.message, "bad");
      btn.disabled = false; btn.textContent = "Run SMTP check";
    }
  });
}

async function loadReadiness() {
  const body = document.getElementById("readinessBody");
  if (!body) return;
  try {
    renderReadiness(await api("/api/readiness"));
  } catch (e) {
    body.innerHTML = `<div class="notice warn"><div>${esc(e.message)}</div></div>`;
  }
}

async function meetingForm(el) {
  const contacts = (await api("/api/contacts")).contacts;
  openModal("Add meeting", `
    <label for="mt_title">Title</label>
    <input type="text" id="mt_title" maxlength="200" placeholder="Intro call">
    <label for="mt_contact">Contact</label>
    <select id="mt_contact">${contacts.map((c) =>
      `<option value="${c.id}">${esc(c.first_name)} ${esc(c.last_name||"")}${
        c.email ? " — " + esc(c.email) : ""}</option>`).join("") ||
      '<option value="">no contacts — add one first</option>'}</select>
    <div class="field-hint">The company is derived from the contact.</div>
    <label for="mt_when">When</label>
    <input type="datetime-local" id="mt_when">
    <label for="mt_notes">Notes <span class="label-opt">optional</span></label>
    <textarea id="mt_notes" rows="3"></textarea>
    <div class="modal-actions">
      <button class="btn" id="mt_cancel">Cancel</button>
      <button class="btn primary" id="mt_save">Add meeting</button>
    </div>`);
  $("#mt_cancel").addEventListener("click", closeModal);
  $("#mt_save").addEventListener("click", async () => {
    const contactId = $("#mt_contact").value;
    const when = $("#mt_when").value;
    if (!contactId) return toast("Select a contact", "bad");
    if (!when) return toast("Pick a date and time", "bad");
    try {
      await api("/api/meetings", {body: {
        title: $("#mt_title").value.trim() || "Meeting",
        contact_id: Number(contactId),
        scheduled_at: when,
        notes: $("#mt_notes").value.trim() || null,
      }});
      closeModal(); toast("Meeting added", "ok");
      if (el) views.dashboard(el);
    } catch (e) { toast(e.message, "bad"); }
  });
}

function eventColor(type) {
  if (type.includes("sent")) return "var(--ok)";
  if (type.includes("bounce")) return "var(--bad)";
  if (type.includes("opt_out") || type.includes("suppress")) return "var(--warn)";
  return "var(--accent)";
}
function prettyEvent(type) {
  return type.replace(/_/g, " ");
}

/* ---------------- companies ---------------- */

views.prospect = async (el) => {
  el.innerHTML = `
    <div class="page-head"><div class="grow">
      <h1>Find prospects</h1>
      <p class="page-sub">Search OpenStreetMap for companies by what they do and
      where they are, then add the ones you want. Free, no API key.</p>
    </div></div>
    <div class="card">
      <div class="form-grid">
        <div><label>What (keyword)</label><input type="text" id="pr_kw" placeholder="e.g. dentist, law firm, agency"></div>
        <div><label>Where *</label><input type="text" id="pr_loc" placeholder="e.g. Austin, Texas"></div>
        <div><label>Max results</label><input type="number" id="pr_limit" value="25" min="1" max="100"></div>
      </div>
      <div class="rc-actions"><button class="btn primary" id="pr_go">Search</button></div>
      <p class="form-hint">Reads public business listings from OpenStreetMap.
        Big areas can be slow; narrow the location if it times out.</p>
    </div>
    <div id="pr_results"></div>`;

  const resultsEl = $("#pr_results");
  $("#pr_go").addEventListener("click", async () => {
    const keyword = $("#pr_kw").value.trim();
    const location = $("#pr_loc").value.trim();
    const limit = Number($("#pr_limit").value) || 25;
    if (!location) return toast("Enter a location", "bad");
    const btn = $("#pr_go"); btn.disabled = true; const old = btn.textContent;
    btn.textContent = "Searching…"; resultsEl.innerHTML = '<div class="empty">Searching OpenStreetMap…</div>';
    try {
      const r = await api("/api/prospect/search", {body: {keyword, location, limit}});
      renderProspects(r.candidates || []);
    } catch (e) {
      resultsEl.innerHTML = "";
      toast(e.message, "bad");
    } finally { btn.disabled = false; btn.textContent = old; }
  });

  function renderProspects(cands) {
    if (!cands.length) {
      resultsEl.innerHTML = '<div class="empty"><div>No companies found. Try a broader keyword or a different location.</div></div>';
      return;
    }
    const rows = cands.map((c, i) => `
      <label style="display:flex;gap:10px;align-items:flex-start;padding:9px 10px;border-bottom:1px solid var(--line);cursor:pointer">
        <input type="checkbox" class="pr-ck" data-i="${i}" checked style="width:auto;margin-top:3px">
        <div style="min-width:0;flex:1">
          <div class="cell-main">${esc(c.name)}</div>
          <div class="cell-sub">${c.domain ? `<span style="font-family:var(--mono)">${esc(c.domain)}</span> · ` : ""}${esc(c.industry || "—")}${c.location ? ` · ${esc(c.location)}` : ""}</div>
          ${c.address ? `<div class="cell-sub">${esc(c.address)}</div>` : ""}
        </div>
      </label>`).join("");
    resultsEl.innerHTML = `
      <div class="card" style="padding:0;margin-top:14px">
        <div class="card-head" style="padding:12px 14px"><div class="grow">
          <h2 style="margin:0">${cands.length} found</h2></div>
          <button class="btn primary sm" id="pr_add">Add selected to Companies</button></div>
        <div>${rows}</div>
      </div>`;
    $("#pr_add").addEventListener("click", async () => {
      const chosen = [...document.querySelectorAll(".pr-ck")]
        .filter((c) => c.checked).map((c) => cands[Number(c.dataset.i)]);
      if (!chosen.length) return toast("Select at least one company", "bad");
      try {
        const r = await api("/api/prospect/import", {body: {companies: chosen}});
        toast(`Added ${r.imported} to Companies${r.skipped ? `, ${r.skipped} skipped` : ""}`, "ok");
        location.hash = "#/companies";
      } catch (e) { toast(e.message, "bad"); }
    });
  }
};

views.companies = async (el, arg) => {
  if (arg) return companyDetail(el, arg);
  const params = new URLSearchParams(location.hash.split("?")[1] || "");
  const q = params.get("q") || "";
  // All three toolbar filters (q, industry, signal) must reach the API —
  // previously only q was sent, so the dropdowns changed the hash but not
  // the table.
  const apiQ = new URLSearchParams();
  for (const k of ["q", "industry", "signal"]) {
    const v = params.get(k);
    if (v) apiQ.set(k, v);
  }
  const data = await api(`/api/companies?${apiQ.toString()}`);
  const industryOpts = ['<option value="">All industries</option>']
    .concat(data.industries.map((i) => `<option ${params.get("industry")===i?"selected":""}>${esc(i)}</option>`)).join("");
  const signalOpts = ['<option value="">Any signal</option>']
    .concat(data.signals.map((s) => `<option ${params.get("signal")===s?"selected":""}>${esc(s)}</option>`)).join("");

  const rows = data.companies.map((c) => `
    <tr>
      <td><a class="rowlink" href="#/company/${c.id}"><span class="cell-main">${esc(c.name)}</span></a>
        <div class="cell-sub">${esc(c.domain || "")}</div></td>
      <td>${esc(c.industry || "—")}</td>
      <td>${esc(c.size || "—")}</td>
      <td>${esc(c.location || "—")}</td>
      <td>${(c.signals||[]).slice(0,2).map((s)=>`<span class="chip accent" title="${esc(s)}">${esc(s)}</span>`).join(" ")}
        ${(c.signals||[]).length>2?`<span class="cell-sub">+${c.signals.length-2}</span>`:""}</td>
      <td class="num">${c.contact_count}</td>
    </tr>`).join("") || '<tr><td colspan="6" class="empty">No companies match. Add one or import a CSV.</td></tr>';

  el.innerHTML = `
    <div class="page-head">
      <div class="grow"><h1>Companies</h1>
        <p class="page-sub">Prospect list with signal tags. ${data.companies.length} shown.</p></div>
      <button class="btn primary" id="addCompany">+ Add company</button>
    </div>
    <form class="toolbar" id="filterForm">
      <input type="search" name="q" placeholder="Search name, domain, location…" value="${esc(q)}">
      <select name="industry">${industryOpts}</select>
      <select name="signal">${signalOpts}</select>
      <button class="btn" type="submit">Filter</button>
    </form>
    <div class="card" style="padding:0">
      <div class="table-wrap"><table class="tbl">
        <thead><tr><th>Company</th><th>Industry</th><th>Size</th><th>Location</th><th>Signals</th><th class="num">Contacts</th></tr></thead>
        <tbody>${rows}</tbody></table></div>
    </div>`;

  $("#filterForm").addEventListener("submit", (e) => {
    e.preventDefault();
    const fd = new FormData(e.target);
    const p = new URLSearchParams();
    for (const [k, v] of fd.entries()) if (v) p.set(k, v);
    location.hash = "#/companies" + (p.toString() ? "?" + p.toString() : "");
  });
  $("#addCompany").addEventListener("click", () => companyForm());
};

async function companyDetail(el, id) {
  const c = await api(`/api/companies/${id}`);
  const contacts = (c.contacts || []).map((ct) => `
    <tr>
      <td><a class="rowlink" href="#/contact/${ct.id}"><span class="cell-main">${esc(ct.first_name)} ${esc(ct.last_name||"")}</span></a>
        <div class="cell-sub">${esc(ct.title||"")}</div></td>
      <td>${esc(ct.email||"—")}</td>
      <td>${EMAIL_CHIP[ct.email_status]||""}</td>
      <td class="num"><button class="btn sm" data-del-contact="${ct.id}">Remove</button></td>
    </tr>`).join("") || '<tr><td colspan="4" class="empty">No contacts yet.</td></tr>';

  el.innerHTML = `
    <p><a href="#/companies" style="color:var(--text-dim)">← Companies</a></p>
    <div class="page-head">
      <div class="grow"><h1>${esc(c.name)}</h1>
        <p class="page-sub">${esc([c.industry, c.size, c.location].filter(Boolean).join(" · ") || "—")}
        ${c.domain ? ` · <span style="font-family:var(--mono)">${esc(c.domain)}</span>` : ""}</p></div>
      <button class="btn" id="editCompany">Edit</button>
      <button class="btn danger" id="delCompany">Delete</button>
    </div>
    ${(c.signals||[]).length ? `<div style="margin-bottom:14px">${c.signals.map((s)=>`<span class="chip accent">${esc(s)}</span>`).join(" ")}</div>` : ""}
    <div class="card" style="padding:0">
      <div class="card-head" style="padding:14px 16px 0;margin-bottom:0"><div class="grow"><h2>Contacts</h2></div>
        ${(c.website || c.domain) ? '<button class="btn sm" id="enrichContacts" title="Read this company\'s public website (about/team/contact) and suggest people to add.">Enrich from website</button>' : ""}
        <button class="btn sm primary" id="addContact">+ Add contact</button></div>
      <div class="table-wrap" style="margin-top:8px"><table class="tbl">
        <thead><tr><th>Name</th><th>Email</th><th>Check*</th><th class="num">Actions</th></tr></thead>
        <tbody>${contacts}</tbody></table></div>
    </div>
    <p class="page-sub" style="margin-top:8px">* Email checks are syntax-only; deliverability is not verified in this build.</p>`;

  $("#editCompany").addEventListener("click", () => companyForm(c));
  $("#delCompany").addEventListener("click", async () => {
    if (!(await confirmDialog(`Delete ${c.name} and its contacts? This can't be undone.`,
          {title: "Delete company", confirmLabel: "Delete", danger: true}))) return;
    await api(`/api/companies/${c.id}`, {method: "DELETE"});
    toast("Company deleted", "ok");
    location.hash = "#/companies";
  });
  $("#addContact").addEventListener("click", () => contactForm({company_id: c.id, company_name: c.name}));
  const enrichBtn = $("#enrichContacts");
  if (enrichBtn) enrichBtn.addEventListener("click", () => enrichCompany(el, c));
  $$("[data-del-contact]", el).forEach((b) => b.addEventListener("click", async () => {
    if (!(await confirmDialog("Remove this contact from the company?",
          {title: "Remove contact", confirmLabel: "Remove", danger: true}))) return;
    await api(`/api/contacts/${b.dataset.delContact}`, {method: "DELETE"});
    toast("Contact removed", "ok");
    companyDetail(el, id);
  }));
}

async function enrichCompany(el, c) {
  openModal("Enrich from website", `<p class="poll-sub">Reading ${esc(c.name)}'s public pages (about, team, contact)…</p>
    <div class="rc-actions"><button class="btn" data-close-modal>Cancel</button></div>`);
  $("#modalBody [data-close-modal]").addEventListener("click", closeModal);
  let r;
  try {
    r = await api(`/api/companies/${c.id}/enrich`, {body: {}});
  } catch (e) {
    openModal("Enrich from website", `<p class="poll-sub" style="color:var(--bad)">${esc(e.message)}</p>
      <div class="rc-actions"><button class="btn" data-close-modal>Close</button></div>`);
    $("#modalBody [data-close-modal]").addEventListener("click", closeModal);
    return;
  }
  const sugg = r.suggestions || [];
  const rows = sugg.map((s, i) => {
    const name = [s.first_name, s.last_name].filter(Boolean).join(" ") || "(no name found)";
    const bits = [s.title, s.email ? `<span style="font-family:var(--mono)">${esc(s.email)}</span>` : ""].filter(Boolean).join(" · ");
    return `<label class="chk" style="border:1px solid var(--border);border-radius:8px;padding:10px 12px;margin:8px 0">
      <input type="checkbox" data-sg="${i}" ${s.existing ? "disabled" : "checked"}>
      <span><strong>${esc(name)}</strong>${s.existing ? ' <span class="chip dim">already on file</span>' : (s.email ? ' <span class="chip warn">found · unverified</span>' : "")}
      ${bits ? `<div class="cell-sub" style="margin-top:3px">${bits}</div>` : ""}
      ${s.source ? `<div class="cell-sub" style="margin-top:2px"><a href="${esc(s.source)}" target="_blank" rel="noopener noreferrer">source ↗</a></div>` : ""}</span>
    </label>`;
  }).join("");
  const inbox = r.company_inbox
    ? `<p class="poll-sub">Company inbox found: <span style="font-family:var(--mono)">${esc(r.company_inbox)}</span> <span class="chip dim">general</span> — not added as a person.</p>` : "";
  const notes = (r.notes || []).length
    ? `<details style="margin-top:8px"><summary class="cell-sub">Pages read (${(r.pages_read||[]).length}) &amp; skips (${r.notes.length})</summary>
       <div class="cell-sub" style="margin-top:6px;word-break:break-all">${(r.pages_read||[]).map(esc).join("<br>")}${r.notes.length?"<br><em>"+r.notes.map(esc).join("<br>")+"</em>":""}</div></details>` : "";
  openModal("Review suggested contacts", `
    ${sugg.length ? "" : '<p class="poll-sub">No people could be found on the public pages read.</p>'}
    ${inbox}
    ${rows}
    ${sugg.length ? '<p class="form-hint">Found addresses are shown as published, not verified — they are saved as “unverified” and never messaged without your approval.</p>' : ""}
    ${notes}
    <div class="rc-actions">
      <button class="btn" data-close-modal>Close</button>
      ${sugg.some(s => !s.existing) ? '<button class="btn primary" id="enrichSave">Save selected</button>' : ""}
    </div>`);
  $("#modalBody [data-close-modal]").addEventListener("click", closeModal);
  const saveBtn = $("#enrichSave");
  if (saveBtn) saveBtn.addEventListener("click", async () => {
    const chosen = [];
    $$("#modalBody [data-sg]").forEach((cb) => { if (cb.checked && !cb.disabled) chosen.push(sugg[+cb.dataset.sg]); });
    if (!chosen.length) return toast("Select at least one person", "bad");
    saveBtn.disabled = true;
    try {
      const res = await api(`/api/companies/${c.id}/enrich/save`, {body: {people: chosen.map(s => ({
        first_name: s.first_name, last_name: s.last_name, title: s.title, email: s.email}))}});
      closeModal();
      toast(`Added ${res.created.length} contact(s)${res.skipped.length ? `, ${res.skipped.length} already existed` : ""}`, "ok");
      companyDetail(el, c.id);
    } catch (e) { toast(e.message, "bad"); saveBtn.disabled = false; }
  });
}

async function companyForm(existing = null) {
  openModal(existing ? "Edit company" : "Add company", `
    <label>Company name *</label>
    <input type="text" id="f_name" maxlength="200" value="${esc(existing?.name||"")}">
    <label>Domain</label>
    <input type="text" id="f_domain" maxlength="253" placeholder="acme.example" value="${esc(existing?.domain||"")}">
    <div style="display:grid;grid-template-columns:1fr 1fr;gap:0 12px">
      <div><label>Industry</label><input type="text" id="f_industry" maxlength="100" value="${esc(existing?.industry||"")}"></div>
      <div><label>Size</label><input type="text" id="f_size" maxlength="50" placeholder="51-200" value="${esc(existing?.size||"")}"></div>
      <div><label>Location</label><input type="text" id="f_location" maxlength="200" value="${esc(existing?.location||"")}"></div>
      <div><label>Website</label><input type="text" id="f_website" maxlength="300" value="${esc(existing?.website||"")}"></div>
    </div>
    <label>Signals (comma-separated)</label>
    <input type="text" id="f_signals" value="${esc((existing?.signals||[]).join(", "))}">
    <div class="field-hint">e.g. “Job post: Data Engineer”, “New VP Sales” — used to filter the prospect list.</div>
    <div class="modal-actions">
      <button class="btn" id="f_cancel">Cancel</button>
      <button class="btn primary" id="f_save">${existing ? "Save" : "Add"}</button>
    </div>`);
  $("#f_cancel").addEventListener("click", closeModal);
  $("#f_save").addEventListener("click", async () => {
    const body = {
      name: $("#f_name").value.trim(), domain: $("#f_domain").value.trim() || null,
      industry: $("#f_industry").value.trim() || null, size: $("#f_size").value.trim() || null,
      location: $("#f_location").value.trim() || null, website: $("#f_website").value.trim() || null,
      signals: $("#f_signals").value.split(",").map((s) => s.trim()).filter(Boolean),
    };
    if (!body.name) return toast("Name is required", "bad");
    try {
      if (existing) await api(`/api/companies/${existing.id}`, {method:"PUT", body});
      else await api("/api/companies", {body});
      closeModal(); toast(existing ? "Company updated" : "Company added", "ok"); navigate();
    } catch (e) { toast(e.message, "bad"); }
  });
}

/* ---------------- contacts ---------------- */

views.contacts = async (el, arg) => {
  if (arg) return contactDetail(el, arg);
  const params = new URLSearchParams(location.hash.split("?")[1] || "");
  const data = await api(`/api/contacts?q=${encodeURIComponent(params.get("q")||"")}` +
    `&email_status=${encodeURIComponent(params.get("email_status")||"")}`);
  const rows = data.contacts.map((c) => `
    <tr>
      <td><a class="rowlink" href="#/contact/${c.id}"><span class="cell-main">${esc(c.first_name)} ${esc(c.last_name||"")}</span></a>
        <div class="cell-sub">${esc(c.title||"")}</div></td>
      <td>${esc(c.email||"—")}</td>
      <td>${EMAIL_CHIP[c.email_status]||""}</td>
      <td><a class="rowlink" href="#/company/${c.company_id}">${esc(c.company_name||"—")}</a></td>
      <td class="num"><button class="btn sm" data-add-msg="${c.id}" title="Draft step-1 message for this contact">Draft</button></td>
    </tr>`).join("") || '<tr><td colspan="5" class="empty">No contacts match.</td></tr>';

  el.innerHTML = `
    <div class="page-head">
      <div class="grow"><h1>Contacts</h1>
        <p class="page-sub">${data.contacts.length} shown. Email status comes from syntax-only checks —
        deliverability is not verified.</p></div>
      <button class="btn primary" id="addContact">+ Add contact</button>
    </div>
    <form class="toolbar" id="filterForm">
      <input type="search" name="q" placeholder="Search name, email, title, company…" value="${esc(params.get("q")||"")}">
      <select name="email_status">
        <option value="">Any status</option>
        ${["valid","risky","invalid","unverified"].map((s)=>`<option value="${s}" ${params.get("email_status")===s?"selected":""}>${s}</option>`).join("")}
      </select>
      <button class="btn" type="submit">Filter</button>
    </form>
    <div class="card" style="padding:0">
      <div class="table-wrap"><table class="tbl">
        <thead><tr><th>Contact</th><th>Email</th><th>Check*</th><th>Company</th><th class="num">Draft</th></tr></thead>
        <tbody>${rows}</tbody></table></div>
    </div>`;

  $("#filterForm").addEventListener("submit", (e) => {
    e.preventDefault();
    const fd = new FormData(e.target);
    const p = new URLSearchParams();
    for (const [k, v] of fd.entries()) if (v) p.set(k, v);
    location.hash = "#/contacts" + (p.toString() ? "?" + p.toString() : "");
  });
  $("#addContact").addEventListener("click", () => contactForm());
  $$("[data-add-msg]", el).forEach((b) => b.addEventListener("click", async () => {
    const campaigns = (await api("/api/campaigns")).campaigns;
    if (!campaigns.length) return toast("Create a campaign first", "bad");
    openModal("Draft message", `
      <p class="page-sub" style="margin-top:0">Generate a step-1 draft for this contact. The draft starts in
      <strong>needs-approval</strong> — nothing is sent automatically.</p>
      <label>Campaign</label>
      <select id="f_campaign">${campaigns.map((c)=>`<option value="${c.id}">${esc(c.name)}</option>`).join("")}</select>
      <div class="modal-actions">
        <button class="btn" id="f_cancel">Cancel</button>
        <button class="btn primary" id="f_go">Create draft</button>
      </div>`);
    $("#f_cancel").addEventListener("click", closeModal);
    $("#f_go").addEventListener("click", async () => {
      try {
        const r = await api(`/api/campaigns/${$("#f_campaign").value}/generate`,
          {body: {contact_ids: [Number(b.dataset.addMsg)]}});
        closeModal();
        toast(r.created ? "Draft created — it needs approval in the review queue" : `Not created: ${r.skipped[0]?.reason||"skipped"}`, r.created ? "ok" : "bad");
        navigate();
      } catch (e) { toast(e.message, "bad"); }
    });
  }));
};

async function contactDetail(el, id) {
  const c = await api(`/api/contacts/${id}`);
  el.innerHTML = `
    <p><a href="#/contacts" style="color:var(--text-dim)">← Contacts</a></p>
    <div class="page-head">
      <div class="grow"><h1>${esc(c.first_name)} ${esc(c.last_name||"")}</h1>
        <p class="page-sub">${esc(c.title||"—")} · ${c.company_id?`<a href="#/company/${c.company_id}">${esc(c.company_name||"company")}</a>`:"no company"}</p></div>
      <button class="btn" id="editContact">Edit</button>
      <button class="btn" id="reverify">Re-check email</button>
      <button class="btn danger" id="delContact">Delete</button>
    </div>
    <div class="card">
      <div class="card-head"><div class="grow"><h2>Email</h2></div>${EMAIL_CHIP[c.email_status]||""}</div>
      <div style="font-family:var(--mono);font-size:13px">${esc(c.email||"—")}</div>
      <p class="card-sub" style="margin-top:6px">${MX_VERIFY
        ? "Re-check verifies syntax (format, role-account, disposable domain) <strong>and the domain's mail servers (MX) via DNS</strong>. A valid individual mailbox is still not guaranteed."
        : "Checks are syntax-only (format, role-account and disposable-domain heuristics). <strong>Deliverability (MX) is not verified</strong> on this server."}</p>
    </div>
    <div class="card">
      <div class="card-head"><div class="grow"><h2>Details</h2></div></div>
      <table class="tbl">
        <tr><td class="cell-sub">Phone</td><td>${esc(c.phone||"—")}</td></tr>
        <tr><td class="cell-sub">LinkedIn</td><td>${esc(c.linkedin||"—")}</td></tr>
        <tr><td class="cell-sub">Location</td><td>${esc(c.location||"—")}</td></tr>
        <tr><td class="cell-sub">Added</td><td>${esc(fmtWhen(c.created_at))}</td></tr>
      </table>
    </div>`;
  $("#editContact").addEventListener("click", () => contactForm(c));
  $("#reverify").addEventListener("click", async () => {
    const r = await api(`/api/contacts/${id}/reverify`, {method: "POST", body: {}});
    const mx = r.mx;
    const kind = r.status === "invalid" ? "bad" : r.status === "risky" ? "warn" : "ok";
    let msg = `Status: ${r.status}${(r.reasons||[]).length ? " (" + r.reasons.join(", ") + ")" : ""}`;
    if (mx && mx.checked) {
      msg += mx.status === "deliverable"
        ? ` · domain accepts mail${mx.mx && mx.mx.length ? " (MX: " + mx.mx[0] + ")" : ""}`
        : mx.status === "undeliverable" ? " · domain has no mail server — would bounce"
        : " · MX not confirmed";
    } else if (!MX_VERIFY) {
      msg += " · syntax-only";
    }
    toast(msg, kind);
    contactDetail(el, id);
  });
  $("#delContact").addEventListener("click", async () => {
    if (!(await confirmDialog("Delete this contact? This can't be undone.",
          {title: "Delete contact", confirmLabel: "Delete", danger: true}))) return;
    await api(`/api/contacts/${id}`, {method: "DELETE"});
    toast("Contact deleted", "ok");
    location.hash = "#/contacts";
  });
}

async function contactForm(existing = null) {
  // `existing` may be a full contact (edit) OR a prefill object like
  // {company_id, company_name} passed by the company page's "Add contact".
  // Only a real id means edit; otherwise we create. Without this guard a
  // prefill was treated as edit and PUT /api/contacts/undefined -> 404.
  const isEdit = !!(existing && existing.id);
  const companies = (await api("/api/companies")).companies;
  openModal(isEdit ? "Edit contact" : "Add contact", `
    <div style="display:grid;grid-template-columns:1fr 1fr;gap:0 12px">
      <div><label>First name *</label><input type="text" id="c_first" maxlength="100" value="${esc(existing?.first_name||"")}"></div>
      <div><label>Last name</label><input type="text" id="c_last" maxlength="100" value="${esc(existing?.last_name||"")}"></div>
    </div>
    <label>Title</label><input type="text" id="c_title" maxlength="200" value="${esc(existing?.title||"")}">
    <label>Email</label><input type="email" id="c_email" maxlength="254" value="${esc(existing?.email||"")}">
    <div class="field-hint">Syntax-checked on save; deliverability is not verified.</div>
    <label>Company</label>
    <select id="c_company"><option value="">— none —</option>
      ${companies.map((co)=>`<option value="${co.id}" ${existing?.company_id===co.id?"selected":""}>${esc(co.name)}</option>`).join("")}
    </select>
    <div style="display:grid;grid-template-columns:1fr 1fr;gap:0 12px">
      <div><label>Phone</label><input type="text" id="c_phone" maxlength="60" value="${esc(existing?.phone||"")}"></div>
      <div><label>Location</label><input type="text" id="c_location" maxlength="200" value="${esc(existing?.location||"")}"></div>
    </div>
    <div class="modal-actions">
      <button class="btn" id="c_cancel">Cancel</button>
      <button class="btn primary" id="c_save">${isEdit ? "Save" : "Add"}</button>
    </div>`);
  $("#c_cancel").addEventListener("click", closeModal);
  $("#c_save").addEventListener("click", async () => {
    const body = {
      first_name: $("#c_first").value.trim(), last_name: $("#c_last").value.trim() || null,
      title: $("#c_title").value.trim() || null, email: $("#c_email").value.trim() || null,
      company_id: $("#c_company").value ? Number($("#c_company").value) : null,
      phone: $("#c_phone").value.trim() || null, location: $("#c_location").value.trim() || null,
    };
    if (!body.first_name) return toast("First name is required", "bad");
    try {
      if (isEdit) await api(`/api/contacts/${existing.id}`, {method:"PUT", body});
      else await api("/api/contacts", {body});
      closeModal(); toast(isEdit ? "Contact updated" : "Contact added", "ok"); navigate();
    } catch (e) { toast(e.message, "bad"); }
  });
}

/* ---------------- campaigns ---------------- */

views.campaigns = async (el) => {
  const data = await api("/api/campaigns");
  const rows = data.campaigns.map((c) => `
    <tr>
      <td><a class="rowlink" href="#/campaign/${c.id}"><span class="cell-main">${esc(c.name)}</span></a>
        <div class="cell-sub">${c.step_count} step(s) · limit ${c.daily_limit}/day · quiet ${esc(c.quiet_start)}–${esc(c.quiet_end)} ${esc(c.timezone||"UTC")}</div></td>
      <td>${CAMPAIGN_CHIP[c.status]||esc(c.status)}</td>
      <td class="num">${c.message_count}</td>
      <td class="num">
        <button class="btn sm primary" data-review="${c.id}" title="Auto-draft every eligible contact, review them on one screen, then approve & send (or simulate) in one click.">Review &amp; send</button>
        <button class="btn sm" data-gen="${c.id}" title="Advanced: just create drafts without the review screen.">Generate drafts</button>
        <button class="btn sm" data-sim="${c.id}" title="Dry run — approved messages are marked sent locally. Nothing is emailed, even when live sending is on.">Simulate send</button>
      </td>
    </tr>`).join("") || '<tr><td colspan="4" class="empty">No campaigns yet. Create one to start drafting.</td></tr>';

  el.innerHTML = `
    <div class="page-head">
      <div class="grow"><h1>Campaigns</h1>
        <p class="page-sub">Sequences with safety settings. ${LIVE?"Approved, eligible messages are emailed over SMTP.":"Dispatch is a labeled simulation in this build."}</p></div>
      <button class="btn primary" id="addCampaign">+ New campaign</button>
    </div>
    <div class="notice warn">
      <svg viewBox="0 0 24 24" class="ic"><path d="M12 9v4m0 4h.01M10.3 3.9L2.4 18a2 2 0 001.7 3h15.8a2 2 0 001.7-3L13.7 3.9a2 2 0 00-3.4 0z"/></svg>
      <div><strong>“Simulate send” never emails anyone${LIVE?", even with live sending on":""}.</strong> It runs the safety pipeline
      (approval → suppression → quiet hours → daily limit) and marks eligible approved messages as
      sent in the local database, so you can exercise the full workflow safely.${LIVE?" Use <strong>Send (live)</strong> to actually email over SMTP.":""}</div>
    </div>
    <div class="card" style="padding:0">
      <div class="table-wrap"><table class="tbl">
        <thead><tr><th>Campaign</th><th>Status</th><th class="num">Messages</th><th class="num">Actions</th></tr></thead>
        <tbody>${rows}</tbody></table></div>
    </div>`;

  $("#addCampaign").addEventListener("click", () => campaignForm(null));
  $$("[data-review]", el).forEach((b) => b.addEventListener("click", () => reviewAndSend(Number(b.dataset.review))));
  $$("[data-gen]", el).forEach((b) => b.addEventListener("click", () => generateForm(Number(b.dataset.gen))));
  $$("[data-sim]", el).forEach((b) => b.addEventListener("click", async () => {
    try {
      const r = await api(`/api/campaigns/${b.dataset.sim}/simulate-send`, {body: {}});
      const heldLabel = { replies_unchecked: "waiting for a reply check" };
      const held = Object.entries(r.held).map(([k, v]) => `${heldLabel[k] || k}: ${v}`).join(", ") || "none";
      toast(`SIMULATION ONLY — ${r.sent} marked sent. Held: ${held}`, "ok");
      navigate();
    } catch (e) { toast(e.message, "bad"); }
  }));
};

// Step 1: pick which contacts get this campaign (all selected by default).
async function reviewAndSend(campaignId) {
  let contacts;
  try { contacts = (await api("/api/contacts")).contacts || []; }
  catch (e) { return toast(e.message, "bad"); }
  const eligible = contacts.filter((c) => (c.email || "").trim());
  if (!eligible.length) {
    openModal("Choose contacts", `
      <p style="line-height:1.5">No contacts with an email address yet. Add some
      (and give this campaign a step), then try again.</p>
      <div class="modal-actions"><button class="btn" id="pk_close">Close</button></div>`);
    return $("#pk_close").addEventListener("click", closeModal);
  }
  // Group contacts by company so a whole company can be picked at once.
  const groups = new Map();
  eligible.forEach((c) => {
    const key = (c.company_name || "").trim() || "— No company —";
    if (!groups.has(key)) groups.set(key, []);
    groups.get(key).push(c);
  });
  const sortedGroups = [...groups.entries()]
    .sort((a, b) => a[0].localeCompare(b[0]));
  const row = (c) => `
    <label class="pk-row" data-hay="${esc(((c.first_name||"")+" "+(c.last_name||"")+" "+(c.email||"")+" "+(c.company_name||"")).toLowerCase())}"
           style="display:flex;gap:10px;align-items:center;padding:6px 10px 6px 26px;border-top:1px solid var(--line);cursor:pointer">
      <input type="checkbox" class="pk-ck" data-id="${c.id}" checked style="width:auto">
      <div style="min-width:0">
        <div class="cell-main">${esc(((c.first_name||"")+" "+(c.last_name||"")).trim()||"—")}</div>
        <div class="cell-sub" style="font-family:var(--mono);font-size:12px">${esc(c.email)}</div>
      </div>
    </label>`;
  const groupHtml = sortedGroups.map(([name, cs], i) => `
    <div class="pk-group" data-grp="${i}">
      <label class="pk-ghead" data-hay="${esc(name.toLowerCase())}"
             style="display:flex;gap:10px;align-items:center;padding:8px 10px;background:var(--bg-soft,rgba(128,128,128,.08));cursor:pointer;position:sticky;top:0">
        <input type="checkbox" class="pk-gck" data-grp="${i}" checked style="width:auto">
        <strong style="flex:1;min-width:0">${esc(name)}</strong>
        <span class="cell-sub">${cs.length}</span>
      </label>
      ${cs.map(row).join("")}
    </div>`).join("");
  openModal("Choose contacts", `
    <div class="field-hint">Pick who gets this campaign — grouped by company, all
      selected by default. Tick a company header to take everyone in it.</div>
    <input type="text" id="pk_search" placeholder="Filter by name, email or company"
           style="margin:8px 0">
    <div style="margin-bottom:6px">
      <button class="btn sm" id="pk_all">Select all</button>
      <button class="btn sm" id="pk_none">Select none</button>
      <span class="cell-sub" id="pk_count" style="margin-left:8px"></span>
    </div>
    ${AI_DRAFTING ? `<label style="display:flex;gap:8px;align-items:center;margin:0 0 8px;cursor:pointer">
      <input type="checkbox" id="pk_ai" style="width:auto">
      <span>✨ Write each draft with AI (Claude) — you still review &amp; approve every one before it sends.</span>
    </label>` : ""}
    <div id="pk_list" style="max-height:48vh;overflow:auto;border:1px solid var(--line);border-radius:8px">
      ${groupHtml}
    </div>
    <div class="modal-actions">
      <button class="btn" id="pk_cancel">Cancel</button>
      <button class="btn primary" id="pk_next">Continue to review →</button>
    </div>`);
  const cks = () => [...document.querySelectorAll(".pk-ck")];
  const visibleRows = (scope) =>
    [...(scope || document).querySelectorAll(".pk-row")]
      .filter((r) => r.style.display !== "none");
  // Reflect each group header's state (checked / unchecked / indeterminate)
  // from its visible rows, and refresh the total count.
  const sync = () => {
    document.querySelectorAll(".pk-group").forEach((g) => {
      const rows = visibleRows(g);
      const on = rows.filter((r) => r.querySelector(".pk-ck").checked).length;
      const gck = g.querySelector(".pk-gck");
      gck.checked = rows.length > 0 && on === rows.length;
      gck.indeterminate = on > 0 && on < rows.length;
    });
    $("#pk_count").textContent =
      `${cks().filter((c) => c.checked).length} selected`;
  };
  document.querySelectorAll(".pk-ck").forEach((c) =>
    c.addEventListener("change", sync));
  document.querySelectorAll(".pk-gck").forEach((gck) =>
    gck.addEventListener("change", (e) => {
      const g = e.target.closest(".pk-group");
      visibleRows(g).forEach((r) => { r.querySelector(".pk-ck").checked = e.target.checked; });
      sync();
    }));
  $("#pk_search").addEventListener("input", (e) => {
    const q = e.target.value.trim().toLowerCase();
    document.querySelectorAll(".pk-group").forEach((g) => {
      const head = g.querySelector(".pk-ghead");
      const companyHit = !q || head.dataset.hay.includes(q);
      let anyRow = false;
      g.querySelectorAll(".pk-row").forEach((r) => {
        const show = !q || companyHit || r.dataset.hay.includes(q);
        r.style.display = show ? "" : "none";
        anyRow = anyRow || show;
      });
      g.style.display = anyRow ? "" : "none";
    });
    sync();
  });
  $("#pk_all").addEventListener("click", () => {
    visibleRows().forEach((r) => { r.querySelector(".pk-ck").checked = true; });
    sync();
  });
  $("#pk_none").addEventListener("click", () => {
    visibleRows().forEach((r) => { r.querySelector(".pk-ck").checked = false; });
    sync();
  });
  $("#pk_cancel").addEventListener("click", closeModal);
  $("#pk_next").addEventListener("click", () => {
    const ids = cks().filter((c) => c.checked).map((c) => Number(c.dataset.id));
    if (!ids.length) return toast("Select at least one contact", "bad");
    const useAi = !!($("#pk_ai") && $("#pk_ai").checked);
    openReviewScreen(campaignId, ids, useAi);
  });
  sync();
}

// Step 2: auto-draft the chosen contacts, show sender + each email's exact
// recipient/subject/body, then one click approves & sends (or simulates) the
// selected batch. Anything edited after this screen opened is held server-side
// (revision+recipient binding); opt-outs, quiet hours and daily limits still
// apply in the send pass.
async function openReviewScreen(campaignId, contactIds, useAi) {
  let data;
  try {
    data = await api(`/api/campaigns/${campaignId}/review`,
                     { body: { contact_ids: contactIds, use_ai: !!useAi } });
  } catch (e) { return toast(e.message, "bad"); }
  const items = data.items || [];
  if (!items.length) {
    openModal("Review & send", `
      <p style="line-height:1.5">No eligible drafts. Add contacts with email
      addresses and give this campaign a step, then try again.</p>
      <div class="modal-actions"><button class="btn" id="rv_close">Close</button></div>`);
    return $("#rv_close").addEventListener("click", closeModal);
  }
  const sender = `${esc(data.from_name || "(no name)")} &lt;${esc(data.from_email || "(no from address)")}&gt;`;
  const rows = items.map((it) => `
    <label style="display:flex;gap:10px;align-items:flex-start;padding:10px;border:1px solid var(--line);border-radius:8px;margin-bottom:8px;cursor:pointer">
      <input type="checkbox" class="rv-ck" data-id="${it.id}" data-rev="${it.revision}"
             data-rcpt="${esc(it.recipient)}" checked style="width:auto;margin-top:3px">
      <div style="min-width:0;flex:1">
        <div class="cell-sub">To <strong>${esc(it.contact_name || "—")}</strong> &lt;${esc(it.recipient)}&gt;${
          it.status === "approved" ? ' <span class="chip ok">approved</span>' : ""}</div>
        <div style="font-weight:600;margin:3px 0">${esc(it.subject)}</div>
        <div style="white-space:pre-wrap;font-size:13px;color:var(--text-dim)">${esc(it.body)}</div>
      </div>
    </label>`).join("");
  openModal("Review & send", `
    <div class="field-hint">From: ${sender}${data.drafted ? ` · ${data.drafted} new draft(s) auto-created` : ""}${data.ai_written ? ` · ✨ ${data.ai_written} written by AI` : ""}${data.ai_failed ? ` · ${data.ai_failed} fell back to template` : ""}</div>
    <div style="max-height:52vh;overflow:auto;margin:10px 0">${rows}</div>
    <div class="field-hint">Approval binds to the exact text and recipient shown here.
      Anything changed after this screen opened is held; opt-outs, quiet hours and
      daily limits still apply.</div>
    <div class="modal-actions">
      <button class="btn" id="rv_cancel">Cancel</button>
      <button class="btn" id="rv_sim">Approve &amp; simulate selected</button>
      <button class="btn danger" id="rv_live">Approve &amp; send selected (live)</button>
    </div>`);
  $("#rv_cancel").addEventListener("click", closeModal);
  const selected = () => [...document.querySelectorAll(".rv-ck")]
    .filter((c) => c.checked)
    .map((c) => ({ id: Number(c.dataset.id), expected_revision: Number(c.dataset.rev),
                   expected_recipient: c.dataset.rcpt }));
  const run = async (live, btn) => {
    const sel = selected();
    if (!sel.length) return toast("Select at least one email", "bad");
    btn.disabled = true; const old = btn.textContent; btn.textContent = "Working…";
    try {
      const r = await api(`/api/campaigns/${campaignId}/approve-send`,
                          { body: { live, items: sel } });
      closeModal();
      const held = (r.held_review || []).length;
      const heldMsg = held ? `, ${held} held (changed since review)` : "";
      toast(`${live ? "LIVE" : "SIMULATION"} — ${r.sent} ${live ? "sent" : "simulated"}${heldMsg}`,
            held ? "warn" : "ok");
      navigate();
    } catch (e) {
      toast(e.message, "bad");
      btn.disabled = false; btn.textContent = old;
    }
  };
  $("#rv_sim").addEventListener("click", (e) => run(false, e.currentTarget));
  $("#rv_live").addEventListener("click", (e) => run(true, e.currentTarget));
}

async function generateForm(campaignId) {
  const [contacts, campaign] = await Promise.all([
    api("/api/contacts").then((r) => r.contacts),
    api(`/api/campaigns/${campaignId}`),
  ]);
  const steps = campaign.steps || [];
  const stepOpts = steps.map((s) =>
    `<option value="${s.step_number}">Step ${s.step_number}${
      s.subject ? " — " + esc(s.subject) : ""}</option>`).join("");
  openModal("Generate drafts", `
    <p class="page-sub" style="margin-top:0">Render a sequence step for selected contacts. Drafts land in the
    review queue as <strong>needs-approval</strong> (approval-by-default).</p>
    <label for="g_step">Sequence step</label>
    <select id="g_step" ${steps.length ? "" : "disabled"}>${
      stepOpts || '<option value="1">Step 1</option>'}</select>
    <label style="margin-top:10px">Contacts (${contacts.length} available)</label>
    <div style="max-height:200px;overflow-y:auto;border:1px solid var(--border);border-radius:7px;padding:8px">
      ${contacts.map((c)=>`<label style="display:flex;gap:8px;align-items:center;margin:4px 0">
        <input type="checkbox" value="${c.id}" style="width:auto" checked>
        <span>${esc(c.first_name)} ${esc(c.last_name||"")} — ${esc(c.email||"no email")} ${EMAIL_CHIP[c.email_status]||""}</span>
      </label>`).join("") || '<span class="empty">No contacts.</span>'}
    </div>
    <div class="field-hint">Contacts without an email, suppressed contacts, and contacts who already have a
    draft for the chosen step are skipped automatically.</div>
    <div class="modal-actions">
      <button class="btn" id="g_cancel">Cancel</button>
      <button class="btn primary" id="g_go">Generate drafts</button>
    </div>`);
  $("#g_cancel").addEventListener("click", closeModal);
  $("#g_go").addEventListener("click", async () => {
    const ids = $$('#modalBody input[type="checkbox"]:checked').map((i) => Number(i.value));
    if (!ids.length) return toast("Select at least one contact", "bad");
    const step = Number($("#g_step").value) || 1;
    try {
      const r = await api(`/api/campaigns/${campaignId}/generate`,
        {body: {contact_ids: ids, step_number: step}});
      closeModal();
      toast(`${r.created} step-${step} draft(s) created · skipped: ${r.skipped.length}`, "ok");
      location.hash = "#/review";
    } catch (e) { toast(e.message, "bad"); }
  });
}

views.campaign = async (el, id) => {
  const c = await api(`/api/campaigns/${id}`);
  const steps = c.steps.map((s) => `
    <div class="review-card">
      <div class="rc-head"><span class="chip accent">Step ${s.step_number}</span>
        <span class="chip dim">wait ${s.wait_days}d</span>
        <div class="grow"></div>
        <button class="btn sm" data-edit-step="${s.step_number}">Edit</button></div>
      <div class="rc-subject" style="font-weight:600">${esc(s.subject)||"(no subject)"}</div>
      <div class="rc-sub" style="white-space:pre-wrap">${esc(s.body)||"(empty)"}</div>
    </div>`).join("") || '<div class="empty">No steps yet — add the first one.</div>';

  el.innerHTML = `
    <p><a href="#/campaigns" style="color:var(--text-dim)">← Campaigns</a></p>
    <div class="page-head">
      <div class="grow"><h1>${esc(c.name)}</h1>
        <p class="page-sub">${CAMPAIGN_CHIP[c.status]} · from ${esc(c.from_name||"—")} &lt;${esc(c.from_email||"—")}&gt;
        · limit ${c.daily_limit}/day · quiet ${esc(c.quiet_start)}–${esc(c.quiet_end)} (${esc(c.timezone||"UTC")})
        · ${c.approval_required ? "approval required" : "approval NOT required"}</p></div>
      <button class="btn" id="previewOffer">Preview offer</button>
      <button class="btn" id="editCampaign">Edit settings</button>
      ${c.status !== "active" ? '<button class="btn primary" id="activate">Set active</button>' : '<button class="btn" id="pause">Pause</button>'}
    </div>
    ${c.sender_warning ? `<div class="notice warn">
      <svg viewBox="0 0 24 24" class="ic"><circle cx="12" cy="12" r="9"/><path d="M12 8v5m0 3h.01"/></svg>
      <div><strong>Sender domain:</strong> ${esc(c.sender_warning)}</div></div>` : ""}
    <div class="card">
      <div class="card-head"><div class="grow"><h2>Sequence</h2>
        <p class="card-sub">Tokens: {{first_name}} {{last_name}} {{full_name}} {{title}} {{company}} {{industry}} {{location}} {{sender_name}}.
        Missing tokens fall back to neutral text and drafts get flagged for review.</p></div>
        <button class="btn sm" id="addStep">+ Add step</button></div>
      ${steps}
    </div>`;

  $("#previewOffer").addEventListener("click", () => previewForm(c));
  $("#editCampaign").addEventListener("click", () => campaignForm(c));
  $("#addStep").addEventListener("click", () => stepForm(c.id, null, c.steps.length));
  $$("[data-edit-step]", el).forEach((b) => b.addEventListener("click", () => {
    const s = c.steps.find((x) => x.step_number === Number(b.dataset.editStep));
    stepForm(c.id, s, c.steps.length);
  }));
  const act = $("#activate") || $("#pause");
  act.addEventListener("click", async () => {
    await api(`/api/campaigns/${id}`, {method: "PUT", body: {status: c.status !== "active" ? "active" : "paused"}});
    toast(c.status !== "active" ? "Campaign active — drafts still require approval" : "Campaign paused", "ok");
    views.campaign(el, id);
  });
};

async function previewForm(c) {
  const contacts = (await api("/api/contacts")).contacts.filter((x) => x.email);
  const steps = c.steps || [];
  openModal(`Preview offer — ${esc(c.name)}`, `
    <div style="display:grid;grid-template-columns:1fr auto;gap:0 12px">
      <div><label for="pv_contact">Recipient</label>
        <select id="pv_contact">${contacts.map((x) =>
          `<option value="${x.id}">${esc(x.first_name)} ${esc(x.last_name||"")} — ${esc(x.email)}</option>`
        ).join("") || '<option value="">no contact has an email</option>'}</select></div>
      <div><label for="pv_step">Step</label>
        <select id="pv_step" style="width:auto">${steps.map((s) =>
          `<option value="${s.step_number}">Step ${s.step_number}</option>`).join("") ||
          '<option value="1">Step 1</option>'}</select></div>
    </div>
    <div id="pv_out" style="margin-top:12px"><div class="empty">Loading…</div></div>
    <div class="modal-actions"><button class="btn" id="pv_close">Close</button></div>`);
  $("#pv_close").addEventListener("click", closeModal);
  const render = async () => {
    const out = $("#pv_out");
    const cid = $("#pv_contact").value;
    const step = $("#pv_step").value || 1;
    if (!cid) {
      out.innerHTML = '<div class="notice warn"><div>Add a contact with an email to preview the offer.</div></div>';
      return;
    }
    out.innerHTML = '<div class="empty">Rendering…</div>';
    try {
      const p = await api(`/api/campaigns/${c.id}/preview?contact_id=${encodeURIComponent(cid)}&step=${encodeURIComponent(step)}`);
      const warn = [];
      if (p.missing_tokens.length) warn.push(`Missing (fell back to neutral text): ${p.missing_tokens.map(esc).join(", ")}`);
      if (p.unknown_tokens.length) warn.push(`Unknown token(s): ${p.unknown_tokens.map(esc).join(", ")}`);
      out.innerHTML = `
        <div class="card" style="margin:0">
          <div class="rc-sub" style="margin-bottom:8px">
            <strong>To:</strong> ${esc(p.to_name||"")} &lt;${esc(p.to_email||"—")}&gt;<br>
            <strong>From:</strong> ${esc(p.from_name||"—")} &lt;${esc(p.from_email||"—")}&gt;
          </div>
          <div class="rc-subject" style="font-weight:600;margin-bottom:6px">${esc(p.subject)||"(no subject)"}</div>
          <div class="rc-sub" style="white-space:pre-wrap">${esc(p.body)||"(empty)"}</div>
        </div>
        ${warn.length
          ? `<div class="notice warn" style="margin-top:10px"><div>${warn.join("<br>")}</div></div>`
          : '<div class="notice ok" style="margin-top:10px"><div>All tokens resolved.</div></div>'}
        <div class="field-hint">Read-only render — no draft was created. This is exactly what
        "Generate drafts" would produce for this contact and step.</div>`;
    } catch (e) {
      out.innerHTML = `<div class="notice bad"><div>${esc(e.message)}</div></div>`;
    }
  };
  $("#pv_contact").addEventListener("change", render);
  $("#pv_step").addEventListener("change", render);
  render();
}

// Hourly options (00:00..23:00) for the quiet-hours selects. A "none" option
// clears them; any already-saved non-hourly value (e.g. "20:30") is preserved.
function quietHourOptions(selected) {
  const opts = ['<option value="">— none —</option>'];
  for (let h = 0; h < 24; h++) {
    const v = String(h).padStart(2, "0") + ":00";      // stored value (24h)
    const ampm = h < 12 ? "AM" : "PM";
    const h12 = ((h + 11) % 12) + 1;                    // 0->12, 13->1 ...
    const label = `${h12}:00 ${ampm} (${v})`;           // e.g. "9:00 PM (21:00)"
    opts.push(`<option value="${v}" ${selected === v ? "selected" : ""}>${label}</option>`);
  }
  if (selected && !/^\d{2}:00$/.test(selected)) {
    opts.push(`<option value="${esc(selected)}" selected>${esc(selected)}</option>`);
  }
  return opts.join("");
}

// IANA timezone options, taken from the browser when available so every value
// is valid; falls back to a short curated list. UTC first; a stored value not
// in the list is preserved so editing never silently drops it.
function timezoneOptions(selected) {
  let zones = [];
  try { zones = Intl.supportedValuesOf("timeZone"); } catch (_) { zones = []; }
  if (!zones.length) {
    zones = ["UTC", "America/New_York", "America/Chicago", "America/Denver",
      "America/Los_Angeles", "Europe/London", "Europe/Paris", "Europe/Berlin",
      "Asia/Kolkata", "Asia/Singapore", "Asia/Tokyo", "Australia/Sydney"];
  }
  if (!zones.includes("UTC")) zones.unshift("UTC");
  const sel = selected || "UTC";
  if (!zones.includes(sel)) zones.unshift(sel);
  return zones.map((z) =>
    `<option value="${esc(z)}" ${z === sel ? "selected" : ""}>${esc(z)}</option>`).join("");
}

async function campaignForm(existing = null) {
  openModal(existing ? "Campaign settings" : "New campaign", `
    <label>Name *</label><input type="text" id="k_name" maxlength="200" value="${esc(existing?.name||"")}">
    <div style="display:grid;grid-template-columns:1fr 1fr;gap:0 12px">
      <div><label>From name</label><input type="text" id="k_fromname" maxlength="120" value="${esc(existing?.from_name||"")}"></div>
      <div><label>From email</label><input type="text" id="k_fromemail" maxlength="254" value="${esc(existing?.from_email||"")}"></div>
    </div>
    <div style="display:grid;grid-template-columns:1fr 1fr 1fr;gap:0 12px">
      <div><label>Daily limit</label><input type="number" id="k_limit" min="1" max="2000" value="${existing?.daily_limit ?? 50}">
        <div class="field-hint">Max ${LIVE?"":"simulated "}sends per day.</div></div>
      <div><label>Quiet from</label><select id="k_qs">${quietHourOptions(existing?.quiet_start||"")}</select></div>
      <div><label>Quiet until</label><select id="k_qe">${quietHourOptions(existing?.quiet_end||"")}</select></div>
    </div>
    <div style="margin-top:12px"><label>Timezone</label>
      <select id="k_tz">${timezoneOptions(existing?.timezone||"UTC")}</select></div>
    <div class="field-hint">Quiet hours are judged in this zone, and a schedule time you enter
      is read as local wall-clock here before being resolved to an absolute instant
      (DST gaps shift forward; ambiguous "fall-back" times take the later instant).</div>
    <label style="display:flex;gap:8px;align-items:center;margin-top:14px">
      <input type="checkbox" id="k_approval" style="width:auto" ${(!existing || existing.approval_required) ? "checked" : ""} disabled>
      Require approval before dispatch (always on in this build)
    </label>
    <div class="modal-actions">
      <button class="btn" id="k_cancel">Cancel</button>
      <button class="btn primary" id="k_save">${existing ? "Save" : "Create"}</button>
    </div>`);
  $("#k_cancel").addEventListener("click", closeModal);
  $("#k_save").addEventListener("click", async () => {
    const body = {
      name: $("#k_name").value.trim(),
      from_name: $("#k_fromname").value.trim() || null,
      from_email: $("#k_fromemail").value.trim() || null,
      daily_limit: Number($("#k_limit").value || 50),
      quiet_start: $("#k_qs").value.trim() || undefined,
      quiet_end: $("#k_qe").value.trim() || undefined,
      timezone: $("#k_tz").value.trim() || undefined,
    };
    if (!body.name) return toast("Name is required", "bad");
    try {
      let r;
      if (existing) r = await api(`/api/campaigns/${existing.id}`, {method: "PUT", body});
      else {
        r = await api("/api/campaigns", {body});
        location.hash = `#/campaign/${r.id}`;
      }
      closeModal(); toast(existing ? "Saved" : "Campaign created — add sequence steps next", "ok");
      if (r && r.sender_warning) toast(r.sender_warning, "warn");
      if (existing) navigate();
    } catch (e) { toast(e.message, "bad"); }
  });
}

async function stepForm(campaignId, step, count) {
  const n = step ? step.step_number : count + 1;
  openModal(step ? `Edit step ${n}` : `Add step ${n}`, `
    <label>Wait days before this step</label>
    <input type="number" id="s_wait" min="0" max="90" value="${step?.wait_days ?? 3}">
    <label>Subject</label>
    <input type="text" id="s_subject" maxlength="500" value="${esc(step?.subject||"")}">
    <div class="field-hint">Tokens like {{first_name}} and {{company}} are substituted per contact.</div>
    <label>Body</label>
    <textarea id="s_body" rows="8">${esc(step?.body||"")}</textarea>
    <div class="modal-actions">
      <button class="btn" id="s_cancel">Cancel</button>
      <button class="btn primary" id="s_save">Save step</button>
    </div>`);
  $("#s_cancel").addEventListener("click", closeModal);
  $("#s_save").addEventListener("click", async () => {
    const c = await api(`/api/campaigns/${campaignId}`);
    const steps = c.steps.map((s) => ({...s}));
    const data = {
      wait_days: Math.max(0, Number($("#s_wait").value || 0)),
      subject: $("#s_subject").value,
      body: $("#s_body").value,
    };
    if (step) Object.assign(steps[n - 1], data);
    else steps.push({step_number: n, ...data});
    try {
      await api(`/api/campaigns/${campaignId}`, {method: "PUT", body: {steps}});
      closeModal(); toast("Step saved", "ok"); navigate();
    } catch (e) { toast(e.message, "bad"); }
  });
}

/* ---------------- review queue ---------------- */

views.review = async (el) => {
  // Fetch every actionable bucket, then classify EXACTLY like the backend:
  // a row is dispatch-ready only when its status is approved/scheduled AND
  // it has non-blank approval evidence AND a non-blank recipient binding
  // that equals the current address. Everything else — pending drafts,
  // null/blank/whitespace evidence, missing recipient, changed recipient —
  // is shown under "needs (re-)approval" with a working re-approve action.
  // Fail-closed: nothing is labeled ready unless the simulated dispatch
  // would actually accept it. A future schedule or a suppression is a
  // DIFFERENT kind of hold (labeled as such, still backend-gated) — it
  // never demands re-approval.
  const [pending, scheduled, approved] = await Promise.all([
    api("/api/messages?status=pending_approval"),
    api("/api/messages?status=scheduled"),
    api("/api/messages?status=approved"),
  ]);
  const all = [...pending.messages, ...scheduled.messages, ...approved.messages];
  const nonBlank = (v) => typeof v === "string" && v.trim().length > 0;
  const isReady = (m) =>
    (m.status === "approved" || m.status === "scheduled") &&
    nonBlank(m.approved_at) &&
    nonBlank(m.approved_recipient) &&
    m.approved_recipient.trim().toLowerCase() ===
      (m.email || "").trim().toLowerCase();
  const needsApproval = all.filter((m) => !isReady(m));
  const ready = all.filter(isReady);
  const evidenceHeld = (m) =>
    m.status !== "pending_approval" &&
    (!nonBlank(m.approved_at) || !nonBlank(m.approved_recipient));
  const recipientChanged = (m) =>
    m.status !== "pending_approval" &&
    nonBlank(m.approved_recipient) && nonBlank(m.email) &&
    m.approved_recipient.trim().toLowerCase() !== m.email.trim().toLowerCase();

  el.innerHTML = `
    <div class="page-head">
      <div class="grow"><h1>Review queue</h1>
        <p class="page-sub">${needsApproval.length} awaiting approval or re-approval ·
        ${ready.length} fully approved awaiting ${LIVE?"":"(simulated) "}dispatch.
        Approval-by-default: nothing dispatches until approved here.</p></div>
    </div>
    <div class="notice">
      <svg viewBox="0 0 24 24" class="ic"><path d="M9 5h6m-6 4h6m-6 4h4M5 3h14v18l-3-2-3 2-3-2-3 2z"/></svg>
      <div>Drafts flagged <strong>“missing tokens”</strong> used neutral fallback text — edit before approving.
      Rows marked <strong>evidence held</strong> (legacy/blank approval data) or <strong>recipient changed</strong>
      are held by the backend until re-approved. A future schedule or a suppression is a separate,
      normal hold — shown in its chip, no re-approval needed.</div>
    </div>
    <h2 style="margin:14px 0 8px">Needs approval or re-approval</h2>
    <div id="reviewList">
      ${needsApproval.map((m) => reviewCard(m, "review", evidenceHeld(m), recipientChanged(m))).join("") ||
        '<div class="empty"><div>No drafts waiting. Generate some from a campaign page.</div></div>'}
    </div>
    <h2 style="margin:18px 0 8px">Approved — awaiting ${LIVE?"":"simulated "}dispatch</h2>
    <div id="readyList">
      ${ready.map((m) => reviewCard(m, "ready", false, false)).join("") ||
        '<div class="empty"><div>Nothing fully approved right now. Approve drafts above, then run “Simulate send” from the campaign page.</div></div>'}
    </div>`;
  bindReviewCards(el);
  refreshReviewBadge();
};

function reviewCard(m, section, evidenceHeldFlag, changed) {
  const who = `${m.first_name || ""} ${m.last_name || ""}`.trim();
  const notes = JSON.stringify(m.token_notes || {});
  const legacy = evidenceHeldFlag || changed;
  const actions = section === "review"
    ? `<button class="btn sm primary" data-act="approve">${legacy ? "Re-approve" : "Approve"}</button>
       <button class="btn sm" data-act="edit">Edit</button>
       <button class="btn sm danger" data-act="reject">Skip</button>`
    : `<button class="btn sm" data-act="schedule" title="Schedules an absolute instant 30 minutes from now. Shown below in your browser's local time.${LIVE?"":" Simulation-only — no email is sent."}">Schedule +30m</button>
       <button class="btn sm" data-act="edit">Edit</button>`;
  return `
  <div class="review-card" data-mid="${m.id}" data-rev="${m.revision}" data-recipient="${esc(m.email||"")}" data-notes="${esc(notes)}">
    <div class="rc-head">
      <div class="grow">
        <span class="cell-main">${esc(who)}</span>
        <span class="cell-sub">· ${esc(m.email||"")} ${EMAIL_CHIP[m.email_status]||""}</span>
        <div class="rc-sub">${esc(m.company_name||"—")} · ${esc(m.campaign_name)} · step ${m.step_number}
          ${evidenceHeldFlag ? '<span class="chip warn" title="Held: approval evidence is missing, blank or whitespace (legacy row) — re-approve to make it eligible.">evidence held</span>' : ""}
          ${changed ? '<span class="chip warn" title="The contact\'s email changed after approval — dispatch is held until re-approval for the current address.">recipient changed</span>' : ""}
          ${m.status === "scheduled" && m.scheduled_at && !changed
            ? `<span class="chip purple" title="Future schedule — a normal hold. Stored as an absolute instant and shown here in your browser's local time${LIVE?"":"; simulation-only"}.">${esc(fmtWhen(m.scheduled_at))}</span>` : ""}
        </div>
      </div>
      ${MSG_CHIP[m.status] || ""}
    </div>
    <div class="rc-body"><div class="rc-subject">${esc(m.subject)}</div>${esc(m.body)}</div>
    <div class="token-warn" data-tokewarn hidden></div>
    <div class="rc-actions">${actions}</div>
    <div class="edit-area">
      <label>Subject</label><input type="text" maxlength="500" data-edit-subject value="${esc(m.subject)}">
      <label>Body</label><textarea data-edit-body rows="7">${esc(m.body)}</textarea>
      <div class="rc-actions">
        ${AI_DRAFTING ? '<button class="btn sm" data-act="ai-draft" title="Suggest a subject and body with Claude. It fills the editor only — you still Save, which requires fresh approval.">Draft with AI</button>' : ""}
        <button class="btn sm primary" data-act="save-edit">Save changes</button>
        <button class="btn sm" data-act="cancel-edit">Cancel</button>
      </div>
    </div>
  </div>`;
}

function bindReviewCards(el) {
  $$(".review-card", el).forEach((card) => {
    const mid = card.dataset.mid;         // used by every action handler below
    const rev = Number(card.dataset.rev); // approval/edit bind to this revision
    const recipient = card.dataset.recipient;
    // Server captured per-draft token health at render time (token_notes).
    let notes = {};
    try { notes = JSON.parse(card.dataset.notes || "{}"); } catch { /* ignore */ }
    const problems = [].concat(notes.missing || [], notes.unknown || []);
    const warnEl = card.querySelector("[data-tokewarn]");
    if (problems.length) {
      warnEl.hidden = false;
      warnEl.textContent =
        "Flagged at render time — these tokens fell back or were unknown: " +
        problems.join(", ") + ". Edit before approving.";
    }
    const reload = () => views.review(card.closest("#main") || el);

    card.querySelectorAll("[data-act]").forEach((b) => b.addEventListener("click", async () => {
      const act = b.dataset.act;
      try {
        if (act === "edit" || act === "cancel-edit") {
          card.querySelector(".edit-area").classList.toggle("open", act === "edit");
          return;
        }
        if (act === "ai-draft") {
          const old = b.textContent; b.disabled = true; b.textContent = "Drafting…";
          try {
            const r = await api(`/api/messages/${mid}/draft`, {body: {}});
            card.querySelector("[data-edit-subject]").value = r.suggestion.subject;
            card.querySelector("[data-edit-body]").value = r.suggestion.body;
            toast("AI suggestion inserted — review, then Save (re-approval required)", "ok");
          } catch (e) { toast(e.message, "bad"); }
          finally { b.disabled = false; b.textContent = old; }
          return;
        }
        if (act === "save-edit") {
          await api(`/api/messages/${mid}`, {method: "PUT", body: {
            subject: card.querySelector("[data-edit-subject]").value,
            body: card.querySelector("[data-edit-body]").value,
            expected_revision: rev,
          }});
          toast("Draft updated — re-approval required for changed content", "ok");
          return reload();
        }
        if (act === "approve") {
          await api(`/api/messages/${mid}/approve`, {method: "POST",
            body: {expected_revision: rev, expected_recipient: recipient}});
        }
        if (act === "reject") await api(`/api/messages/${mid}/reject`, {method: "POST", body: {}});
        toast({approve: "Approved — bound to this revision and recipient",
               reject: "Skipped"}[act], "ok");
        reload();
      } catch (e) {
        toast(e.message, "bad");
        if (e.message && e.message.includes("refresh")) reload();
      }
    }));
  });
}

async function refreshReviewBadge() {
  try {
    const d = await api("/api/messages?status=pending_approval");
    const n = d.messages.length;
    const badge = $("#reviewBadge");
    if (badge) { badge.hidden = !n; badge.textContent = n; }
    // New view keeps its own review count in the sidebar.
    if (window.OutreachUI && window.OutreachUI.setReviewCount) {
      window.OutreachUI.setReviewCount(n);
    }
  } catch { /* ignore */ }
}

/* ---------------- my mailbox (per-member sending identity) ---------------- */

function mailboxCard(mb) {
  const smtpChip = mb.smtp_verified_at
    ? `<span class="chip ok" title="Verified ${esc(fmtWhen(mb.smtp_verified_at))}">SMTP ✓</span>`
    : '<span class="chip warn">SMTP unverified</span>';
  const imapChip = !mb.imap_host
    ? '<span class="chip dim">IMAP not set</span>'
    : (mb.imap_verified_at
        ? `<span class="chip ok" title="Verified ${esc(fmtWhen(mb.imap_verified_at))}">IMAP ✓</span>`
        : '<span class="chip warn">IMAP unverified</span>');
  const testDisabled = mb.smtp_verified_at ? "" : "disabled";
  return `
  <div class="card mbx-card" data-mbx="${mb.id}" data-from="${esc(mb.from_email)}">
    <div class="rc-head">
      <div class="grow">
        <span class="cell-main">${esc(mb.from_email)}</span>
        ${mb.label ? `<span class="cell-sub">· ${esc(mb.label)}</span>` : ""}
        <div class="rc-sub">SMTP ${esc(mb.smtp_user)} @ ${esc(mb.smtp_host)}:${mb.smtp_port} (${esc(mb.smtp_security)})
          ${mb.imap_host ? `· IMAP ${esc(mb.imap_user||"")} @ ${esc(mb.imap_host)}:${mb.imap_port}` : ""}</div>
      </div>
      ${smtpChip} ${imapChip}
    </div>
    <div class="rc-actions">
      <button class="btn sm" data-act="verify-smtp">Verify SMTP</button>
      <button class="btn sm" data-act="verify-imap" ${mb.imap_host ? "" : "disabled"}>Verify IMAP</button>
      <button class="btn sm" data-act="toggle-test" ${testDisabled} title="${testDisabled ? "Verify SMTP first" : "Send one real test email you approve"}">Send test…</button>
      ${mb.imap_verified_at ? '<button class="btn sm" data-act="poll" title="Read this mailbox now; a confirmed reply stops that sequence, a hard bounce suppresses.">Check replies now</button>' : ""}
      <button class="btn sm danger" data-act="remove">Remove</button>
    </div>
    <div class="mbx-test" hidden>
      <div class="notice warn"><div><strong>This sends one real email.</strong> Campaign sending stays off — this is a single message you explicitly approve.</div></div>
      <label>Test recipient (an inbox you control)</label>
      <input type="email" data-test-to placeholder="you@example.com">
      <label class="chk"><input type="checkbox" data-test-confirm>
        I approve sending one email <strong>from ${esc(mb.from_email)}</strong> to this address.</label>
      <div class="rc-actions">
        <button class="btn sm primary" data-act="send-test">Send test email</button>
        <button class="btn sm" data-act="cancel-test">Cancel</button>
      </div>
    </div>
  </div>`;
}

views.mailbox = async (el) => {
  const data = await api("/api/mailboxes");
  const cards = data.mailboxes.map(mailboxCard).join("") ||
    '<div class="empty"><div>No mailbox connected yet. Connect yours below to send from your own address.</div></div>';
  const ai = await api("/api/ai/key").catch(() => ({ configured: false, available: false }));
  const curProv = ai.provider || "anthropic";
  const provs = ai.providers || ["anthropic", "openrouter"];
  const provLabel = (p) => AI_PROVIDER_LABEL[p] || p;
  const provOpts = provs.map((p) =>
    `<option value="${p}"${p === curProv ? " selected" : ""}>${provLabel(p)}</option>`).join("");
  const curModel = ai.model || AI_DEFAULT_MODEL[curProv] || "";
  const inList = (AI_MODELS[curProv] || []).includes(curModel);
  const aiFields = (keyLabel, keyPlaceholder) => `
    <div class="form-grid">
      <div><label>Provider</label><select id="ai_provider">${provOpts}</select></div>
      <div><label>Model</label>
        <select id="ai_model_select">${aiModelOptions(curProv, curModel)}</select>
        <input type="text" id="ai_model_custom" placeholder="type a model id"
               value="${inList ? "" : esc(curModel)}"
               style="margin-top:6px;${inList ? "display:none" : ""}"></div>
    </div>
    <div class="form-grid">
      <div style="grid-column:1/-1"><label>${keyLabel}</label>
        <input type="password" id="ai_key" autocomplete="new-password" placeholder="${keyPlaceholder}"></div>
    </div>
    <p class="form-hint" id="ai_hint"></p>`;
  const aiCard = `
    <div class="card" id="aiCard">
      <div class="card-head"><div class="grow"><h2>AI drafting (your API key)</h2>
        <p class="card-sub">Let AI write your campaign drafts with your own key. Use
        <strong>OpenRouter</strong> with a free model for no cost, or Anthropic. Your key is
        encrypted and never shown back, and every draft still goes through your approval before
        it can send.</p></div></div>
      ${!ai.available ? `<div class="notice warn"><svg viewBox="0 0 24 24" class="ic"><path d="M12 9v4m0 4h.01"/></svg>
        <div>Key storage isn't configured on this server yet. Ask the operator to set an
        encryption key (<code>OUTREACH_CRED_KEY</code>).</div></div>`
      : ai.configured ? `
        <p>✅ Configured — <code>${esc(provLabel(curProv))}</code>, key ending
          <code>…${esc(ai.hint || "")}</code>, model <code>${aiModel}</code>${ai.updated_at ? ` · updated ${esc(ai.updated_at)}` : ""}.</p>
        ${aiFields("Replace key (leave blank to keep the model/provider change)", "sk-… (leave blank to keep)")}
        <div class="rc-actions"><button class="btn primary" id="ai_save">Save changes</button>
          <button class="btn danger" id="ai_remove">Remove key</button></div>`
      : `
        ${aiFields("API key *", "sk-… your provider key")}
        <div class="rc-actions"><button class="btn primary" id="ai_save">Save key</button></div>`}
    </div>`;

  el.innerHTML = `
    <div class="page-head">
      <div class="grow"><h1>My Mailbox</h1>
        <p class="page-sub">Connect your own sending account. Your credentials are encrypted
        and tied to your member account — no deployment settings change, and no one else can use your mailbox.</p></div>
    </div>
    <div class="notice">
      <svg viewBox="0 0 24 24" class="ic"><path d="M12 2l8 4v6c0 5-3.5 8-8 10-4.5-2-8-5-8-10V6z"/></svg>
      <div>Enter an <strong>app password</strong>, not your main account password (Gmail/Workspace: create one under
      Security → App passwords). It is encrypted at rest; the app never shows it back. Verifying only logs in — it sends nothing.</div>
    </div>

    <div id="mbxList">${cards}</div>

    ${aiCard}

    <div class="card">
      <div class="card-head"><div class="grow"><h2>Connect a mailbox</h2>
        <p class="card-sub">Defaults are prefilled for Google Workspace / Gmail.</p></div></div>
      <div class="form-grid">
        <div><label>From email *</label><input type="email" id="mb_from" placeholder="you@yourdomain.com"></div>
        <div><label>From name</label><input type="text" id="mb_fromname" placeholder="Your Name"></div>
        <div><label>Label</label><input type="text" id="mb_label" placeholder="optional"></div>
      </div>
      <h3 class="form-sub">Sending (SMTP)</h3>
      <div class="form-grid">
        <div><label>SMTP host *</label><input type="text" id="mb_smtphost" value="smtp.gmail.com"></div>
        <div><label>Port</label><input type="number" id="mb_smtpport" value="587"></div>
        <div><label>Security</label><select id="mb_smtpsec"><option value="starttls">STARTTLS</option><option value="ssl">SSL</option><option value="none">None</option></select></div>
        <div><label>SMTP username</label><input type="text" id="mb_smtpuser" placeholder="defaults to From email"></div>
        <div><label>App password *</label><input type="password" id="mb_smtppass" autocomplete="new-password"></div>
      </div>
      <p class="form-hint">Gmail / Workspace needs an <strong>app password</strong>, not your normal password (2-Step Verification must be on).
        <a href="https://myaccount.google.com/apppasswords" target="_blank" rel="noopener noreferrer">Create an app password \u2197</a></p>
      <h3 class="form-sub">Replies &amp; bounces (IMAP)</h3>
      <div class="form-grid">
        <div><label>IMAP host</label><input type="text" id="mb_imaphost" value="imap.gmail.com"></div>
        <div><label>Port</label><input type="number" id="mb_imapport" value="993"></div>
        <div><label>Security</label><select id="mb_imapsec"><option value="ssl">SSL</option><option value="starttls">STARTTLS</option><option value="none">None</option></select></div>
        <div><label>IMAP username</label><input type="text" id="mb_imapuser" placeholder="defaults to SMTP username"></div>
        <div><label>IMAP password</label><input type="password" id="mb_imappass" autocomplete="new-password" placeholder="defaults to app password"></div>
      </div>
      <div class="rc-actions"><button class="btn primary" id="mb_connect">Connect mailbox</button></div>
    </div>`;

  // Connect
  $("#mb_connect").addEventListener("click", async () => {
    const body = {
      from_email: $("#mb_from").value, from_name: $("#mb_fromname").value,
      label: $("#mb_label").value,
      smtp_host: $("#mb_smtphost").value, smtp_port: Number($("#mb_smtpport").value) || 587,
      smtp_security: $("#mb_smtpsec").value, smtp_user: $("#mb_smtpuser").value,
      smtp_password: $("#mb_smtppass").value,
      imap_host: $("#mb_imaphost").value, imap_port: Number($("#mb_imapport").value) || 993,
      imap_security: $("#mb_imapsec").value, imap_user: $("#mb_imapuser").value,
      imap_password: $("#mb_imappass").value,
    };
    try {
      await api("/api/mailboxes", {body});
      toast("Mailbox connected — now verify SMTP and IMAP", "ok");
      views.mailbox(el);
    } catch (e) { toast(e.message, "bad"); }
  });

  // AI key: provider hint + model dropdown + save / remove (key never shown)
  const aiHint = () => {
    const p = ($("#ai_provider") && $("#ai_provider").value) || "anthropic";
    const hintEl = $("#ai_hint");
    if (hintEl) hintEl.innerHTML = AI_PROVIDER_HINT[p] || "";
  };
  // Show the free-text model box only when the dropdown is on "Custom…".
  const aiModelToggle = () => {
    const sel = $("#ai_model_select"), custom = $("#ai_model_custom");
    if (sel && custom) custom.style.display = sel.value === "__custom__" ? "" : "none";
  };
  const chosenModel = () => {
    const sel = $("#ai_model_select"), custom = $("#ai_model_custom");
    if (!sel) return "";
    return sel.value === "__custom__" ? (custom ? custom.value.trim() : "") : sel.value;
  };
  if ($("#ai_model_select")) $("#ai_model_select").addEventListener("change", aiModelToggle);
  if ($("#ai_provider")) $("#ai_provider").addEventListener("change", (e) => {
    const p = e.target.value;
    const sel = $("#ai_model_select");
    if (sel) {                       // repopulate models for the new provider
      sel.innerHTML = aiModelOptions(p, AI_DEFAULT_MODEL[p] || "");
    }
    aiModelToggle();
    aiHint();
  });
  aiHint();
  aiModelToggle();
  if ($("#ai_save")) $("#ai_save").addEventListener("click", async () => {
    const key = ($("#ai_key") && $("#ai_key").value.trim()) || "";
    const model = chosenModel();
    const provider = ($("#ai_provider") && $("#ai_provider").value) || "anthropic";
    if (!key && !ai.configured) return toast("Enter your API key", "bad");
    if ($("#ai_model_select") && $("#ai_model_select").value === "__custom__" && !model) {
      return toast("Type a model id, or pick one from the list", "bad");
    }
    try {
      await api("/api/ai/key", {method: "PUT",
        body: {api_key: key || undefined, model: model || undefined, provider}});
      await refreshAiStatus();
      toast("AI drafting settings saved", "ok");
      views.mailbox(el);
    } catch (e) { toast(e.message, "bad"); }
  });
  if ($("#ai_remove")) $("#ai_remove").addEventListener("click", async () => {
    if (!(await confirmDialog(
          "Remove your saved AI key? AI drafting turns off for your account; "
          + "your campaigns and template drafts are unaffected.",
          {title: "Remove AI key", confirmLabel: "Remove", danger: true}))) return;
    try {
      await api("/api/ai/key", {method: "DELETE"});
      await refreshAiStatus();
      toast("AI key removed", "ok");
      views.mailbox(el);
    } catch (e) { toast(e.message, "bad"); }
  });

  // Per-card actions
  $$(".mbx-card", el).forEach((card) => {
    const id = card.dataset.mbx;
    const testPanel = card.querySelector(".mbx-test");
    card.querySelectorAll("[data-act]").forEach((b) => b.addEventListener("click", async () => {
      const act = b.dataset.act;
      try {
        if (act === "toggle-test") { testPanel.hidden = false; return; }
        if (act === "cancel-test") { testPanel.hidden = true; return; }
        if (act === "verify-smtp" || act === "verify-imap") {
          const which = act === "verify-smtp" ? "smtp" : "imap";
          const old = b.textContent; b.disabled = true; b.textContent = "Checking…";
          try {
            await api(`/api/mailboxes/${id}/verify-${which}`, {body: {}});
            toast(`${which.toUpperCase()} verified`, "ok");
            views.mailbox(el);
          } finally { b.disabled = false; b.textContent = old; }
          return;
        }
        if (act === "poll") {
          const old = b.textContent; b.disabled = true; b.textContent = "Checking…";
          try {
            const r = await api(`/api/mailboxes/${id}/poll`, {body: {}});
            const s = r.summary;
            const nothing = !s.seen;
            openModal("Reply check complete", `
              <div class="poll-result">
                <p class="poll-sub">${nothing ? "No new messages in this mailbox." : `Read ${s.seen} new message${s.seen === 1 ? "" : "s"}.`}</p>
                <div class="poll-grid">
                  <div class="poll-stat"><span class="poll-n ${s.replies ? "ok" : ""}">${s.replies}</span><span class="poll-lbl">repl${s.replies === 1 ? "y" : "ies"}<br><small>sequence paused</small></span></div>
                  <div class="poll-stat"><span class="poll-n ${s.bounces ? "bad" : ""}">${s.bounces}</span><span class="poll-lbl">bounce${s.bounces === 1 ? "" : "s"}<br><small>auto-suppressed</small></span></div>
                  <div class="poll-stat"><span class="poll-n ${s.review ? "warn" : ""}">${s.review}</span><span class="poll-lbl">for review</span></div>
                </div>
                <div class="rc-actions"><button class="btn primary" data-close-modal>Done</button></div>
              </div>`);
            $("#modalBody [data-close-modal]").addEventListener("click", closeModal);
          } finally { b.disabled = false; b.textContent = old; }
          return;
        }
        if (act === "remove") {
          if (!(await confirmDialog("Remove this mailbox? Its stored credentials are deleted.",
                {title: "Remove mailbox", confirmLabel: "Remove", danger: true}))) return;
          await api(`/api/mailboxes/${id}`, {method: "DELETE"});
          toast("Mailbox removed", "ok");
          views.mailbox(el);
          return;
        }
        if (act === "send-test") {
          const to = card.querySelector("[data-test-to]").value.trim();
          const ok = card.querySelector("[data-test-confirm]").checked;
          if (!to) return toast("Enter a test recipient", "bad");
          if (!ok) return toast("Tick the approval box to authorize the send", "bad");
          b.disabled = true;
          try {
            const r = await api(`/api/mailboxes/${id}/send-test`, {body:
              {to, confirm_from: card.dataset.from,
               subject: "Outreach test message",
               body: "This is a test message confirming your mailbox sends correctly."}});
            toast(`Sent from ${r.from} to ${r.to} — check that inbox`, "ok");
            testPanel.hidden = true;
          } finally { b.disabled = false; }
          return;
        }
      } catch (e) { toast(e.message, "bad"); }
    }));
  });
};

/* ---------------- suppressions ---------------- */

views.suppressions = async (el) => {
  const data = await api("/api/suppressions");
  const rows = data.suppressions.map((s) => `
    <tr>
      <td><span class="cell-main">${esc(s.email || `@${s.domain}`)}</span>
        <div class="cell-sub">${esc(s.note||"")}</div></td>
      <td><span class="chip ${s.reason === "opt_out" ? "warn" : s.reason === "bounce" ? "bad" : "dim"}">${esc(s.reason)}</span></td>
      <td>${esc(fmtWhen(s.created_at))}</td>
      <td class="num"><button class="btn sm" data-del="${s.id}">Remove</button></td>
    </tr>`).join("") || '<tr><td colspan="4" class="empty">Suppression list is empty.</td></tr>';

  el.innerHTML = `
    <div class="page-head">
      <div class="grow"><h1>Suppressions</h1>
        <p class="page-sub">Emails and domains that must never be contacted. Enforced on draft
        generation and on every dispatch pass${LIVE?"":" (simulated or, later, real)"}.</p></div>
      <button class="btn primary" id="addSup">+ Suppress email or domain</button>
    </div>
    <div class="notice warn">
      <svg viewBox="0 0 24 24" class="ic"><circle cx="12" cy="12" r="9"/><path d="M5.6 5.6l12.8 12.8"/></svg>
      <div><strong>Opt-outs are permanent in spirit:</strong> removing an opt-out entry is possible for
      data hygiene, but the honorable default is to leave it. Bounces are auto-suppressed and stop the
      contact's other pending drafts.</div>
    </div>
    <div class="card" style="padding:0">
      <div class="table-wrap"><table class="tbl">
        <thead><tr><th>Email / domain</th><th>Reason</th><th>Added</th><th class="num">Actions</th></tr></thead>
        <tbody>${rows}</tbody></table></div>
    </div>`;

  $("#addSup").addEventListener("click", () => {
    openModal("Add suppression", `
      <label>Email address</label><input type="text" id="sup_email" maxlength="254" placeholder="person@company.example">
      <label>or whole domain</label><input type="text" id="sup_domain" maxlength="253" placeholder="company.example">
      <label>Reason</label>
      <select id="sup_reason"><option>opt_out</option><option>bounce</option><option>manual</option><option>complaint</option></select>
      <label>Note</label><input type="text" id="sup_note" maxlength="500">
      <div class="modal-actions">
        <button class="btn" id="sup_cancel">Cancel</button>
        <button class="btn primary" id="sup_save">Suppress</button>
      </div>`);
    $("#sup_cancel").addEventListener("click", closeModal);
    $("#sup_save").addEventListener("click", async () => {
      try {
        await api("/api/suppressions", {body: {
          email: $("#sup_email").value.trim(), domain: $("#sup_domain").value.trim(),
          reason: $("#sup_reason").value, note: $("#sup_note").value.trim()}});
        closeModal(); toast("Suppression added", "ok"); views.suppressions(el);
      } catch (e) { toast(e.message, "bad"); }
    });
  });
  $$("[data-del]", el).forEach((b) => b.addEventListener("click", async () => {
    if (!(await confirmDialog("Remove this suppression? Opt-outs should generally stay.",
          {title: "Remove suppression", confirmLabel: "Remove", danger: true}))) return;
    await api(`/api/suppressions/${b.dataset.del}`, {method: "DELETE"});
    toast("Suppression removed", "ok"); views.suppressions(el);
  }));
};

/* ---------------- import / export ---------------- */

views.data = async (el) => {
  el.innerHTML = `
    <h1>Import / Export</h1>
    <p class="page-sub">Everything happens locally — files never leave this machine.</p>

    <div class="grid-2">
      <div>
        <div class="card">
          <div class="card-head"><div class="grow"><h2>Import contacts</h2>
            <p class="card-sub">CSV with headers: first_name, last_name, title, email, company_name,
            company_domain… Common synonyms accepted. Duplicate emails update the existing contact
            (reported as “updated”). Max 5,000 rows; oversized fields reject that row.</p></div></div>
          <textarea id="imp_contacts" rows="7" placeholder="first_name,last_name,title,email,company_name,company_domain"></textarea>
          <div class="rc-actions" style="margin-top:10px">
            <button class="btn sm" id="loadSample">Load example rows</button>
            <button class="btn sm primary" id="runContacts">Import contacts</button>
          </div>
          <div id="resContacts" style="margin-top:10px"></div>
        </div>
        <div class="card">
          <div class="card-head"><div class="grow"><h2>Import companies</h2>
            <p class="card-sub">Headers: name, domain, industry, size, location, website, signals, notes.
            Duplicate name+domain updates the existing company.</p></div></div>
          <textarea id="imp_companies" rows="5" placeholder="name,domain,industry,size,location"></textarea>
          <div class="rc-actions" style="margin-top:10px">
            <button class="btn sm primary" id="runCompanies">Import companies</button>
          </div>
          <div id="resCompanies" style="margin-top:10px"></div>
        </div>
      </div>
      <div>
        <div class="card">
          <div class="card-head"><div class="grow"><h2>Export</h2>
            <p class="card-sub">Downloads a CSV of the current local data. Exported cells are sanitized
            against spreadsheet formula injection (leading = + - @ get a leading apostrophe).</p></div></div>
          <div class="rc-actions">
            <a class="btn sm primary" href="/api/export/contacts?download=1" download>Export contacts CSV</a>
            <a class="btn sm primary" href="/api/export/companies?download=1" download>Export companies CSV</a>
          </div>
        </div>
        <div class="card">
          <div class="card-head"><div class="grow"><h2>Sample data</h2>
            <p class="card-sub">Loads the synthetic demo set — only when the database is completely
            empty. Existing data is never deleted or overwritten.</p></div></div>
          <button class="btn" id="reseed">Load sample data</button>
          <div class="field-hint" style="margin-top:8px" id="reseedNote">
            If any companies, contacts, campaigns, messages, suppressions or meetings exist, this is a no-op.</div>
        </div>
      </div>
    </div>`;

  $("#loadSample").addEventListener("click", () => {
    $("#imp_contacts").value =
      "first_name,last_name,title,email,company_name,company_domain\n" +
      "Jordan,Fields,Ops Manager,jordan.fields@brightline.example,Brightline Co,brightline.example\n" +
      "Casey,Rivera,VP Sales,casey.rivera@brightline.example,Brightline Co,brightline.example\n" +
      "=HYPERLINK(\"http://evil.example\",\"click\"),Eve,CEO,=cmd|'/c calc'!A0@x.example,Formula Test,formula.example";
  });
  $("#runContacts").addEventListener("click", async () => {
    try {
      const r = await api("/api/import/contacts", {body: {csv: $("#imp_contacts").value}, timeout: 120000});
      $("#resContacts").innerHTML = importResult(r);
      toast(`Imported: ${r.created} created, ${r.updated} updated, ${r.skipped.length} skipped`, "ok");
    } catch (e) { toast(e.message, "bad"); }
  });
  $("#runCompanies").addEventListener("click", async () => {
    try {
      const r = await api("/api/import/companies", {body: {csv: $("#imp_companies").value}, timeout: 120000});
      $("#resCompanies").innerHTML = importResult(r);
      toast(`Imported: ${r.created} created, ${r.updated} updated, ${r.skipped.length} skipped`, "ok");
    } catch (e) { toast(e.message, "bad"); }
  });
  $("#reseed").addEventListener("click", async () => {
    try {
      const r = await api("/api/reseed", {body: {}});
      toast(r.note, r.seeded ? "ok" : "");
      if (r.seeded) navigate();
    } catch (e) { toast(e.message, "bad"); }
  });
};

function importResult(r) {
  return `<div class="notice ok" style="margin:0"><div>
    <strong>${r.created} created · ${r.updated} updated · ${r.skipped.length} skipped.</strong>
    ${r.warnings.length ? "<br>Warnings: " + esc(r.warnings.join("; ")) : ""}
    ${r.skipped.length ? "<br>" + r.skipped.slice(0, 5).map((s) => `row ${s.line}: ${esc(s.reason)}`).join("<br>") +
      (r.skipped.length > 5 ? `<br>…and ${r.skipped.length - 5} more` : "") : ""}
  </div></div>`;
}

/* ---------------- roadmap ---------------- */

views.guide = async (el) => {
  el.innerHTML = `
    <div class="page-head"><div class="grow">
      <h1>Guide — how to use this</h1>
      <p class="page-sub">The short version: add who you're emailing, write a
      campaign, then review &amp; send. Nothing is ever emailed until you approve it.</p>
    </div></div>

    <div class="md card">
      <h2>Quick start (5 steps)</h2>
      <ol>
        <li><strong>Connect your mailbox.</strong> Go to
          <a href="#/mailbox">My Mailbox</a>, add your SMTP/IMAP details and verify
          both. Emails send <em>from</em> this mailbox; it's encrypted at rest.</li>
        <li><strong>Add contacts.</strong> Add them under
          <a href="#/contacts">Contacts</a> (linked to a
          <a href="#/companies">Company</a>), or bulk-load a spreadsheet from
          <a href="#/data">Import / Export</a> — so you're not typing them one by
          one. Each contact needs a valid email.</li>
        <li><strong>Create a campaign.</strong> Under
          <a href="#/campaigns">Campaigns</a>, click <em>+ New campaign</em>. Set the
          from-name/email, a step with a subject and body (use tokens like
          <code>{{first_name}}</code>), and your safety settings (quiet hours,
          timezone, daily limit).</li>
        <li><strong>Review &amp; send.</strong> On the campaign row click
          <strong>Review &amp; send</strong>. Pick who gets it (whole companies at
          once), then you'll see every email's exact sender, recipient, subject and
          body on one screen.</li>
        <li><strong>Approve.</strong> Click <em>Approve &amp; simulate</em> to dry-run
          (nothing is emailed), or <em>Approve &amp; send (live)</em> to actually
          send over your mailbox. Done.</li>
      </ol>

      <h2>The one rule: nothing sends without your approval</h2>
      <p>Every draft starts as <em>pending approval</em>. Sending only ever goes out
      for drafts you approved, bound to the <strong>exact text and recipient</strong>
      you saw. If you edit a draft after opening the review screen, that one is
      <strong>held</strong> (it needs a fresh look) while the rest of the batch
      proceeds. On top of that, every send pass still honors opt-outs
      (<a href="#/suppressions">Suppressions</a>), quiet hours and your daily limit.</p>

      <h2>Choosing contacts</h2>
      <p>In <strong>Review &amp; send</strong>, the picker groups contacts by company.
      Tick a <strong>company header</strong> to take everyone in it at once, search by
      name / email / company, or use <em>Select all / none</em>. Only the contacts you
      pick get a draft.</p>

      <h2>Writing the emails</h2>
      <p>By default, drafts are filled from your campaign template with tokens like
      <code>{{first_name}}</code> and <code>{{company}}</code> swapped in.${AI_DRAFTING ? `
      You can also tick <strong>“✨ Write each draft with AI”</strong> in the picker to
      have Claude write each one — they still land in the review queue for your
      approval, exactly like template drafts.` : `
      <em>Want AI to write each email? Add your own API key under
      <a href="#/mailbox">My Mailbox → AI drafting</a> — use OpenRouter with a free
      model for no cost, or Anthropic. Then a “✨ Write each draft with AI” option
      appears in the picker. Your key is encrypted and drafts still need your
      approval.</em>`}
      You can edit any draft on the review screen before approving.</p>

      <h2>Simulate vs. live</h2>
      <ul>
        <li><strong>Approve &amp; simulate</strong> — runs the full pipeline
          (approval → suppression → quiet hours → daily limit) and marks drafts sent
          <em>locally only</em>. No email leaves. Use it to rehearse safely.</li>
        <li><strong>Approve &amp; send (live)</strong> — actually emails over your
          verified mailbox. ${LIVE ? "Live sending is enabled on this server." : "Needs a verified mailbox connected under My Mailbox."}</li>
      </ul>

      <h2>After you send</h2>
      <ul>
        <li><strong>Replies &amp; bounces</strong> are detected from your mailbox
          (IMAP): a reply pauses that contact's sequence; a bounce auto-adds the
          address to <a href="#/suppressions">Suppressions</a>.</li>
        <li><strong>Autonomous engine</strong> (optional) — a scheduled worker drips
          due follow-ups and checks replies for you. Opt in with a worker token.</li>
        <li><strong>Dashboard</strong> — see the funnel and recent activity on the
          <a href="#/dashboard">Dashboard</a>.</li>
      </ul>

      <h2>Keeping deliverability healthy</h2>
      <ul>
        <li>Set a realistic <strong>daily limit</strong> and <strong>quiet hours</strong>
          on each campaign — the send pass enforces both.</li>
        <li>Check <a href="#/domain">Sending domain</a> for SPF/DMARC health.</li>
        <li>Honor opt-outs — unsubscribes and bounces land in
          <a href="#/suppressions">Suppressions</a> and are skipped automatically.</li>
      </ul>

      <p class="field-hint" style="margin-top:14px">Want the engineering view of what's
      built vs. planned? See the <a href="#/roadmap">Roadmap</a>.</p>
    </div>`;
};

views.roadmap = async (el) => {
  el.innerHTML = `
    <h1>Roadmap</h1>
    <p class="page-sub">What works today, and the honest order of what comes next.</p>
    <div class="md card">
      <h2>Working now (v0.1 vertical slice)</h2>
      <ul>
        <li><strong>Prospecting lists</strong> — companies with signal tags, search + industry/signal filters.</li>
        <li><strong>Contacts</strong> — CRUD, company linking, syntax-only email checks with clear labels.</li>
        <li><strong>CSV import/export</strong> — header synonyms, duplicate handling, formula-injection-safe export, row/field limits.</li>
        <li><strong>Campaigns</strong> — sequences with token templates, fallbacks, and safety settings.</li>
        <li><strong>Review queue</strong> — approval-by-default, per-draft edit/approve/schedule/skip.</li>
        <li><strong>Safeguards</strong> — suppressions (email/domain), quiet hours, daily limits, bounce auto-suppression — enforced on every dispatch pass.</li>
        <li><strong>Dispatch</strong> — ${LIVE?"live SMTP sending behind the approval gate, plus a labeled dry-run simulation":"clearly labeled simulation; exercises the full pipeline without email"}.</li>
        <li><strong>My Mailbox</strong> — each member connects their own SMTP/IMAP (encrypted at rest), verifies both, and campaigns send from it.</li>
        <li><strong>Reply &amp; bounce detection</strong> — IMAP poll matches replies/bounces by Message-ID; replies pause the sequence, bounces auto-suppress.</li>
        <li><strong>Autonomous engine</strong> — a scheduled worker drips due follow-ups from each member's mailbox and checks replies automatically (opt-in via a worker token).</li>
        <li><strong>Email verification (MX)</strong> &amp; <strong>live domain health</strong> — real DNS checks for mail servers (MX) and published SPF/DMARC, when the server has DNS enabled.</li>
        <li><strong>Dashboard</strong> — funnel, activity, meetings.</li>
      </ul>
      <h2>Next (planned, not implemented)</h2>
      <ul>
        <li><strong>Contact enrichment / signal prospecting</strong> — pull titles/emails/company signals from an external provider. <em>Requires a vendor + API key; nothing wired.</em></li>
        <li><strong>Per-mailbox SMTP handshake</strong> — an optional RCPT probe for individual-mailbox existence (beyond domain MX), behind an allowlist. <em>Not built.</em></li>
        <li><strong>Integrations</strong> — calendar sync, CRM export. <em>Later.</em></li>
      </ul>
      <h2>Non-goals</h2>
      <ul>
        <li>Scraping or purchasing contact data inside the app; compliance remains the operator's responsibility.</li>
        <li>Sending without per-message approval — human approval stays mandatory by design.</li>
      </ul>
    </div>`;
};

/* ---------------- auth (membership login) ---------------- */

function syncUserChip() {
  const chip = document.getElementById("userChip");
  const btn = document.getElementById("logoutBtn");
  if (ME) {
    chip.textContent = ME.display_name || ME.email;
    chip.hidden = false;
    btn.hidden = false;
  } else {
    chip.hidden = true;
    btn.hidden = true;
  }
}

// Header mode chip: honest in both modes — "nothing is sent" in simulation,
// a live-sending warning when OUTREACH_SEND_LIVE is on.
function syncModeChip() {
  const chip = document.getElementById("modeChip");
  const text = document.getElementById("modeChipText");
  if (!chip || !text) return;
  if (LIVE) {
    chip.classList.add("live");
    chip.title = "Live sending is ON — approved emails in active campaigns are really sent.";
    text.textContent = "Live sending ON";
  } else {
    chip.classList.remove("live");
    chip.title = "No sender is connected yet, so nothing can be sent. Approved emails wait.";
    text.textContent = "No sender connected";
  }
}

// Sidebar workspace switcher (new view only). Label comes from ME (cheap, no
// fetch); the workspace list is fetched lazily when the menu is opened.
function renderWorkspaceSwitcher() {
  const box = document.getElementById("wsSwitch");
  if (!box) return;
  const isNew = document.body.dataset.ui === "new";
  if (!ME || !isNew) { box.hidden = true; return; }
  box.hidden = false;
  const owned = ME.workspace_owned !== false;
  const name = ME.workspace_name || ME.display_name || ME.email || "Workspace";
  const nameEl = document.getElementById("wsSwitchName");
  if (nameEl) nameEl.textContent = name;
  const subEl = box.querySelector(".ws-switch-sub");
  if (subEl) subEl.textContent = owned ? "your workspace" : "shared workspace";
  const ic = document.getElementById("wsSwitchIc");
  if (ic) ic.innerHTML = `<svg viewBox="0 0 24 24" aria-hidden="true">${owned
    ? '<path d="M3 11l9-7 9 7M5 10v10h5v-6h4v6h5V10"/>'
    : '<circle cx="9" cy="8" r="3.5"/><path d="M2.5 20a6.5 6.5 0 0113 0M17 4.6a3.5 3.5 0 010 6.8M21.5 20a6.5 6.5 0 00-4.5-6.2"/>'}</svg>`;
}

function wireWorkspaceSwitcher() {
  const btn = document.getElementById("wsSwitchBtn");
  const menu = document.getElementById("wsSwitchMenu");
  if (!btn || !menu || btn.dataset.wired) return;
  btn.dataset.wired = "1";
  const close = () => { menu.hidden = true; btn.setAttribute("aria-expanded", "false"); };
  btn.addEventListener("click", async (e) => {
    e.stopPropagation();
    if (!menu.hidden) { close(); return; }
    menu.innerHTML = '<div class="ws-switch-loading">Loading…</div>';
    menu.hidden = false; btn.setAttribute("aria-expanded", "true");
    try {
      const r = await api("/api/workspaces");
      const list = (r.workspaces || []).map((w) => `
        <button class="ws-switch-item${w.owner === r.active ? " on" : ""}" data-ws="${esc(w.owner)}" type="button">
          <span class="ws-switch-item-txt"><span class="ws-switch-item-name">${esc(w.name)}</span>
            <span class="ws-switch-item-sub">${w.owned ? "Your workspace" : "Shared · " + esc(w.role)}</span></span>
          ${w.owner === r.active ? '<span class="ws-switch-check">✓</span>' : ""}</button>`).join("");
      menu.innerHTML = list + '<a class="ws-switch-manage" href="#/members">Manage workspace →</a>';
      menu.querySelectorAll("[data-ws]").forEach((b) => b.addEventListener("click", async () => {
        if (b.classList.contains("on")) { close(); return; }
        b.disabled = true;
        try { await api("/api/workspace/switch", { body: { workspace: b.dataset.ws } }); location.reload(); }
        catch (err) { b.disabled = false; toast(err.message, "bad"); }
      }));
      const manage = menu.querySelector(".ws-switch-manage");
      if (manage) manage.addEventListener("click", close);
    } catch (err) {
      menu.innerHTML = `<div class="ws-switch-loading">${esc(err.message)}</div>`;
    }
  });
  document.addEventListener("click", (e) => {
    if (!menu.hidden && !e.target.closest("#wsSwitch")) close();
  });
}

views.login = async (el) => {
  let hasUsers = true, openSignup = false;
  try {
    const st = await api("/api/auth/status");
    hasUsers = st.has_users;
    openSignup = !!st.open_signup;
  } catch { /* ignore */ }

  // "register" when there is no account yet (forced first-run setup), or when
  // the visitor chooses to create one and open sign-up is enabled; otherwise
  // "login". The toggle only appears once an account exists AND open sign-up
  // is on (nothing to switch to during first-run setup).
  let mode = hasUsers ? "login" : "register";

  const submit = async (ev) => {
    if (ev) ev.preventDefault();
    const isReg = mode === "register";
    const email = document.getElementById("lg_email").value.trim();
    const password = document.getElementById("lg_pass").value;
    if (!email) return toast("Enter your email", "bad");
    if (!password) return toast("Enter a password", "bad");
    if (isReg) {
      if (password.length < 10) return toast("Password must be at least 10 characters", "bad");
      if (password !== document.getElementById("lg_confirm").value) {
        return toast("Passwords do not match", "bad");
      }
    }
    try {
      const path = isReg ? "/api/auth/register" : "/api/auth/login";
      const body = isReg
        ? {email, password, display_name: document.getElementById("lg_name").value.trim()}
        : {email, password};
      const r = await api(path, {body});
      ME = r.user;
      // Everything boot() learns about a member, which it could not know yet.
      await Promise.all([refreshLive(), refreshAiStatus()]);
      if (window.OutreachUI && window.OutreachUI.refresh) window.OutreachUI.refresh();
      refreshReviewBadge();
      syncUserChip();
      toast(`Signed in as ${ME.email}`, "ok");
      location.hash = "#/dashboard";
    } catch (e) { toast(e.message, "bad"); }
  };

  const render = () => {
    const isReg = mode === "register";
    const canToggle = hasUsers && openSignup;
    const form = !isReg ? `
      <label for="lg_email">Email</label>
      <input type="email" id="lg_email" maxlength="254" autocomplete="username">
      <label for="lg_pass">Password</label>
      <input type="password" id="lg_pass" autocomplete="current-password">`
      : `
      <label for="lg_email">Email</label>
      <input type="email" id="lg_email" maxlength="254" autocomplete="username">
      <label for="lg_name">Display name <span class="label-opt">optional</span></label>
      <input type="text" id="lg_name" maxlength="120">
      <label for="lg_pass">Password</label>
      <input type="password" id="lg_pass" autocomplete="new-password">
      <div class="field-hint">At least 10 characters.</div>
      <label for="lg_confirm">Confirm password</label>
      <input type="password" id="lg_confirm" autocomplete="new-password">`;
    const title = isReg ? (hasUsers ? "Create an account" : "Create your account") : "Sign in";
    const sub = isReg
      ? (hasUsers ? "Create a new account for this workspace."
                  : "Set up the first member account for this workspace.")
      : "Sign in to your Outreach workspace.";
    const toggle = canToggle ? `
        <p class="login-toggle">
          ${isReg ? "Already have an account?" : "Need an account?"}
          <a href="#" id="lg_toggle">${isReg ? "Sign in" : "Create one"}</a>
        </p>` : "";
    el.innerHTML = `
      <div class="login-wrap">
        <div class="card login-card">
          <h2 class="login-title">${title}</h2>
          <p class="login-sub">${sub}</p>
          <form id="lg_form" novalidate>
            ${form}
            ${isReg ? `<p class="login-terms">By creating an account, you agree to the <a href="/terms" target="_blank" rel="noopener noreferrer">Terms and Conditions</a> and <a href="/privacy" target="_blank" rel="noopener noreferrer">Privacy Policy</a>.</p>` : ""}
            <button type="submit" class="btn primary login-submit" id="lg_go">${
              isReg ? "Create account" : "Sign in"}</button>
          </form>
          <p class="login-legal"><a href="/terms" target="_blank" rel="noopener noreferrer">Terms</a><span aria-hidden="true">·</span><a href="/privacy" target="_blank" rel="noopener noreferrer">Privacy</a></p>
          ${toggle}
        </div>
      </div>`;
    document.getElementById("lg_form").addEventListener("submit", submit);
    if (canToggle) {
      document.getElementById("lg_toggle").addEventListener("click", (ev) => {
        ev.preventDefault();
        mode = isReg ? "login" : "register";
        render();
      });
    }
  };

  render();
};

/* ---------------- members (management) ---------------- */

views.members = async (el) => {
  const data = await api("/api/members");
  const members = data.members || [];
  const total = members.length;
  const rows = members.map((u) => {
    const isSelf = ME && ME.email === u.email;
    const status = u.locked
      ? '<span class="chip warn">locked</span>'
      : '<span class="chip ok">active</span>';
    const actions = [
      `<button class="btn sm" data-view="${u.id}">View</button>`,
      `<button class="btn sm" data-edit="${u.id}">Edit</button>`,
      u.locked ? `<button class="btn sm" data-unlock="${u.id}">Unlock</button>` : "",
      (isSelf || total <= 1) ? ""
        : `<button class="btn sm danger" data-remove="${u.id}" data-email="${esc(u.email)}">Remove</button>`,
    ].filter(Boolean).join(" ");
    return `<tr>
      <td><span class="cell-main">${esc(u.display_name || "—")}</span>${
        isSelf ? ' <span class="chip dim">you</span>' : ""}
        <div class="cell-sub">${esc(u.email)}</div></td>
      <td>${status}</td>
      <td>${esc(fmtWhen(u.created_at))}</td>
      <td class="num">${actions}</td>
    </tr>`;
  }).join("") || '<tr><td colspan="4" class="empty">No members yet.</td></tr>';

  el.innerHTML = `
    <div class="page-head">
      <div class="grow"><h1>Members</h1>
        <p class="page-sub">Accounts that can sign in to this workspace. Passwords are
        scrypt-hashed; sessions are HttpOnly cookies. Every data endpoint requires a member.</p></div>
      <button class="btn primary" id="mb_add">Add member</button>
    </div>
    <div class="card" style="padding:0">
      <div class="table-wrap"><table class="tbl">
        <thead><tr><th>Member</th><th>Status</th><th>Added</th><th class="num">Actions</th></tr></thead>
        <tbody>${rows}</tbody></table></div>
    </div>
    <p class="field-hint" style="margin-top:10px">You can't remove your own account or the last
    remaining member — that would lock everyone out. A <strong>locked</strong> member hit the login
    throttle (5 failed attempts → 15-minute lock); <strong>Unlock</strong> clears it immediately.</p>`;

  document.getElementById("mb_add").addEventListener("click", () => addMemberForm(el));
  el.querySelectorAll("[data-view]").forEach((b) =>
    b.addEventListener("click", () => memberView(el, b.dataset.view)));
  el.querySelectorAll("[data-edit]").forEach((b) =>
    b.addEventListener("click", () => memberEditForm(el, b.dataset.edit)));
  el.querySelectorAll("[data-unlock]").forEach((b) =>
    b.addEventListener("click", async () => {
      try {
        await api(`/api/members/${b.dataset.unlock}/unlock`, {body: {}});
        toast("Member unlocked", "ok"); views.members(el);
      } catch (e) { toast(e.message, "bad"); }
    }));
  el.querySelectorAll("[data-remove]").forEach((b) =>
    b.addEventListener("click", async () => {
      if (!(await confirmDialog(`Remove ${b.dataset.email}? Their sessions end immediately.`,
            {title: "Remove member", confirmLabel: "Remove", danger: true}))) return;
      try {
        await api(`/api/members/${b.dataset.remove}`, {method: "DELETE"});
        toast("Member removed", "ok"); views.members(el);
      } catch (e) { toast(e.message, "bad"); }
    }));
};

function addMemberForm(el) {
  openModal("Add member", `
    <label for="mb_email">Email</label>
    <input type="email" id="mb_email" maxlength="254">
    <label for="mb_name">Display name <span class="label-opt">optional</span></label>
    <input type="text" id="mb_name" maxlength="120">
    <label for="mb_pass">Password</label>
    <input type="password" id="mb_pass" autocomplete="new-password">
    <div class="field-hint">At least 10 characters.</div>
    <label for="mb_confirm">Confirm password</label>
    <input type="password" id="mb_confirm" autocomplete="new-password">
    <div class="modal-actions">
      <button class="btn" id="mb_cancel">Cancel</button>
      <button class="btn primary" id="mb_save">Add member</button>
    </div>`);
  document.getElementById("mb_cancel").addEventListener("click", closeModal);
  document.getElementById("mb_save").addEventListener("click", async () => {
    const email = document.getElementById("mb_email").value.trim();
    const password = document.getElementById("mb_pass").value;
    const display_name = document.getElementById("mb_name").value.trim();
    if (!email) return toast("Enter an email", "bad");
    if (password.length < 10) return toast("Password must be at least 10 characters", "bad");
    if (password !== document.getElementById("mb_confirm").value) {
      return toast("Passwords do not match", "bad");
    }
    try {
      await api("/api/members", {body: {email, password, display_name}});
      closeModal(); toast("Member added", "ok"); views.members(el);
    } catch (e) { toast(e.message, "bad"); }
  });
}

async function memberView(el, id) {
  let m;
  try { m = (await api(`/api/members/${id}`)).member; }
  catch (e) { return toast(e.message, "bad"); }
  const status = m.locked
    ? '<span class="chip warn">locked</span>'
    : '<span class="chip ok">active</span>';
  openModal("Member", `
    <div style="display:grid;gap:10px">
      <div><div class="cell-sub">Display name</div>
        <div class="cell-main">${esc(m.display_name || "—")}</div></div>
      <div><div class="cell-sub">Email</div>
        <div style="font-family:var(--mono);font-size:13px">${esc(m.email)}</div></div>
      <div><div class="cell-sub">Status</div>${status}</div>
      <div><div class="cell-sub">Added</div>${esc(fmtWhen(m.created_at))}</div>
      <div><div class="cell-sub">Owns</div>
        <div>${m.companies_count} companies · ${m.contacts_count} contacts · ${m.campaigns_count} campaigns</div></div>
    </div>
    <div class="modal-actions">
      <button class="btn" id="mv_close">Close</button>
      <button class="btn primary" id="mv_edit">Edit</button>
    </div>`);
  $("#mv_close").addEventListener("click", closeModal);
  $("#mv_edit").addEventListener("click", () => memberEditForm(el, id, m));
}

async function memberEditForm(el, id, prefetched = null) {
  let m = prefetched;
  if (!m) {
    try { m = (await api(`/api/members/${id}`)).member; }
    catch (e) { return toast(e.message, "bad"); }
  }
  openModal("Edit member", `
    <label>Email</label>
    <input type="email" value="${esc(m.email)}" disabled>
    <div class="field-hint">Email can't be changed.</div>
    <label for="me_name">Display name <span class="label-opt">optional</span></label>
    <input type="text" id="me_name" maxlength="120" value="${esc(m.display_name || "")}">
    <label for="me_pass">New password <span class="label-opt">optional</span></label>
    <input type="password" id="me_pass" autocomplete="new-password">
    <div class="field-hint">Leave blank to keep the current password. At least 10 characters.</div>
    <label for="me_confirm">Confirm new password</label>
    <input type="password" id="me_confirm" autocomplete="new-password">
    <div class="modal-actions">
      <button class="btn" id="me_cancel">Cancel</button>
      <button class="btn primary" id="me_save">Save</button>
    </div>`);
  $("#me_cancel").addEventListener("click", closeModal);
  $("#me_save").addEventListener("click", async () => {
    const display_name = $("#me_name").value.trim();
    const password = $("#me_pass").value;
    const body = { display_name };
    if (password) {
      if (password.length < 10) return toast("Password must be at least 10 characters", "bad");
      if (password !== $("#me_confirm").value) return toast("Passwords do not match", "bad");
      body.password = password;
    }
    try {
      await api(`/api/members/${id}`, { method: "PUT", body });
      closeModal(); toast("Member updated", "ok"); views.members(el);
    } catch (e) { toast(e.message, "bad"); }
  });
}

/* ---------------- sending domain ---------------- */

views.domain = async (el) => {
  const data = await api("/api/domains");
  const saved = data.domains;
  const rows = saved.map((d) => `
    <tr>
      <td><span class="cell-main" style="font-family:var(--mono)">${esc(d.domain)}</span></td>
      <td><span class="chip ${d.role === "sending" ? "accent" : "dim"}">${esc(d.role)}</span></td>
      <td>${esc(fmtWhen(d.created_at))}</td>
      <td class="num"><button class="btn sm" data-del-domain="${d.id}">Remove</button></td>
    </tr>`).join("") || '<tr><td colspan="4" class="empty">No domains saved yet.</td></tr>';

  el.innerHTML = `
    <div class="page-head">
      <div class="grow"><h1>Sending domain</h1>
        <p class="page-sub">Save the domains you send from, and get DNS record guidance
        (SPF / DKIM / DMARC) for each.</p></div>
    </div>
    <div class="notice warn">
      <svg viewBox="0 0 24 24" class="ic"><circle cx="12" cy="12" r="9"/><path d="M12 8v5m0 3h.01"/></svg>
      <div><strong>Guidance only — nothing is verified.</strong> This build performs no DNS
      lookups and cannot confirm any record exists or is correct, and it does not send email.
      Publishing DNS records affects your domain's mail deliverability; check with your DNS
      host before applying anything shown here.</div>
    </div>
    <div class="card" style="padding:0">
      <div class="card-head" style="padding:14px 16px 0;margin-bottom:0"><div class="grow"><h2>Your domains</h2></div></div>
      <div class="table-wrap" style="margin-top:8px"><table class="tbl">
        <thead><tr><th>Domain</th><th>Role</th><th>Added</th><th class="num">Actions</th></tr></thead>
        <tbody>${rows}</tbody></table></div>
      <div style="padding:12px 16px">
        <label>Add a domain</label>
        <div class="toolbar" style="margin-bottom:0">
          <input type="text" id="dm_domain" maxlength="253" placeholder="example.com" style="max-width:280px">
          <select id="dm_role" style="width:auto">
            <option value="sending">sending domain</option>
            <option value="email">email domain</option>
          </select>
          <button class="btn primary sm" id="dm_add">Save domain</button>
        </div>
        <div class="field-hint">Syntactically validated only — saving does not verify ownership.</div>
      </div>
    </div>
    <div class="card">
      <div class="card-head"><div class="grow"><h2>DNS record guidance</h2>
        <p class="card-sub">Templates for the domain you send from. Copy-paste shapes, not verified values.</p></div></div>
      <div class="toolbar">
        <input type="text" id="dr_domain" maxlength="253" placeholder="example.com" style="max-width:240px" list="dm_saved">
        <datalist id="dm_saved">${saved.map((d) => `<option value="${esc(d.domain)}">`).join("")}</datalist>
        <input type="email" id="dr_rua" maxlength="254" placeholder="reports@example.com (for DMARC)" style="max-width:240px">
        <select id="dr_provider" style="width:auto">
          <option value="">No provider chosen</option>
          <option value="google_workspace">Google Workspace</option>
          <option value="microsoft_365">Microsoft 365</option>
          <option value="sendgrid">SendGrid</option>
          <option value="mailgun">Mailgun</option>
          <option value="zoho">Zoho</option>
        </select>
        <button class="btn primary sm" id="dr_go">Generate records</button>
      </div>
      <div id="dr_out"></div>
    </div>`;

  document.getElementById("dm_add").addEventListener("click", async () => {
    try {
      await api("/api/domains", {body: {
        domain: document.getElementById("dm_domain").value.trim(),
        role: document.getElementById("dm_role").value}});
      toast("Domain saved", "ok");
      views.domain(el);
    } catch (e) { toast(e.message, "bad"); }
  });
  el.querySelectorAll("[data-del-domain]").forEach((b) =>
    b.addEventListener("click", async () => {
      if (!(await confirmDialog("Remove this sending domain?",
            {title: "Remove domain", confirmLabel: "Remove", danger: true}))) return;
      await api(`/api/domains/${b.dataset.delDomain}`, {method: "DELETE"});
      toast("Domain removed", "ok");
      views.domain(el);
    }));
  document.getElementById("dr_go").addEventListener("click", async () => {
    const p = new URLSearchParams();
    p.set("domain", document.getElementById("dr_domain").value.trim());
    if (document.getElementById("dr_rua").value.trim())
      p.set("rua", document.getElementById("dr_rua").value.trim());
    if (document.getElementById("dr_provider").value)
      p.set("provider", document.getElementById("dr_provider").value);
    try {
      const r = await api(`/api/domain-records?${p.toString()}`);
      const rec = (key, title) => {
        const x = r.records[key];
        return `<div class="card" style="margin-top:10px">
          <div class="card-head"><div class="grow"><h2>${title}</h2></div></div>
          <div style="font-family:var(--mono);font-size:12.5px;background:var(--bg);
               border:1px solid var(--border-soft);border-radius:7px;padding:10px 12px;
               overflow-x:auto;white-space:pre">${esc(x.record)}</div>
          ${x.warnings.map((w) => `<div class="token-warn" style="display:block">${esc(w)}</div>`).join("")}
          ${x.note ? `<p class="card-sub" style="margin-top:6px">${esc(x.note)}</p>` : ""}
        </div>`;
      };
      const liveBlock = () => {
        const L = r.live;
        if (!L || !L.checked) return "";
        const yn = (ok, found) => found
          ? `<span class="chip ${ok ? "ok" : "warn"}">${ok ? "published" : "found — review"}</span>`
          : `<span class="chip bad">missing</span>`;
        const mxOk = L.mx && L.mx.found;
        const spf = L.spf || {}, dmarc = L.dmarc || {};
        const row = (label, chip, detail) => `<tr><td class="cell-sub">${label}</td>
          <td>${chip}${detail ? `<div style="font-family:var(--mono);font-size:12px;color:var(--text-dim);margin-top:3px;word-break:break-all">${esc(detail)}</div>` : ""}</td></tr>`;
        return `<div class="card" style="margin-top:10px">
          <div class="card-head"><div class="grow"><h2>Live DNS status</h2>
            <p class="card-sub">What is actually published for <strong>${esc(r.domain)}</strong> right now.</p></div></div>
          <table class="tbl">
            ${row("MX (mail servers)", yn(mxOk, mxOk), mxOk ? (L.mx.hosts||[]).join(", ") : (L.mx && L.mx.error) || "no MX record")}
            ${row("SPF", yn(spf.ok, spf.found), spf.value || spf.note || spf.error || "")}
            ${row("DMARC", yn(!!dmarc.policy, dmarc.found), dmarc.found ? `policy: p=${dmarc.policy||"?"} — ${dmarc.value||""}` : (dmarc.note || dmarc.error || ""))}
          </table>
          <p class="card-sub" style="margin-top:6px">DKIM is selector-specific and can't be auto-detected — copy the record from your provider.</p>
        </div>`;
      };
      document.getElementById("dr_out").innerHTML = `
        ${liveBlock()}
        ${rec("spf", "SPF (who may send as this domain)")}
        ${rec("dkim", "DKIM (signature key from your provider)")}
        ${rec("dmarc", "DMARC (policy + reports)")}
        <div class="card" style="margin-top:10px">
          <div class="card-head"><div class="grow"><h2>Manual checklist</h2>
            <p class="card-sub">${MX_VERIFY ? "MX/SPF/DMARC are auto-checked above; verify the rest yourself." : "Verify each item yourself — this server checks nothing for you."}</p></div></div>
          <ul class="md" style="margin:6px 0 0">${r.checklist.map((c) =>
            `<li><label style="display:flex;gap:8px;align-items:center;margin:4px 0">
             <input type="checkbox" style="width:auto"><span>${esc(c)}</span></label></li>`).join("")}</ul>
        </div>`;
    } catch (e) { toast(e.message, "bad"); }
  });
};

/* ---------------- boot ---------------- */

/* Singular detail routes: #/company/<id> and #/contact/<id> reuse the list
   views, which render detail pages when an id is supplied. (views.campaign
   is defined separately; #/campaign/<id> has its own view.) */
views.company = (el, arg) => views.companies(el, arg);
views.contact = (el, arg) => views.contacts(el, arg);

document.getElementById("logoutBtn").addEventListener("click", async () => {
  try { await api("/api/auth/logout", {body: {}}); } catch { /* ignore */ }
  ME = null;
  syncUserChip();
  toast("Signed out");
  location.hash = "#/login";
});

// AI drafting is per-member: enabled only when THIS member has saved a key.
async function refreshAiStatus() {
  try {
    const s = await api("/api/ai/key");
    AI_DRAFTING = !!s.configured;
    AI_AVAILABLE = AI_AVAILABLE || !!s.available;
  } catch { AI_DRAFTING = false; }
}

// Can THIS member's mail really go out? True with a verified mailbox or a
// sending domain connected to a verified email provider — the same senders the
// server would use — or when the deployment itself sends.
let SERVER_LIVE = false;
async function refreshLive() {
  LIVE = SERVER_LIVE;
  if (!LIVE && ME) {
    try {
      const r = await api("/api/senders");
      LIVE = (r.senders || []).some((s) => s.via === "mailbox")
        || (r.domains || []).some((d) => d.connected && d.provider_verified && d.default_from);
    } catch { /* keep the cautious answer */ }
  }
  syncModeChip();
}

(async function boot() {
  try { ME = (await api("/api/auth/me")).user; } catch { ME = null; }
  try { const meta = await api("/api/meta"); AI_AVAILABLE = !!meta.ai_available; SERVER_LIVE = !!meta.send_live; MX_VERIFY = !!meta.mx_verification; }
  catch { AI_AVAILABLE = false; MX_VERIFY = false; }
  await Promise.all([refreshLive(), ME ? refreshAiStatus() : null]);
  // Now that the member is known, apply THEIR saved view choice (new/legacy).
  if (window.OutreachUI && window.OutreachUI.refresh) window.OutreachUI.refresh();
  syncModeChip();
  syncUserChip();
  wireWorkspaceSwitcher();
  navigate();
  if (ME) { refreshReviewBadge(); window.refreshCampaignAlerts?.(); window.refreshRepliesBadge?.(); }
})();
