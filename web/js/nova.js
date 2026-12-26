/* Nova chat. One client (NovaChat) holds the conversation; the full page and the
   floating widget are two views of it, so they always show the same thread,
   draft text and pending request.

   Each message carries a request id. If the response is lost, the client asks
   the server what became of that id instead of sending the message again. */
"use strict";

/* Keep dropping a file outside Nova's chat from navigating the browser to it.
   Registered once at module level (and once for dragend highlight cleanup). */
(function guardFileDrops() {
  const hasFiles = (e) => {
    const dt = e.dataTransfer;
    if (!dt) return false;
    try { return Array.from(dt.types || []).includes("Files"); } catch { return false; }
  };
  const guard = (e) => hasFiles(e) && !e.defaultPrevented
    && !(e.target && e.target.closest && e.target.closest("input[type=file]"));
  window.addEventListener("dragover", (e) => {
    if (!guard(e)) return;
    e.preventDefault();
    if (e.dataTransfer) {
      try { e.dataTransfer.dropEffect = "none"; } catch { /* ignore */ }
    }
  });
  window.addEventListener("drop", (e) => {
    if (!guard(e)) return;
    e.preventDefault();
  });
  document.addEventListener("dragend", () => {
    document.querySelectorAll(".nova-drop").forEach((el) => el.classList.remove("nova-drop"));
  });
})();

const NovaChat = (() => {
  const PATH = "/api/assistant/threads", FLIGHT = "nova_flight";
  const fresh = () => ({
    ready: false, loading: false, loadError: "",
    threads: [], chat: null,        // chat: the server's view, or null for a new one
    flight: null,                   // the one request in progress
    notice: null,                   // {text, action, label} shown above the composer
    drafts: new Map(), files: new Map(), view: 0, context: null, said: "",
    landedNew: null,               // chat id a new chat just received (same conversation)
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

  // ---- attachments (kept per chat, in memory only; never saved) --------
  const MAX_FILES = 5, MAX_IMAGES = 3, MAX_TOTAL = 3000000, MAX_IMAGE_SIDE = 1600;
  const IMAGE_EXTS = new Set([".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp", ".avif",
    ".heic", ".heif", ".tif", ".tiff"]);
  // Refused before upload. Anything else goes to the server, which reads it if it holds text.
  const REFUSED = [
    [/\.(zip|rar|7z|gz|tgz|tar|bz2|xz)$/i, "Nova can't open ZIP files. Take the files out and attach them directly."],
    [/\.(mp4|mov|avi|mkv|webm|wmv|m4v|mp3|wav|m4a|aac|ogg|flac)$/i, "Nova can't watch or listen to files. Attach a transcript or a screenshot instead."],
    [/\.(exe|msi|apk|app|dmg|iso|dll|bin|jar|deb|rpm)$/i, "Program files have nothing Nova can read."],
    [/\.(doc|dot)$/i, "This is an older Word file. Save it as .docx or PDF and attach that."],
    [/\.(ppt|pps)$/i, "This is an older PowerPoint file. Save it as .pptx or PDF and attach that."],
    [/\.(pages|numbers|odt|ods|odp|epub)$/i, "Nova can't read this format. Export it as a PDF and attach that."],
    [/\.(psd|ai|sketch|fig|indd)$/i, "Nova can't read design files. Export it as a PNG or PDF and attach that."],
    [/\.key$/i, "This could be a private key, so it wasn't sent to your AI provider. If it's a Keynote file, export it as a PDF."],
    [/^(?:\.env.*|.*\.(?:env|pem|p12|pfx|ppk|keystore|jks|kdbx))$/i, "This file may hold passwords or keys, so it wasn't sent to your AI provider."],
  ];
  let fileSeq = 0, addQueue = Promise.resolve();

  const chatFiles = (s, k) => {
    if (!s.files.has(k)) s.files.set(k, []);
    return s.files.get(k);
  };
  const currentFiles = () => (S.files.get(key()) || []).slice();
  const listFor = (s, k, id) => {
    const direct = s.files.get(k);
    if (direct && direct.some((a) => a.id === id)) return direct;
    for (const arr of s.files.values()) {
      if (arr.some((a) => a.id === id)) return arr;
    }
    return null;
  };
  const keyFor = (s, k, flight) => (k === 0 && flight && flight.landedChat)
    ? flight.landedChat : k;
  const extOf = (name) => {
    const m = /\.[^.]+$/.exec(String(name || ""));
    return m ? m[0].toLowerCase() : "";
  };
  const cleanFileName = (raw) => {
    const base = String(raw || "").split(/[\\/]/).pop()
      .replace(/[\u0000-\u001f\u007f]/g, "").trim().slice(0, 120);
    return base || "file";
  };
  const replaceExt = (name, ext) => {
    const clean = cleanFileName(name);
    const i = clean.lastIndexOf(".");
    return (i > 0 ? clean.slice(0, i) : clean) + ext;
  };
  const readDataUrl = (blob) => new Promise((resolve, reject) => {
    const r = new FileReader();
    r.onload = () => resolve(String(r.result || ""));
    r.onerror = () => reject(r.error || new Error("read failed"));
    r.readAsDataURL(blob);
  });
  const removeAttachment = (s, k, id) => {
    const arr = listFor(s, k, id);
    if (!arr) return false;
    const i = arr.findIndex((a) => a.id === id);
    if (i < 0) return false;
    arr.splice(i, 1);
    if (!arr.length) {
      for (const [kk, vv] of s.files) if (vv === arr) s.files.delete(kk);
    }
    return true;
  };
  const screenshotName = (arr) => {
    const taken = new Set((arr || []).map((a) => a.name));
    let n = 1, name = "Screenshot.jpg";
    while (taken.has(name)) { n += 1; name = `Screenshot ${n}.jpg`; }
    return name;
  };
  async function decodeImage(file) {
    if (typeof createImageBitmap === "function") {
      try {
        const bmp = await createImageBitmap(file, { imageOrientation: "from-image" });
        if (bmp && (bmp.width || bmp.height)) {
          return { source: bmp, w: bmp.width, h: bmp.height,
            close: () => { try { bmp.close && bmp.close(); } catch { /* ignore */ } } };
        }
      } catch { /* fall back to <img> (older browsers) */ }
    }
    const url = URL.createObjectURL(file);
    try {
      return await new Promise((resolve, reject) => {
        const img = new Image();
        img.onload = () => resolve({ source: img, w: img.naturalWidth || img.width,
          h: img.naturalHeight || img.height, close: () => {} });
        img.onerror = () => reject(new Error("decode"));
        img.src = url;
      });
    } finally { URL.revokeObjectURL(url); }
  }
  async function shrinkImage(file) {
    const img = await decodeImage(file);
    try {
      const scale = Math.min(1, MAX_IMAGE_SIDE / Math.max(img.w || 1, img.h || 1));
      const w = Math.max(1, Math.round((img.w || 1) * scale));
      const h = Math.max(1, Math.round((img.h || 1) * scale));
      const canvas = document.createElement("canvas");
      canvas.width = w; canvas.height = h;
      const ctx = canvas.getContext("2d");
      if (!ctx) throw new Error("canvas");
      ctx.fillStyle = "#fff";
      ctx.fillRect(0, 0, w, h);
      ctx.drawImage(img.source, 0, 0, w, h);
      return await new Promise((resolve, reject) => {
        if (!canvas.toBlob) return reject(new Error("encode"));
        canvas.toBlob((blob) => blob ? resolve(blob) : reject(new Error("encode")),
          "image/jpeg", 0.85);
      });
    } finally { img.close(); }
  }

  async function processOne(s, k0, file, opts, flight) {
    if (!file) return;
    const k = keyFor(s, k0, flight);
    const rawName = cleanFileName(file.name || (opts.screenshot ? "Screenshot" : "file"));
    let ext = extOf(rawName);
    if (!ext && file.type && /^image\/(jpe?g|png|webp|gif|bmp|avif|hei[cf]|tiff)$/.test(file.type)) ext = ".jpg";
    const refused = REFUSED.find(([kind]) => kind.test(rawName));
    if (refused) { toast(`${rawName}: ${refused[1]}`, "bad"); return; }
    const isImage = IMAGE_EXTS.has(ext);
    const arr = chatFiles(s, k);
    if (arr.length >= MAX_FILES) {
      toast(`You can attach at most ${MAX_FILES} files.`, "bad");
      return;
    }
    if (isImage && arr.filter((a) => a.kind === "image").length >= MAX_IMAGES) {
      toast(`You can attach at most ${MAX_IMAGES} images.`, "bad");
      return;
    }
    if (!isImage) {
      const total = arr.reduce((n, a) => n + (a.size || 0), 0);
      if (total + (file.size || 0) > MAX_TOTAL) {
        toast("Those files are too big. You can attach up to 3 MB in total.", "bad");
        return;
      }
    }
    const finalName = isImage
      ? (opts.screenshot ? screenshotName(arr) : replaceExt(rawName, ".jpg"))
      : rawName;
    const att = { id: String(++fileSeq), name: finalName, kind: isImage ? "image" : "file",
      size: file.size || 0, data: "", preview: "", busy: true, error: "" };
    arr.push(att);
    emit();
    if (isImage) {
      try {
        const blob = await shrinkImage(file);
        if (s !== S) return;
        const cur = listFor(s, k, att.id);
        if (!cur) return;
        const others = cur.reduce((n, a) => n + (a.id === att.id ? 0 : (a.size || 0)), 0);
        if (others + blob.size > MAX_TOTAL) {
          removeAttachment(s, k, att.id);
          emit();
          toast("Those files are too big. You can attach up to 3 MB in total.", "bad");
          return;
        }
        const dataUrl = await readDataUrl(blob);
        if (s !== S || !listFor(s, k, att.id)) return;
        Object.assign(att, { size: blob.size, data: dataUrl.slice(dataUrl.indexOf(",") + 1),
          preview: dataUrl, busy: false, error: "" });
        emit();
      } catch {
        const present = s === S && !!listFor(s, k, att.id);
        if (present) { removeAttachment(s, k, att.id); emit(); }
        if (present) toast(`${rawName} can't be opened as an image. Save it as a JPG or PNG and try again.`, "bad");
      }
      return;
    }
    try {
      const dataUrl = await readDataUrl(file);
      if (s !== S || !listFor(s, k, att.id)) return;
      Object.assign(att, { data: dataUrl.slice(dataUrl.indexOf(",") + 1),
        busy: false, error: "" });
      emit();
    } catch {
      const present = s === S && !!listFor(s, k, att.id);
      if (present) { removeAttachment(s, k, att.id); emit(); toast(`${rawName} couldn't be read. Try attaching it again.`, "bad"); }
    }
  }

  function addFiles(fileList, opts = {}) {
    const list = Array.from(fileList || []).filter(Boolean);
    if (!list.length) return Promise.resolve();
    const s = S, k = key(), flight = S.flight;
    addQueue = addQueue.then(async () => {
      for (const file of list) {
        if (s !== S) break;
        await processOne(s, k, file, opts, flight);
      }
    }).catch(() => {});
    return addQueue;
  }

  function dropFile(id) {
    if (removeAttachment(S, key(), String(id))) emit();
  }

  // A different member or workspace never sees the previous one's chat.
  function sync() {
    const now = ME ? `${ME.email}|${ME.workspace}` : "";
    if (now !== owner) { owner = now; S = fresh(); }
  }

  function remember(f) {
    try {
      if (f) {
        const safe = { ...f, owner, view: undefined };
        delete safe.attachments;          // in-memory only (never file data)
        delete safe.restored;
        if (safe.fields) {
          const fields = { ...safe.fields };
          const files = fields.files;
          delete fields.files;            // never write base64 data to storage
          safe.fields = fields;
          if (Array.isArray(files) && files.length) {
            safe.fileNames = files.map((x) => x && x.name).filter(Boolean);
          }
        }
        sessionStorage.setItem(FLIGHT, JSON.stringify(safe));
      } else sessionStorage.removeItem(FLIGHT);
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
    S.landedNew = null;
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
        S.landedNew = null;
      }
    }
  }

  const newId = () => (window.crypto?.randomUUID ? crypto.randomUUID()
    : Date.now().toString(36) + Math.random().toString(36).slice(2) + "-nova");

  // fields: {text} for a message, or {proposal, decision, items} for a card.
  function send(fields, { typed = false, draft = fields?.text } = {}) {
    if (S.flight) return;
    const campaign = /^#\/campaign\/(\d+)$/.exec(location.hash);
    const hasFiles = Array.isArray(fields?.files) && fields.files.length > 0;
    const atts = hasFiles ? currentFiles() : [];
    if (hasFiles) S.files.delete(key());     // cleared when sent
    S.flight = {
      id: newId(), thread: S.chat?.id || null, view: S.view, typed, draft, fields,
      fileNames: hasFiles ? (atts.length ? atts.map((a) => a.name)
        : fields.files.map((f) => f && f.name).filter(Boolean)) : undefined,
      attachments: hasFiles && atts.length ? atts : undefined,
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
    const isMine = mine(f);
    if (isMine) {
      if (f.thread == null) {           // the new chat got its real id
        const moved = S.files.get(0) || [];
        const existing = S.files.get(chat.id) || [];
        if (moved.length) S.files.set(chat.id, [...existing, ...moved]);
        S.files.delete(0);
        const pendingDraft = S.drafts.get(0);
        if (pendingDraft && !S.drafts.get(chat.id)) S.drafts.set(chat.id, pendingDraft);
        S.drafts.delete(0);
        f.landedChat = chat.id;         // queued/processing attachments follow the chat
      }
      S.landedNew = (f.thread == null && S.chat == null) ? chat.id : null;
      S.chat = chat; S.notice = null;
    } else toast(`Nova replied in “${chat.title}”`, "ok");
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
    const asked = Array.isArray(f.fields?.files) && f.fields.files.length > 0;
    const names = Array.isArray(f.fileNames) ? f.fileNames
      : (asked ? f.fields.files.map((x) => x && x.name).filter(Boolean) : []);
    const restoredFiles = !asked && names.length > 0;   // flight restored without data
    const attachAgain = restoredFiles
      ? ` The files weren't kept after reload (${names.join(", ")}), so attach them again.` : "";
    // Typed words always come back to the composer they were typed in.
    const restoreText = f.draft != null ? f.draft : (f.fields?.text || "");
    const k = f.thread || 0;
    if (f.typed && restoreText && !S.drafts.get(k)) S.drafts.set(k, restoreText);
    if (Array.isArray(f.attachments) && f.attachments.length && !(S.files.get(k)?.length)) {
      S.files.set(k, f.attachments.map((a) => ({ ...a })));   // come back with the text
    }
    if (!mine(f)) toast(e.message + attachAgain, "bad");
    else if (e.code === "workspace") S.notice = { text: e.message + attachAgain,
      label: "Reload", action: () => location.reload() };
    else if (stale) S.notice = { text: e.message + (f.typed
      ? " It's up to date now. Your message is still here to send." : " It's up to date now.") + attachAgain };
    else if (restoredFiles) S.notice = { text: e.message + attachAgain };
    else S.notice = {
      text: e.message, label: (asked || f.fields?.text) ? "Try again" : "",
      // Same id: if the first attempt did land after all, it is not repeated.
      action: () => {
        if (!asked) {                       // messages without files: as before
          if (f.typed) S.drafts.delete(f.thread || 0);
          dispatch({ ...f, view: S.view, settling: false });
          return;
        }
        const orig = Array.isArray(f.attachments) ? f.attachments : [];
        const tray = S.files.get(k) || [];
        const draft = S.drafts.get(k) || "";
        const sameTray = tray.length === orig.length
          && tray.every((a, i) => a.id === orig[i].id);
        const unchanged = sameTray && draft === restoreText;
        if (unchanged) {
          if (f.typed) S.drafts.delete(k);
          S.files.delete(k);
          dispatch({ ...f, view: S.view, settling: false });
          return;
        }
        // Edited or removed: send the current tray and draft as a NEW message.
        const text = draft.trim();
        const busy = tray.some((a) => a.busy);
        if (busy) return;
        if (!text && !tray.length) {
          S.notice = null;
          emit();
          return;
        }
        const fields = { text: text || NOVA_FILES_TEXT };
        if (tray.length) fields.files = tray.map((a) => ({ name: a.name, data: a.data }));
        send(fields, { typed: true, draft: text });
      },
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
    S.files.delete(id);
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
    files: () => { sync(); return currentFiles(); },
    addFiles, dropFile,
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

function novaFileChipsHtml(names) {
  if (!Array.isArray(names) || !names.length) return "";
  return `<div class="nova-filechips">${names.map((n) =>
    `<span class="nova-filechip">${esc(n)}</span>`).join("")}</div>`;
}

function novaFileSize(n) {
  n = Number(n) || 0;
  if (n < 1024) return `${n} B`;
  if (n < 1024 * 1024) return `${(n / 1024).toFixed(n < 10240 ? 1 : 0).replace(/\.0$/, "")} KB`;
  return `${(n / (1024 * 1024)).toFixed(1).replace(/\.0$/, "")} MB`;
}

function novaTrayHtml(files) {
  return files.map((a) => {
    const thumb = a.kind === "image"
      ? (a.preview ? `<img class="nova-file-thumb" src="${esc(a.preview)}" alt="">`
        : `<span class="nova-file-thumb nova-file-busy" aria-hidden="true"></span>`)
      : `<span class="nova-file-thumb nova-file-doc" aria-hidden="true"><svg viewBox="0 0 24 24"><path d="M6 3h8l4 4v14H6z"/><path d="M14 3v4h4"/></svg></span>`;
    const size = a.busy ? "…" : novaFileSize(a.size);
    return `<div class="nova-file" title="${esc(a.name)}">
      ${thumb}
      <span class="nova-file-meta"><span class="nova-file-name">${esc(a.name)}</span><span class="nova-file-size">${esc(size)}</span></span>
      <button type="button" class="nova-x" data-drop="${esc(a.id)}" aria-label="Remove ${esc(a.name)}">${wic("x")}</button>
    </div>`;
  }).join("");
}

function novaMessageHtml(m, chat, { last, locked }) {
  if (m.kind === "summary") return novaSummaryHtml(m);
  if (m.settled) return "";     // the cancelled card says it
  if (m.role === "user") return `<div class="nova-msg me"><div class="nova-text">${fmtNova(m.content)}</div>${novaFileChipsHtml(m.files)}</div>`;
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

/* Short visible label for a model id: drop a leading vendor/ and mark :free. */
function novaModelLabel(id) {
  let s = String(id || "").trim();
  s = s.replace(/^[^/]+\//, "");
  if (/:free$/i.test(s)) return s.replace(/:free$/i, "") + " (free)";
  return s;
}
// Models that obviously don't chat, hidden from the picker (never the current one).
const NOVA_MODEL_SKIP = /(?:embed|whisper|tts|transcribe|speech|dall-e|imagen|gpt-image|image-generation|-image(?![a-z])|veo|sora|moderation|guard|rerank|realtime|-audio|aqa|lyria)/i;
// Successful model lists by owner + active profile id, kept in memory only.
const novaModelCache = new Map();
const novaOwnerKey = () => (typeof ME !== "undefined" && ME ? `${ME.email}|${ME.workspace}` : "");

let novaUiSeq = 0, openPopCloser = null;
const novaLiveViews = new Set();
function pruneNovaViews() {
  for (const v of [...novaLiveViews]) if (!v.root.isConnected) v.dispose();
}
window.addEventListener("hashchange", () => {
  pruneNovaViews();
  setTimeout(pruneNovaViews, 0);
});

function novaView(root, { botSize, onPaint, onLeave, navigator = false } = {}) {
  const find = (s) => root.querySelector(s);
  const stream = find("[data-stream]"), form = find("form"), input = find("textarea"), note = find("[data-notice]");
  const status = find("[data-status]"), left = find("[data-left]"), chip = find("[data-context]");
  const tray = find("[data-files]"), filesNote = find("[data-files-note]");
  const imageInput = find("[data-image-input]");
  const fileInput = find("[data-file-input]");
  const addBtn = find("[data-attach]"), addMenu = find("[data-add-menu]");
  const addWrap = addBtn?.closest(".nova-add") || find(".nova-add");
  const voice = wireNovaVoice(input);
  let shown = "", key = null;

  /* ---- chat-space ring and usage pop-up ---- */
  const normSpace = (s) => ({
    messages: Math.max(0, Math.floor(Number(s?.messages) || 0)),
    max_messages: Math.max(1, Math.floor(Number(s?.max_messages) || 24)),
    percent: Math.min(100, Math.max(0, Math.round(Number(s?.percent) || 0))),
  });
  let space = normSpace(null);
  const inputRow = find(".nova-input-row");
  const micBtn = inputRow?.querySelector(".nova-mic");
  const ringId = `nova-usage-pop-${++novaUiSeq}`;
  const ring = document.createElement("button");
  ring.type = "button";
  ring.className = "nova-ring";
  ring.setAttribute("aria-controls", ringId);
  ring.setAttribute("aria-expanded", "false");
  ring.setAttribute("aria-label", "Chat space 0% used. Show usage");
  ring.innerHTML = '<svg viewBox="0 0 24 24" aria-hidden="true">' +
    '<circle class="nova-ring-track" cx="12" cy="12" r="9"/>' +
    '<circle class="nova-ring-arc" cx="12" cy="12" r="9" pathLength="100" stroke-dasharray="100 100"/>' +
    '</svg>';
  if (micBtn) micBtn.before(ring);
  else if (inputRow?.querySelector("[type=submit]")) inputRow.querySelector("[type=submit]").before(ring);
  else inputRow?.appendChild(ring);
  const ringArc = ring.querySelector(".nova-ring-arc");
  const pop = document.createElement("div");
  pop.className = "nova-usage-pop";
  pop.id = ringId;
  pop.setAttribute("role", "dialog");
  pop.setAttribute("aria-label", "Chat usage");
  pop.hidden = true;
  let popOpen = false;

  function renderRing() {
    const p = space.percent;
    ring.setAttribute("aria-label", `Chat space ${p}% used. Show usage`);
    ring.classList.toggle("is-high", p >= 80);
    if (ringArc) ringArc.style.strokeDashoffset = String(100 - p);
    ring.setAttribute("aria-expanded", String(popOpen));
  }

  function usagePopHtml() {
    const countPct = Math.floor(space.messages * 100 / space.max_messages);
    const lengthLimited = space.percent > countPct;
    let html = `<section class="nova-usage-sec">
      <h3>Chat space</h3>
      <p class="nova-usage-pct">${space.percent}% used</p>
      <div class="nova-usage-bar" role="img" aria-label="${space.percent}% used"><span style="width:${space.percent}%"></span></div>
      <p class="nova-usage-count">${space.messages} of ${space.max_messages} messages</p>
      <p class="nova-usage-note">When full, Nova turns older messages into a short summary.</p>
      ${lengthLimited ? '<p class="nova-usage-note">Long messages fill the space faster.</p>' : ""}
    </section>`;
    const ai = window.NovaAi;
    if (!ai || !ai.configured) return html;
    const active = (ai.profiles || []).find((p) => p.active);
    const provider = String(ai.provider || active?.provider || "");
    const model = String(ai.model || active?.model || "");
    const counts = (ai.usage || []).find((u) => u.provider === provider && u.model === model) || {};
    const fmt = (n) => {
      const v = Number(n);
      return (Number.isFinite(v) ? Math.max(0, Math.round(v)) : 0).toLocaleString("en-US");
    };
    const unreported = Number(counts.unreported || 0);
    return html + `<section class="nova-usage-sec" aria-label="Active model usage">
      <h3>Active model</h3>
      <p class="nova-usage-model">${esc(provider)}${provider && model ? " · " : ""}${esc(model)}</p>
      <dl class="nova-usage-stats">
        <div><dt>Requests</dt><dd>${esc(fmt(counts.requests || 0))}</dd></div>
        <div><dt>Tokens</dt><dd>${esc(fmt(counts.tokens || 0))}</dd></div>
      </dl>
      <p class="nova-usage-note">All-time, for this model</p>
      ${unreported > 0 ? '<p class="nova-usage-note">Some requests didn\'t report tokens, so this total is partial.</p>' : ""}
    </section>`;
  }

  function renderPop() {
    if (!popOpen) return;
    pop.innerHTML = usagePopHtml();
  }

  function positionPop() {
    if (!popOpen) return;
    const box = inputRow?.closest(".nova-input") || inputRow || ring;
    const br = box.getBoundingClientRect();
    const vw = window.innerWidth || document.documentElement.clientWidth;
    const vh = window.innerHeight || document.documentElement.clientHeight;
    const pr = pop.getBoundingClientRect();
    const w = Math.min(pr.width || 290, Math.max(1, vw - 16));
    const h = pr.height || 0;
    let left = br.left + (br.width - w) / 2;
    left = Math.min(Math.max(8, left), Math.max(8, vw - w - 8));
    let top = br.top - h - 8;
    if (top < 8) top = 8;
    if (h && top + h > vh - 8) top = Math.max(8, vh - h - 8);
    pop.style.left = `${Math.round(left)}px`;
    pop.style.top = `${Math.round(top)}px`;
  }

  function onPopDocClick(e) {
    if (!popOpen) return;
    if (pop.contains(e.target) || ring.contains(e.target)) return;
    closePop();
  }
  function onPopKey(e) {
    if (e.key !== "Escape" || !popOpen) return;
    e.preventDefault();
    e.stopPropagation();
    if (e.stopImmediatePropagation) e.stopImmediatePropagation();
    closePop({ focusRing: true });
  }
  const onAi = () => {
    if (!popOpen) return;
    renderPop();
    positionPop();
  };
  function openPop() {
    if (popOpen) return;
    if (openPopCloser && openPopCloser !== closePop) openPopCloser();
    openPopCloser = closePop;
    popOpen = true;
    ring.setAttribute("aria-expanded", "true");
    pop.hidden = false;
    renderPop();
    document.body.appendChild(pop);
    positionPop();
    document.addEventListener("click", onPopDocClick);
    window.addEventListener("keydown", onPopKey, true);
    window.addEventListener("resize", positionPop);
    window.addEventListener("nova-ai", onAi);
    if (typeof refreshNovaModels === "function") {
      Promise.resolve(refreshNovaModels()).then(() => {
        if (popOpen) { renderPop(); positionPop(); }
      }).catch(() => {});
    }
  }
  function closePop({ focusRing = false } = {}) {
    if (!popOpen) return;
    popOpen = false;
    pop.hidden = true;
    ring.setAttribute("aria-expanded", "false");
    pop.innerHTML = "";
    pop.remove();
    document.removeEventListener("click", onPopDocClick);
    window.removeEventListener("keydown", onPopKey, true);
    window.removeEventListener("resize", positionPop);
    window.removeEventListener("nova-ai", onAi);
    if (openPopCloser === closePop) openPopCloser = null;
    if (focusRing && ring.isConnected) ring.focus({ preventScroll: true });
  }
  ring.addEventListener("click", (e) => {
    e.preventDefault();
    if (popOpen) closePop();
    else openPop();
  });

  /* ---- AI model button and popup ---- */
  const modelBtn = find("[data-model]");
  const modelName = modelBtn?.querySelector(".nova-model-name");
  const modelPopId = `nova-model-pop-${++novaUiSeq}`;
  const modelPop = document.createElement("div");
  modelPop.className = "nova-model-pop";
  modelPop.id = modelPopId;
  modelPop.setAttribute("role", "dialog");
  modelPop.setAttribute("aria-label", "Choose AI model");
  modelPop.hidden = true;
  if (modelBtn) modelBtn.setAttribute("aria-controls", modelPopId);

  let modelPopOpen = false, modelLoading = false, modelError = "";
  let modelSearch = "", modelData = null, modelLoadedKey = "";
  let modelSaving = false, modelSwitching = false;
  let modelLoadSeq = 0, modelActionSeq = 0;

  const novaProviderName = (p) => ({
    google: "Google", groq: "Groq", openrouter: "OpenRouter", openai: "OpenAI",
    anthropic: "Anthropic", xai: "xAI", deepseek: "DeepSeek",
  }[p] || String(p || ""));

  function activeAiInfo(ai) {
    const profiles = Array.isArray(ai?.profiles) ? ai.profiles : [];
    const active = profiles.find((p) => p.active) || null;
    return {
      active,
      id: active && active.id != null ? String(active.id) : "",
      provider: String(ai?.provider || active?.provider || ""),
      model: String(ai?.model || active?.model || ""),
    };
  }
  const modelProfileKey = (ai) => {
    const cur = activeAiInfo(ai);
    const hint = cur.active?.hint ?? ai?.hint ?? "";
    return `${novaOwnerKey()}|${cur.id || `p:${cur.provider}`}|${cur.provider}|${String(hint)}`;
  };
  function syncModelBtn() {
    if (!modelBtn) return;
    const ai = window.NovaAi;
    if (!ai || !ai.configured) { modelBtn.hidden = true; return; }
    const cur = activeAiInfo(ai);
    modelBtn.hidden = false;
    if (modelName) modelName.textContent = novaModelLabel(cur.model) || cur.model;
    modelBtn.title = cur.provider && cur.model ? `${cur.provider} · ${cur.model}`
      : (cur.model || cur.provider || "AI model");
  }
  function modelChoices(ai) {
    const cur = activeAiInfo(ai).model;
    const out = [], seen = new Set();
    if (cur) { out.push(cur); seen.add(cur); }
    for (const raw of (Array.isArray(modelData) ? modelData : [])) {
      const id = String(raw || "");
      if (!id || seen.has(id) || NOVA_MODEL_SKIP.test(id)) continue;
      seen.add(id);
      out.push(id);
    }
    return out;
  }
  function modelShown(all) {
    const q = modelSearch.trim().toLowerCase();
    return q ? all.filter((m) => m.toLowerCase().includes(q)) : all;
  }
  function modelOptionHtml(id, current, disabled) {
    const sel = id === current;
    return `<button type="button" role="option" class="nova-model-opt" data-model-id="${esc(id)}" aria-selected="${sel ? "true" : "false"}"${disabled ? " disabled" : ""}>
      <span class="nova-model-opt-txt">${esc(id)}</span>${sel ? `<span class="nova-model-tick" aria-hidden="true">${wic("check")}</span>` : ""}</button>`;
  }
  function modelResultsHtml(ai) {
    const cur = activeAiInfo(ai).model;
    const shown = modelShown(modelChoices(ai));
    const disabled = modelSaving || modelSwitching;
    let html = `<div class="nova-model-listbox" role="listbox" aria-label="Models" data-model-list>${
      shown.map((m) => modelOptionHtml(m, cur, disabled)).join("")}</div>`;
    if (modelLoading) html += `<p class="nova-model-msg" role="status">Loading models…</p>`;
    else if (modelError) html += `<p class="nova-model-msg is-bad" role="alert">Couldn't load models: ${esc(modelError)}</p>
      <button type="button" class="nova-model-retry" data-model-retry>Try again</button>`;
    else if (!shown.length) html += `<p class="nova-model-msg" role="status">No matches</p>`;
    return html;
  }
  function renderModelPop() {
    if (!modelPopOpen) return;
    const ai = window.NovaAi || {};
    const profiles = Array.isArray(ai.profiles) ? ai.profiles : [];
    let html = "";
    if (profiles.length >= 2) {
      const counts = {};
      for (const p of profiles) {
        const k = String(p.provider || "");
        counts[k] = (counts[k] || 0) + 1;
      }
      const busy = modelSaving || modelSwitching;
      html += `<section class="nova-model-sec"><h3>Your AI keys</h3><div class="nova-model-profiles" role="group" aria-label="Your AI keys">${
        profiles.map((p) => {
          const id = p.id != null ? String(p.id) : "";
          const provider = String(p.provider || "");
          const hint = counts[provider] > 1 && p.hint ? ` …${p.hint}` : "";
          const active = !!p.active;
          return `<button type="button" class="nova-model-profile" data-profile-id="${esc(id)}" aria-pressed="${active ? "true" : "false"}"${busy ? " disabled" : ""}>
            <span class="nova-model-row-txt">${esc(novaProviderName(provider))}${esc(hint)}</span>${active ? `<span class="nova-model-tick" aria-hidden="true">${wic("check")}</span>` : ""}</button>`;
        }).join("")}</div></section>`;
    }
    const all = modelChoices(ai);
    const showSearch = !modelLoading && !modelError && all.length > 8;
    html += `<section class="nova-model-sec"><h3>Models</h3>`;
    if (showSearch) {
      html += `<div class="nova-model-search-wrap"><input type="search" class="nova-model-search" data-model-search placeholder="Search models" aria-label="Search models" autocomplete="off" value="${esc(modelSearch)}"></div>`;
    }
    html += `<div data-model-results>${modelResultsHtml(ai)}</div></section>`;
    html += `<div class="nova-model-foot"><a class="nova-model-link" href="#/settings" data-model-settings>Add another provider</a></div>`;
    modelPop.innerHTML = html;
  }
  function updateModelResults() {
    if (!modelPopOpen) return;
    const box = modelPop.querySelector("[data-model-results]");
    if (box) box.innerHTML = modelResultsHtml(window.NovaAi || {});
    positionModelPop();
  }
  function positionModelPop() {
    if (!modelPopOpen) return;
    const box = inputRow?.closest(".nova-input") || inputRow || modelBtn;
    if (!box) return;
    const br = box.getBoundingClientRect();
    const vw = window.innerWidth || document.documentElement.clientWidth;
    const vh = window.innerHeight || document.documentElement.clientHeight;
    const maxByAbove = Math.max(0, br.top - 16);      // 8px gap + 8px top margin
    modelPop.style.maxHeight = `${Math.max(0, Math.min(420, maxByAbove, vh - 16))}px`;
    const pr = modelPop.getBoundingClientRect();
    const w = Math.min(pr.width || 340, Math.max(1, vw - 16));
    const h = pr.height || 0;
    const anchor = modelBtn && modelBtn.isConnected ? modelBtn.getBoundingClientRect() : br;
    let left = anchor.left;
    left = Math.min(Math.max(8, left), Math.max(8, vw - w - 8));
    let top = br.top - h - 8;
    if (top < 8) top = 8;
    if (h && top + h > vh - 8) top = Math.max(8, vh - h - 8);
    modelPop.style.left = `${Math.round(left)}px`;
    modelPop.style.top = `${Math.round(top)}px`;
  }
  function focusModelInitial() {
    if (!modelPopOpen) return;
    const coarse = !!(window.matchMedia && window.matchMedia("(pointer: coarse)").matches);
    const search = modelPop.querySelector("[data-model-search]");
    if (search && !coarse) { search.focus({ preventScroll: true }); return; }
    const opt = modelPop.querySelector('[role="option"][aria-selected="true"]')
      || modelPop.querySelector('[role="option"]');
    if (opt) {
      opt.focus({ preventScroll: true });
      opt.scrollIntoView({ block: "nearest" });
    }
  }
  function focusModelAfterLoad() {
    if (!modelPopOpen) return;
    const search = modelPop.querySelector("[data-model-search]");
    if (!search) return;
    if (window.matchMedia && window.matchMedia("(pointer: coarse)").matches) return;
    const active = document.activeElement;
    if (!active || active === document.body || active === modelPop
        || (modelPop.contains(active) && active.getAttribute && active.getAttribute("role") === "option")) {
      search.focus({ preventScroll: true });
    }
  }
  async function loadModelsForCurrent({ force = false } = {}) {
    const ai = window.NovaAi;
    if (!ai || !ai.configured) {
      modelLoading = false; modelError = ""; modelData = null;
      renderModelPop(); positionModelPop();
      return;
    }
    const cur = activeAiInfo(ai);
    const key = modelProfileKey(ai);
    modelLoadedKey = key;
    if (!force && novaModelCache.has(key)) {
      modelData = novaModelCache.get(key);
      modelError = ""; modelLoading = false;
      renderModelPop(); positionModelPop();
      return;
    }
    const seq = ++modelLoadSeq;
    modelData = null; modelError = ""; modelLoading = true; modelSearch = "";
    renderModelPop(); positionModelPop();
    try {
      const r = await api("/api/ai/models", { method: "POST", body: { provider: cur.provider } });
      if (seq !== modelLoadSeq || !modelPopOpen) return;
      if (modelProfileKey(window.NovaAi || {}) !== key) return;
      const models = Array.isArray(r?.models) ? r.models.map((m) => String(m)) : [];
      novaModelCache.set(key, models);
      modelData = models; modelLoading = false; modelError = "";
      renderModelPop(); positionModelPop(); focusModelAfterLoad();
    } catch (e) {
      if (seq !== modelLoadSeq || !modelPopOpen) return;
      if (modelProfileKey(window.NovaAi || {}) !== key) return;
      modelData = null; modelLoading = false;
      modelError = e && e.message ? String(e.message) : "Request failed";
      renderModelPop(); positionModelPop();
    }
  }
  function onModelDocClick(e) {
    if (!modelPopOpen) return;
    const path = typeof e.composedPath === "function" ? e.composedPath() : [];
    if (path.includes(modelPop) || (modelBtn && path.includes(modelBtn))
        || modelPop.contains(e.target) || (modelBtn && modelBtn.contains(e.target))) return;
    closeModelPop();
  }
  function onModelKey(e) {
    if (!modelPopOpen) return;
    if (e.key === "Escape") {
      e.preventDefault();
      e.stopPropagation();
      if (e.stopImmediatePropagation) e.stopImmediatePropagation();
      closeModelPop({ focusButton: true });
      return;
    }
    const active = document.activeElement;
    const isSearch = !!(active && active.matches && active.matches("[data-model-search]"));
    const inPop = !!(active && modelPop.contains(active));
    const opts = [...modelPop.querySelectorAll('[role="option"]:not(:disabled)')];
    if (e.key === "ArrowDown" || e.key === "ArrowUp") {
      if (!opts.length || (!inPop && active !== modelBtn)) return;
      e.preventDefault();
      const i = opts.indexOf(active);
      const next = i < 0 ? (e.key === "ArrowDown" ? opts[0] : opts[opts.length - 1])
        : opts[(i + (e.key === "ArrowDown" ? 1 : -1) + opts.length) % opts.length];
      next.focus({ preventScroll: true });
      next.scrollIntoView({ block: "nearest" });
      return;
    }
    if (e.key === "Home" || e.key === "End") {
      if (isSearch || !inPop || !opts.length) return;
      e.preventDefault();
      const next = e.key === "Home" ? opts[0] : opts[opts.length - 1];
      next.focus({ preventScroll: true });
      next.scrollIntoView({ block: "nearest" });
      return;
    }
    if (e.key === "Enter") {
      if (active && active.getAttribute && active.getAttribute("role") === "option"
          && modelPop.contains(active)) {
        e.preventDefault();
        active.click();
      } else if (isSearch && opts.length) {
        e.preventDefault();
        opts[0].click();
      }
    }
  }
  function onModelPopClick(e) {
    if (!modelPopOpen) return;
    if (e.target.closest("[data-model-settings]")) {
      closeModelPop();
      onLeave?.();
      return;
    }
    const retry = e.target.closest("[data-model-retry]");
    if (retry) {
      e.preventDefault();
      if (modelLoading || modelSwitching || modelSaving) return;
      loadModelsForCurrent({ force: true });
      return;
    }
    const profile = e.target.closest("[data-profile-id]");
    if (profile) {
      e.preventDefault();
      selectModelProfile(profile.dataset.profileId);
      return;
    }
    const opt = e.target.closest('[role="option"][data-model-id]');
    if (opt) {
      e.preventDefault();
      chooseModel(opt.dataset.modelId);
    }
  }
  function onModelPopInput(e) {
    if (!modelPopOpen) return;
    if (!e.target || !e.target.matches || !e.target.matches("[data-model-search]")) return;
    modelSearch = e.target.value || "";
    updateModelResults();
  }
  modelPop.addEventListener("click", onModelPopClick);
  modelPop.addEventListener("input", onModelPopInput);

  async function selectModelProfile(profileId) {
    if (modelSaving || modelSwitching) return;
    const ai = window.NovaAi || {};
    const cur = activeAiInfo(ai);
    if (!profileId || cur.id === String(profileId)) return;
    const owner = novaOwnerKey();
    const seq = ++modelActionSeq;
    modelSwitching = true;
    modelLoadSeq++;
    modelData = null; modelError = ""; modelLoading = false; modelSearch = "";
    renderModelPop(); positionModelPop();
    try {
      await api("/api/ai/key", { method: "PUT", body: { profile_id: Number(profileId) } });
      await refreshNovaModels();
      modelSwitching = false;
      if (novaOwnerKey() !== owner) return;
      if (!modelPopOpen || seq !== modelActionSeq) return;
      modelLoadedKey = "";
      loadModelsForCurrent();
      positionModelPop();
    } catch (e) {
      modelSwitching = false;
      if (novaOwnerKey() !== owner) return;
      toast(e && e.message ? e.message : "Couldn't switch AI key", "bad");
      if (modelPopOpen && seq === modelActionSeq) { renderModelPop(); positionModelPop(); }
    }
  }

  async function chooseModel(id) {
    if (modelSaving || modelSwitching || !id) return;
    const cur = activeAiInfo(window.NovaAi || {});
    if (id === cur.model) { closeModelPop({ focusButton: true }); return; }
    const owner = novaOwnerKey();
    const profileKey = modelProfileKey(window.NovaAi || {});
    const seq = ++modelActionSeq;
    modelSaving = true;
    renderModelPop(); positionModelPop();
    try {
      await api("/api/ai/key", { method: "PUT", body: { provider: cur.provider, model: id } });
      await refreshNovaModels();
      modelSaving = false;
      if (novaOwnerKey() !== owner) return;
      if (modelProfileKey(window.NovaAi || {}) !== profileKey) {
        if (modelPopOpen && seq === modelActionSeq) {
          modelLoadedKey = "";
          loadModelsForCurrent();
        }
        return;
      }
      const openAtFinish = modelPopOpen && seq === modelActionSeq;
      if (openAtFinish) closeModelPop();
      if (openAtFinish && input) {
        try { input.focus({ preventScroll: true }); } catch { input.focus(); }
      }
      toast("Model switched for Nova and drafting", "ok");
    } catch (e) {
      modelSaving = false;
      if (novaOwnerKey() !== owner) return;
      toast(e && e.message ? e.message : "Couldn't switch model", "bad");
      if (modelPopOpen && seq === modelActionSeq) { renderModelPop(); positionModelPop(); }
    }
  }

  function openModelPop() {
    if (modelPopOpen || !window.NovaAi || !window.NovaAi.configured) return;
    if (openPopCloser && openPopCloser !== closeModelPop) openPopCloser();
    openPopCloser = closeModelPop;
    modelPopOpen = true;
    modelBtn?.setAttribute("aria-expanded", "true");
    modelSearch = ""; modelError = ""; modelData = null;
    modelLoading = false; modelSaving = false; modelSwitching = false; modelLoadedKey = "";
    modelLoadSeq++; modelActionSeq++;
    modelPop.hidden = false;
    document.body.appendChild(modelPop);
    renderModelPop();
    positionModelPop();
    document.addEventListener("click", onModelDocClick);
    window.addEventListener("keydown", onModelKey, true);
    loadModelsForCurrent();
    focusModelInitial();
  }
  function closeModelPop({ focusButton = false } = {}) {
    if (!modelPopOpen) return;
    modelPopOpen = false;
    modelLoadSeq++; modelActionSeq++;
    modelSaving = false; modelSwitching = false;
    modelPop.hidden = true;
    modelPop.innerHTML = "";
    modelPop.remove();
    modelBtn?.setAttribute("aria-expanded", "false");
    document.removeEventListener("click", onModelDocClick);
    window.removeEventListener("keydown", onModelKey, true);
    if (openPopCloser === closeModelPop) openPopCloser = null;
    if (focusButton && modelBtn?.isConnected && !modelBtn.hidden) {
      modelBtn.focus({ preventScroll: true });
    }
  }
  const onNovaAi = () => {
    syncModelBtn();
    if (!window.NovaAi || !window.NovaAi.configured) {
      if (modelPopOpen) closeModelPop();
      return;
    }
    if (!modelPopOpen || modelSwitching || modelSaving) return;
    if (modelProfileKey(window.NovaAi) !== modelLoadedKey) {
      loadModelsForCurrent();
    } else if (!modelLoading) {
      renderModelPop(); positionModelPop();
    }
  };
  window.addEventListener("nova-ai", onNovaAi);
  syncModelBtn();

  /* ---- + menu: add an image or a file ---- */
  let addOpen = false;
  const addItems = () => addMenu ? [...addMenu.querySelectorAll('[role="menuitem"]')] : [];
  function focusAddItem(el) {
    if (el && addMenu && addMenu.contains(el)) el.focus({ preventScroll: true });
  }
  function onAddDocClick(e) {
    if (!addOpen) return;
    if (addWrap && addWrap.contains(e.target)) return;
    closeAdd();
  }
  function onAddKey(e) {
    if (!addOpen) return;
    if (e.key === "Escape") {
      e.preventDefault();
      e.stopPropagation();
      if (e.stopImmediatePropagation) e.stopImmediatePropagation();
      closeAdd({ focusButton: true });
      return;
    }
    if (e.key === "Tab") {
      closeAdd();
      return;
    }
    const items = addItems();
    if (!items.length) return;
    const active = document.activeElement;
    const onButton = active === addBtn || e.target === addBtn;
    if (onButton) {
      if (e.key === "ArrowDown") { e.preventDefault(); focusAddItem(items[0]); }
      else if (e.key === "ArrowUp") { e.preventDefault(); focusAddItem(items[items.length - 1]); }
      return;
    }
    const i = items.indexOf(active);
    if (i < 0) return;
    let next = null;
    if (e.key === "ArrowDown") next = items[(i + 1) % items.length];
    else if (e.key === "ArrowUp") next = items[(i - 1 + items.length) % items.length];
    else if (e.key === "Home") next = items[0];
    else if (e.key === "End") next = items[items.length - 1];
    if (!next) return;
    e.preventDefault();
    focusAddItem(next);
  }
  function openAdd({ focusFirst = false } = {}) {
    if (addOpen || !addBtn || !addMenu) return;
    if (openPopCloser && openPopCloser !== closeAdd) openPopCloser();
    openPopCloser = closeAdd;
    addOpen = true;
    addBtn.setAttribute("aria-expanded", "true");
    addMenu.hidden = false;
    document.addEventListener("click", onAddDocClick);
    window.addEventListener("keydown", onAddKey, true);
    if (focusFirst) focusAddItem(addItems()[0]);
    else if (addBtn.isConnected && document.activeElement !== addBtn) addBtn.focus({ preventScroll: true });
  }
  function closeAdd({ focusButton = false } = {}) {
    if (!addOpen) return;
    addOpen = false;
    addBtn?.setAttribute("aria-expanded", "false");
    if (addMenu) addMenu.hidden = true;
    document.removeEventListener("click", onAddDocClick);
    window.removeEventListener("keydown", onAddKey, true);
    if (openPopCloser === closeAdd) openPopCloser = null;
    if (focusButton && addBtn?.isConnected) addBtn.focus({ preventScroll: true });
  }

  /* ---- message navigator (full page) ---- */
  let nav = null, navLines = null, navPop = null, navBtn = null;
  let navItems = [], navOpen = false, navCurrent = -1, navPointerType = "";
  let navCloseTimer = 0, navRaf = 0, navHighlightTimer = 0, navHighlightEl = null;
  let navHighlightIndex = -1, navHighlightUntil = 0;
  let syncNav = () => {}, placeNav = () => {}, positionNavPop = () => {};
  let closeNav = () => {}, clearNavHighlight = () => {};

  if (navigator) {
    const chat = find(".nova-chat") || stream.parentElement;
    nav = document.createElement("nav");
    nav.className = "nova-nav";
    nav.setAttribute("aria-label", "Your messages");
    nav.hidden = true;
    navLines = document.createElement("div");
    navLines.className = "nova-nav-lines";
    navPop = document.createElement("div");
    navPop.className = "nova-nav-pop";
    navPop.id = `nova-msg-list-${++novaUiSeq}`;
    navPop.setAttribute("role", "group");
    navPop.setAttribute("aria-label", "Messages");
    navPop.hidden = true;
    nav.append(navLines, navPop);
    chat.appendChild(nav);
    navBtn = find("#novaMsgs");
    if (navBtn) {
      navBtn.setAttribute("aria-controls", navPop.id);
      navBtn.hidden = true;
      navBtn.setAttribute("aria-expanded", "false");
    }

    const isPhone = () => window.matchMedia("(max-width: 940px)").matches;

    function closeNavSync() {
      if (!navOpen) return;
      navOpen = false;
      navPop.hidden = true;
      if (navBtn) navBtn.setAttribute("aria-expanded", "false");
      document.removeEventListener("click", onNavDocClick);
      window.removeEventListener("keydown", onNavKey, true);
      window.removeEventListener("resize", positionNavPop);
      clearTimeout(navCloseTimer);
      navCloseTimer = 0;
      if (openPopCloser === closeNavSync) openPopCloser = null;
    }

    function onNavDocClick(e) {
      if (!navOpen) return;
      if (nav.contains(e.target) || (navBtn && navBtn.contains(e.target))) return;
      closeNavSync();
    }
    function onNavKey(e) {
      if (e.key !== "Escape" || !navOpen) return;
      e.preventDefault();
      e.stopPropagation();
      if (e.stopImmediatePropagation) e.stopImmediatePropagation();
      const insidePop = navPop.contains(document.activeElement);
      closeNavSync();
      if (insidePop) {
        const line = navLines.querySelector(`.nova-nav-line[data-index="${navCurrent}"]`);
        const target = isPhone() && navBtn && !navBtn.hidden ? navBtn : (line || navBtn || stream);
        target?.focus({ preventScroll: true });
      }
    }

    function placeNavPop() {
      if (!navOpen) return;
      const vw = window.innerWidth || document.documentElement.clientWidth;
      const vh = window.innerHeight || document.documentElement.clientHeight;
      const pr = navPop.getBoundingClientRect();
      const w = Math.min(pr.width || 300, Math.max(1, vw - 16));
      const h = pr.height || 0;
      let left, top;
      if (isPhone()) {
        const br = (navBtn && !navBtn.hidden ? navBtn : nav).getBoundingClientRect();
        left = br.left;
        top = br.bottom + 6;
      } else {
        const br = navLines.getBoundingClientRect();
        left = br.right + 10;
        top = br.top + (br.height - h) / 2;
      }
      left = Math.min(Math.max(8, left), Math.max(8, vw - w - 8));
      top = Math.min(Math.max(8, top), Math.max(8, vh - h - 8));
      navPop.style.left = `${Math.round(left)}px`;
      navPop.style.top = `${Math.round(top)}px`;
    }

    function updateNavCurrentClasses() {
      if (!nav) return;
      navLines.querySelectorAll(".nova-nav-line").forEach((b, i) => {
        b.classList.toggle("is-current", i === navCurrent);
      });
      navPop.querySelectorAll(".nova-nav-item").forEach((b, i) => {
        if (i === navCurrent) b.setAttribute("aria-current", "true");
        else b.removeAttribute("aria-current");
      });
    }

    function navLabel(el) {
      const textEl = el.querySelector(".nova-text");
      let txt = "";
      if (textEl) {
        try { txt = textEl.innerText || textEl.textContent || ""; }
        catch { txt = textEl.textContent || ""; }
      }
      txt = txt.replace(/\s+/g, " ").trim();
      const names = [...el.querySelectorAll(".nova-filechip")]
        .map((c) => (c.textContent || "").trim()).filter(Boolean).join(", ");
      if (names && (!txt || txt === NOVA_FILES_TEXT)) txt = names;
      return txt || names || "Message";
    }

    function buildNavLines() {
      const activeIdx = navLines.contains(document.activeElement)
        ? document.activeElement.dataset.index : null;
      navLines.replaceChildren(...navItems.map((it, i) => {
        const b = document.createElement("button");
        b.type = "button";
        b.className = "nova-nav-line";
        b.dataset.index = String(i);
        b.setAttribute("aria-label", `Message ${i + 1}: ${it.label}`);
        b.title = `Message ${i + 1}`;
        if (i === navCurrent) b.classList.add("is-current");
        return b;
      }));
      if (activeIdx != null) {
        const b = [...navLines.querySelectorAll(".nova-nav-line")]
          .find((x) => x.dataset.index === activeIdx);
        b?.focus({ preventScroll: true });
      }
    }

    function buildNavList() {
      const activeIdx = navPop.contains(document.activeElement)
        ? document.activeElement.dataset.index : null;
      navPop.replaceChildren(...navItems.map((it, i) => {
        const b = document.createElement("button");
        b.type = "button";
        b.className = "nova-nav-item";
        b.dataset.index = String(i);
        if (i === navCurrent) b.setAttribute("aria-current", "true");
        const txt = document.createElement("span");
        txt.className = "nova-nav-item-txt";
        txt.textContent = it.label;
        const num = document.createElement("span");
        num.className = "nova-nav-item-num";
        num.textContent = String(i + 1);
        b.append(txt, num);
        return b;
      }));
      if (activeIdx != null) {
        const b = [...navPop.querySelectorAll(".nova-nav-item")]
          .find((x) => x.dataset.index === activeIdx);
        b?.focus({ preventScroll: true });
      }
    }

    function updateCurrent() {
      if (!nav || nav.hidden || !navItems.length) return;
      let idx = 0;
      const atBottom = stream.scrollHeight - stream.scrollTop - stream.clientHeight <= 4;
      if (atBottom) idx = navItems.length - 1;
      else {
        const sr = stream.getBoundingClientRect();
        const lim = sr.top + 44;
        for (let i = 0; i < navItems.length; i++) {
          if (navItems[i].el.getBoundingClientRect().top <= lim) idx = i;
          else break;
        }
      }
      if (idx === navCurrent) {
        updateNavCurrentClasses();
        return;
      }
      navCurrent = idx;
      updateNavCurrentClasses();
    }

    function cancelNavClose() {
      clearTimeout(navCloseTimer);
      navCloseTimer = 0;
    }
    function scheduleNavClose() {
      cancelNavClose();
      navCloseTimer = setTimeout(() => { navCloseTimer = 0; closeNavSync(); }, 180);
    }

    function focusNavItem(which) {
      const items = [...navPop.querySelectorAll(".nova-nav-item")];
      if (!items.length) return;
      const target = which === "current"
        ? (items[Math.max(0, navCurrent)] || items[0]) : items[0];
      target.focus({ preventScroll: true });
    }

    function openNav(reason, { focusList = false } = {}) {
      if (!nav || nav.hidden || navItems.length < 3) return;
      cancelNavClose();
      if (navOpen) {
        if (focusList) focusNavItem(reason === "button" ? "current" : "first");
        return;
      }
      if (openPopCloser && openPopCloser !== closeNavSync) openPopCloser();
      openPopCloser = closeNavSync;
      navOpen = true;
      buildNavList();
      navPop.hidden = false;
      if (navBtn) navBtn.setAttribute("aria-expanded", "true");
      placeNavPop();
      document.addEventListener("click", onNavDocClick);
      window.addEventListener("keydown", onNavKey, true);
      window.addEventListener("resize", positionNavPop);
      if (focusList) focusNavItem(reason === "button" ? "current" : "first");
    }

    closeNav = (opts = {}) => {
      closeNavSync();
      if (opts.focus) {
        if (isPhone() && navBtn && !navBtn.hidden) navBtn.focus({ preventScroll: true });
        else {
          const line = navLines.querySelector(`.nova-nav-line[data-index="${navCurrent}"]`);
          (line || stream).focus({ preventScroll: true });
        }
      }
    };

    clearNavHighlight = () => {
      clearTimeout(navHighlightTimer);
      navHighlightTimer = 0;
      if (navHighlightEl) navHighlightEl.classList.remove("nova-msg-target");
      navHighlightEl = null;
      navHighlightIndex = -1;
      navHighlightUntil = 0;
    };

    function highlightNav(index) {
      clearNavHighlight();
      const item = navItems[index];
      if (!item) return;
      navHighlightIndex = index;
      navHighlightUntil = Date.now() + 1500;
      navHighlightEl = item.el;
      item.el.classList.add("nova-msg-target");
      navHighlightTimer = setTimeout(() => {
        if (navHighlightEl) navHighlightEl.classList.remove("nova-msg-target");
        navHighlightEl = null;
        navHighlightIndex = -1;
        navHighlightUntil = 0;
        navHighlightTimer = 0;
      }, 1500);
    }

    function chooseNav(index) {
      const item = navItems[index];
      if (!item) return;
      const reduced = window.matchMedia && window.matchMedia("(prefers-reduced-motion: reduce)").matches;
      const sr = stream.getBoundingClientRect();
      const elTop = item.el.getBoundingClientRect().top - sr.top + stream.scrollTop;
      const maxTop = Math.max(0, stream.scrollHeight - stream.clientHeight);
      const top = Math.max(0, Math.min(maxTop, elTop - 24));
      try { stream.scrollTo({ top, behavior: reduced ? "auto" : "smooth" }); }
      catch { stream.scrollTop = top; }
      if (reduced) updateCurrent();
      highlightNav(index);
      closeNavSync();
      stream.focus({ preventScroll: true });
    }

    placeNav = () => {
      if (!nav || nav.hidden || !navLines) return;
      if (isPhone()) return;
      const parent = nav.offsetParent || chat;
      const cr = parent.getBoundingClientRect();
      const sr = stream.getBoundingClientRect();
      const h = navLines.offsetHeight || 0;
      const centerY = (sr.top - cr.top) + stream.clientHeight / 2;
      nav.style.top = `${Math.round(Math.max(8, centerY - h / 2))}px`;
    };
    positionNavPop = placeNavPop;

    syncNav = () => {
      if (!nav) return;
      navItems = [...stream.querySelectorAll(".nova-msg.me")].map((el) => ({
        el, label: navLabel(el),
      }));
      const show = navItems.length >= 3;
      nav.hidden = !show;
      if (navBtn) navBtn.hidden = !show;
      root.classList.toggle("nova-nav-on", show);
      if (!show) {
        closeNavSync();
        navLines.replaceChildren();
        navPop.replaceChildren();
        return;
      }
      buildNavLines();
      nav.classList.toggle("is-dense", navItems.length > 12);
      if (navOpen) {
        buildNavList();
        placeNavPop();
      } else {
        navPop.hidden = true;
      }
      if (navHighlightIndex >= 0 && Date.now() < navHighlightUntil) {
        const item = navItems[navHighlightIndex];
        if (item) { item.el.classList.add("nova-msg-target"); navHighlightEl = item.el; }
        else clearNavHighlight();
      }
      placeNav();
      updateCurrent();
    };

    navLines.addEventListener("mouseenter", () => { openNav("hover"); });
    navLines.addEventListener("mouseleave", scheduleNavClose);
    navLines.addEventListener("focusin", (e) => {
      if (e.target.closest(".nova-nav-line")) openNav("focus");
    });
    navLines.addEventListener("pointerdown", (e) => {
      navPointerType = e.pointerType || "";
    });
    navLines.addEventListener("pointercancel", () => { navPointerType = ""; });
    navLines.addEventListener("click", (e) => {
      const line = e.target.closest(".nova-nav-line");
      if (!line) return;
      const pointer = navPointerType;
      navPointerType = "";
      if (pointer === "mouse") {
        const idx = Number(line.dataset.index);
        if (Number.isInteger(idx)) chooseNav(idx);
        return;
      }
      openNav(pointer ? "touch" : "click");
    });
    navLines.addEventListener("keydown", (e) => {
      if (e.key !== "Enter" && e.key !== " ") return;
      if (!e.target.closest(".nova-nav-line")) return;
      navPointerType = "";
      e.preventDefault();
      openNav("key", { focusList: true });
    });
    navPop.addEventListener("mouseenter", cancelNavClose);
    navPop.addEventListener("mouseleave", scheduleNavClose);
    navPop.addEventListener("click", (e) => {
      const b = e.target.closest(".nova-nav-item");
      if (!b) return;
      const i = Number(b.dataset.index);
      if (Number.isInteger(i)) chooseNav(i);
    });
    nav.addEventListener("focusout", () => {
      setTimeout(() => {
        if (!navOpen) return;
        if (nav.contains(document.activeElement)) return;
        if (navBtn && navBtn.contains(document.activeElement)) return;
        closeNavSync();
      }, 0);
    });
    if (navBtn) {
      navBtn.addEventListener("click", (e) => {
        e.preventDefault();
        if (navOpen) closeNavSync();
        else openNav("button", { focusList: true });
      });
    }
    stream.addEventListener("scroll", () => {
      if (!nav || nav.hidden) return;
      if (navRaf) return;
      navRaf = requestAnimationFrame(() => { navRaf = 0; updateCurrent(); });
    }, { passive: true });
  }

  const onWindowResize = () => {
    if (popOpen) positionPop();
    if (modelPopOpen) positionModelPop();
    if (navigator) { placeNav(); if (navOpen) positionNavPop(); }
  };
  window.addEventListener("resize", onWindowResize);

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
    const files = NovaChat.files();
    const busy = files.some((a) => a.busy);
    find("[type=submit]").disabled = !!NovaChat.state.flight || busy
      || (!input.value.trim() && !files.length);
  };

  function paint(what) {
    const S = NovaChat.state, f = S.flight, here = f && NovaChat.mine(f);
    const working = here ? (f.settling ? "Checking what happened to your last message…" : f.doing || "Nova is thinking…")
      : S.chat?.pending ? "Nova is working on a message from another tab…" : "";
    const nextKey = S.chat?.id || 0;
    const adopted = key === 0 && nextKey !== 0 && S.chat?.id === nextKey && S.landedNew === nextKey;
    const chatChanged = key !== null && nextKey !== key;
    if (chatChanged && !adopted) {
      voice?.stop?.({ silent: true, clearMessage: true });
      closePop();
      closeAdd();
      closeModelPop();
      closeNav();
      clearNavHighlight();
    }
    let repainted = false;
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
        const names = here && Array.isArray(f.fileNames) ? f.fileNames : [];
        if (working && (text || names.length)) html += novaMessageHtml({ role: "user", content: text || "", files: names }, null, {});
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
        repainted = true;
      }
      if (repainted || chatChanged) syncNav();
      const files = NovaChat.files();
      if (tray) {
        const trayHtml = files.length ? novaTrayHtml(files) : "";
        if (tray.dataset.html !== trayHtml) { tray.innerHTML = trayHtml; tray.dataset.html = trayHtml; }
        tray.hidden = !files.length;
      }
      if (filesNote) filesNote.hidden = !files.length;
      note.hidden = !S.notice;
      if (S.notice) {
        note.innerHTML = `<span>${esc(S.notice.text)}</span>${S.notice.label
          ? `<button type="button" class="btn sm" data-notice-go>${esc(S.notice.label)}</button>` : ""}
          <button type="button" class="nova-x" data-notice-x aria-label="Dismiss">${wic("x")}</button>`;
      }
      chip.hidden = !S.context;
      if (S.context) chip.innerHTML = `<span>About: ${esc(S.context.name)}</span>
        <button type="button" class="nova-x" data-context-x aria-label="Stop using this campaign">${wic("x")}</button>`;
      if (input) {
        if (adopted && input.value && NovaChat.text() !== input.value) NovaChat.draft(input.value);
        const want = NovaChat.text();
        if ((document.activeElement !== input || key !== nextKey || !want || !input.value)
            && input.value !== want) input.value = want;
      }
      key = nextKey;
      space = normSpace(S.chat?.space);
      renderRing();
      if (popOpen) { renderPop(); positionPop(); }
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
    if ((b = at("[data-attach]"))) {
      if (addOpen) closeAdd();
      else openAdd({ focusFirst: e.detail === 0 });
      return;
    }
    if ((b = at("[data-model]"))) {
      e.preventDefault();
      if (modelPopOpen) closeModelPop();
      else openModelPop();
      return;
    }
    if ((b = at("[data-add]"))) {
      const kind = b.dataset.add;
      closeAdd();
      if (kind === "image") imageInput?.click();
      else if (kind === "file") fileInput?.click();
      return;
    }
    if ((b = at("[data-drop]"))) { NovaChat.dropFile(b.dataset.drop); input?.focus(); return; }
    if ((b = at("[data-prompt]"))) {
      if (!input) return;
      input.value = b.dataset.prompt; NovaChat.draft(input.value); voice?.edit?.(); size(); input.focus();
    } else if ((b = at("[data-say]"))) {
      voice?.stop?.({ silent: true, clearMessage: true });
      NovaChat.send({ text: b.dataset.say });
    } else if ((b = at("[data-go]"))) {
      const last = S.chat?.messages.at(-1);
      const a = last?.actions?.[b.dataset.go];
      if (a) {
        const href = a.type === "find_people" ? `#/company/${a.company_id}` : a.href;
        if (href === "#/prospect" && last?.icp) window.NOVA_ICP = last.icp;
        if (href === "#/prospect" && location.hash === "#/prospect") navigate();
        else location.hash = href;
        onLeave?.();
      }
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
  const hasFileDrag = (e) => {
    const dt = e.dataTransfer;
    if (!dt) return false;
    try { return Array.from(dt.types || []).includes("Files"); } catch { return false; }
  };
  const clearDrag = () => root.classList.remove("nova-drop");
  root.addEventListener("dragenter", (e) => {
    if (!hasFileDrag(e)) return;
    e.preventDefault();
    root.classList.add("nova-drop");
  });
  root.addEventListener("dragover", (e) => {
    if (!hasFileDrag(e)) return;
    e.preventDefault();
    if (e.dataTransfer) { try { e.dataTransfer.dropEffect = "copy"; } catch { /* ignore */ } }
    root.classList.add("nova-drop");
  });
  root.addEventListener("dragleave", (e) => {
    if (!root.classList.contains("nova-drop")) return;
    const to = e.relatedTarget;
    if (!to || !root.contains(to)) clearDrag();
  });
  root.addEventListener("drop", (e) => {
    const files = e.dataTransfer?.files;
    if (!hasFileDrag(e) && !(files && files.length)) return;
    e.preventDefault();
    clearDrag();
    if (files && files.length) NovaChat.addFiles(files);
  });
  const onFilesPicked = (e) => {
    const inputEl = e.currentTarget;
    if (inputEl?.files && inputEl.files.length) NovaChat.addFiles(inputEl.files);
    if (inputEl) inputEl.value = "";
  };
  if (imageInput) imageInput.addEventListener("change", onFilesPicked);
  if (fileInput) fileInput.addEventListener("change", onFilesPicked);
  if (input) {
    input.oninput = () => { NovaChat.draft(input.value); size(); };
    input.onkeydown = (e) => {
      if (e.key === "Enter" && !e.shiftKey && !e.isComposing) { e.preventDefault(); form.requestSubmit(); }
    };
    input.addEventListener("paste", (e) => {
      const cd = e.clipboardData;
      if (!cd) return;
      let files = cd.files ? Array.from(cd.files) : [];
      if (!files.length && cd.items) {
        for (const it of cd.items) {
          if (it.kind === "file") {
            const f = it.getAsFile && it.getAsFile();
            if (f) files.push(f);
          }
        }
      }
      if (!files.length) return;
      const text = (cd.getData && cd.getData("text/plain")) || "";
      if (text && text.trim()) return;    // normal text paste
      e.preventDefault();
      NovaChat.addFiles(files, { screenshot: true });
    });
    form.onsubmit = (e) => {
      e.preventDefault();
      closeAdd();
      const files = NovaChat.files();
      if (NovaChat.state.flight || !NovaChat.state.ready || files.some((a) => a.busy)) return;
      voice?.stop?.({ silent: true, clearMessage: true });
      const text = input.value.trim();
      if (!text && !files.length) return;
      input.value = "";
      const fields = { text: text || NOVA_FILES_TEXT };
      if (files.length) fields.files = files.map((a) => ({ name: a.name, data: a.data }));
      NovaChat.send(fields, { typed: true, draft: text });
    };
  }
  let disposed = false;
  const dispose = () => {
    if (disposed) return;
    disposed = true;
    closePop();
    closeAdd();
    closeModelPop();
    closeNav();
    clearNavHighlight();
    clearTimeout(navCloseTimer);
    cancelAnimationFrame(navRaf);
    navRaf = 0;
    pop.remove();
    modelPop.remove();
    window.removeEventListener("nova-ai", onNovaAi);
    window.removeEventListener("resize", onWindowResize);
    novaLiveViews.delete(viewEntry);
  };
  const viewEntry = { root, dispose };
  novaLiveViews.add(viewEntry);
  pruneNovaViews();
  NovaChat.attach({
    alive: () => {
      if (!root.isConnected) dispose();
      return !disposed && root.isConnected;
    },
    paint,
  });
  paint();
  return {
    input, paint, voice,
    closeOverlays: () => { closePop(); closeAdd(); closeModelPop(); closeNav(); },
  };
}

const NOVA_FILES_TEXT = "Analyze these files and work out my ideal customer.";
const NOVA_FILES_NOTE = "Sent to your AI provider. Files aren't saved. Emails and phone numbers are hidden in documents, but not in images.";
const NOVA_PLUS = '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M12 5v14M5 12h14"/></svg>';
const NOVA_IMAGE = '<svg viewBox="0 0 24 24" aria-hidden="true"><rect x="3" y="3" width="18" height="18" rx="3"/><circle cx="8.5" cy="8.5" r="1.5"/><path d="M21 15l-5-5L5 21"/></svg>';
const NOVA_FILE = '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M14 3H6a2 2 0 00-2 2v14a2 2 0 002 2h12a2 2 0 002-2V9z"/><path d="M14 3v6h6"/></svg>';
const NOVA_FILE_ACCEPT = [
  ".pdf", ".docx", ".docm", ".pptx", ".pptm", ".ppsx", ".xlsx", ".xlsm", ".xls", ".csv", ".tsv", ".txt", ".md", ".rtf", ".html", ".htm", ".eml", ".json", ".jsonl", ".ndjson", ".geojson",
  ".xml", ".yaml", ".yml", ".toml", ".ini", ".cfg", ".conf", ".log", ".sql", ".py", ".js", ".mjs", ".ts", ".tsx", ".jsx", ".css", ".scss", ".java", ".c", ".h", ".cpp", ".cs", ".go", ".rs", ".rb", ".php", ".sh", ".bat", ".ps1", ".kt", ".swift", ".r", ".ipynb", ".vcf", ".ics", ".srt", ".vtt", ".tex",
  "application/pdf", "text/plain", "text/csv", "text/html", "text/markdown", "application/json", "application/rtf", "message/rfc822", "application/vnd.ms-excel", "application/vnd.openxmlformats-officedocument.wordprocessingml.document", "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", "application/vnd.openxmlformats-officedocument.presentationml.presentation",
].join(",");
const NOVA_CHEV = '<svg class="nova-model-chev" viewBox="0 0 24 24" aria-hidden="true"><path d="M6 9l6 6 6-6"/></svg>';
const novaComposer = (send) => `
  <div class="nova-notice" data-notice role="alert" hidden></div>
  <div class="nova-context" data-context hidden></div>
  <form class="nova-input" autocomplete="off">
    <div class="nova-files" data-files hidden></div>
    <div class="nova-files-note" data-files-note hidden>${NOVA_FILES_NOTE}</div>
    <div class="nova-input-row">
      <textarea rows="1" maxlength="4000" placeholder="Message Nova…" aria-label="Message Nova"></textarea>
      <div class="nova-add">
        <button class="nova-attach" type="button" data-attach aria-label="Add an image or file" title="Add an image or file" aria-haspopup="menu" aria-expanded="false">${NOVA_PLUS}</button>
        <div class="nova-add-menu" data-add-menu role="menu" aria-label="Add to message" hidden>
          <button type="button" role="menuitem" tabindex="-1" data-add="image">${NOVA_IMAGE}<span>Image</span></button>
          <button type="button" role="menuitem" tabindex="-1" data-add="file">${NOVA_FILE}<span>File</span></button>
        </div>
      </div>
      <button type="button" class="nova-model-btn" data-model aria-haspopup="dialog" aria-expanded="false" hidden><span class="nova-model-name"></span>${NOVA_CHEV}</button>
      <input type="file" data-image-input accept="image/*" hidden multiple>
      <input type="file" data-file-input accept="${NOVA_FILE_ACCEPT}" hidden multiple>
      <button class="nova-send" type="submit" aria-label="Send" disabled>${send}</button>
    </div>
  </form>
  <div class="nova-under"><span data-left aria-live="polite"></span></div>`;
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
        <button type="button" class="btn sm nova-msgs" id="novaMsgs" hidden aria-haspopup="true" aria-expanded="false">Messages</button>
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
  const { input, voice, closeOverlays } = novaView(shell, { botSize: 120, navigator: true, onPaint(S) {
    find("#novaTitle").textContent = S.chat?.title || "New chat";
    options.hidden = !S.chat;
    paintList();
    window.BgFx?.sync();
  } });
  const go = async (id) => {
    voice?.stop?.({ silent: true, clearMessage: true });
    closeOverlays?.();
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
    let voice = null;
    hist.onclick = async (e) => {
      const b = e.target.closest("[data-thread]");
      if (!b) return;
      history(false);
      voice?.stop?.({ silent: true, clearMessage: true });
      view?.closeOverlays?.();
      await NovaChat.open(Number(b.dataset.thread));
      if (!panel.hidden) input.focus();
    };
    panel.addEventListener("click", (e) => {
      if (!hist.hidden && !hist.contains(e.target) && !histBtn.contains(e.target)) history(false);
    });

    const toggle = (open = panel.hidden) => {
      if (!open) {
        voice?.stop?.({ silent: true, clearMessage: true });
        view?.closeOverlays?.();
      }
      const had = panel.contains(document.activeElement);
      panel.hidden = !open;
      if (!open) history(false);
      w.classList.toggle("open", open);
      for (const b of [phone, fab]) b.setAttribute("aria-expanded", String(open));
      if (open) { refreshNovaModels(); NovaChat.load(); setTimeout(() => input.focus(), 60);
        const s = $w("[data-stream]"); s.scrollTop = s.scrollHeight; }
      else if (had) (fab.offsetParent ? fab : phone).focus();
      window.BgFx?.sync();
    };
    const view = novaView(panel, { botSize: 72, onLeave: () => toggle(false), onPaint(S) {
      $w("[data-title]").textContent = S.chat?.title || "New chat";
      paintHist();
      window.BgFx?.sync();
    } });
    const input = view.input;
    voice = view.voice;
    toggle(false);
    phone.onclick = fab.onclick = () => toggle();
    $w("#novaWClose").onclick = () => toggle(false);
    $w("#novaWFull").onclick = () => toggle(false);
    $w("#novaWNew").onclick = () => { voice?.stop?.({ silent: true, clearMessage: true }); view?.closeOverlays?.(); NovaChat.open(null); input.focus(); };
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
      window.BgFx?.sync();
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
