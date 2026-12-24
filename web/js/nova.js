/* Nova chat. One client (NovaChat) holds the conversation; the full page and the
   floating widget are two views of it, so they always show the same thread,
   draft text and pending request.

   Each message carries a request id. If the response is lost, the client asks
   the server what became of that id instead of sending the message again. */
"use strict";

const NovaChat = (() => {
  const PATH = "/api/assistant/threads", FLIGHT = "nova_flight";
  const fresh = () => ({
    ready: false, loading: false, loadError: "",
    threads: [], chat: null,        // chat: the server's view, or null for a new one
    flight: null,                   // the one request in progress
    notice: null,                   // {text, action, label} shown above the composer
    drafts: new Map(), view: 0, context: null, said: "",
  });
  let S = fresh(), owner = "";
  const views = new Set();
  const wait = (ms) => new Promise((r) => setTimeout(r, ms));
  const emit = (what = "all") => views.forEach((v) => {
    if (v.alive()) v.paint(what); else views.delete(v);
  });
  const key = () => S.chat?.id || 0;
  const url = (id) => id ? `${PATH}/${id}` : PATH;
  const mine = (f) => f.view === S.view || (f.thread && f.thread === S.chat?.id);

  // A different member or workspace never sees the previous one's chat.
  function sync() {
    const now = ME ? `${ME.email}|${ME.workspace}` : "";
    if (now !== owner) { owner = now; S = fresh(); }
  }

  function remember(f) {
    try {
      if (f) sessionStorage.setItem(FLIGHT, JSON.stringify({ ...f, owner, view: undefined }));
      else sessionStorage.removeItem(FLIGHT);
    } catch { /* private mode: only a page reload loses track */ }
  }
  function recall() {
    try {
      const f = JSON.parse(sessionStorage.getItem(FLIGHT) || "null");
      return f && f.owner === owner ? f : null;
    } catch { return null; }
  }

  async function load() {
    sync();
    if (S.ready || S.loading || !owner) return;
    const s = S;
    s.loading = true; s.loadError = ""; emit();
    try {
      const threads = (await api(PATH)).threads || [];
      const left = recall();
      const first = left ? left.thread : threads[0]?.id;
      const chat = first ? await api(url(first)).catch((e) => {
        if (e.status === 404) return null;
        throw e;
      }) : null;
      if (s !== S) return;
      Object.assign(s, { threads, chat, ready: true });
      if (left) {
        s.flight = { ...left, view: s.view };
        settle(s.flight);
      } else watch();
    } catch (e) { s.loadError = e.message; }
    finally { s.loading = false; if (s === S) emit(); }
  }

  // Another tab is waiting on this chat: follow along until its reply lands.
  async function watch() {
    const s = S, id = S.chat?.id;
    while (s === S && !S.flight && S.chat?.id === id && S.chat?.pending) {
      await wait(4000);
      if (document.hidden) continue;
      try {
        const chat = await api(url(id));
        if (s === S && !S.flight && S.chat?.id === id) { S.chat = chat; emit(); }
      } catch { return; }
    }
  }

  async function open(id) {
    const s = S, view = ++S.view;
    S.notice = null;
    if (!id) { S.chat = null; emit(); return; }
    try {
      const chat = await api(url(id));
      if (s !== S || view !== S.view) return;
      S.chat = chat;
      watch();
    } catch (e) {
      if (s !== S || view !== S.view) return;
      if (e.status === 404) S.threads = S.threads.filter((t) => t.id !== id);
      S.notice = { text: "Couldn't open that chat. " + e.message };
    }
    emit();
  }

  async function refresh() {
    const s = S, id = S.chat?.id;
    if (!id) return;
    try {
      const chat = await api(url(id));
      if (s === S && S.chat?.id === id) S.chat = chat;
    } catch (e) {
      if (e.status === 404 && s === S) {
        S.threads = S.threads.filter((t) => t.id !== id);
        S.chat = null;
      }
    }
  }

  const newId = () => (window.crypto?.randomUUID ? crypto.randomUUID()
    : Date.now().toString(36) + Math.random().toString(36).slice(2) + "-nova");

  // fields: {text} for a message, or {proposal, decision, items} for a card.
  function send(fields, { typed = false } = {}) {
    if (S.flight) return;
    const campaign = /^#\/campaign\/(\d+)$/.exec(location.hash);
    S.flight = {
      id: newId(), thread: S.chat?.id || null, view: S.view, typed, fields,
      body: {
        workspace: ME.workspace, revision: S.chat ? S.chat.revision : undefined,
        client_timezone: browserZone(),
        open_campaign_id: campaign ? Number(campaign[1]) : S.context?.id,
      },
    };
    if (typed) S.drafts.delete(key());
    dispatch(S.flight);
  }

  async function dispatch(f) {
    const s = S;
    S.flight = f; S.notice = null; f.doing = "";
    remember(f); emit();
    progress(f);
    try {
      const chat = await api(url(f.thread), {
        body: { ...f.body, ...f.fields, request_id: f.id }, timeout: 90000 });
      if (s === S) land(f, chat);
    } catch (e) {
      if (s !== S || S.flight !== f) return;
      // No clear answer from the app itself: find out before anything repeats.
      if (!e.status || e.code === "in_progress" || (e.status >= 500 && !e.code)) settle(f);
      else fail(f, e);
    }
  }

  // While waiting, show the step the server says it is on.
  async function progress(f) {
    await wait(5000);
    while (S.flight === f && !f.settling) {
      try {
        const r = await api("/api/assistant/requests/" + f.id);
        if (S.flight === f && (r.doing || "") !== f.doing) { f.doing = r.doing || ""; emit("status"); }
      } catch { /* the request itself reports problems */ }
      await wait(4000);
    }
  }

  async function settle(f) {
    if (f.settling) return;
    f.settling = true; f.lost = false; emit();
    let unknown = 0, offline = 0;
    while (S.flight === f) {
      try {
        const r = await api("/api/assistant/requests/" + f.id);
        if (S.flight !== f) return;
        offline = 0;
        if (r.status === "done") {
          try { land(f, await api(url(r.thread_id))); }
          catch (e) { fail(f, e); }
          return;
        }
        if (r.status === "failed" || (r.status === "unknown" && ++unknown > 2)) {
          fail(f, { message: r.error || "Your message didn't reach Nova. Nothing was changed." });
          return;
        }
        if ((r.doing || "") !== f.doing) { f.doing = r.doing || ""; emit("status"); }
      } catch (e) {
        if (S.flight !== f) return;
        if (e.status && e.status < 500) { fail(f, e); return; }
        if (++offline > 5) {
          f.settling = false; f.lost = true;
          S.notice = { text: "I can't reach the server, so I don't know yet whether that finished. " +
            "It won't be sent twice.", label: "Check again", action: () => { S.notice = null; settle(f); } };
          emit();
          return;
        }
      }
      await wait(3000);
    }
  }

  function land(f, chat) {
    if (S.flight !== f) return;
    S.flight = null; remember(null);
    S.threads = [{ id: chat.id, title: chat.title }, ...S.threads.filter((t) => t.id !== chat.id)];
    if (mine(f)) { S.chat = chat; S.notice = null; }
    else toast(`Nova replied in “${chat.title}”`, "ok");
    const last = chat.messages[chat.messages.length - 1] || {};
    S.said = "Nova replied. " + String(last.lead || last.content || "").slice(0, 300);
    emit();
    if (typeof refreshReviewBadge === "function") refreshReviewBadge();
    refreshNovaModels();
    updatePage(last);
  }

  async function fail(f, e) {
    if (S.flight !== f) return;
    const s = S, stale = e.code === "conflict" || e.code === "busy" || e.status === 404;
    if (stale && mine(f)) await refresh();
    if (s !== S || S.flight !== f) return;
    S.flight = null; remember(null);
    // Typed words always come back to the composer they were typed in.
    if (f.typed && !S.drafts.get(f.thread || 0)) S.drafts.set(f.thread || 0, f.fields.text);
    if (!mine(f)) toast(e.message, "bad");
    else if (e.code === "workspace") S.notice = { text: e.message, label: "Reload", action: () => location.reload() };
    else if (stale) S.notice = { text: e.message + (f.typed
      ? " It's up to date now. Your message is still here to send." : " It's up to date now.") };
    else S.notice = {
      text: e.message, label: f.fields.text ? "Try again" : "",
      // Same id: if the first attempt did land after all, it is not repeated.
      action: () => { if (f.typed) S.drafts.delete(f.thread || 0); dispatch({ ...f, view: S.view, settling: false }); },
    };
    if (/AI key|saved key|AI setup/.test(e.message)) Object.assign(S.notice, { label: "Open settings", action: () => { location.hash = "#/settings"; } });
    if (S.notice) S.said = S.notice.text;
    emit();
  }

  // The page behind the chat may now be out of date. Never discard typing.
  function updatePage(last) {
    if (!(last.results || []).some((r) => r.status === "done" || r.status === "held")) return;
    if (!/^#\/(home|campaigns?|review|contacts?|domain|suppressions)\b/.test(location.hash)) return;
    if (!document.getElementById("modal").hidden) return;
    const typed = $("#cgSeq")?.dataset.unsaved || [...document.querySelectorAll(
      "#main textarea, #main input:not([type=checkbox]):not([type=radio]):not([type=search])")]
      .some((i) => i.value !== i.defaultValue && i === document.activeElement);
    if (typed) toast("Nova made changes. Your unsaved edits are still open; reload when you're done.");
    else navigate();
  }

  async function rename(title) {
    const id = S.chat.id;
    await api(url(id), { method: "PUT", body: { title } });
    S.threads.forEach((t) => { if (t.id === id) t.title = title; });
    if (S.chat?.id === id) S.chat.title = title;
    emit();
  }
  async function remove() {
    const id = S.chat.id;
    await api(url(id), { method: "DELETE" });
    S.threads = S.threads.filter((t) => t.id !== id);
    S.drafts.delete(id);
    if (S.chat?.id === id) await open(null);
    emit();
  }

  return {
    get state() { sync(); return S; },
    attach(v) { sync(); views.add(v); },
    load, open, send, rename, remove, emit, mine,
    retryLoad() { S.loadError = ""; load(); },
    draft(text) { if (text) S.drafts.set(key(), text); else S.drafts.delete(key()); },
    text: () => S.drafts.get(key()) || "",
    decide: (proposal, decision, items) => send({ proposal, decision, items }),
  };
})();

/* ---- what a message looks like ---- */

const NOVA_STEP = {
  done: ["check", "Done"], unchanged: ["back", "No change"], skipped: ["block", "Skipped"],
  failed: ["x", "Failed"], unknown: ["search", "Needs checking"], held: ["lock", "Partly held"],
  waiting: ["review", "Needs your decision"],
};

function novaStepHtml(r) {
  const [icon, label] = NOVA_STEP[r.status] || NOVA_STEP.done;
  return `<li class="nova-step is-${esc(r.status)}">${wic(r.status === "unchanged" ? "chevron" : icon)}
    <span class="nova-step-txt"><span class="nova-sr">${label}: </span>${fmtNova(r.text)}</span>
    ${r.href ? `<a class="w-link" href="${esc(r.href)}">${esc(r.link || "Open")}</a>` : ""}</li>`;
}

function novaProposalHtml(p, locked) {
  if (!p) return "";
  const state = {
    expired: "This expired. Nothing was done.", stale: "This changed after you saw it. Nothing was done.",
    replaced: "Replaced by a newer request.", cancelled: "Cancelled. Nothing was changed.",
    done: "Approved.", failed: "This didn't finish.", running: "Working on it…",
    unknown: "This was cut off. Check before trying again.",
  }[p.status];
  const off = locked ? "disabled" : "";
  const buttons = p.status === "pending"
    ? `<button type="button" class="btn sm ${p.type.startsWith("delete") ? "danger" : "primary"}" ${off}
         data-decide="${p.type === "approve_and_send" ? "review" : "approve"}" data-pid="${p.id}">${
         p.type === "approve_and_send" ? `Review ${p.count} email${p.count === 1 ? "" : "s"}` : esc(p.confirm)}</button>
       <button type="button" class="btn sm" ${off} data-decide="cancel" data-pid="${p.id}">Cancel</button>`
    : ["expired", "unknown", "failed"].includes(p.status)
      ? `<button type="button" class="btn sm" ${off} data-decide="refresh" data-pid="${p.id}">Check again</button>` : "";
  return `<div class="nova-card nova-ask is-${esc(p.status)}" role="group" aria-label="${esc(p.title)}">
    <strong>${esc(p.title)}</strong>
    ${["replaced", "cancelled"].includes(p.status) ? "" : p.lines.map((l) => `<p>${esc(l)}</p>`).join("")}
    ${state ? `<p class="nova-ask-state">${state}</p>` : ""}
    ${buttons ? `<div class="nova-acts">${buttons}</div>` : ""}</div>`;
}

function novaResultsHtml(m, chat, locked) {
  const cards = [], steps = [];
  for (const r of m.results) {
    if (r.status === "waiting") cards.push(novaProposalHtml(chat.proposals?.[r.proposal], locked));
    else if (r.title) cards.push(`<div class="nova-card">
      <strong>${esc(r.title)}</strong>${r.about ? `<span class="nova-about">${esc(r.about)}</span>` : ""}
      <details><summary>Details</summary><p>${fmtNova(r.text)}</p></details>
      ${r.href ? `<a class="btn sm primary" href="${esc(r.href)}">${esc(r.link)}</a>` : ""}</div>`);
    else steps.push(r);
  }
  let list = steps.length ? `<ul class="nova-steplist">${steps.map(novaStepHtml).join("")}</ul>` : "";
  if (steps.length > 3) {
    const bad = steps.filter((r) => !["done", "unchanged"].includes(r.status)).length;
    list = `<details class="nova-activity" ${bad ? "open" : ""}><summary>${steps.length - bad} of ${steps.length} steps done${
      bad ? ` · ${bad} need${bad === 1 ? "s" : ""} attention` : ""}</summary>${list}</details>`;
  }
  return list + cards.join("");
}

function novaMessageHtml(m, chat, { last, locked }) {
  if (m.kind === "summary") return novaSummaryHtml(m);
  if (m.settled) return "";     // the cancelled card says it
  if (m.role === "user") return `<div class="nova-msg me"><div class="nova-text">${fmtNova(m.content)}</div></div>`;
  const text = m.results ? m.lead : m.content;
  const first = m.results?.every((r) => r.status === "waiting");   // say why, then show the card
  const extra = !last ? "" : [
    ...(m.actions || []).map((a, i) => `<button type="button" class="btn sm" data-go="${i}">${esc(novaActLabel(a))}</button>`),
    ...(m.choices || []).map((c) => `<button type="button" class="btn sm nova-choice" data-say="${esc(c)}" ${locked ? "disabled" : ""}>${esc(c)}</button>`),
  ].join("");
  return `<div class="nova-msg nova"><div class="nova-body">
    ${m.intent ? `<div class="nova-intent">${fmtNova(m.intent)}</div>` : ""}
    ${m.results && !first ? novaResultsHtml(m, chat, locked) : ""}
    ${text ? `<div class="nova-text">${fmtNova(text)}</div>` : ""}
    ${first ? novaResultsHtml(m, chat, locked) : ""}
    ${extra ? `<div class="nova-acts">${extra}</div>` : ""}</div></div>`;
}

/* The exact emails a send covers. Only what is ticked here is approved. */
async function openNovaSendReview(pid) {
  let p;
  try { p = await api("/api/assistant/proposals/" + pid); }
  catch (e) { return toast(e.message, "bad"); }
  if (p.status !== "pending" || !p.items.length) {
    openModal("Review emails", `<p>${p.items.length ? "This request is no longer open." : "Every draft changed since Nova prepared this."}
      Ask Nova to send again to review the current versions.</p>
      <div class="modal-actions"><button class="btn" id="nrClose">Close</button></div>`);
    $("#nrClose").onclick = closeModal;
    return;
  }
  // Sending an email also approves the follow-ups shown under it.
  const cid = p.items[0].campaign_id, later = {};
  let seen = true;
  try {
    const r = await api(`/api/campaigns/${cid}/followups`);
    r.items.forEach((f) => { (later[f.contact_id] = later[f.contact_id] || []).push(f); });
    seen = r.replies_seen;
  } catch { /* not shown, so not approved: they wait in Review when due */ }
  const any = p.items.some((it) => later[it.contact_id]);
  openModal(p.title.replace(/\?$/, ""), `
    ${any ? `<p class="w-hint">This also approves the follow-ups shown under each email. They send automatically when due, unless the person replies, bounces or unsubscribes.</p>
      ${seen ? "" : `<div class="w-note warn"><div>${NO_REPLIES_SEEN}</div></div>`}` : ""}
    ${p.lines.map((l) => `<p class="w-hint">${esc(l)}</p>`).join("")}
    ${p.changed ? `<p class="w-note warn">${p.changed} changed since Nova prepared this and won't be sent.</p>` : ""}
    <label class="nova-rv-all"><input type="checkbox" id="nrAll" checked> Select all</label>
    <div class="nova-rv">${p.items.map((it, i) => `<label class="nova-rv-item">
      <input type="checkbox" data-i="${i}" checked>
      <span><span class="nova-rv-to">To ${it.name ? `<strong>${esc(it.name)}</strong> ` : ""}&lt;${esc(it.recipient)}&gt;</span>
        <strong>${esc(it.subject || "(no subject)")}</strong><span class="nova-rv-body">${esc(it.body)}</span>${followupPreview(later[it.contact_id] || [])}</span></label>`).join("")}</div>
    <div class="modal-actions"><button class="btn" id="nrClose">Back</button>
      <button class="btn primary" id="nrSend"></button></div>`);
  const boxes = $$(".nova-rv input"), go = $("#nrSend");
  const count = () => {
    const n = boxes.filter((b) => b.checked).length;
    go.textContent = `Approve and send ${n} email${n === 1 ? "" : "s"}`;
    go.disabled = !n;
    $("#nrAll").checked = n === boxes.length;
  };
  boxes.forEach((b) => { b.onchange = count; });
  $("#nrAll").onchange = (e) => { boxes.forEach((b) => { b.checked = e.target.checked; }); count(); };
  $("#nrClose").onclick = closeModal;
  go.onclick = async () => {
    if (NovaChat.state.flight) return toast("Wait for Nova to finish first.");
    const chosen = boxes.filter((b) => b.checked).map((b) => p.items[b.dataset.i]);
    const items = chosen.map(({ id, revision, recipient }) => ({ id, revision, recipient }));
    const extra = chosen.flatMap((it) => later[it.contact_id] || []);
    go.disabled = true;
    if (extra.length) await approveFollowups(cid, extra).catch(() =>
      toast("The follow-ups couldn’t be approved. They will wait in Review when due.", "warn"));
    closeModal();
    NovaChat.decide(pid, "approve", items);
  };
  count();
}

/* ---- one view of the chat: wires a stream, composer and status line ---- */

function novaView(root, { botSize, onPaint, onLeave }) {
  const find = (s) => root.querySelector(s);
  const stream = find("[data-stream]"), form = find("form"), input = find("textarea"), note = find("[data-notice]");
  const status = find("[data-status]"), left = find("[data-left]"), chip = find("[data-context]");
  wireNovaVoice(input);
  let shown = "", key = null;

  const intro = () => `<div class="nova-intro">${window.NovaFur.html(botSize, "nova-intro-bot")}
    <h2>What can I help you with?</h2><div class="nova-prompts">${
    ["Summarize my campaigns", "Draft for a list", "Show emails waiting for review"]
      .map((t) => `<button type="button" class="btn sm" data-prompt="${t}">${t}</button>`).join("")}</div></div>`;

  const size = () => {
    if (!input) return;
    input.style.height = "auto";
    input.style.height = Math.min(input.scrollHeight, 160) + "px";
    const room = 4000 - input.value.length;
    left.textContent = room < 500 ? `${room} characters left` : "";
    find("[type=submit]").disabled = !!NovaChat.state.flight || !input.value.trim();
  };

  function paint(what) {
    const S = NovaChat.state, f = S.flight, here = f && NovaChat.mine(f);
    const working = here ? (f.settling ? "Checking what happened to your last message…" : f.doing || "Nova is thinking…")
      : S.chat?.pending ? "Nova is working on a message from another tab…" : "";
    if (what !== "status") {
      let html;
      const atEnd = stream.scrollHeight - stream.scrollTop - stream.clientHeight < 40;
      if (S.loadError) html = `<div class="nova-empty"><p>Couldn't load your chats. ${esc(S.loadError)}</p>
        <button type="button" class="btn sm" data-reload>Try again</button></div>`;
      else if (!S.ready) html = '<div class="nova-empty">Loading your chats…</div>';
      else {
        const list = S.chat?.messages || [];
        html = list.map((m, i) => novaMessageHtml(m, S.chat, { last: i === list.length - 1 && !working, locked: !!f })).join("");
        const text = here ? f.fields.text : S.chat?.pending?.text;
        if (working && text) html += novaMessageHtml({ role: "user", content: text }, null, {});
        if (!html) html = working ? "" : intro();
        if (working) html += `<div class="nova-msg nova"><div class="nova-body nova-working">
          <span class="nova-typing" aria-hidden="true"><span></span><span></span><span></span></span><span data-doing>${esc(working)}</span></div></div>`;
      }
      if (html !== shown) {
        const open = [...stream.querySelectorAll("details")].map((d) => d.open);
        const same = key === (S.chat?.id || 0);
        const stay = same && stream.scrollHeight - stream.scrollTop - stream.clientHeight > 160 && !here;
        const top = stream.scrollTop;
        stream.innerHTML = shown = html;
        if (same) [...stream.querySelectorAll("details")].forEach((d, i) => { if (open[i] != null) d.open = open[i]; });
        window.NovaFur.paint(stream);
        stream.scrollTop = stay ? top : stream.scrollHeight;
      }
      note.hidden = !S.notice;
      if (S.notice) {
        note.innerHTML = `<span>${esc(S.notice.text)}</span>${S.notice.label
          ? `<button type="button" class="btn sm" data-notice-go>${esc(S.notice.label)}</button>` : ""}
          <button type="button" class="nova-x" data-notice-x aria-label="Dismiss">${wic("x")}</button>`;
      }
      chip.hidden = !S.context;
      if (S.context) chip.innerHTML = `<span>About: ${esc(S.context.name)}</span>
        <button type="button" class="nova-x" data-context-x aria-label="Stop using this campaign">${wic("x")}</button>`;
      if (input && document.activeElement !== input || key !== (S.chat?.id || 0) || !NovaChat.text() || !input?.value) {
        if (input) input.value = NovaChat.text();
      }
      key = S.chat?.id || 0;
      size();
      onPaint?.(S);
      if (atEnd) stream.scrollTop = stream.scrollHeight;    // the notice or chip took some room
    } else {
      const el = stream.querySelector("[data-doing]");
      if (el) el.textContent = working;
      shown = "";
    }
    const say = working || S.said;
    if (status.textContent !== say) status.textContent = say;
  }

  root.addEventListener("click", (e) => {
    const S = NovaChat.state, at = (s) => e.target.closest(s);
    let b;
    if ((b = at("[data-prompt]"))) {
      if (!input) return;
      input.value = b.dataset.prompt; NovaChat.draft(input.value); size(); input.focus();
    } else if ((b = at("[data-say]"))) NovaChat.send({ text: b.dataset.say });
    else if ((b = at("[data-go]"))) {
      const a = S.chat?.messages.at(-1)?.actions?.[b.dataset.go];
      if (a) { location.hash = a.type === "find_people" ? `#/company/${a.company_id}` : a.href; onLeave?.(); }
    } else if ((b = at("[data-decide]"))) {
      const pid = Number(b.dataset.pid);
      if (b.dataset.decide === "review") openNovaSendReview(pid);
      else NovaChat.decide(pid, b.dataset.decide);
    } else if (at("[data-reload]")) NovaChat.retryLoad();
    else if (at("[data-notice-go]")) S.notice?.action?.();
    else if (at("[data-notice-x]")) { S.notice = null; NovaChat.emit(); }
    else if (at("[data-context-x]")) { S.context = null; NovaChat.emit(); input?.focus(); }
    else if (at("[data-stream] a[href^='#/']")) onLeave?.();
  });
  if (input) {
    input.oninput = () => { NovaChat.draft(input.value); size(); };
    input.onkeydown = (e) => {
      if (e.key === "Enter" && !e.shiftKey && !e.isComposing) { e.preventDefault(); form.requestSubmit(); }
    };
    form.onsubmit = (e) => {
      e.preventDefault();
      const text = input.value.trim();
      if (!text || NovaChat.state.flight || !NovaChat.state.ready) return;
      input.value = "";
      NovaChat.send({ text }, { typed: true });
    };
  }
  NovaChat.attach({ alive: () => root.isConnected, paint });
  paint();
  return { input, paint };
}

const novaComposer = (send) => `
  <div class="nova-notice" data-notice role="alert" hidden></div>
  <div class="nova-context" data-context hidden></div>
  <form class="nova-input" autocomplete="off">
    <textarea rows="1" maxlength="4000" placeholder="Message Nova…" aria-label="Message Nova"></textarea>
    <button class="nova-send" type="submit" aria-label="Send" disabled>${send}</button>
  </form>
  <div class="nova-under"><div class="nova-models" hidden></div><span data-left aria-live="polite"></span></div>`;
const NOVA_SEND = '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M12 19V5M5 12l7-7 7 7"/></svg>';

// Past chats, newest first, for the full page and the widget.
function novaThreadsHtml(S, query) {
  const q = query.trim().toLowerCase();
  return S.threads.filter((t) => t.title.toLowerCase().includes(q)).map((t) =>
    `<button type="button" data-thread="${t.id}" aria-current="${t.id === S.chat?.id}" title="${esc(t.title)}">${esc(t.title)}</button>`)
    .join("") || (q ? "No matches" : "Your chats will appear here.");
}

/* ---- full page ---- */

NV.assistant = async (el) => {
  el.innerHTML = `<section class="nova-shell">
    <aside class="nova-history" id="novaHistory" aria-label="Chat history">
      <button type="button" class="btn primary" id="novaNew">＋ New chat</button>
      <input type="search" id="novaSearch" placeholder="Search chats" aria-label="Search chat titles">
      <strong>Recent chats</strong>
      <div id="novaList"></div>
    </aside>
    <div class="nova-chat">
      <header class="nova-bar">
        <button type="button" class="btn sm" id="novaToggle" aria-controls="novaHistory">History</button>
        <strong id="novaTitle">Nova</strong>
        <button type="button" class="btn sm" id="novaMemory">Memory</button>
        <details class="nova-options" hidden>
          <summary class="btn sm" aria-label="Chat options">•••</summary>
          <div><button type="button" class="btn sm" id="novaRename">Rename</button>
            <button type="button" class="btn sm danger" id="novaDelete">Delete</button></div>
        </details>
        <button type="button" class="btn sm" id="novaPlus" aria-label="New chat">＋</button>
      </header>
      <div class="nova-stream" data-stream tabindex="0" role="region" aria-label="Conversation"></div>
      <div class="nova-sr" data-status role="status"></div>
      ${AI_DRAFTING ? novaComposer(NOVA_SEND)
      : `<div data-notice hidden></div><div data-context hidden></div>
        <button type="button" class="btn primary" id="novaConnect">Choose an AI provider to start</button>`}
    </div></section>`;
  const shell = $(".nova-shell", el), find = (s) => $(s, shell);
  const search = find("#novaSearch"), toggle = find("#novaToggle"), options = find(".nova-options");
  const small = () => window.matchMedia("(max-width: 940px)").matches;
  const historyOpen = (open) => {
    find("#novaHistory").hidden = !open;
    toggle.setAttribute("aria-expanded", String(open));
  };
  historyOpen(!small());
  const paintList = () => {
    find("#novaList").innerHTML = novaThreadsHtml(NovaChat.state, search.value);
  };
  const { input } = novaView(shell, { botSize: 120, onPaint(S) {
    find("#novaTitle").textContent = S.chat?.title || "New chat";
    options.hidden = !S.chat;
    paintList();
  } });
  const go = async (id) => {
    if (small()) historyOpen(false);
    await NovaChat.open(id);
    if (!small() && shell.isConnected) input?.focus();
  };
  search.oninput = paintList;
  find("#novaList").onclick = (e) => {
    const b = e.target.closest("[data-thread]");
    if (b) go(Number(b.dataset.thread));
  };
  find("#novaNew").onclick = find("#novaPlus").onclick = () => go(null);
  find("#novaMemory").onclick = openNovaMemory;
  toggle.onclick = () => historyOpen(find("#novaHistory").hidden);
  shell.addEventListener("click", (e) => {
    if (!e.target.closest("summary")) options.open = false;
    if (small() && e.target.closest(".nova-chat") && !toggle.contains(e.target)) historyOpen(false);
  });
  shell.addEventListener("keydown", (e) => {
    if (e.key !== "Escape") return;
    if (options.open) { options.open = false; $("summary", options).focus(); }
    else if (small() && !find("#novaHistory").hidden) { historyOpen(false); toggle.focus(); }
  });
  const guard = async (work) => { try { await work(); } catch (e) { toast(e.message, "bad"); } };
  find("#novaRename").onclick = () => {
    const title = window.prompt("Chat title", NovaChat.state.chat.title)?.trim();
    if (title) guard(() => NovaChat.rename(title));
  };
  find("#novaDelete").onclick = async () => {
    if (await confirmDialog("Permanently delete this chat?", { danger: true, confirmLabel: "Delete" }))
      guard(() => NovaChat.remove());
  };
  const connect = find("#novaConnect");
  if (connect) connect.onclick = () => openAiPicker(() => NV.assistant(el));
  refreshNovaModels();
  NovaChat.load();
  if (!small()) input?.focus();
};

/* ---- floating widget: the same chat, on every other page ---- */

(function novaWidget() {
  let mounted = false;

  // The campaign you came from stays the subject on the full page until cleared.
  function follow() {
    const m = /^#\/campaign\/(\d+)$/.exec(location.hash), S = NovaChat.state;
    if (m) {
      const id = Number(m[1]);
      if (S.context?.id === id) return;
      S.context = { id, name: "this campaign" };
      NovaChat.emit();
      api("/api/campaigns/" + id).then((c) => {
        if (S.context?.id === id) { S.context.name = c.name; NovaChat.emit(); }
      }, () => { if (S.context?.id === id) { S.context = null; NovaChat.emit(); } });
    } else if (!location.hash.startsWith("#/assistant") && S.context) { S.context = null; NovaChat.emit(); }
  }

  function mount() {
    if (typeof ME === "undefined" || !ME) return;      // only when signed in
    if (mounted) return;
    mounted = true;
    const w = document.createElement("div");
    w.className = "nova-widget";
    w.innerHTML = `<button class="nova-fab" id="novaFab" type="button" aria-label="Chat with Nova" title="Chat with Nova">${window.NovaFur.html(76)}</button>
      <section class="nova-widget-panel" id="novaWPanel" hidden aria-label="Nova chat">
        <header class="nova-whead">${window.NovaFur.html(40, "nova-whead-bot")}
          <span class="nova-whead-txt"><strong>Nova</strong><span data-title></span></span>
          <button class="nova-wicon" id="novaWHistory" type="button" title="Past chats" aria-label="Past chats" aria-expanded="false" aria-controls="novaWHist">
            <svg viewBox="0 0 24 24" class="ic" aria-hidden="true"><path d="M3 12a9 9 0 1 0 3-6.7L3 8M3 3v5h5M12 7v5l3 2"/></svg></button>
          <button class="nova-wicon" id="novaWNew" type="button" title="New chat" aria-label="New chat">＋</button>
          <button class="btn sm" id="novaWMemory" type="button">Memory</button>
          <a class="nova-wicon" href="#/assistant" id="novaWFull" title="Open this chat in full view" aria-label="Open this chat in full view">
            <svg viewBox="0 0 24 24" class="ic" aria-hidden="true"><path d="M15 3h6v6M9 21H3v-6M21 3l-7 7M3 21l7-7"/></svg></a>
          <button class="nova-wicon" id="novaWClose" type="button" aria-label="Close">${wic("x")}</button>
          <div class="nova-whist" id="novaWHist" hidden>
            <input type="search" placeholder="Search chats" aria-label="Search chat titles">
            <div class="nova-whist-list"></div></div></header>
        <div class="nova-wstream" data-stream tabindex="0" role="region" aria-label="Conversation"></div>
        <div class="nova-sr" data-status role="status"></div>
        ${novaComposer(NOVA_SEND)}</section>`;
    document.body.appendChild(w);
    window.NovaFur.paint(w); window.NovaFur.wire();
    const $w = (s) => w.querySelector(s), panel = $w("#novaWPanel"), fab = $w("#novaFab");
    const phone = document.createElement("button");
    Object.assign(phone, { id: "novaMobile", className: "btn sm", type: "button", innerHTML: wic("spark") + " Nova" });
    phone.setAttribute("aria-controls", "novaWPanel");
    document.querySelector(".topbar .brand")?.after(phone);

    // Past chats drop down over the conversation; picking one switches to it.
    const hist = $w("#novaWHist"), find = $w("#novaWHist input"), histBtn = $w("#novaWHistory");
    const paintHist = () => {
      if (!hist.hidden) $w(".nova-whist-list").innerHTML = novaThreadsHtml(NovaChat.state, find.value);
    };
    const history = (open) => {
      hist.hidden = !open;
      histBtn.setAttribute("aria-expanded", String(open));
      if (open) { find.value = ""; paintHist(); find.focus(); }
    };
    histBtn.onclick = () => history(hist.hidden);
    find.oninput = paintHist;
    hist.onclick = async (e) => {
      const b = e.target.closest("[data-thread]");
      if (!b) return;
      history(false);
      await NovaChat.open(Number(b.dataset.thread));
      if (!panel.hidden) input.focus();
    };
    panel.addEventListener("click", (e) => {
      if (!hist.hidden && !hist.contains(e.target) && !histBtn.contains(e.target)) history(false);
    });

    const toggle = (open = panel.hidden) => {
      const had = panel.contains(document.activeElement);
      panel.hidden = !open;
      if (!open) history(false);
      w.classList.toggle("open", open);
      for (const b of [phone, fab]) b.setAttribute("aria-expanded", String(open));
      if (open) { refreshNovaModels(); NovaChat.load(); setTimeout(() => input.focus(), 60);
        const s = $w("[data-stream]"); s.scrollTop = s.scrollHeight; }
      else if (had) (fab.offsetParent ? fab : phone).focus();
    };
    const { input } = novaView(panel, { botSize: 72, onLeave: () => toggle(false), onPaint(S) {
      $w("[data-title]").textContent = S.chat?.title || "New chat";
      paintHist();
    } });
    toggle(false);
    phone.onclick = fab.onclick = () => toggle();
    $w("#novaWClose").onclick = () => toggle(false);
    $w("#novaWFull").onclick = () => toggle(false);
    $w("#novaWNew").onclick = () => { NovaChat.open(null); input.focus(); };
    $w("#novaWMemory").onclick = () => { toggle(false); openNovaMemory(); };
    panel.addEventListener("keydown", (e) => {
      if (e.key !== "Escape") return;
      if (hist.hidden) toggle(false); else { history(false); histBtn.focus(); }
    });

    const route = () => {       // redundant on the full page
      const full = location.hash.startsWith("#/assistant");
      if (full && !panel.hidden) toggle(false);
      phone.hidden = full;
      w.classList.toggle("hidden", full);
      if (ME) follow();
    };
    window.addEventListener("hashchange", route);
    route();
  }

  // syncChrome runs on every navigation in the signed-in app.
  if (window.OutreachUI && window.OutreachUI.syncChrome) {
    const before = window.OutreachUI.syncChrome;
    window.OutreachUI.syncChrome = function () { before.apply(this, arguments); mount(); };
  }
  window.addEventListener("hashchange", mount);
  setTimeout(mount, 400);
})();
