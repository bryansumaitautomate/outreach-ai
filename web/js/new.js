/* Outreach — new workspace (the default view).
   Vanilla JS, no framework. This file ADDS a second set of screens on top of
   the existing app.js. It reuses app.js's shared helpers and the same JSON API,
   sign-in and permissions — only the presentation and task flow are new.

   The router (in app.js) prefers window.NV[name] in the new view and falls back
   to the legacy `views[name]` for anything not yet moved, so every existing
   link keeps working. The person's choice of view is remembered per account.

   Shared globals from app.js used here: api, esc, $, $$, toast, openModal,
   closeModal, confirmDialog, fmtWhen, ME, LIVE, AI_DRAFTING, refreshReviewBadge,
   and window.__navigate. */

"use strict";

/* =====================================================================
   View-mode machinery + Legacy/New toggle (remembered per member)
   ===================================================================== */
(function () {
  const MODES = ["new", "legacy"];
  const sidenav = document.getElementById("sidenav");
  const LEGACY_NAV = sidenav ? sidenav.innerHTML : "";   // capture once

  const NEW_NAV = `
    <a href="#/home" class="nav-item" data-view="home">
      <svg viewBox="0 0 24 24" class="ic" aria-hidden="true"><path d="M3 11l9-8 9 8M5 10v10h5v-6h4v6h5V10"/></svg>
      Home
    </a>
    <a href="#/campaigns" class="nav-item" data-view="campaigns">
      <svg viewBox="0 0 24 24" class="ic" aria-hidden="true"><path d="M4 6h16M4 6v12h5l3-3v3h8V6M4 18l4.5-6 3.5 3"/></svg>
      Campaigns
    </a>
    <a href="#/review" class="nav-item" data-view="review">
      <svg viewBox="0 0 24 24" class="ic" aria-hidden="true"><path d="M9 5h6m-6 4h6m-6 4h4M5 3h14v18l-3-2-3 2-3-2-3 2zM9 17l2 2 4-4"/></svg>
      Review <span class="nav-count" id="nvReviewCount" hidden>0</span>
    </a>
    <div class="nav-section">Your list</div>
    <a href="#/contacts" class="nav-item" data-view="contacts">
      <svg viewBox="0 0 24 24" class="ic" aria-hidden="true"><circle cx="9" cy="8" r="3.5"/><path d="M2.5 20a6.5 6.5 0 0113 0M17 4.6a3.5 3.5 0 010 6.8M21.5 20a6.5 6.5 0 00-4.5-6.2"/></svg>
      Contacts
    </a>
    <a href="#/companies" class="nav-item" data-view="companies">
      <svg viewBox="0 0 24 24" class="ic" aria-hidden="true"><path d="M4 21V5a2 2 0 012-2h8a2 2 0 012 2v16M4 21h16M16 9h4v12M8 7h2m-2 4h2m-2 4h2"/></svg>
      Companies
    </a>
    <a href="#/prospect" class="nav-item" data-view="prospect">
      <svg viewBox="0 0 24 24" class="ic" aria-hidden="true"><circle cx="11" cy="11" r="7"/><path d="M21 21l-4.3-4.3"/></svg>
      Find prospects
    </a>
    <div class="nav-section">Setup</div>
    <a href="#/mailbox" class="nav-item" data-view="mailbox">
      <svg viewBox="0 0 24 24" class="ic" aria-hidden="true"><path d="M3 7l9 6 9-6M4 5h16a1 1 0 011 1v12a1 1 0 01-1 1H4a1 1 0 01-1-1V6a1 1 0 011-1z"/></svg>
      My Mailbox
    </a>
    <a href="#/settings" class="nav-item" data-view="settings">
      <svg viewBox="0 0 24 24" class="ic" aria-hidden="true"><circle cx="12" cy="12" r="3"/><path d="M19.4 13a1.7 1.7 0 00.4 1.8l.1.1a2 2 0 11-2.8 2.8l-.1-.1a1.7 1.7 0 00-1.8-.4 1.7 1.7 0 00-1 1.5V21a2 2 0 11-4 0v-.1a1.7 1.7 0 00-1.1-1.5 1.7 1.7 0 00-1.8.4l-.1.1a2 2 0 11-2.8-2.8l.1-.1a1.7 1.7 0 00.4-1.8 1.7 1.7 0 00-1.5-1H3a2 2 0 110-4h.1a1.7 1.7 0 001.5-1.1 1.7 1.7 0 00-.4-1.8l-.1-.1a2 2 0 112.8-2.8l.1.1a1.7 1.7 0 001.8.4H9a1.7 1.7 0 001-1.5V3a2 2 0 114 0v.1a1.7 1.7 0 001 1.5 1.7 1.7 0 001.8-.4l.1-.1a2 2 0 112.8 2.8l-.1.1a1.7 1.7 0 00-.4 1.8V9a1.7 1.7 0 001.5 1H21a2 2 0 110 4h-.1a1.7 1.7 0 00-1.5 1z"/></svg>
      Settings
    </a>`;

  function emailKey() { return "outreach.ui.mode::" + ((typeof ME !== "undefined" && ME && ME.email) || "__anon"); }
  function readInitial() {
    try { const l = localStorage.getItem("outreach.ui.lastmode"); if (MODES.includes(l)) return l; } catch (e) {}
    return "new";
  }
  function readForUser() {
    try { const v = localStorage.getItem(emailKey()); if (MODES.includes(v)) return v; } catch (e) {}
    return "new";   // new is the default
  }
  let _mode = readInitial();
  let _builtMode = null;

  function mode() { return _mode; }
  function setMode(m) {
    if (!MODES.includes(m)) return;
    _mode = m;
    try {
      localStorage.setItem(emailKey(), m);
      localStorage.setItem("outreach.ui.lastmode", m);
    } catch (e) {}
  }
  function refresh() { _mode = readForUser(); }

  function setReviewCount(n) {
    const el = document.getElementById("nvReviewCount");
    if (el) { el.hidden = !n; el.textContent = n; }
  }

  // renderMode = what to paint now; storedMode = the saved preference.
  function syncChrome(renderMode, storedMode) {
    storedMode = storedMode || _mode;
    if (_builtMode !== renderMode && sidenav) {
      sidenav.innerHTML = (renderMode === "new") ? NEW_NAV : LEGACY_NAV;
      _builtMode = renderMode;
      if (renderMode === "new" && typeof ME !== "undefined" && ME && typeof refreshReviewBadge === "function") {
        refreshReviewBadge();   // repopulate the new sidebar's Review count
      }
    }
    const vs = document.getElementById("viewSwitch");
    if (vs) {
      // A visible one-click switch in BOTH views. It preserves the current
      // hash, so switching from a campaign returns to the same campaign.
      // (The new view ALSO has a clearly-labeled "Switch to Legacy view" in
      // Settings, as the primary place for it.)
      const signedIn = (typeof ME !== "undefined" && !!ME);
      vs.hidden = !signedIn;
      vs.textContent = (storedMode === "legacy") ? "Switch to new view" : "Switch to Legacy view";
    }
  }

  function switchTo(m) {
    setMode(m);
    if (window.__navigate) window.__navigate();
    toast(m === "new" ? "Switched to the new workspace" : "Switched to Legacy view");
  }

  // Topbar button toggles to the other view, preserving the current hash.
  const vsBtn = document.getElementById("viewSwitch");
  if (vsBtn) vsBtn.addEventListener("click", () => switchTo(mode() === "new" ? "legacy" : "new"));

  window.OutreachUI = { mode, setMode, refresh, syncChrome, setReviewCount, switchTo };
})();

/* =====================================================================
   Shared helpers for the new view
   ===================================================================== */
const NV = {};
window.NV = NV;

const WICN = {
  mail: '<path d="M3 7l9 6 9-6M4 5h16a1 1 0 011 1v12a1 1 0 01-1 1H4a1 1 0 01-1-1V6a1 1 0 011-1z"/>',
  users: '<circle cx="9" cy="8" r="3.5"/><path d="M2.5 20a6.5 6.5 0 0113 0M17 4.6a3.5 3.5 0 010 6.8M21.5 20a6.5 6.5 0 00-4.5-6.2"/>',
  send: '<path d="M22 2L11 13M22 2l-7 20-4-9-9-4z"/>',
  review: '<path d="M9 5h6m-6 4h6m-6 4h4M5 3h14v18l-3-2-3 2-3-2-3 2zM9 17l2 2 4-4"/>',
  check: '<path d="M20 6L9 17l-5-5"/>',
  inbox: '<path d="M4 13h4l2 3h4l2-3h4M4 13V5a1 1 0 011-1h14a1 1 0 011 1v8M4 13v6a1 1 0 001 1h14a1 1 0 001-1v-6"/>',
  building: '<path d="M4 21V5a2 2 0 012-2h8a2 2 0 012 2v16M4 21h16M16 9h4v12M8 7h2m-2 4h2m-2 4h2"/>',
  search: '<circle cx="11" cy="11" r="7"/><path d="M21 21l-4.3-4.3"/>',
  chart: '<path d="M4 6h16M4 6v12h5l3-3v3h8V6"/>',
};
function wic(name, cls = "ic") {
  return `<svg viewBox="0 0 24 24" class="${cls}" aria-hidden="true">${WICN[name] || ""}</svg>`;
}

function wrap(html) { return `<div class="w-wrap">${html}</div>`; }
function wHead(title, sub) {
  return `<div class="w-head"><h1>${esc(title)}</h1>${sub ? `<p>${sub}</p>` : ""}</div>`;
}

// Prominent, honest mode marker shown on action screens.
function modeNote() {
  return LIVE
    ? `<div class="w-note ok" style="margin-bottom:18px">${wic("check")}<div><strong>Live sending is on.</strong> Approved, eligible emails are actually sent from your verified mailbox. Suppression, quiet hours and daily limits still apply.</div></div>`
    : `<div class="w-note warn" style="margin-bottom:18px">${wic("send")}<div><strong>Simulation mode.</strong> Approving runs a safe dispatch pass — <strong>no email leaves this machine</strong>. Connect and verify a mailbox to send for real.</div></div>`;
}

function statusInfo(status, live) {
  switch (status) {
    case "pending_approval": return { cls: "review", label: "Needs review" };
    case "approved": return { cls: "scheduled", label: "Approved" };
    case "scheduled": return { cls: "scheduled", label: "Scheduled" };
    case "sent": return live ? { cls: "sent", label: "Sent" } : { cls: "sim", label: "Sent (simulated)" };
    case "replied": return { cls: "replied", label: "Replied" };
    case "bounced": return { cls: "bounced", label: "Bounced" };
    case "skipped": return { cls: "neutral", label: "Skipped" };
    default: return { cls: "neutral", label: status || "—" };
  }
}
function statusPill(status, live) {
  const s = statusInfo(status, live);
  return `<span class="w-status ${s.cls}">${esc(s.label)}</span>`;
}
const HELD_REASON = {
  quiet_hours: "held for quiet hours — will go out after the quiet window",
  daily_limit: "held — daily sending limit reached for today",
  suppressed: "recipient is suppressed or opted out",
  not_approved: "not approved yet",
  recipient_changed: "recipient address changed since review",
  stale_state: "the draft changed during sending — review again",
  send_error: "the mail server rejected it — check your mailbox and retry",
  scheduled_future: "scheduled for a later time",
};
function heldReasonText(k) { return HELD_REASON[k] || k.replace(/_/g, " "); }

function emptyState(icon, title, body, ctaHtml) {
  return `<div class="w-empty"><div class="w-empty-ic">${wic(icon, "ic")}</div>
    <h3>${esc(title)}</h3><p>${body}</p>${ctaHtml || ""}</div>`;
}

/* =====================================================================
   Home — "what do I need to do next?"
   ===================================================================== */
NV.home = async (el) => {
  const [mbR, dashR, campsR] = await Promise.all([
    api("/api/mailboxes").catch(() => ({ mailboxes: [] })),
    api("/api/dashboard").catch(() => ({ metrics: {}, review_queue_count: 0 })),
    api("/api/campaigns").catch(() => ({ campaigns: [] })),
  ]);
  const mbx = mbR.mailboxes || [];
  const m = dashR.metrics || {};
  const funnel = m.funnel || {};
  const pending = dashR.review_queue_count || 0;
  const camps = campsR.campaigns || [];
  const contacts = m.contacts || 0;
  const sent = funnel.sent || 0, replied = funnel.replied || 0, bounced = funnel.bounced || 0;

  const hasMbx = mbx.length > 0;
  const verified = mbx.some((x) => x.smtp_verified_at);
  const anyCampaign = camps.length > 0;
  const campNoDrafts = camps.find((c) => (c.message_count || 0) === 0);

  // Single most-relevant next action.
  let next;
  if (!hasMbx) {
    next = { ic: "mail", title: "Connect your mailbox", href: "#/mailbox", cta: "Connect mailbox",
      desc: "Outreach sends from your own email account. Connect it once to get started." };
  } else if (!verified) {
    next = { ic: "mail", title: "Verify your mailbox", href: "#/mailbox", cta: "Verify now",
      desc: "Your mailbox is added but not verified. Verify it so you can send and check replies." };
  } else if (contacts === 0) {
    next = { ic: "users", title: "Add your first contacts", href: "#/contacts", cta: "Add contacts",
      desc: "Add the people you want to reach — by hand, by CSV import, or by finding companies." };
  } else if (!anyCampaign) {
    next = { ic: "send", title: "Create your first campaign", href: "#/campaigns", cta: "New campaign",
      desc: "A campaign turns your contacts into email drafts you review before anything sends." };
  } else if (pending > 0) {
    next = { ic: "review", title: `Review ${pending} draft${pending > 1 ? "s" : ""}`, href: "#/review", cta: `Review ${pending}`,
      desc: "Drafts are waiting for your approval. Nothing is sent until you approve it." };
  } else if (campNoDrafts) {
    next = { ic: "send", title: `Generate drafts for “${esc(campNoDrafts.name)}”`, href: `#/campaign/${campNoDrafts.id}`, cta: "Open campaign",
      desc: "This campaign has no drafts yet. Open it to create drafts for your contacts." };
  } else if (sent > 0) {
    next = { done: true, ic: "check", title: "You’re all caught up", href: "#/campaigns", cta: "View results",
      desc: `${sent} sent · ${replied} replied · ${bounced} bounced. Open a campaign to see the details.` };
  } else {
    next = { ic: "send", title: "Generate drafts", href: "#/campaigns", cta: "Open campaigns",
      desc: "Open a campaign and create drafts for your contacts." };
  }

  // Getting-started checklist (real state, useful even when empty).
  const steps = [
    { done: verified, label: "Connect & verify your mailbox", href: "#/mailbox" },
    { done: contacts > 0, label: "Add contacts to reach", href: "#/contacts" },
    { done: anyCampaign, label: "Create a campaign", href: "#/campaigns" },
    { done: sent > 0 || replied > 0, label: "Review drafts and send", href: "#/review" },
  ];
  const allDone = steps.every((s) => s.done);
  const checklist = steps.map((s) => `
    <li class="w-li">
      <span class="w-status ${s.done ? "sent" : "neutral"}" style="min-width:76px;justify-content:center">
        ${s.done ? "Done" : "To do"}</span>
      <span class="w-grow"><a class="w-link" href="${s.href}">${esc(s.label)}</a></span>
    </li>`).join("");

  const stat = (n, k) => `<div class="w-stat"><div class="n">${n}</div><div class="k">${esc(k)}</div></div>`;
  const sentLabel = LIVE ? "Sent" : "Sent (sim)";

  el.innerHTML = wrap(`
    ${wHead("Home", `Welcome${ME && ME.display_name ? ", " + esc(ME.display_name.split(" ")[0]) : ""}. Here’s what to do next.`)}
    <div class="w-next ${next.done ? "done" : ""}">
      <div class="w-next-ic">${wic(next.ic)}</div>
      <div class="w-grow"><h2>${esc(next.title)}</h2><p>${esc(next.desc)}</p></div>
      <a class="btn primary" href="${next.href}">${esc(next.cta)}</a>
    </div>

    <div class="w-sec">
      <div class="w-stats">
        ${stat(contacts, "Contacts")}
        ${stat(pending, "Need review")}
        ${stat(sent, sentLabel)}
        ${stat(replied, "Replied")}
      </div>
    </div>

    <div class="w-sec">
      <h2>${allDone ? "You’ve set everything up" : "Getting started"}</h2>
      <div class="w-panel"><ul class="w-list">${checklist}</ul></div>
    </div>
  `);
};
NV.dashboard = NV.home;   // existing #/dashboard links land on the new Home

/* =====================================================================
   Settings — appearance (view switch) + where other tools live
   ===================================================================== */
NV.settings = async (el) => {
  el.innerHTML = wrap(`
    ${wHead("Settings", "Your workspace preferences.")}

    <div class="w-panel">
      <div class="w-panel-head"><h2>Appearance</h2></div>
      <div class="w-panel-body">
        <p class="w-muted" style="margin:0 0 14px">
          You’re using the <strong>new workspace</strong>. The Legacy view is the original
          interface — it uses the same sign-in, the same data, and the same rules. You can
          switch back any time; links to the same campaign keep working across both.</p>
        <button class="btn" id="setLegacy">Switch to Legacy view</button>
      </div>
    </div>

    <div class="w-panel">
      <div class="w-panel-head"><h2>AI drafting</h2></div>
      <div class="w-panel-body">
        <p class="w-muted" style="margin:0 0 12px">
          Optionally let AI write first-draft emails using your own API key
          (a free provider works). Drafts still go through review — AI never sends.</p>
        <button class="btn" data-legacy="#/mailbox">Open AI drafting settings</button>
      </div>
    </div>

    <div class="w-panel">
      <div class="w-panel-head"><h2>More tools</h2></div>
      <ul class="w-list">
        <li class="w-li"><span class="w-grow"><a class="w-link" href="#/domain">Sending domain</a>
          <div class="w-li-sub">SPF, DKIM and DMARC for better deliverability</div></span></li>
        <li class="w-li"><span class="w-grow"><a class="w-link" href="#/suppressions">Suppression list</a>
          <div class="w-li-sub">Addresses and domains that will never be emailed</div></span></li>
        <li class="w-li"><span class="w-grow"><a class="w-link" href="#/data">Import / Export</a>
          <div class="w-li-sub">Bulk-load or export contacts and companies by CSV</div></span></li>
        <li class="w-li"><span class="w-grow"><a class="w-link" href="#/members">Members</a>
          <div class="w-li-sub">People with access to this workspace</div></span></li>
      </ul>
    </div>
  `);
  $("#setLegacy").addEventListener("click", () => window.OutreachUI.switchTo("legacy"));
  $$('[data-legacy]', el).forEach((b) => b.addEventListener("click", () => {
    location.hash = b.dataset.legacy;   // mailbox exists in the new view
  }));
};

/* =====================================================================
   My Mailbox — guided connect + check-your-inbox
   (No "Sign in with Google": this build has no Google OAuth. Gmail/Workspace
   connect with an APP PASSWORD, which we explain and link. Server details live
   under Advanced. Credentials are never returned or logged.)
   ===================================================================== */
function mbMapError(msg) {
  const m = (msg || "").toLowerCase();
  if (/password|auth|535|credential|username|login/.test(m))
    return { field: "nmb_pass", text: "The server rejected these credentials.",
      next: "Use a Google <strong>app password</strong> (not your normal password), and check the SMTP username under Advanced." };
  if (/host|getaddrinfo|name or service|resolve|refused|timed out|connect|network|-2/.test(m))
    return { field: "nmb_smtphost", text: "Couldn’t reach the mail server.",
      next: "Check the SMTP host, port and security under Advanced." };
  if (/from|email/.test(m) && /required|valid/.test(m))
    return { field: "nmb_from", text: "A valid From email is required.", next: "" };
  return { field: "", text: msg || "Something went wrong.", next: "" };
}
function mbSetFieldError(info) {
  $$(".w-field").forEach((f) => f.classList.remove("bad"));
  if (info.field) {
    const inp = document.getElementById(info.field);
    const field = inp && inp.closest(".w-field");
    if (field) {
      field.classList.add("bad");
      const err = field.querySelector(".w-field-err");
      if (err) err.innerHTML = esc(info.text);
      inp.focus();
    }
  }
  const banner = $("#mbErr");
  if (banner) {
    banner.innerHTML = `${wic("send")}<div><strong>${esc(info.text)}</strong>${info.next ? "<br>" + info.next : ""}</div>`;
    banner.hidden = false;
  }
}

function mbConnectForm() {
  return `
    <div class="w-panel">
      <div class="w-panel-head"><h2>Connect your mailbox</h2></div>
      <div class="w-panel-body">
        <div class="w-note" style="margin-bottom:16px">${wic("mail")}<div>
          Outreach sends from <strong>your own</strong> email account. For Gmail or Google
          Workspace you connect with an <strong>app password</strong> — a one-time code Google
          generates for apps, used instead of your normal password (your 2-Step Verification
          must be on).
          <a href="https://myaccount.google.com/apppasswords" target="_blank" rel="noopener noreferrer">Create a Google app password ↗</a></div></div>

        <div class="w-note bad" id="mbErr" hidden></div>

        <div class="w-grid2">
          <div class="w-field"><label class="w-label" for="nmb_from">Your email address</label>
            <input type="email" id="nmb_from" placeholder="you@yourcompany.com" autocomplete="off">
            <div class="w-field-err"></div></div>
          <div class="w-field"><label class="w-label" for="nmb_fromname">Your name (shown to recipients)</label>
            <input type="text" id="nmb_fromname" placeholder="Alex Rivera" value="${esc((ME && ME.display_name) || "")}"></div>
        </div>
        <div class="w-field"><label class="w-label" for="nmb_pass">App password</label>
          <input type="password" id="nmb_pass" autocomplete="new-password" placeholder="16-character app password">
          <p class="w-hint">Paste the app password from Google. It’s encrypted on the server and never shown again.</p>
          <div class="w-field-err"></div></div>

        <details class="w-adv">
          <summary>Advanced — mail server settings</summary>
          <p class="w-hint" style="margin:0 0 12px">Prefilled for Gmail / Google Workspace. Change these only if your provider differs.</p>
          <div class="w-grid2">
            <div class="w-field"><label class="w-label" for="nmb_smtphost">SMTP host</label>
              <input type="text" id="nmb_smtphost" value="smtp.gmail.com"><div class="w-field-err"></div></div>
            <div class="w-field"><label class="w-label" for="nmb_smtpport">SMTP port</label>
              <input type="number" id="nmb_smtpport" value="587"></div>
            <div class="w-field"><label class="w-label" for="nmb_smtpsec">SMTP security</label>
              <select id="nmb_smtpsec"><option value="starttls">STARTTLS (587)</option><option value="ssl">SSL (465)</option><option value="none">None</option></select></div>
            <div class="w-field"><label class="w-label" for="nmb_smtpuser">SMTP username</label>
              <input type="text" id="nmb_smtpuser" placeholder="defaults to your email"></div>
            <div class="w-field"><label class="w-label" for="nmb_imaphost">IMAP host (to check replies)</label>
              <input type="text" id="nmb_imaphost" value="imap.gmail.com"></div>
            <div class="w-field"><label class="w-label" for="nmb_imapport">IMAP port</label>
              <input type="number" id="nmb_imapport" value="993"></div>
          </div>
        </details>

        <div class="w-row" style="margin-top:6px">
          <button class="btn primary" id="mbConnect">Connect &amp; verify</button>
          <span class="w-faint">Verifying only logs in to check the details — it sends nothing.</span>
        </div>
      </div>
    </div>`;
}

NV.mailbox = async (el) => {
  const data = await api("/api/mailboxes").catch(() => ({ mailboxes: [] }));
  const mbx = data.mailboxes || [];

  if (!mbx.length) {
    el.innerHTML = wrap(wHead("My Mailbox", "Connect the email account you’ll send from.") + mbConnectForm());
    wireConnect(el);
    return;
  }

  const cards = mbx.map((mb) => {
    const smtpOk = !!mb.smtp_verified_at;
    const imapSet = !!mb.imap_host;
    const imapOk = !!mb.imap_verified_at;
    return `
    <div class="w-panel" data-mbx="${mb.id}">
      <div class="w-panel-head">
        <div class="w-grow"><h2>${esc(mb.from_name ? mb.from_name + " · " : "")}${esc(mb.from_email)}</h2>
          <div class="w-li-sub">${esc(mb.smtp_host)}:${esc(String(mb.smtp_port))} · ${esc(mb.smtp_security)}</div></div>
        <span class="w-status ${smtpOk ? "sent" : "review"}">${smtpOk ? "Ready to send" : "Not verified"}</span>
      </div>
      <div class="w-panel-body">
        <ul class="w-list" style="margin:-16px -16px 14px">
          <li class="w-li"><span class="w-grow"><span class="w-li-main">Sending (SMTP)</span>
            <div class="w-li-sub">${smtpOk ? "Verified " + esc(fmtWhen(mb.smtp_verified_at)) : "Not verified yet — verify to enable sending."}</div></span>
            <button class="btn sm" data-act="verify-smtp">${smtpOk ? "Re-verify" : "Verify"}</button></li>
          <li class="w-li"><span class="w-grow"><span class="w-li-main">Replies (IMAP)</span>
            <div class="w-li-sub">${!imapSet ? "Not set — add an IMAP host under Advanced to check replies."
              : imapOk ? "Verified " + esc(fmtWhen(mb.imap_verified_at)) : "Added but not verified."}</div></span>
            ${imapSet ? `<button class="btn sm" data-act="verify-imap">${imapOk ? "Re-verify" : "Verify"}</button>` : ""}
            ${imapOk ? `<button class="btn sm" data-act="poll">Check inbox now</button>` : ""}</li>
        </ul>
        <div class="w-row wrap">
          <button class="btn sm" data-act="test" ${smtpOk ? "" : "disabled"}>Send a test email</button>
          <button class="btn sm" data-act="password">Update app password</button>
          <button class="btn sm danger" data-act="remove">Remove</button>
        </div>
        <div class="w-note" data-poll hidden style="margin-top:14px"></div>
      </div>
    </div>`;
  }).join("");

  const addMore = `
    <div class="w-sec"><details class="w-adv" style="border:0;padding:0">
      <summary style="color:var(--w-accent)">Connect another mailbox</summary>
      <div style="margin-top:12px">${mbConnectForm()}</div>
    </details></div>`;

  el.innerHTML = wrap(wHead("My Mailbox", "The email account you send from and check for replies.") + cards + addMore);
  wireConnect(el);
  mbx.forEach((mb) => wireMailboxCard(el, mb));
};

function readConnectBody() {
  return {
    from_email: $("#nmb_from").value.trim(),
    from_name: $("#nmb_fromname").value.trim(),
    smtp_password: $("#nmb_pass").value,
    smtp_host: $("#nmb_smtphost").value.trim(),
    smtp_port: Number($("#nmb_smtpport").value) || 587,
    smtp_security: $("#nmb_smtpsec").value,
    smtp_user: $("#nmb_smtpuser").value.trim(),
    imap_host: $("#nmb_imaphost").value.trim(),
    imap_port: Number($("#nmb_imapport").value) || 993,
  };
}

function wireConnect(el) {
  const btn = $("#mbConnect", el);
  if (!btn) return;
  btn.addEventListener("click", async () => {
    const body = readConnectBody();
    if (!body.from_email) return mbSetFieldError({ field: "nmb_from", text: "Enter your email address.", next: "" });
    if (!body.smtp_password) return mbSetFieldError({ field: "nmb_pass", text: "Paste your app password.", next: "" });
    const err = $("#mbErr"); if (err) err.hidden = true;
    $$(".w-field").forEach((f) => f.classList.remove("bad"));
    btn.disabled = true; const label = btn.textContent; btn.textContent = "Connecting…";
    let mb;
    try {
      mb = (await api("/api/mailboxes", { body })).mailbox;
    } catch (e) {
      btn.disabled = false; btn.textContent = label;
      return mbSetFieldError(mbMapError(e.message));
    }
    btn.textContent = "Verifying…";
    try {
      await api(`/api/mailboxes/${mb.id}/verify-smtp`, { body: {} });
      toast("Mailbox connected and verified", "ok");
      LIVE = true;                      // a verified mailbox means real sending is possible
      if (typeof syncModeChip === "function") syncModeChip();
      navigate();
    } catch (e) {
      btn.disabled = false; btn.textContent = label;
      const info = mbMapError(e.message);
      info.next = (info.next || "") + ' Your mailbox was saved — fix the detail above and press <strong>Verify</strong> on it below.';
      mbSetFieldError(info);
      navigate();                       // show the saved (unverified) mailbox with actions
    }
  });
}

function wireMailboxCard(el, mb) {
  const card = $(`[data-mbx="${mb.id}"]`, el);
  if (!card) return;
  const pollBox = card.querySelector("[data-poll]");
  card.querySelectorAll("[data-act]").forEach((b) => b.addEventListener("click", async () => {
    const act = b.dataset.act;
    try {
      if (act === "verify-smtp") {
        b.disabled = true; b.textContent = "Verifying…";
        await api(`/api/mailboxes/${mb.id}/verify-smtp`, { body: {} });
        toast("SMTP verified — ready to send", "ok"); LIVE = true;
        if (typeof syncModeChip === "function") syncModeChip();
        navigate();
      } else if (act === "verify-imap") {
        b.disabled = true; b.textContent = "Verifying…";
        await api(`/api/mailboxes/${mb.id}/verify-imap`, { body: {} });
        toast("IMAP verified — replies can be checked", "ok"); navigate();
      } else if (act === "poll") {
        b.disabled = true; b.textContent = "Checking…";
        const r = await api(`/api/mailboxes/${mb.id}/poll`, { body: {} });
        const s = r.summary || {};
        pollBox.hidden = false;
        pollBox.innerHTML = `${wic("inbox")}<div>Checked your inbox: <strong>${s.seen || 0}</strong> message(s) scanned,
          <strong>${s.replies || 0}</strong> reply(ies), <strong>${s.bounces || 0}</strong> bounce(s).
          ${s.review ? `<strong>${s.review}</strong> need a look. ` : ""}Replies and bounces are matched to your sent emails automatically.</div>`;
        b.disabled = false; b.textContent = "Check inbox now";
      } else if (act === "test") {
        openTestModal(mb);
      } else if (act === "password") {
        openPasswordModal(mb);
      } else if (act === "remove") {
        if (!(await confirmDialog(`Remove ${mb.from_email}? Campaigns that used it will need another verified mailbox to send.`,
          { title: "Remove mailbox", confirmLabel: "Remove", danger: true }))) return;
        await api(`/api/mailboxes/${mb.id}`, { method: "DELETE" });
        toast("Mailbox removed"); navigate();
      }
    } catch (e) {
      toast(e.message, "bad");
      b.disabled = false;
      if (act === "verify-smtp") b.textContent = "Verify";
      if (act === "verify-imap") b.textContent = "Verify";
      if (act === "poll") b.textContent = "Check inbox now";
    }
  }));
}

function openTestModal(mb) {
  openModal("Send a test email", `
    <p class="w-muted" style="margin:0 0 12px">One real email, to an address you control, so you can confirm delivery. Campaign sending is untouched.</p>
    <div class="w-field"><label class="w-label">From (must match this mailbox)</label>
      <input type="email" id="tst_from" value="${esc(mb.from_email)}"></div>
    <div class="w-field"><label class="w-label">Send test to</label>
      <input type="email" id="tst_to" placeholder="you@somewhere.com"></div>
    <div class="modal-actions"><button class="btn" id="tst_cancel">Cancel</button>
      <button class="btn primary" id="tst_send">Send test</button></div>`);
  $("#tst_cancel").addEventListener("click", closeModal);
  $("#tst_send").addEventListener("click", async () => {
    const to = $("#tst_to").value.trim();
    if (!to) return toast("Enter a recipient", "bad");
    try {
      await api(`/api/mailboxes/${mb.id}/send-test`, {
        body: { to, confirm_from: $("#tst_from").value.trim(),
          subject: "Outreach test email", body: "This is a test from your Outreach mailbox." } });
      closeModal(); toast("Test sent — check that inbox", "ok");
    } catch (e) { toast(e.message, "bad"); }
  });
}

function openPasswordModal(mb) {
  openModal("Update app password", `
    <p class="w-muted" style="margin:0 0 12px">Paste a fresh app password. It replaces the stored one and the mailbox will need re-verifying.</p>
    <div class="w-field"><label class="w-label">New app password</label>
      <input type="password" id="pw_new" autocomplete="new-password"></div>
    <div class="modal-actions"><button class="btn" id="pw_cancel">Cancel</button>
      <button class="btn primary" id="pw_save">Save &amp; verify</button></div>`);
  $("#pw_cancel").addEventListener("click", closeModal);
  $("#pw_save").addEventListener("click", async () => {
    const pw = $("#pw_new").value;
    if (!pw) return toast("Enter the new app password", "bad");
    try {
      await api(`/api/mailboxes/${mb.id}`, { method: "PUT", body: { smtp_password: pw } });
      await api(`/api/mailboxes/${mb.id}/verify-smtp`, { body: {} });
      closeModal(); toast("Updated and verified", "ok"); navigate();
    } catch (e) { toast(e.message, "bad"); }
  });
}

/* =====================================================================
   Campaigns — list + guided detail (contacts → drafts → review → results)
   ===================================================================== */
function campaignStatusPill(s) {
  if (s === "active") return '<span class="w-status sent">Active</span>';
  if (s === "paused") return '<span class="w-status paused">Paused</span>';
  return '<span class="w-status neutral">Draft</span>';
}

NV.campaigns = async (el) => {
  const [cR, mbR] = await Promise.all([
    api("/api/campaigns").catch(() => ({ campaigns: [] })),
    api("/api/mailboxes").catch(() => ({ mailboxes: [] })),
  ]);
  const camps = cR.campaigns || [];
  const mbx = mbR.mailboxes || [];

  const head = `<div class="w-row"><div class="w-grow">${wHead("Campaigns", "Each campaign turns contacts into drafts you review before anything sends.")}</div>
    <button class="btn primary" id="cNew">New campaign</button></div>`;

  let body;
  if (!camps.length) {
    body = `<div class="w-panel">${emptyState("send", "No campaigns yet",
      "Create a campaign, then generate email drafts for your contacts. You review and approve every message — nothing sends on its own.",
      '<button class="btn primary" id="cNew2">Create your first campaign</button>')}</div>`;
  } else {
    const rows = camps.map((c) => `
      <tr>
        <td><a class="w-link" href="#/campaign/${c.id}">${esc(c.name)}</a>
          <div class="w-li-sub">${esc(c.from_email || "no sender set")}</div></td>
        <td>${campaignStatusPill(c.status)}</td>
        <td>${c.message_count || 0}</td>
        <td><a class="w-link" href="#/campaign/${c.id}">${(c.message_count || 0) === 0 ? "Create drafts →" : "Open →"}</a></td>
      </tr>`).join("");
    body = `<div class="w-panel w-panel-body flush"><table class="w-table">
      <thead><tr><th>Campaign</th><th>Status</th><th>Drafts</th><th></th></tr></thead>
      <tbody>${rows}</tbody></table></div>`;
  }

  el.innerHTML = wrap(head + body);
  const open = () => openNewCampaign(mbx);
  if ($("#cNew")) $("#cNew").addEventListener("click", open);
  if ($("#cNew2")) $("#cNew2").addEventListener("click", open);
};

function openNewCampaign(mbx) {
  const verified = (mbx || []).find((m) => m.smtp_verified_at) || (mbx || [])[0];
  const fromEmail = verified ? verified.from_email : ((ME && ME.email) || "");
  const fromName = (verified && verified.from_name) || (ME && ME.display_name) || "";
  openModal("New campaign", `
    <div class="w-field"><label class="w-label">Campaign name</label>
      <input type="text" id="nc_name" placeholder="e.g. Q1 outreach to agencies"></div>
    <div class="w-grid2">
      <div class="w-field"><label class="w-label">From name</label>
        <input type="text" id="nc_fromname" value="${esc(fromName)}"></div>
      <div class="w-field"><label class="w-label">From email</label>
        <input type="email" id="nc_fromemail" value="${esc(fromEmail)}"></div>
    </div>
    <p class="w-hint">${verified ? "Sends from your verified mailbox." : "Connect a verified mailbox in My Mailbox to send for real; until then approvals run as a simulation."}</p>
    <div class="modal-actions"><button class="btn" id="nc_cancel">Cancel</button>
      <button class="btn primary" id="nc_create">Create campaign</button></div>`);
  $("#nc_cancel").addEventListener("click", closeModal);
  $("#nc_create").addEventListener("click", async () => {
    const name = $("#nc_name").value.trim();
    if (!name) return toast("Name your campaign", "bad");
    try {
      const r = await api("/api/campaigns", { body: {
        name, from_name: $("#nc_fromname").value.trim(), from_email: $("#nc_fromemail").value.trim() } });
      closeModal();
      location.hash = `#/campaign/${r.id}`;
    } catch (e) { toast(e.message, "bad"); }
  });
}

NV.campaign = async (el, id) => {
  id = parseInt(id, 10);
  if (!id) { location.hash = "#/campaigns"; return; }
  const [c, msgsR] = await Promise.all([
    api(`/api/campaigns/${id}`).catch(() => null),
    api(`/api/messages?campaign_id=${id}`).catch(() => ({ messages: [] })),
  ]);
  if (!c) { el.innerHTML = wrap(`<div class="w-note bad">${wic("send")}<div>Campaign not found.</div></div>`); return; }
  const msgs = msgsR.messages || [];
  const by = (s) => msgs.filter((m) => m.status === s).length;
  const pending = by("pending_approval");
  const sent = by("sent"), replied = by("replied"), bounced = by("bounced");
  const scheduled = by("scheduled"), approved = by("approved");
  const total = msgs.length;

  const stepState = total === 0 ? 0 : (pending > 0 || approved > 0 ? 1 : 2);
  const step = (i, label) => {
    const cls = i < stepState ? "done" : (i === stepState ? "on" : "todo");
    const num = i < stepState ? "✓" : (i + 1);
    return `<div class="w-step ${cls}"><span class="num">${num}</span><span class="lbl">${esc(label)}</span></div>`;
  };

  const aiToggle = AI_DRAFTING
    ? `<label class="w-row" style="gap:7px;margin:0 0 12px;font-size:13px"><input type="checkbox" class="w-ck" id="cgAi" checked> Write first drafts with AI</label>`
    : "";

  const results = total === 0 ? "" : `
    <div class="w-sec"><h2>Results</h2>
      <div class="w-panel"><ul class="w-list">
        ${pending ? resultRow("review", `${pending} need review`, "Approve them in the review queue.", '<a class="btn sm primary" href="#/review">Review</a>') : ""}
        ${scheduled ? resultRow("scheduled", `${scheduled} scheduled`, "Waiting for the send window (e.g. after quiet hours).", "") : ""}
        ${sent ? resultRow("sent", `${sent} ${LIVE ? "sent" : "sent (simulated)"}`, LIVE ? "Delivered over SMTP from your mailbox." : "Simulated — no email left this machine.", "") : ""}
        ${replied ? resultRow("replied", `${replied} replied`, "Matched from your inbox.", "") : ""}
        ${bounced ? resultRow("bounced", `${bounced} bounced`, "Address suppressed automatically.", "") : ""}
      </ul></div></div>`;

  el.innerHTML = wrap(`
    <div class="w-row"><div class="w-grow">${wHead(c.name, esc(c.from_name ? c.from_name + " · " : "") + esc(c.from_email || "no sender set"))}</div>
      ${campaignStatusPill(c.status)}</div>
    ${modeNote()}
    <div class="w-panel"><div class="w-steps">
      ${step(0, "Create drafts")}${step(1, "Review & approve")}${step(2, "Results")}</div></div>

    <div class="w-sec"><h2>Drafts</h2>
      <div class="w-panel"><div class="w-panel-body">
        <p class="w-muted" style="margin:0 0 12px">${total === 0
          ? "Create email drafts for this campaign’s eligible contacts. Suppressed contacts and those without an email are skipped. You’ll review every draft before anything sends."
          : `This campaign has <strong>${total}</strong> draft${total > 1 ? "s" : ""}. Creating again only adds drafts for contacts that don’t have one yet — it never duplicates.`}</p>
        ${aiToggle}
        <div class="w-row"><button class="btn primary" id="cgGen">${total === 0 ? "Create drafts" : "Create drafts for new contacts"}</button>
          <span class="w-faint" id="cgMsg"></span></div>
        <div class="w-progress" id="cgBar" hidden style="margin-top:12px"><span></span></div>
      </div></div>
    </div>
    ${results}
  `);

  $("#cgGen").addEventListener("click", async () => {
    const btn = $("#cgGen"); btn.disabled = true;
    const bar = $("#cgBar"); const fill = bar.querySelector("span");
    bar.hidden = false; let p = 8; fill.style.width = p + "%";
    const tick = setInterval(() => { p = Math.min(88, p + 7); fill.style.width = p + "%"; }, 180);
    const useAi = !!($("#cgAi") && $("#cgAi").checked);
    try {
      const r = await api(`/api/campaigns/${id}/review`, { body: { use_ai: useAi } });
      clearInterval(tick); fill.style.width = "100%";
      const made = r.drafted || 0;
      const totalItems = (r.items || []).length;
      let msg;
      if (made === 0 && totalItems === 0) {
        msg = "No eligible contacts yet — add contacts (or import some), then create drafts.";
      } else {
        msg = made === 0 ? "All eligible contacts already have a draft." : `Created ${made} draft${made > 1 ? "s" : ""}.`;
        if (r.ai_written) msg += ` ${r.ai_written} written with AI.`;
        if (r.ai_failed) msg += ` ${r.ai_failed} fell back to a template (AI failed) — you can re-run with AI to retry those.`;
      }
      $("#cgMsg").textContent = msg;
      toast("Drafts updated", "ok");
      if (typeof refreshReviewBadge === "function") refreshReviewBadge();
      setTimeout(() => navigate(), 650);   // refresh results/steps
    } catch (e) {
      clearInterval(tick); bar.hidden = true; btn.disabled = false;
      $("#cgMsg").textContent = "";
      toast(e.message, "bad");
    }
  });
};
function resultRow(cls, main, sub, action) {
  return `<li class="w-li"><span class="w-status ${cls}" style="min-width:120px;justify-content:center">${esc(main)}</span>
    <span class="w-grow w-li-sub" style="font-size:13px">${esc(sub)}</span>${action}</li>`;
}

/* =====================================================================
   Review queue — one queue across campaigns; inspect the exact email;
   approve with revision+recipient binding; hold & report changed ones.
   ===================================================================== */
NV.review = async (el) => {
  const [mR, cR, mbR] = await Promise.all([
    api("/api/messages?status=pending_approval").catch(() => ({ messages: [] })),
    api("/api/campaigns").catch(() => ({ campaigns: [] })),
    api("/api/mailboxes").catch(() => ({ mailboxes: [] })),
  ]);
  const msgs = mR.messages || [];
  const campMap = {};
  (cR.campaigns || []).forEach((c) => { campMap[c.id] = c; });
  const verified = (mbR.mailboxes || []).find((m) => m.smtp_verified_at);
  const canLive = !!verified;

  if (!msgs.length) {
    el.innerHTML = wrap(wHead("Review queue", "Every draft waits here for your approval.") +
      `<div class="w-panel">${emptyState("review", "Nothing to review",
        "When you create drafts in a campaign, they appear here. You’ll see the exact From, To, subject and body before approving.",
        '<a class="btn primary" href="#/campaigns">Go to campaigns</a>')}</div>`);
    return;
  }

  // Group by campaign.
  const groups = {};
  msgs.forEach((m) => { (groups[m.campaign_id] = groups[m.campaign_id] || []).push(m); });
  const groupHtml = Object.keys(groups).map((cid) => {
    const c = campMap[cid] || {};
    const fromName = c.from_name || "";
    const fromEmail = c.from_email || "(no sender set)";
    const rows = groups[cid].map((m) => {
      const to = (m.email || "").trim();
      const name = `${m.first_name || ""} ${m.last_name || ""}`.trim() || to || "(no name)";
      return `
      <div class="w-draft" data-mid="${m.id}" data-rev="${m.revision}" data-rcpt="${esc(to.toLowerCase())}" data-cid="${cid}">
        <div class="w-draft-head">
          <input type="checkbox" class="w-ck rv-ck" checked onclick="event.stopPropagation()">
          <svg viewBox="0 0 24 24" class="ic chev" aria-hidden="true"><path d="M9 6l6 6-6 6"/></svg>
          <span class="w-grow"><span class="w-li-main">${esc(name)}</span>
            <div class="w-li-sub">${esc(m.subject || "(no subject)")}</div></span>
          <span class="w-li-sub">${esc(to)}</span>
        </div>
        <div class="w-draft-body"><div><div class="w-email">
          <div class="hdr"><span class="k">From</span><span class="v">${esc(fromName ? fromName + " <" + fromEmail + ">" : fromEmail)}</span></div>
          <div class="hdr"><span class="k">To</span><span class="v">${esc(to || "(no email on contact)")}</span></div>
          <div class="hdr"><span class="k">Subject</span><span class="v">${esc(m.subject || "")}</span></div>
          <div class="msgbody">${esc(m.body || "")}</div>
        </div></div></div>
      </div>`;
    }).join("");
    return `<div class="w-panel">
      <div class="w-panel-head"><div class="w-grow"><h2>${esc(c.name || "Campaign")}</h2>
        <div class="w-li-sub">From ${esc(fromName ? fromName + " · " : "")}${esc(fromEmail)}</div></div>
        <span class="w-faint">${groups[cid].length} draft${groups[cid].length > 1 ? "s" : ""}</span></div>
      <div class="w-panel-body flush">${rows}</div></div>`;
  }).join("");

  const senderLine = canLive
    ? `<div class="w-li-sub">Will send from <strong>${esc(verified.from_name ? verified.from_name + " · " : "")}${esc(verified.from_email)}</strong> — your verified mailbox.</div>`
    : `<div class="w-li-sub">No verified mailbox yet, so this runs as a <strong>simulation</strong>. <a href="#/mailbox">Connect one</a> to send for real.</div>`;

  const actions = canLive
    ? `<button class="btn primary" id="rvSend">Approve &amp; send <span id="rvN">${msgs.length}</span> emails</button>
       <button class="btn" id="rvSim">Simulate (no send)</button>`
    : `<button class="btn primary" id="rvSim">Approve &amp; simulate <span id="rvN">${msgs.length}</span></button>`;

  el.innerHTML = wrap(`
    ${wHead("Review queue", "Inspect each email, then approve. Approval binds to the exact wording and recipient you saw.")}
    ${modeNote()}
    <div class="w-panel"><div class="w-panel-body">
      <div class="w-row wrap">
        <label class="w-row" style="gap:7px;font-size:13px"><input type="checkbox" class="w-ck" id="rvAll" checked> Select all</label>
        <span class="w-grow"></span>${actions}
      </div>
      ${senderLine}
      <div class="w-note" id="rvResult" hidden style="margin-top:14px"></div>
    </div></div>
    ${groupHtml}
  `);

  // expand/collapse a draft to inspect the exact email
  $$(".w-draft-head", el).forEach((h) => h.addEventListener("click", () => {
    h.closest(".w-draft").classList.toggle("open");
  }));
  const cks = () => $$(".rv-ck", el);
  const updateN = () => { const n = cks().filter((c) => c.checked).length; const t = $("#rvN"); if (t) t.textContent = n; };
  $("#rvAll").addEventListener("change", (e) => { cks().forEach((c) => { c.checked = e.target.checked; }); updateN(); });
  cks().forEach((c) => c.addEventListener("change", updateN));

  const run = async (live) => {
    const chosen = $$(".w-draft", el).filter((d) => d.querySelector(".rv-ck").checked);
    if (!chosen.length) return toast("Select at least one draft", "bad");
    // group selected by campaign
    const perCampaign = {};
    chosen.forEach((d) => {
      const cid = d.dataset.cid;
      (perCampaign[cid] = perCampaign[cid] || []).push({
        id: parseInt(d.dataset.mid, 10),
        expected_revision: parseInt(d.dataset.rev, 10),
        expected_recipient: d.dataset.rcpt,
      });
    });
    const btns = $$("#rvSend, #rvSim", el); btns.forEach((b) => (b.disabled = true));
    let sent = 0; const held = {}; const changed = [];
    try {
      for (const cid of Object.keys(perCampaign)) {
        const r = await api(`/api/campaigns/${cid}/approve-send`, { body: { live, items: perCampaign[cid] } });
        sent += r.sent || 0;
        Object.entries(r.held || {}).forEach(([k, v]) => { held[k] = (held[k] || 0) + v; });
        (r.held_review || []).forEach((h) => changed.push(h.id));
      }
    } catch (e) { btns.forEach((b) => (b.disabled = false)); return toast(e.message, "bad"); }

    // Report outcome honestly.
    const box = $("#rvResult"); box.hidden = false;
    const nameById = {}; msgs.forEach((m) => { nameById[m.id] = `${m.first_name || ""} ${m.last_name || ""}`.trim() || m.email; });
    let lines = [];
    if (sent) lines.push(`<strong>${sent}</strong> ${live ? "sent" : "simulated"} successfully.`);
    const heldBits = Object.entries(held).map(([k, v]) => `${v} ${heldReasonText(k)}`);
    if (heldBits.length) lines.push("Held: " + heldBits.join("; ") + ".");
    if (changed.length) lines.push(`<strong>${changed.length}</strong> changed since you reviewed and were held for re-approval: ` +
      changed.map((id) => esc(nameById[id] || ("#" + id))).join(", ") + ".");
    box.className = "w-note " + (sent ? "ok" : (changed.length || heldBits.length ? "warn" : ""));
    box.innerHTML = `${wic("check")}<div>${live ? "<strong>Live.</strong> " : "<strong>Simulation.</strong> No email left this machine. "}${lines.join(" ") || "Nothing to send."}</div>`;
    toast(live ? `${sent} sent` : `${sent} simulated`, sent ? "ok" : "");
    if (typeof refreshReviewBadge === "function") refreshReviewBadge();
    setTimeout(() => navigate(), 1400);   // reload the (now shorter) queue
  };

  if ($("#rvSend")) $("#rvSend").addEventListener("click", () => run(true));
  if ($("#rvSim")) $("#rvSim").addEventListener("click", () => run(false));
};

/* =====================================================================
   Contacts
   ===================================================================== */
function emailChip(status) {
  const map = { valid: ["sent", "valid"], risky: ["sim", "risky"], invalid: ["bounced", "invalid"], unverified: ["neutral", "unverified"] };
  const [cls, lbl] = map[status] || ["neutral", status || "—"];
  return `<span class="w-status ${cls}">${esc(lbl)}</span>`;
}

NV.contacts = async (el) => {
  const params = new URLSearchParams(location.hash.split("?")[1] || "");
  const q = params.get("q") || "";
  const data = await api("/api/contacts" + (q ? "?q=" + encodeURIComponent(q) : "")).catch(() => ({ contacts: [] }));
  const rows = data.contacts || [];

  const head = `<div class="w-row"><div class="w-grow">${wHead("Contacts", "The people you’ll reach. Add them by hand, import a CSV, or find companies.")}</div>
    <button class="btn" data-legacy="#/data">Import CSV</button>
    <button class="btn primary" id="ctNew">Add contact</button></div>`;

  let body;
  if (!rows.length && !q) {
    body = `<div class="w-panel">${emptyState("users", "No contacts yet",
      "Add the people you want to email. You can add them one at a time, import a spreadsheet, or discover companies and pull in their contacts.",
      '<button class="btn primary" id="ctNew2">Add your first contact</button> <a class="btn" href="#/prospect">Find prospects</a>')}</div>`;
  } else {
    const trs = rows.map((c) => `
      <tr><td><span class="w-li-main">${esc(`${c.first_name || ""} ${c.last_name || ""}`.trim() || "—")}</span></td>
        <td>${esc(c.email || "—")} ${c.email ? emailChip(c.email_status) : ""}</td>
        <td>${esc(c.company_name || "—")}</td><td>${esc(c.title || "—")}</td></tr>`).join("");
    body = `<div class="w-panel w-panel-body flush"><table class="w-table">
      <thead><tr><th>Name</th><th>Email</th><th>Company</th><th>Title</th></tr></thead>
      <tbody>${trs || `<tr><td colspan="4" class="w-muted" style="padding:20px">No contacts match “${esc(q)}”.</td></tr>`}</tbody></table></div>`;
  }
  el.innerHTML = wrap(head + body);
  const open = () => openAddContact();
  if ($("#ctNew")) $("#ctNew").addEventListener("click", open);
  if ($("#ctNew2")) $("#ctNew2").addEventListener("click", open);
  $$('[data-legacy]', el).forEach((b) => b.addEventListener("click", () => { location.hash = b.dataset.legacy; }));
};

function openAddContact() {
  openModal("Add contact", `
    <div class="w-grid2">
      <div class="w-field"><label class="w-label">First name</label><input type="text" id="ac_first"></div>
      <div class="w-field"><label class="w-label">Last name</label><input type="text" id="ac_last"></div>
    </div>
    <div class="w-field"><label class="w-label">Email</label><input type="email" id="ac_email"></div>
    <div class="w-field"><label class="w-label">Title</label><input type="text" id="ac_title" placeholder="e.g. Head of Marketing"></div>
    <div class="modal-actions"><button class="btn" id="ac_cancel">Cancel</button>
      <button class="btn primary" id="ac_save">Add contact</button></div>`);
  $("#ac_cancel").addEventListener("click", closeModal);
  $("#ac_save").addEventListener("click", async () => {
    const first = $("#ac_first").value.trim();
    if (!first) return toast("A first name is required", "bad");
    try {
      await api("/api/contacts", { body: {
        first_name: first, last_name: $("#ac_last").value.trim(),
        email: $("#ac_email").value.trim(), title: $("#ac_title").value.trim() } });
      closeModal(); toast("Contact added", "ok"); navigate();
    } catch (e) { toast(e.message, "bad"); }
  });
}

/* =====================================================================
   Companies — list + website enrichment (review sources before saving)
   ===================================================================== */
NV.companies = async (el) => {
  const data = await api("/api/companies").catch(() => ({ companies: [] }));
  const rows = data.companies || [];
  const head = `<div class="w-row"><div class="w-grow">${wHead("Companies", "Organizations in your workspace. Pull contacts from a company’s website.")}</div>
    <a class="btn" href="#/prospect">Find companies</a></div>`;
  let body;
  if (!rows.length) {
    body = `<div class="w-panel">${emptyState("building", "No companies yet",
      "Find companies on the map by what they do and where they are, then add the ones you want.",
      '<a class="btn primary" href="#/prospect">Find prospects</a>')}</div>`;
  } else {
    const trs = rows.map((c) => `
      <tr data-co="${c.id}"><td><span class="w-li-main">${esc(c.name)}</span>
        ${c.domain ? `<div class="w-li-sub" style="font-family:var(--w-mono)">${esc(c.domain)}</div>` : ""}</td>
        <td>${esc(c.industry || "—")}</td><td>${esc(c.location || "—")}</td>
        <td><button class="btn sm" data-enrich="${c.id}" data-name="${esc(c.name)}" ${c.domain || c.website ? "" : "disabled title='Add a website/domain to enrich'"}>Find contacts</button></td></tr>`).join("");
    body = `<div class="w-panel w-panel-body flush"><table class="w-table">
      <thead><tr><th>Company</th><th>Industry</th><th>Location</th><th></th></tr></thead>
      <tbody>${trs}</tbody></table></div>`;
  }
  el.innerHTML = wrap(head + body);
  $$("[data-enrich]", el).forEach((b) => b.addEventListener("click", () => enrichCompany(parseInt(b.dataset.enrich, 10), b.dataset.name)));
};

async function enrichCompany(id, name) {
  openModal(`Find contacts — ${name}`, `<div class="w-note">${wic("search")}<div>Reading the company’s website…</div></div>`);
  let r;
  try { r = await api(`/api/companies/${id}/enrich`, { body: {} }); }
  catch (e) { $("#modalBody").innerHTML = `<div class="w-note bad">${wic("search")}<div>${esc(e.message)}</div></div>
    <div class="modal-actions"><button class="btn" onclick="closeModal()">Close</button></div>`; return; }
  const sugg = r.suggestions || [];
  const pages = (r.pages_read || []).length;
  if (!sugg.length) {
    $("#modalBody").innerHTML = `<p class="w-muted">No people found on the site (${pages} page(s) read). ${esc(r.disclaimer || "")}</p>
      <div class="modal-actions"><button class="btn" id="en_close">Close</button></div>`;
    $("#en_close").addEventListener("click", closeModal); return;
  }
  const items = sugg.map((p, i) => {
    const nm = `${p.first_name || ""} ${p.last_name || ""}`.trim() || p.email || "(unnamed)";
    const host = (() => { try { return new URL(p.source).hostname; } catch (e) { return p.source || ""; } })();
    return `<label class="w-li" style="align-items:flex-start;cursor:pointer">
      <input type="checkbox" class="w-ck en-ck" data-i="${i}" ${p.existing ? "disabled" : "checked"} style="margin-top:3px">
      <span class="w-grow"><span class="w-li-main">${esc(nm)}${p.existing ? ' <span class="w-faint">(already saved)</span>' : ""}</span>
        <div class="w-li-sub">${esc(p.title || "—")}${p.email ? " · " + esc(p.email) : ""}</div>
        <div class="w-li-sub">Found on <a href="${esc(p.source)}" target="_blank" rel="noopener noreferrer">${esc(host)} ↗</a></div></span></label>`;
  }).join("");
  $("#modalBody").innerHTML = `
    <div class="w-note warn" style="margin-bottom:12px">${wic("search")}<div>${esc(r.disclaimer || "Review before saving.")}</div></div>
    <div class="w-panel w-panel-body flush" style="margin-bottom:14px"><div class="w-list">${items}</div></div>
    <div class="modal-actions"><button class="btn" id="en_cancel">Cancel</button>
      <button class="btn primary" id="en_save">Save selected</button></div>`;
  $("#en_cancel").addEventListener("click", closeModal);
  $("#en_save").addEventListener("click", async () => {
    const people = $$(".en-ck", $("#modalBody")).filter((c) => c.checked && !c.disabled).map((c) => sugg[parseInt(c.dataset.i, 10)]);
    if (!people.length) return toast("Select at least one person", "bad");
    try {
      const res = await api(`/api/companies/${id}/enrich/save`, { body: { people } });
      closeModal();
      toast(`Saved ${(res.created || []).length} contact(s)` + (res.skipped && res.skipped.length ? `, ${res.skipped.length} skipped` : ""), "ok");
    } catch (e) { toast(e.message, "bad"); }
  });
}

/* =====================================================================
   Find prospects (OpenStreetMap) — light-theme mirror of the legacy flow
   ===================================================================== */
NV.prospect = async (el) => {
  el.innerHTML = wrap(`
    ${wHead("Find prospects", "Search OpenStreetMap for companies by what they do and where they are, then add the ones you want. Free, no API key.")}
    <div class="w-panel"><div class="w-panel-body">
      <div class="w-grid2">
        <div class="w-field"><label class="w-label">What (keyword)</label><input type="text" id="pr_kw" placeholder="e.g. dentist, law firm, agency"></div>
        <div class="w-field"><label class="w-label">Where</label><input type="text" id="pr_loc" placeholder="e.g. Austin, Texas"></div>
      </div>
      <div class="w-row"><button class="btn primary" id="pr_go">Search</button>
        <span class="w-faint">Big areas can be slow — narrow the location if it times out.</span></div>
    </div></div>
    <div id="pr_out"></div>`);
  const out = $("#pr_out");
  $("#pr_go").addEventListener("click", async () => {
    const keyword = $("#pr_kw").value.trim();
    const location = $("#pr_loc").value.trim();
    if (!location) return toast("Enter a location", "bad");
    const btn = $("#pr_go"); btn.disabled = true; const lbl = btn.textContent; btn.textContent = "Searching…";
    out.innerHTML = `<div class="w-sec"><div class="w-note">${wic("search")}<div>Searching OpenStreetMap…</div></div></div>`;
    try {
      const r = await api("/api/prospect/search", { body: { keyword, location, limit: 25 } });
      renderProspects(r.candidates || []);
    } catch (e) { out.innerHTML = ""; toast(e.message, "bad"); }
    finally { btn.disabled = false; btn.textContent = lbl; }
  });
  function renderProspects(cands) {
    if (!cands.length) { out.innerHTML = `<div class="w-sec"><div class="w-panel">${emptyState("search", "No companies found", "Try a broader keyword or a different location.", "")}</div></div>`; return; }
    const rows = cands.map((c, i) => `
      <label class="w-li" style="cursor:pointer">
        <input type="checkbox" class="w-ck pr-ck" data-i="${i}" checked>
        <span class="w-grow"><span class="w-li-main">${esc(c.name)}</span>
          <div class="w-li-sub">${c.domain ? `<span style="font-family:var(--w-mono)">${esc(c.domain)}</span> · ` : ""}${esc(c.industry || "—")}${c.location ? " · " + esc(c.location) : ""}</div></span></label>`).join("");
    out.innerHTML = `<div class="w-sec"><div class="w-panel">
      <div class="w-panel-head"><div class="w-grow"><h2>${cands.length} found</h2></div>
        <button class="btn primary sm" id="pr_add">Add selected to Companies</button></div>
      <div class="w-list">${rows}</div></div></div>`;
    $("#pr_add").addEventListener("click", async () => {
      const chosen = $$(".pr-ck", out).filter((c) => c.checked).map((c) => cands[parseInt(c.dataset.i, 10)]);
      if (!chosen.length) return toast("Select at least one", "bad");
      try {
        const r = await api("/api/prospect/import", { body: { companies: chosen } });
        toast(`Added ${r.imported} to Companies` + (r.skipped ? `, ${r.skipped} skipped` : ""), "ok");
        location.hash = "#/companies";
      } catch (e) { toast(e.message, "bad"); }
    });
  }
};
