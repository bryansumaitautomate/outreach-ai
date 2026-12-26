/* Outreach — new workspace (the default view).
   Vanilla JS, no framework. This file ADDS a second set of screens on top of
   the existing app.js. It reuses app.js's shared helpers and the same JSON API,
   sign-in and permissions — only the presentation and task flow are new.

   The router (in app.js) prefers window.NV[name] in the new view and falls back
   to the legacy `views[name]` for anything not yet moved, so every existing
   link keeps working. The person's choice of view is remembered per account.

   Shared globals from app.js used here: api, esc, $, $$, toast, openModal,
   closeModal, confirmDialog, fmtWhen, fmtDate, ME, LIVE, AI_DRAFTING, refreshReviewBadge,
   and window.__navigate. */

"use strict";

/* =====================================================================
   View-mode machinery + Legacy/New toggle (remembered per member)
   ===================================================================== */
(function () {
  // The Legacy view has been retired — the workspace is new-view only now.
  const MODES = ["new"];
  const sidenav = document.getElementById("sidenav");
  // Paint as the new view from the very first frame (kills the flash of the
  // old dark legacy screen on reload). A boot snippet in index.html also does
  // this before any script, so CSS never paints the legacy look first.
  document.body.dataset.ui = "new";

  // Rounded-polygon path (very round corners) → the soft 3D blob silhouette.
  const roundedPoly = (pts, r) => {
    const n = pts.length, unit = (a, b) => {
      const dx = b.x - a.x, dy = b.y - a.y, L = Math.hypot(dx, dy) || 1;
      return { x: dx / L, y: dy / L };
    };
    let d = "";
    for (let i = 0; i < n; i++) {
      const p0 = pts[(i - 1 + n) % n], p1 = pts[i], p2 = pts[(i + 1) % n];
      const v1 = unit(p1, p0), v2 = unit(p1, p2);
      const a = { x: p1.x + v1.x * r, y: p1.y + v1.y * r };
      const b = { x: p1.x + v2.x * r, y: p1.y + v2.y * r };
      d += (i ? `L${a.x.toFixed(1)} ${a.y.toFixed(1)}` : `M${a.x.toFixed(1)} ${a.y.toFixed(1)}`)
         + `Q${p1.x} ${p1.y} ${b.x.toFixed(1)} ${b.y.toFixed(1)}`;
    }
    return d + "Z";
  };

  /* Nova's body — a plush, furry 3D creature drawn strand by strand.
     The silhouette (a rounded triangle, point down) is inflated into a dome;
     thousands of tapered hairs are then rooted across it, each leaning along
     the surface normal + a combing flow, and each lit on its own (wrap light
     from the top-left, a rim light, darker roots → brighter tips). That is
     what gives real fur depth and a wispy outline instead of a fuzzy edge.
     Rendered once per size to a canvas and cached; the eyes are a separate
     SVG layer so they can follow the pointer and blink. */
  const NovaFur = (() => {
    const BODY = roundedPoly([{ x: 26, y: 46 }, { x: 174, y: 46 }, { x: 100, y: 180 }], 52);
    const EYES = [{ x: 85.5, y: 99 }, { x: 114.5, y: 99 }];   // pill centres
    const EYE_W = 14.5, EYE_H = 31;
    const RAMP = [[0, 26, 12, 92], [.3, 62, 34, 178], [.55, 108, 74, 236],
                  [.78, 160, 136, 250], [1, 226, 216, 255]];
    const G = 100, CELL = 200 / G, DOME = 43;
    let field = null;
    const cache = new Map();

    const smooth = (a, b, x) => { const t = Math.min(1, Math.max(0, (x - a) / (b - a))); return t * t * (3 - 2 * t); };
    const ramp = (v) => {
      v = Math.min(1, Math.max(0, v));
      let i = 1; while (i < RAMP.length - 1 && v > RAMP[i][0]) i++;
      const a = RAMP[i - 1], b = RAMP[i], t = (v - a[0]) / (b[0] - a[0] || 1);
      return `rgb(${Math.round(a[1] + (b[1] - a[1]) * t)},${Math.round(a[2] + (b[2] - a[2]) * t)},${Math.round(a[3] + (b[3] - a[3]) * t)})`;
    };
    const rng = (seed) => () => {           // mulberry32 — same coat every time
      seed |= 0; seed = seed + 0x6D2B79F5 | 0;
      let t = Math.imul(seed ^ seed >>> 15, 1 | seed);
      t = t + Math.imul(t ^ t >>> 7, 61 | t) ^ t;
      return ((t ^ t >>> 14) >>> 0) / 4294967296;
    };

    // Height field of the inflated body: distance-to-edge → circular dome.
    function build() {
      const c = document.createElement("canvas"); c.width = c.height = G;
      const x = c.getContext("2d", { willReadFrequently: true });
      x.scale(G / 200, G / 200); x.fill(new Path2D(BODY));
      const px = x.getImageData(0, 0, G, G).data;
      const d = new Float32Array(G * G);
      for (let i = 0; i < G * G; i++) d[i] = px[i * 4 + 3] > 127 ? 1e6 : 0;
      const at = (X, Y) => (X < 0 || Y < 0 || X >= G || Y >= G) ? 0 : d[Y * G + X];
      for (let Y = 0; Y < G; Y++) for (let X = 0; X < G; X++) {
        if (!d[Y * G + X]) continue;
        d[Y * G + X] = Math.min(d[Y * G + X], at(X - 1, Y) + 1, at(X, Y - 1) + 1,
                                at(X - 1, Y - 1) + 1.414, at(X + 1, Y - 1) + 1.414);
      }
      for (let Y = G - 1; Y >= 0; Y--) for (let X = G - 1; X >= 0; X--) {
        if (!d[Y * G + X]) continue;
        d[Y * G + X] = Math.min(d[Y * G + X], at(X + 1, Y) + 1, at(X, Y + 1) + 1,
                                at(X + 1, Y + 1) + 1.414, at(X - 1, Y + 1) + 1.414);
      }
      let h = new Float32Array(G * G);
      for (let i = 0; i < G * G; i++) {
        const t = Math.min(1, d[i] * CELL / DOME);
        h[i] = DOME * Math.sqrt(1 - (1 - t) * (1 - t));
      }
      for (let pass = 0; pass < 2; pass++) {          // soften chamfer facets
        const o = new Float32Array(G * G);
        for (let Y = 1; Y < G - 1; Y++) for (let X = 1; X < G - 1; X++) {
          let s = 0;
          for (let j = -1; j <= 1; j++) for (let i = -1; i <= 1; i++) s += h[(Y + j) * G + X + i];
          o[Y * G + X] = s / 9;
        }
        h = o;
      }
      field = { d, h };
    }
    const sample = (arr, x, y) => {
      const fx = Math.min(G - 1.001, Math.max(0, x / CELL - .5)), fy = Math.min(G - 1.001, Math.max(0, y / CELL - .5));
      const X = fx | 0, Y = fy | 0, tx = fx - X, ty = fy - Y, i = Y * G + X;
      return (arr[i] * (1 - tx) + arr[i + 1] * tx) * (1 - ty) + (arr[i + G] * (1 - tx) + arr[i + G + 1] * tx) * ty;
    };
    function render(px) {
      if (cache.has(px)) return cache.get(px);
      if (!field) build();
      const c = document.createElement("canvas"); c.width = c.height = px;
      const g = c.getContext("2d"), s = px / 200, rand = rng(20261223);
      g.scale(s, s);
      // Undercoat so no skin shows between hairs.
      g.fillStyle = "#2a1486"; g.fill(new Path2D(BODY));

      const count = Math.round(Math.min(11000, Math.max(2400, px * px * 0.2)));
      const width = Math.max(1.5, 1.15 / s);            // ≥ ~1.15 device px
      const roots = [];
      for (let tries = 0; roots.length < count && tries < count * 8; tries++) {
        const x = 12 + rand() * 176, y = 30 + rand() * 152;
        if (sample(field.d, x, y) < .45) continue;
        roots.push({ x, y, h: sample(field.h, x, y) + rand() * 7,
                     a: rand(), b: rand(), c: rand(), e: rand() });
      }
      roots.sort((p, q) => p.h - q.h);                  // rim first, crown last

      const LX = -.50, LY = -.80, LZ = .33;             // key light: up-left, front
      for (const p of roots) {
        const gx = (sample(field.h, p.x + 2.5, p.y) - sample(field.h, p.x - 2.5, p.y)) / 5;
        const gy = (sample(field.h, p.x, p.y + 2.5) - sample(field.h, p.x, p.y - 2.5)) / 5;
        const inv = 1 / Math.hypot(gx, gy, 1);
        const nx = -gx * inv, ny = -gy * inv, nz = inv, out = Math.hypot(nx, ny);
        const loft = 1;                                 // even coat; eyes sit on top

        // Combing: hairs follow the surface outward, a slow flow field, gravity.
        const flow = 2.3 * Math.sin(.052 * p.x + 1.1 * Math.sin(.047 * p.y)) + 1.3 * Math.sin(.066 * p.y - .031 * p.x);
        const ang = Math.PI / 2 + flow * .42 + (p.a - .5) * 1.5;
        let dx = nx * 1.35 + Math.cos(ang) * .34, dy = ny * 1.35 + Math.sin(ang) * .34 + .16;
        const dl = Math.hypot(dx, dy) || 1; dx /= dl; dy /= dl;
        const L = (8 + 6.5 * p.b) * loft * (.38 + .84 * out);
        const tx = p.x + dx * L, ty = p.y + dy * L;
        const qx = -dy, qy = dx, curl = (p.c - .5) * .55 * L;
        const mx = p.x + dx * L * .55 + qx * curl, my = p.y + dy * L * .55 + qy * curl + L * .08;
        const hw = width * (.42 + .3 * p.e);

        // Per-hair lighting.
        const diff = nx * LX + ny * LY + nz * LZ;
        const wrap = Math.min(1, Math.max(0, (diff + .62) / 1.62));
        const rim = .40 * (1 - smooth(.10, .8, nz)) * smooth(-.2, .8, nx * .66 - ny * .75);
        const lit = (.21 + .47 * wrap * wrap + .2 * wrap + rim + (p.e - .5) * .18);

        const grad = g.createLinearGradient(p.x, p.y, tx, ty);
        grad.addColorStop(0, ramp(lit * .56));
        grad.addColorStop(.55, ramp(lit * .92 + .02));
        grad.addColorStop(1, ramp(lit * 1.16 + .07));
        g.fillStyle = grad;
        g.beginPath();
        g.moveTo(p.x - qx * hw, p.y - qy * hw);
        g.quadraticCurveTo(mx - qx * hw * .6, my - qy * hw * .6, tx, ty);
        g.quadraticCurveTo(mx + qx * hw * .6, my + qy * hw * .6, p.x + qx * hw, p.y + qy * hw);
        g.closePath(); g.fill();
      }
      cache.set(px, c);
      return c;
    }

    // Paint every not-yet-painted mascot canvas under `root`.
    function paint(root) {
      (root || document).querySelectorAll("canvas.nova-fur").forEach((cv) => {
        const css = parseFloat(cv.dataset.size) || cv.clientWidth || 64;
        const dpr = Math.min(2.5, Math.max(1.5, window.devicePixelRatio || 1));
        const px = Math.round(css * dpr);
        if (cv.width === px && cv.dataset.done) return;
        try {
          cv.width = cv.height = px;
          cv.getContext("2d").drawImage(render(px), 0, 0);
          cv.dataset.done = "1";
        } catch (e) { /* no canvas → the CSS fallback blob shows */ }
      });
    }

    // Markup for one mascot. `size` = its largest on-screen size in CSS px.
    function html(size, cls) {
      const eye = (e, tilt) => `<rect x="${e.x - EYE_W / 2}" y="${e.y - EYE_H / 2}" width="${EYE_W}" height="${EYE_H}" rx="${EYE_W / 2}" fill="url(#novaEyeG)" transform="rotate(${tilt} ${e.x} ${e.y})"/>`;
      return `<span class="nova-bot ${cls || ""}" aria-hidden="true">`
        + `<span class="nova-bot-shadow"></span>`
        + `<span class="nova-bot-float">`
        + `<canvas class="nova-fur" data-size="${size}"></canvas>`
        + `<svg class="nova-face" viewBox="0 0 200 200">`
        + `<defs><linearGradient id="novaEyeG" x1="0" y1="0" x2="0" y2="1">`
        + `<stop offset="0" stop-color="#ffffff"/><stop offset="1" stop-color="#e6e2f6"/></linearGradient></defs>`
        + `<g class="nova-eyes"><g class="nova-eyes-inner">${eye(EYES[0], -6)}${eye(EYES[1], 6)}</g></g>`
        + `</svg></span></span>`;
    }

    // Every mascot on the page watches the pointer; they look around when idle.
    let wired = false;
    function wire() {
      if (wired) return; wired = true;
      const R = 6.5;                                    // eye travel, viewBox units
      let idle = 0;
      const bots = () => document.querySelectorAll(".nova-bot");
      document.addEventListener("pointermove", (e) => {
        idle = 0;
        bots().forEach((bot) => {
          const r = bot.getBoundingClientRect();
          if (!r.width) return;
          const dx = (e.clientX - (r.left + r.width / 2)) / (r.width * 1.6);
          const dy = (e.clientY - (r.top + r.height / 2)) / (r.height * 1.6);
          const m = Math.min(1, Math.hypot(dx, dy)), a = Math.atan2(dy, dx);
          bot.style.setProperty("--nova-ex", (Math.cos(a) * m * R).toFixed(1) + "px");
          bot.style.setProperty("--nova-ey", (Math.sin(a) * m * R).toFixed(1) + "px");
        });
      }, { passive: true });
      setInterval(() => {
        if (++idle < 3) return;                         // after ~3s of stillness
        const x = (Math.random() * 2 - 1) * R * .75, y = (Math.random() * 2 - 1) * R * .55;
        bots().forEach((bot) => {
          bot.style.setProperty("--nova-ex", x.toFixed(1) + "px");
          bot.style.setProperty("--nova-ey", y.toFixed(1) + "px");
        });
      }, 1100);
    }

    return { html, paint, wire };
  })();
  window.NovaFur = NovaFur;

  // Nova at the top of the sidebar — the giant mascot is the way into the AI.
  const NOVA_MASCOT = `
    <a href="#/assistant" class="nova-mascot" data-view="assistant" aria-label="Open Nova, your AI assistant">
      <span class="nova-mascot-bubble" aria-hidden="true">Click me!</span>
      ${NovaFur.html(112)}
      <span class="nova-mascot-name">Nova</span>
    </a>`;

  const NEW_NAV = NOVA_MASCOT + `
    <a href="#/home" class="nav-item" data-view="home">
      <svg viewBox="0 0 24 24" class="ic" aria-hidden="true"><path d="M3 11l9-8 9 8M5 10v10h5v-6h4v6h5V10"/></svg>
      Home
    </a>
    <a href="#/campaigns" class="nav-item" data-view="campaigns">
      <svg viewBox="0 0 24 24" class="ic" aria-hidden="true"><path d="M4 6h16M4 6v12h5l3-3v3h8V6M4 18l4.5-6 3.5 3"/></svg>
      Campaigns <span class="nav-count is-alert" id="nvCampaignAlerts" hidden>0</span>
    </a>
    <a href="#/review" class="nav-item" data-view="review">
      <svg viewBox="0 0 24 24" class="ic" aria-hidden="true"><path d="M9 5h6m-6 4h6m-6 4h4M5 3h14v18l-3-2-3 2-3-2-3 2zM9 17l2 2 4-4"/></svg>
      Review <span class="nav-count" id="nvReviewCount" hidden>0</span>
    </a>
    <a href="#/replies" class="nav-item" data-view="replies">
      <svg viewBox="0 0 24 24" class="ic" aria-hidden="true"><path d="M9 7L4 12l5 5M4 12h10a6 6 0 016 6"/></svg>
      Replies <span class="nav-count" id="nvRepliesCount" hidden>0</span>
    </a>
    <div class="nav-section">Your list</div>
    <a href="#/contacts" class="nav-item" data-view="contacts">
      <svg viewBox="0 0 24 24" class="ic" aria-hidden="true"><circle cx="9" cy="8" r="3.5"/><path d="M2.5 20a6.5 6.5 0 0113 0M17 4.6a3.5 3.5 0 010 6.8M21.5 20a6.5 6.5 0 00-4.5-6.2"/></svg>
      Contacts
    </a>
    <a href="#/companies" class="nav-item" data-view="companies">
      <svg viewBox="0 0 24 24" class="ic" aria-hidden="true"><path d="M4 21V5a2 2 0 012-2h8a2 2 0 012 2v16M4 21h16M16 9h4v12M8 7h2m-2 4h2m-2 4h2"/></svg>
      Companies <span class="nav-beta">Beta</span>
    </a>
    <a href="#/prospect" class="nav-item" data-view="prospect">
      <svg viewBox="0 0 24 24" class="ic" aria-hidden="true"><circle cx="11" cy="11" r="7"/><path d="M21 21l-4.3-4.3"/></svg>
      Find prospects <span class="nav-beta">Beta</span>
    </a>
    <div class="nav-section">Deliverability</div>
    <a href="#/domain" class="nav-item" data-view="domain">
      <svg viewBox="0 0 24 24" class="ic" aria-hidden="true"><path d="M12 2l8 3v6c0 5-3.4 8-8 11-4.6-3-8-6-8-11V5z"/></svg>
      Sending domains
    </a>
    <a href="#/suppressions" class="nav-item" data-view="suppressions">
      <svg viewBox="0 0 24 24" class="ic" aria-hidden="true"><circle cx="12" cy="12" r="9"/><path d="M5.6 5.6l12.8 12.8"/></svg>
      Suppression list
    </a>
    <div class="nav-section">Setup</div>
    <a href="#/mailbox" class="nav-item" data-view="mailbox">
      <svg viewBox="0 0 24 24" class="ic" aria-hidden="true"><path d="M3 7l9 6 9-6M4 5h16a1 1 0 011 1v12a1 1 0 01-1 1H4a1 1 0 01-1-1V6a1 1 0 011-1z"/></svg>
      My Mailbox
    </a>
    <a href="#/settings" class="nav-item" data-view="settings">
      <svg viewBox="0 0 24 24" class="ic" aria-hidden="true"><circle cx="12" cy="12" r="3"/><path d="M19.4 13a1.7 1.7 0 00.4 1.8l.1.1a2 2 0 11-2.8 2.8l-.1-.1a1.7 1.7 0 00-1.8-.4 1.7 1.7 0 00-1 1.5V21a2 2 0 11-4 0v-.1a1.7 1.7 0 00-1.1-1.5 1.7 1.7 0 00-1.8.4l-.1.1a2 2 0 11-2.8-2.8l.1-.1a1.7 1.7 0 00.4-1.8 1.7 1.7 0 00-1.5-1H3a2 2 0 110-4h.1a1.7 1.7 0 001.5-1.1 1.7 1.7 0 00-.4-1.8l-.1-.1a2 2 0 112.8-2.8l.1.1a1.7 1.7 0 001.8.4H9a1.7 1.7 0 001-1.5V3a2 2 0 114 0v.1a1.7 1.7 0 001 1.5 1.7 1.7 0 001.8-.4l.1-.1a2 2 0 112.8 2.8l-.1.1a1.7 1.7 0 00-.4 1.8V9a1.7 1.7 0 001.5 1H21a2 2 0 110 4h-.1a1.7 1.7 0 00-1.5 1z"/></svg>
      Settings
    </a>
    <a href="#/updates" class="nav-item" data-view="updates" title="What's new">
      <svg viewBox="0 0 24 24" class="ic" aria-hidden="true"><path d="M4 10v4h3l9 5V5L7 10zM19.5 9a4 4 0 010 6M8 14l1.5 6h2.5l-1-4.5"/></svg>
      What's new <span class="nav-beta" id="nvUpdatesNew" hidden>New</span>
    </a>
    <button class="nav-collapse" id="navCollapse" type="button" aria-label="Collapse sidebar" title="Collapse sidebar">
      <svg viewBox="0 0 24 24" class="ic" aria-hidden="true"><rect x="3" y="4" width="18" height="16" rx="2.5"/><line x1="9.5" y1="4" x2="9.5" y2="20"/></svg>
      <span class="nav-collapse-lbl">Collapse</span>
    </button>
    <div class="nav-legal">
      <a href="/terms" target="_blank" rel="noopener noreferrer">Terms</a>
      <span aria-hidden="true">·</span>
      <a href="/privacy" target="_blank" rel="noopener noreferrer">Privacy</a>
    </div>`;

  let _mode = "new";
  let _builtMode = null;

  const NAV_COLLAPSE_KEY = "outreach.ui.navCollapsed";
  function applyNavCollapsed() {
    let on = false;
    try { on = localStorage.getItem(NAV_COLLAPSE_KEY) === "1"; } catch (e) {}
    document.body.classList.toggle("nav-collapsed", on);
  }
  function wireNovaMascot() { NovaFur.paint(sidenav); NovaFur.wire(); }

  function wireNavCollapse() {
    // Give each item a tooltip for the collapsed (icon-only) rail.
    if (sidenav) sidenav.querySelectorAll(".nav-item").forEach((a) => {
      if (!a.title) a.title = (a.textContent || "").trim();
    });
    const btn = document.getElementById("navCollapse");
    if (btn) btn.addEventListener("click", () => {
      const on = !document.body.classList.contains("nav-collapsed");
      document.body.classList.toggle("nav-collapsed", on);
      try { localStorage.setItem(NAV_COLLAPSE_KEY, on ? "1" : "0"); } catch (e) {}
    });
  }

  function mode() { return _mode; }     // always "new" now
  function setMode() { _mode = "new"; }
  // --- theme (light / dark / system), remembered per member ---
  const THEMES = ["light", "dark", "system"];
  function themeKey() { return "outreach.ui.theme::" + ((typeof ME !== "undefined" && ME && ME.email) || "__anon"); }
  function readTheme() {
    try { const v = localStorage.getItem(themeKey()); if (THEMES.includes(v)) return v; } catch (e) {}
    try { const l = localStorage.getItem("outreach.ui.lasttheme"); if (THEMES.includes(l)) return l; } catch (e) {}
    return "light";
  }
  let _theme = readTheme();
  function theme() { return _theme; }
  function resolvedTheme() {
    if (_theme === "system") {
      return (window.matchMedia && window.matchMedia("(prefers-color-scheme: dark)").matches) ? "dark" : "light";
    }
    return _theme;
  }
  function applyTheme() {
    const t = resolvedTheme();
    document.body.dataset.theme = t;
    try { document.documentElement.style.colorScheme = t; } catch (e) {}
  }
  function setTheme(t) {
    if (!THEMES.includes(t)) return;
    _theme = t;
    try { localStorage.setItem(themeKey(), t); localStorage.setItem("outreach.ui.lasttheme", t); } catch (e) {}
    applyTheme();
  }
  // Follow the OS when set to "system".
  if (window.matchMedia) {
    try { window.matchMedia("(prefers-color-scheme: dark)").addEventListener("change", () => { if (_theme === "system") applyTheme(); }); } catch (e) {}
  }

  function refresh() { _mode = "new"; _theme = readTheme(); applyTheme(); }

  function setReviewCount(n) {
    const el = document.getElementById("nvReviewCount");
    if (el) { el.hidden = !n; el.textContent = n; }
  }

  // Always the new view now. Build the new sidebar once.
  function syncChrome() {
    applyTheme();
    if (_builtMode !== "new" && sidenav) {
      sidenav.innerHTML = NEW_NAV;
      _builtMode = "new";
      wireNavCollapse();
      wireNovaMascot();
      applyNavCollapsed();
      if (typeof ME !== "undefined" && ME && typeof refreshReviewBadge === "function") {
        refreshReviewBadge();   // repopulate the new sidebar's Review count
      }
    }
  }

  // Kept as a no-op so any lingering caller stays on the new view.
  function switchTo() { if (window.__navigate) window.__navigate(); }

  window.OutreachUI = { mode, setMode, refresh, syncChrome, setReviewCount, switchTo, theme, setTheme };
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
  shield: '<path d="M12 3l8 3v5c0 5-3.5 8-8 10-4.5-2-8-5-8-10V6z"/>',
  download: '<path d="M12 3v12m0 0l-4-4m4 4l4-4M4 19h16"/>',
  block: '<circle cx="12" cy="12" r="9"/><path d="M5.6 5.6l12.8 12.8"/>',
  chevron: '<path d="M9 6l6 6-6 6"/>',
  back: '<path d="M15 6l-6 6 6 6"/>',
  folder: '<path d="M10 4H4c-1.1 0-2 .9-2 2v12c0 1.1.9 2 2 2h16c1.1 0 2-.9 2-2V8c0-1.1-.9-2-2-2h-8l-2-2z"/>',
  grip: '<circle cx="9" cy="6" r="1.4"/><circle cx="15" cy="6" r="1.4"/><circle cx="9" cy="12" r="1.4"/><circle cx="15" cy="12" r="1.4"/><circle cx="9" cy="18" r="1.4"/><circle cx="15" cy="18" r="1.4"/>',
  lock: '<rect x="5" y="11" width="14" height="9" rx="2"/><path d="M8 11V8a4 4 0 018 0v3"/>',
  home: '<path d="M3 11l9-7 9 7M5 10v10h5v-6h4v6h5V10"/>',
  x: '<path d="M6 6l12 12M18 6L6 18"/>',
  spark: '<path d="M12 3l1.8 5.2L19 10l-5.2 1.8L12 17l-1.8-5.2L5 10l5.2-1.8z"/><path d="M19 15l.7 2 2 .7-2 .7-.7 2-.7-2-2-.7 2-.7z"/>',
};
function wic(name, cls = "ic") {
  return `<svg viewBox="0 0 24 24" class="${cls}" aria-hidden="true">${WICN[name] || ""}</svg>`;
}

function wrap(html) { return `<div class="w-wrap">${html}</div>`; }

// Client-side pagination. Keeps every <tr> in the DOM (so per-row handlers set
// elsewhere stay bound) and just shows one page at a time, driven by a pager
// bar. Pass the <tbody>, the per-page size, and the pager container element.
function pageTableRows(tbody, per, pager) {
  if (!tbody || !pager) return;
  const rows = Array.prototype.slice.call(tbody.querySelectorAll("tr")).filter((r) => !r.dataset.noPage && !r.hidden);
  const n = rows.length;
  if (n <= per) { rows.forEach((r) => { r.style.display = ""; }); pager.hidden = true; return; }
  pager.hidden = false;
  const pages = Math.ceil(n / per);
  let page = 0;
  const draw = () => {
    page = Math.max(0, Math.min(page, pages - 1));
    const a = page * per, b = a + per;
    rows.forEach((r, i) => { r.style.display = (i >= a && i < b) ? "" : "none"; });
    pager.innerHTML = `<span class="w-faint">${a + 1}–${Math.min(b, n)} of ${n}</span>
      <span class="w-grow"></span>
      <button class="btn sm" data-pg="prev" ${page === 0 ? "disabled" : ""}>← Prev</button>
      <button class="btn sm" data-pg="next" ${page >= pages - 1 ? "disabled" : ""}>Next →</button>`;
    const prev = pager.querySelector('[data-pg="prev"]'); if (prev) prev.onclick = () => { page--; draw(); };
    const next = pager.querySelector('[data-pg="next"]'); if (next) next.onclick = () => { page++; draw(); };
  };
  draw();
}

// When it was added, and everything that happened since. The list loads when opened.
function historyHtml(created, word = "Added", open = false) {
  return `<details class="w-history"${open ? " open" : ""}><summary><strong>History</strong>
    <span>${esc(word)} ${esc(fmtDate(created, true))}</span></summary><div class="w-history-list">Loading…</div></details>`;
}
function wireHistory(root, path) {
  const box = $(".w-history", root);
  if (!box) return;
  const list = $(".w-history-list", box);
  let asked = false;
  const load = async () => {
    if (!box.open || asked) return;
    asked = true;
    try {
      const r = await api(path + "/history");
      list.innerHTML = `<ol>${r.entries.map((e, i) => `${r.more && i === r.entries.length - 1 ? '<li class="w-faint">Older steps are not shown.</li>' : ""}
        <li><time datetime="${esc(e.at)}">${esc(fmtDate(e.at, true))}</time><span><strong>${esc(e.text)}</strong>${
          e.detail ? `<span class="w-history-d">${esc(e.detail)}</span>` : ""}</span></li>`).join("")}</ol>`;
    } catch (e) {
      asked = false;
      list.innerHTML = `Couldn’t load the history. <button type="button" class="btn sm">Try again</button>`;
      $("button", list).addEventListener("click", () => { list.textContent = "Loading…"; load(); });
    }
  };
  box.addEventListener("toggle", load);
  load();
}

// "All companies" plus each company in `items` ({company_id, company_name}), with counts.
function companyOptions(items, selected) {
  const by = new Map();
  items.forEach((x) => {
    const id = String(x.company_id || 0);
    if (!by.has(id)) by.set(id, { id, name: x.company_id ? x.company_name : "No company", n: 0 });
    by.get(id).n++;
  });
  const list = [...by.values()].sort((a, b) => (a.id === "0") - (b.id === "0") || a.name.localeCompare(b.name));
  return `<option value="">All companies</option>` + list.map((c) =>
    `<option value="${c.id}"${c.id === selected ? " selected" : ""}>${esc(c.name)} (${c.n})</option>`).join("");
}
// A "select all" box: ticked for all, a dash for some, empty for none.
function paintAll(box, cks) {
  const on = cks.filter((c) => c.checked).length;
  box.checked = on > 0 && on === cks.length;
  box.indeterminate = on > 0 && on < cks.length;
  return on;
}

// Make whole table rows clickable. Each <tr data-href="..."> navigates on
// click, EXCEPT when the click lands on an interactive child (a link, button,
// input, or the drag grip) so checkboxes / buttons still work on their own.
function wireRowLinks(container) {
  if (!container) return;
  container.querySelectorAll("tr[data-href]").forEach((tr) => {
    tr.classList.add("w-rowlink");
    tr.addEventListener("click", (e) => {
      if (e.target.closest("a, button, input, label, .w-grip")) return;
      location.hash = tr.dataset.href;
    });
  });
}

// A big folder glyph (GNOME Files / Adwaita style): a back panel with a tab
// plus a lighter front flap with a top highlight. One shared gradient def
// (FOLDER_DEFS) is emitted once. variant: "blue" (lists, default), "yellow"
// (the fixed All-contacts folder), or "muted" (grey).
const FOLDER_DEFS = `<svg width="0" height="0" class="w-folder-defs" aria-hidden="true"><defs>
  <linearGradient id="wFolderGrad" x1="0" y1="0" x2="0" y2="1"><stop offset="0" stop-color="#63a0f1"/><stop offset="1" stop-color="#3877cf"/></linearGradient>
  <linearGradient id="wFolderGradYel" x1="0" y1="0" x2="0" y2="1"><stop offset="0" stop-color="#f6c653"/><stop offset="1" stop-color="#e0a93a"/></linearGradient>
  <linearGradient id="wFolderGradMut" x1="0" y1="0" x2="0" y2="1"><stop offset="0" stop-color="#cbd3df"/><stop offset="1" stop-color="#aeb8c7"/></linearGradient>
</defs></svg>`;
function folderSvg(variant) {
  const V = {
    blue: ["url(#wFolderGrad)", "#3569bd", "#8fbaf8"],
    yellow: ["url(#wFolderGradYel)", "#bf8a1c", "#fbe3a0"],
    muted: ["url(#wFolderGradMut)", "#9aa5b6", "#e2e7ef"],
  };
  const [front, back, top] = V[variant] || V.blue;
  return `<svg class="w-foldericon" viewBox="0 0 64 54" aria-hidden="true">
    <path d="M6 9a4 4 0 014-4h13.4a4 4 0 012.8 1.2L31 10h23a4 4 0 014 4v30a4 4 0 01-4 4H10a4 4 0 01-4-4z" fill="${back}"/>
    <path d="M3 19a4 4 0 014-4h50a4 4 0 014 4v25a4 4 0 01-4 4H7a4 4 0 01-4-4z" fill="${front}"/>
    <path d="M3 20a4 4 0 014-4h50a4 4 0 014 4v2.5H3z" fill="${top}" opacity=".6"/>
  </svg>`;
}

// Routes that have their own sidebar entry — these need no back button.
const NV_NAV_ROUTES = ["home", "dashboard", "campaigns", "review", "replies", "assistant", "ai", "contacts", "companies", "prospect", "domain", "suppressions", "mailbox", "settings", "updates"];
// For pages reached from Settings / deep links, where "back" should go.
const NV_PARENT = {
  guide: "settings", suppressions: "settings", domain: "settings", data: "settings", members: "settings",
  campaign: "campaigns", company: "companies", contact: "contacts", __notfound: "home",
};
const NV_ROUTE_LABEL = {
  settings: "Settings", campaigns: "Campaigns", companies: "Companies", contacts: "Contacts", home: "Home",
};
// Back link for any page not in the sidebar, so it's never a dead end.
function wBack() {
  const h = (typeof location !== "undefined" && location.hash) || "";
  const name = (h.split("/")[1] || "home");
  if (NV_NAV_ROUTES.includes(name)) return "";
  const parent = NV_PARENT[name] || "home";
  return `<a class="w-back" href="#/${parent}">${wic("back", "w-back-ic")}Back to ${esc(NV_ROUTE_LABEL[parent] || "Home")}</a>`;
}
function wHead(title, sub) {
  return `<div class="w-head">${wBack()}<h1>${esc(title)}</h1>${sub ? `<p>${sub}</p>` : ""}</div>`;
}

// Prominent, honest mode marker shown on action screens.
function modeNote() {
  return LIVE
    ? `<div class="w-note ok" style="margin-bottom:18px">${wic("check")}<div><strong>Live sending is on.</strong> Approved, eligible emails are really sent from your connected sender. Suppression, quiet hours and daily limits still apply.</div></div>`
    : `<div class="w-note warn" style="margin-bottom:18px">${wic("send")}<div><strong>Nothing can send yet.</strong> Approved emails wait safely until you connect <a href="#/domain">a sending domain</a> or <a href="#/mailbox">a mailbox</a>.</div></div>`;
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
  daily_limit_reached: "held — daily sending limit reached for today",
  rate_capped: "paced for bulk sending — continues automatically on the next pass",
  suppressed: "recipient is suppressed or opted out",
  not_approved: "not approved yet",
  recipient_changed: "recipient address changed since review",
  stale_state: "the draft changed during sending — review again",
  send_error: "failed to send — the reason is on each contact in the campaign",
  send_failed: "sending was stopped after a problem — open the campaign to see what to do",
  no_sender: "no connected mailbox or domain can send it",
  scheduled_future: "scheduled for a later time",
  replies_unchecked: "waiting for a reply check",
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
    api("/api/mailboxes").then((r) => r.mailboxes || []).catch(() => null),
    api("/api/dashboard").catch(() => null),
    api("/api/campaigns").catch(() => null),
  ]);
  // A failed dashboard must never look like a brand-new, empty account.
  if (!dashR || !campsR) {
    el.innerHTML = wrap(`<div class="w-dash-card w-dash-error">
      <p>Couldn't load your dashboard.</p>
      <button type="button" class="btn" id="dashRetry">Try again</button>
    </div>`);
    const retry = $("#dashRetry", el);
    if (retry) retry.addEventListener("click", () => { if (window.__navigate) window.__navigate(); });
    return;
  }
  const m = dashR.metrics || {};
  const funnel = m.funnel || {};
  const pending = dashR.review_queue_count || 0;
  const unreadReplies = Number(dashR.unread_replies) || 0;
  setRepliesCount(unreadReplies);
  const camps = Array.isArray(campsR.campaigns) ? campsR.campaigns : [];
  paintCampaignAlerts(camps);

  const contacts = m.contacts || 0;
  const replied = funnel.replied || 0;
  const bounced = funnel.bounced || 0;
  const sentTotal = (funnel.sent || 0) + replied + bounced;
  const replyRate = (m.reply_rate != null)
    ? m.reply_rate : (sentTotal ? Math.round((replied / sentTotal) * 100) : 0);

  // A failed mailbox request is "unknown", not "none connected".
  const mbxKnown = Array.isArray(mbR);
  const mbx = mbxKnown ? mbR : [];
  const hasMbx = mbx.length > 0;
  const verified = LIVE || mbx.some((x) => x.smtp_verified_at);
  const newestCamp = camps.reduce((a, c) => (!a || (c.id || 0) > (a.id || 0)) ? c : a, null);
  const step4Action = pending > 0
    ? { label: `Review ${pending}`, href: "#/review" }
    : { label: "Open campaign", href: newestCamp ? `#/campaign/${esc(newestCamp.id)}` : "#/campaigns" };

  const steps = [
    {
      done: verified,
      label: "Connect a mailbox or sending domain",
      action: mbxKnown && hasMbx
        ? { label: "Verify now", href: "#/mailbox" }
        : mbxKnown ? { label: "Connect", href: "#/mailbox" }
          : { label: "Open mailbox", href: "#/mailbox" },
      help: mbxKnown && hasMbx
        ? "Your mailbox is added but not verified yet. Verify it so you can send and check replies."
        : mbxKnown
          ? "Connect your own mailbox or sending domain so approved emails can go out."
          : "Open My Mailbox to check whether a mailbox or sending domain is connected.",
    },
    {
      done: contacts > 0,
      label: "Add contacts",
      action: { label: "Add contacts", href: "#/contacts" },
      help: "Add the people you want to reach, by hand, from a CSV file or from Find prospects.",
    },
    {
      done: camps.length > 0,
      label: "Create a campaign",
      action: { label: "New campaign", href: "#/campaigns" },
      help: "A campaign turns your contacts into drafts you review before anything sends.",
    },
    {
      done: sentTotal > 0,
      label: "Review, approve and activate",
      action: step4Action,
      help: pending > 0
        ? "Drafts are waiting for your approval. Nothing sends until you approve them."
        : "Open your campaign to create drafts and get it ready to send.",
    },
  ];
  const doneCount = steps.filter((s) => s.done).length;
  const setupMode = sentTotal === 0 && doneCount < steps.length;
  const stepPct = Math.round((doneCount / steps.length) * 100);

  // Heading: greeting + date, escaped once by wHead (title) and here (sub).
  const firstName = ME && ME.display_name ? ME.display_name.split(" ")[0] : "";
  const hour = new Date().getHours();
  const greet = hour < 12 ? "Good morning" : hour < 18 ? "Good afternoon" : "Good evening";
  const dateLine = new Date().toLocaleDateString(undefined,
    { weekday: "long", month: "long", day: "numeric" });
  const headHtml = wHead(`${greet}${firstName ? ", " + firstName : ""}`, esc(dateLine));

  const problems = campaignProblems(camps);
  const problemIds = new Set(problems.map(([c]) => String(c.id)));
  const problemRows = problems.slice(0, 3).map(([c, text]) => ({
    dot: "bad",
    html: `“${esc(c.name || "Campaign")}” ${esc(text)}`,
    label: "See why",
    href: `#/campaign/${esc(c.id)}`,
  }));
  if (problems.length > 3) {
    const more = problems.length - 3;
    problemRows.push({
      dot: "bad",
      html: `${more} more campaign${more === 1 ? "" : "s"} need${more === 1 ? "s" : ""} attention`,
      label: "See all",
      href: "#/campaigns",
    });
  }
  const todoList = (rows) => `<ul class="w-dash-todo">${rows.map((r) => `
    <li class="w-dash-todo-item">
      <span class="w-dash-dot is-${r.dot}" aria-hidden="true"></span>
      <span class="w-dash-todo-txt">${r.html}</span>
      <a class="w-dash-act" href="${r.href}">${esc(r.label)}</a>
    </li>`).join("")}</ul>`;

  const replyTodo = unreadReplies > 0 ? {
    dot: "info",
    html: `${unreadReplies} new ${unreadReplies === 1 ? "reply" : "replies"}`,
    label: "Read", href: "#/replies",
  } : null;
  const setupProblems = replyTodo ? [replyTodo, ...problemRows] : problemRows;

  // To do rows for normal mode, in priority order.
  const todoRows = [];
  if (!setupMode) {
    if (replyTodo) todoRows.push(replyTodo);
    todoRows.push(...problemRows);
    if (!verified && mbxKnown) {
      if (hasMbx) {
        todoRows.push({ dot: "warn", html: "Your mailbox isn't verified yet.",
          label: "Verify", href: "#/mailbox" });
      } else {
        todoRows.push({ dot: "warn", html: "No sender is connected, so nothing can send.",
          label: "Connect", href: "#/mailbox" });
      }
    }
    if (pending > 0) {
      todoRows.push({
        dot: "info",
        html: pending === 1 ? "1 email needs your review" : `${pending} emails need your review`,
        label: "Review", href: "#/review",
      });
    }
    camps.filter((c) => {
      if (c.status === "active" || c.status === "completed" || problemIds.has(String(c.id))) return false;
      const s = c.stats || {};
      return ((s.approved || 0) + (s.scheduled || 0)) > 0;
    }).slice(0, 2).forEach((c) => {
      const s = c.stats || {};
      const n = (s.approved || 0) + (s.scheduled || 0);
      const why = c.status === "paused" ? "it is paused" : "it hasn't been started";
      todoRows.push({
        dot: "warn",
        html: `“${esc(c.name || "Campaign")}” has ${n} approved email${n === 1 ? "" : "s"} waiting because ${why}`,
        label: "Open", href: `#/campaign/${esc(c.id)}`,
      });
    });
    camps.filter((c) =>
      c.status !== "completed" && (c.message_count || 0) === 0 && !problemIds.has(String(c.id))
    ).slice(0, 2).forEach((c) => {
      todoRows.push({
        dot: "muted",
        html: `“${esc(c.name || "Campaign")}” has no drafts yet`,
        label: "Open", href: `#/campaign/${esc(c.id)}`,
      });
    });
  }

  // Get started card (setup mode only).
  let firstOpen = true;
  const stepsHtml = steps.map((s, i) => {
    const isNext = !s.done && firstOpen;
    if (isNext) firstOpen = false;
    return `<li class="w-dash-step${s.done ? " is-done" : ""}${isNext ? " is-next" : ""}">
      <span class="w-dash-step-mark" aria-hidden="true">${s.done ? wic("check") : (i + 1)}</span>
      <span class="w-dash-step-main">
        <span class="w-dash-step-lbl">${esc(s.label)}${s.done ? '<span class="w-dash-sr"> (done)</span>' : ""}</span>
        ${isNext ? `<span class="w-dash-step-help">${esc(s.help)}</span>` : ""}
      </span>
      ${isNext ? `<a class="btn primary w-dash-step-btn" href="${s.action.href}">${esc(s.action.label)}</a>` : ""}
    </li>`;
  }).join("");
  const setupCard = setupMode ? `
    <section class="w-dash-card w-dash-setup" aria-labelledby="dashSetupTitle">
      <div class="w-dash-setup-head">
        <h2 id="dashSetupTitle" class="w-dash-card-title">Get started</h2>
        <span class="w-dash-count">${doneCount} of ${steps.length} done</span>
      </div>
      <div class="w-dash-progress" role="progressbar" aria-label="Setup progress" aria-valuemin="0" aria-valuemax="${steps.length}" aria-valuenow="${doneCount}">
        <span style="width:${stepPct}%"></span>
      </div>
      <ol class="w-dash-steps">${stepsHtml}</ol>
    </section>` : "";

  // Results card (only once something has been sent).
  const days = [];
  const today = new Date();
  for (let i = 13; i >= 0; i--) {
    const d = new Date(today); d.setDate(d.getDate() - i);
    days.push(d.toISOString().slice(0, 10));
  }
  const byDay = m.sent_by_day || {};
  const maxDay = Math.max(1, ...days.map((k) => byDay[k] || 0));
  const total14 = days.reduce((s, k) => s + (byDay[k] || 0), 0);
  const barsHtml = days.map((k) => {
    const n = byDay[k] || 0;
    const h = n ? Math.max(8, Math.round(100 * n / maxDay)) : 0;
    return `<span class="w-dash-barcol"><span class="w-dash-bar${n ? "" : " is-zero"}" style="height:${h}%" title="${esc(fmtDay(k))}: ${n} ${LIVE ? "sent" : "simulated"}"></span></span>`;
  }).join("");
  const chartHtml = total14
    ? `<div class="w-dash-chart" role="img" aria-label="Emails sent, last 14 days: ${total14} total">${barsHtml}</div>`
    : `<p class="w-dash-chart-empty">Nothing sent in the last 14 days</p>`;
  const resultsCard = sentTotal > 0 ? `
    <section class="w-dash-card w-dash-results" aria-labelledby="dashResultsTitle">
      <h2 id="dashResultsTitle" class="w-dash-card-title">Results</h2>
      <div class="w-dash-stats">
        <div class="w-dash-stat"><span class="w-dash-stat-n">${sentTotal}</span><span class="w-dash-stat-k">${LIVE ? "Sent" : "Sent (simulated)"}</span></div>
        <div class="w-dash-stat"><span class="w-dash-stat-n">${replied}</span><span class="w-dash-stat-k">Replied</span></div>
        <div class="w-dash-stat"><span class="w-dash-stat-n">${replyRate}%</span><span class="w-dash-stat-k">Reply rate</span></div>
        <div class="w-dash-stat"><span class="w-dash-stat-n">${bounced}</span><span class="w-dash-stat-k">Bounced</span></div>
      </div>
      <p class="w-dash-chart-cap">Emails sent, last 14 days</p>
      ${chartHtml}
    </section>` : "";

  // Campaigns card: 5 newest.
  const campSummary = (c) => {
    const s = c.stats || {};
    const sent = (s.sent || 0) + (s.replied || 0) + (s.bounced || 0);
    const drafts = c.message_count || 0;
    if (sent > 0) return `${sent} sent · ${s.replied || 0} replied`;
    if (drafts > 0) return `${drafts} draft${drafts === 1 ? "" : "s"}`;
    return "No drafts yet";
  };
  const campRowsHtml = camps.slice(0, 5).map((c) => `
    <li class="w-dash-camp-item">
      <a class="w-dash-camp-link" href="#/campaign/${esc(c.id)}">
        <span class="w-dash-camp-main">
          <span class="w-dash-camp-name">${esc(c.name || "Campaign")}</span>
          <span class="w-dash-camp-sub">${esc(campSummary(c))}</span>
        </span>
        ${campaignStatusPill(c.status)}
      </a>
    </li>`).join("");
  const campsCard = camps.length ? `
    <section class="w-dash-card w-dash-camps" aria-labelledby="dashCampsTitle">
      <div class="w-dash-card-head">
        <h2 id="dashCampsTitle" class="w-dash-card-title">Campaigns</h2>
        <a class="w-dash-more" href="#/campaigns">See all</a>
      </div>
      <ul class="w-dash-camp-list">${campRowsHtml}</ul>
    </section>` : "";

  if (setupMode) {
    el.innerHTML = wrap(`
      ${headHtml}
      ${setupProblems.length ? `<section class="w-dash-card w-dash-todo-card">${todoList(setupProblems)}</section>` : ""}
      ${setupCard}
      ${campsCard}
    `);
  } else {
    el.innerHTML = wrap(`
      <div class="w-dash-head">
        ${headHtml}
        <button type="button" class="btn primary w-dash-new" id="dashNewCampaign">New campaign</button>
      </div>
      <section class="w-dash-card w-dash-todo-card" aria-labelledby="dashTodoTitle">
        <div class="w-dash-card-head"><h2 id="dashTodoTitle" class="w-dash-card-title">To do</h2></div>
        ${todoRows.length ? todoList(todoRows)
          : `<div class="w-dash-caught">${wic("check")}<span>You're all caught up.</span></div>`}
      </section>
      ${resultsCard}
      ${campsCard}
    `);
    const newBtn = $("#dashNewCampaign", el);
    if (newBtn) newBtn.addEventListener("click", async () => {
      if (typeof openNewCampaign !== "function") { location.hash = "#/campaigns"; return; }
      newBtn.disabled = true;
      try {
        const snd = await api("/api/senders").catch(() => ({ senders: [], domains: [] }));
        openNewCampaign(snd.senders || [], snd.domains || []);
      } finally { newBtn.disabled = false; }
    });
  }
};
NV.dashboard = NV.home;   // existing #/dashboard links land on the new Home

/* =====================================================================
   Assistant — "Nova": BYOK chat that acts on its own. Write actions are carried
   out server-side during the turn (api._execute_nova_actions); Nova still never
   sends email and never bypasses review — drafts land in the Review queue.
   Only navigation actions reach the UI, as links.
   ===================================================================== */
const NOVA_VOICE_LANG_KEY = "outreach.ui.novaVoiceLang";
const NOVA_VOICE_TEXT = {
  blocked: "Your microphone is blocked. Allow it in your browser's site settings, then try again.",
  audio: "No microphone was found.",
  network: "Voice typing needs an internet connection. Check it and try again.",
  language: "Your browser can't listen in that language. Try the other one.",
  unsupported: "Voice typing doesn't work in this browser. Try Chrome, Edge or Safari.",
  quiet: "Stopped listening because it was quiet. Tap the mic to continue.",
  full: "Your message is full (4,000 characters).",
  stopped: "Voice typing stopped. Tap the mic to try again.",
};
let activeNovaVoice = null;

function wireNovaVoice(input) {
  if (!input) return { stop() {}, edit() {} };
  const noop = () => {};
  const mic = document.createElement("button");
  mic.type = "button";
  mic.className = "nova-mic";
  mic.setAttribute("aria-pressed", "false");
  mic.title = "Type with your voice";
  mic.setAttribute("aria-label", mic.title);
  mic.innerHTML = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" aria-hidden="true"><rect x="9" y="2" width="6" height="13" rx="3"/><path d="M5 10v2a7 7 0 0 0 14 0v-2M12 19v3"/></svg>';
  input.after(mic);

  const row = document.createElement("div");
  row.className = "nova-dictation";
  row.hidden = true;
  row.innerHTML = `<div class="nova-dictation-head">
      <span class="nova-dictation-state" data-voice-state hidden></span>
      <div class="nova-dictation-langs" role="group" aria-label="Voice typing language">
        <button type="button" class="nova-dictation-lang" data-voice-lang="en" aria-pressed="false">English</button>
        <button type="button" class="nova-dictation-lang" data-voice-lang="fil" aria-pressed="false">Filipino</button>
      </div>
    </div>
    <p class="nova-dictation-note">Your browser may send your voice to its own speech service.</p>
    <p class="nova-dictation-msg" data-voice-msg hidden></p>`;
  const form = input.closest("form");
  if (form) form.after(row);
  else (input.parentElement || document.body).appendChild(row);
  const live = document.createElement("span");
  live.className = "nova-sr";
  live.setAttribute("role", "status");
  live.setAttribute("aria-live", "polite");
  row.after(live);
  const stateEl = row.querySelector("[data-voice-state]");
  const msgEl = row.querySelector("[data-voice-msg]");
  const langBtns = [...row.querySelectorAll("[data-voice-lang]")];

  function readLang() {
    try {
      const saved = localStorage.getItem(NOVA_VOICE_LANG_KEY);
      if (saved === "en" || saved === "fil") return saved;
    } catch (e) { /* ignore */ }
    const nav = String(navigator.language || "").toLowerCase();
    return nav.startsWith("fil") || nav.startsWith("tl") ? "fil" : "en";
  }
  let langChoice = readLang();
  let listening = false, session = null;
  let restartTimer = 0, silenceTimer = 0, quickEnds = 0;
  let base = input.value, owned = input.value, phrase = "", message = "";
  let selfInput = false, observer = null, globals = false;

  function recognitionLang() {
    if (langChoice === "fil") return "fil-PH";
    const nav = String(navigator.language || "");
    return nav.toLowerCase().startsWith("en") ? nav : "en-US";
  }
  function announce(text) { live.textContent = text; }
  function updateUI() {
    mic.classList.toggle("is-listening", listening);
    mic.setAttribute("aria-pressed", String(listening));
    const label = listening ? "Stop listening" : "Type with your voice";
    mic.title = label;
    mic.setAttribute("aria-label", label);
    stateEl.hidden = !listening;
    stateEl.textContent = listening ? "Listening…" : "";
    for (const b of langBtns) {
      const on = b.dataset.voiceLang === langChoice;
      b.setAttribute("aria-pressed", String(on));
      b.classList.toggle("is-on", on);
    }
    msgEl.hidden = !message;
    msgEl.textContent = message;
    row.hidden = !listening && !message;
  }
  function showMessage(text) {
    message = text || "";
    updateUI();
    if (text) announce(text);
  }
  function detachRec(rec) {
    try {
      rec.onresult = noop;
      rec.onerror = noop;
      rec.onend = noop;
      rec.onstart = noop;
    } catch (e) { /* ignore */ }
  }
  function dropSession(abort) {
    const s = session;
    session = null;
    if (!s) return;
    detachRec(s.rec);
    if (abort) {
      try { if (typeof s.rec.abort === "function") s.rec.abort(); } catch (e) { /* ignore */ }
    }
  }
  function inputUnavailable() {
    if (!input.isConnected || document.hidden) return true;
    for (let el = input; el && el.nodeType === 1; el = el.parentElement) {
      if (el.hidden) return true;
      let cs = null;
      try { cs = getComputedStyle(el); } catch (e) { /* ignore */ }
      if (cs && (cs.display === "none" || cs.visibility === "hidden")) return true;
    }
    return false;
  }
  function resetSilence() {
    clearTimeout(silenceTimer);
    silenceTimer = setTimeout(() => {
      silenceTimer = 0;
      if (!listening) return;
      stopListening({ silent: true });
      showMessage(NOVA_VOICE_TEXT.quiet);
    }, 30000);
  }
  function clearTimers() {
    clearTimeout(restartTimer);
    restartTimer = 0;
    clearTimeout(silenceTimer);
    silenceTimer = 0;
  }
  const onKeyDown = (e) => {
    if (e.key !== "Escape") return;
    e.preventDefault();
    e.stopPropagation();
    if (e.stopImmediatePropagation) e.stopImmediatePropagation();
    stopListening();
  };
  const onVisibility = () => {
    if (document.hidden) stopListening({ silent: true });
  };
  const onPageHide = () => stopListening({ silent: true });
  const onNavigate = () => stopListening({ silent: true });
  const checkAlive = () => {
    if (listening && inputUnavailable()) stopListening({ silent: true });
  };
  function addGlobals() {
    if (globals) return;
    globals = true;
    document.addEventListener("keydown", onKeyDown, true);
    document.addEventListener("visibilitychange", onVisibility);
    window.addEventListener("pagehide", onPageHide);
    window.addEventListener("hashchange", onNavigate);
    if (typeof MutationObserver === "function") {
      observer = new MutationObserver(checkAlive);
      try {
        observer.observe(document.body, {
          childList: true, subtree: true, attributes: true,
          attributeFilter: ["hidden", "class", "style"],
        });
      } catch (e) { observer = null; }
    }
  }
  function removeGlobals() {
    if (!globals) return;
    globals = false;
    document.removeEventListener("keydown", onKeyDown, true);
    document.removeEventListener("visibilitychange", onVisibility);
    window.removeEventListener("pagehide", onPageHide);
    window.removeEventListener("hashchange", onNavigate);
    if (observer) { observer.disconnect(); observer = null; }
  }
  function stopListening(opts) {
    const o = opts || {};
    const was = listening;
    listening = false;
    clearTimers();
    dropSession(true);
    if (activeNovaVoice === voiceApi) activeNovaVoice = null;
    base = input.value;
    owned = input.value;
    phrase = "";
    removeGlobals();
    if (o.clearMessage) message = "";
    updateUI();
    if (was && !o.silent && !o.clearMessage) announce("Stopped listening.");
  }
  function startListening() {
    if (listening) return;
    if (inputUnavailable()) return;
    const Speech = window.SpeechRecognition || window.webkitSpeechRecognition;
    if (!Speech) {
      showMessage(NOVA_VOICE_TEXT.unsupported);
      return;
    }
    if (activeNovaVoice && activeNovaVoice !== voiceApi) {
      activeNovaVoice.stop({ silent: true, clearMessage: true });
    }
    message = "";
    listening = true;
    quickEnds = 0;
    base = input.value;
    owned = input.value;
    phrase = "";
    activeNovaVoice = voiceApi;
    addGlobals();
    updateUI();
    announce("Listening. Speak now.");
    resetSilence();
    startSession();
  }
  function startSession() {
    if (!listening) return;
    if (inputUnavailable()) { stopListening({ silent: true }); return; }
    clearTimeout(restartTimer);
    restartTimer = 0;
    const Speech = window.SpeechRecognition || window.webkitSpeechRecognition;
    if (!Speech) {
      stopListening({ silent: true });
      showMessage(NOVA_VOICE_TEXT.unsupported);
      return;
    }
    base = input.value;
    owned = input.value;
    phrase = "";
    let rec;
    try { rec = new Speech(); }
    catch (e) {
      stopListening({ silent: true });
      showMessage(NOVA_VOICE_TEXT.unsupported);
      return;
    }
    const s = { rec, startAt: Date.now(), hadResult: false };
    try {
      rec.continuous = false;
      rec.interimResults = true;
      rec.maxAlternatives = 1;
      rec.lang = recognitionLang();
    } catch (e) { /* ignore */ }
    rec.onresult = (e) => { if (session === s && listening) onResult(s, e); };
    rec.onerror = (e) => { if (session === s && listening) onError(s, e); };
    rec.onend = () => { if (session === s && listening) finishSession(s, false); };
    session = s;
    try {
      rec.start();
    } catch (err) {
      if (session !== s) return;
      const code = String((err && (err.error || err.name)) || "");
      if (code === "NotAllowedError" || code === "SecurityError") failWith(NOVA_VOICE_TEXT.blocked);
      else if (code === "NotSupportedError") failWith(NOVA_VOICE_TEXT.unsupported);
      else finishSession(s, true);
    }
  }
  function scheduleRestart() {
    clearTimeout(restartTimer);
    restartTimer = setTimeout(() => {
      restartTimer = 0;
      if (!listening) return;
      if (inputUnavailable()) { stopListening({ silent: true }); return; }
      startSession();
    }, 250);
  }
  function failWith(text) {
    stopListening({ silent: true });
    showMessage(text);
  }
  function finishSession(s, abort) {
    if (session !== s) return;
    session = null;
    detachRec(s.rec);
    if (abort) {
      try { if (typeof s.rec.abort === "function") s.rec.abort(); } catch (e) { /* ignore */ }
    }
    if (!listening) return;
    const quick = !s.hadResult && (Date.now() - s.startAt) < 1000;
    if (quick) {
      quickEnds += 1;
      if (quickEnds >= 5) {
        stopListening({ silent: true });
        showMessage(NOVA_VOICE_TEXT.stopped);
        return;
      }
    } else {
      quickEnds = 0;
    }
    scheduleRestart();
  }
  function startsWithWholeWord(text, prefix) {
    const t = text.toLowerCase(), p = prefix.toLowerCase();
    if (!t.startsWith(p)) return false;
    if (t.length === p.length) return true;
    return !/[\p{L}\p{N}]/u.test(t.charAt(p.length));
  }
  function phraseFromResults(results) {
    const parts = [];
    if (!results) return "";
    for (let i = 0; i < results.length; i++) {
      const r = results[i];
      const alt = r && r[0];
      const text = String((alt && alt.transcript) || "").trim();
      if (!text) continue;
      if (parts.length && startsWithWholeWord(text, parts[parts.length - 1])) {
        parts[parts.length - 1] = text;
      } else {
        parts.push(text);
      }
    }
    return parts.join(" ");
  }
  function onResult(s, e) {
    if (session !== s || !listening) return;
    if (inputUnavailable()) { stopListening({ silent: true }); return; }
    resetSilence();
    s.hadResult = true;
    quickEnds = 0;
    const next = phraseFromResults(e.results);
    if (input.value !== owned) {
      base = input.value;
      owned = input.value;
      phrase = "";
      dropSession(true);
      scheduleRestart();
      return;
    }
    renderPhrase(next);
  }
  function onError(s, e) {
    if (session !== s) return;
    const code = String((e && e.error) || "");
    if (code === "no-speech" || code === "aborted") {
      finishSession(s, true);
      return;
    }
    if (code === "not-allowed" || code === "service-not-allowed") { failWith(NOVA_VOICE_TEXT.blocked); return; }
    if (code === "audio-capture") { failWith(NOVA_VOICE_TEXT.audio); return; }
    if (code === "network") { failWith(NOVA_VOICE_TEXT.network); return; }
    if (code === "language-not-supported") { failWith(NOVA_VOICE_TEXT.language); return; }
    failWith(NOVA_VOICE_TEXT.stopped);
  }
  function joinBase(b, t) {
    if (!t) return b;
    if (!b) return t;
    return b + (/\s$/.test(b) ? "" : " ") + t;
  }
  function writeValue(value) {
    owned = value;
    if (input.value === value) return;
    input.value = value;
    selfInput = true;
    try {
      input.dispatchEvent(new Event("input", { bubbles: true }));
    } finally {
      selfInput = false;
    }
    try { input.scrollTop = input.scrollHeight; } catch (e) { /* ignore */ }
  }
  function renderPhrase(text) {
    if (text === phrase) return;
    const joined = joinBase(base, text);
    if (joined.length > 4000) {
      writeValue(joined.slice(0, 4000));
      base = input.value;
      owned = input.value;
      phrase = "";
      stopListening({ silent: true });
      showMessage(NOVA_VOICE_TEXT.full);
      return;
    }
    phrase = text;
    writeValue(joined);
  }
  function rebase() {
    base = input.value;
    owned = input.value;
    phrase = "";
    dropSession(true);
    scheduleRestart();
  }
  function onUserInput() {
    if (selfInput || !listening) return;
    if (input.value === owned) return;
    rebase();
  }
  function externalEdit() {
    if (!listening || input.value === owned) return;
    rebase();
  }
  function setLang(next) {
    if (next !== "en" && next !== "fil") return;
    const changed = next !== langChoice;
    langChoice = next;
    try { localStorage.setItem(NOVA_VOICE_LANG_KEY, langChoice); } catch (e) { /* ignore */ }
    updateUI();
    if (changed && listening) {
      base = input.value;
      owned = input.value;
      phrase = "";
      dropSession(true);
      clearTimeout(restartTimer);
      restartTimer = 0;
      startSession();
    }
  }

  const voiceApi = { stop: stopListening, edit: externalEdit };
  mic.onclick = () => {
    if (listening) {
      message = "";
      stopListening();
      return;
    }
    message = "";
    updateUI();
    startListening();
  };
  for (const b of langBtns) b.addEventListener("click", () => setLang(b.dataset.voiceLang));
  input.addEventListener("input", onUserInput);
  updateUI();
  return voiceApi;
}

function novaProfileOptions(ai) {
  const profiles = ai.profiles?.length ? ai.profiles : [ai];
  return profiles.map(p => `<option value="${p.id || ""}" ${p.active ? "selected" : ""}>${esc(p.provider)} · ${esc(p.model)} · …${esc(p.hint)}</option>`).join("");
}
let novaAiSeq = 0;
window.NovaAi = window.NovaAi || null;
function novaUsage(u) {
  return `${u?.requests || 0} requests · ${Number(u?.tokens || 0).toLocaleString()} tokens${u?.unreported ? " (partial)" : ""}`;
}
async function refreshNovaModels() {
  const bars = $$(".nova-models");
  const seq = ++novaAiSeq;
  try {
    const ai = await api("/api/ai/key");
    if (seq !== novaAiSeq) return window.NovaAi || ai;
    window.NovaAi = ai;
    try { window.dispatchEvent(new CustomEvent("nova-ai", { detail: ai })); } catch (e) { /* ignore */ }
    const settings = document.getElementById("aiSetupPanel");
    const active = ai.profiles?.find(p => p.active);
    if (settings && active && settings.dataset.profile !== String(active.id)) {
      settings.outerHTML = aiSetupPanelHtml(ai);
      const panel = document.getElementById("aiSetupPanel");
      wireAiSetup(panel, ai, () => NV.settings(document.getElementById("main")));
    }
    for (const bar of bars) {
      if (!ai.configured) { bar.hidden = true; continue; }
      bar.hidden = false;
      bar.innerHTML = `<select aria-label="Active AI profile">${novaProfileOptions(ai)}</select>`;
      const picker = bar.querySelector("select");
      picker.disabled = (ai.profiles?.length || 0) < 2;
      picker.onchange = async () => {
        picker.disabled = true;
        try {
          await api("/api/ai/key", {method: "PUT", body: {profile_id: Number(picker.value)}});
          toast("Model switched for Nova and drafting", "ok");
        } catch (err) { toast(err.message, "bad"); }
        await refreshNovaModels();
      };
    }
    return ai;
  } catch { bars.forEach(bar => bar.hidden = true); return window.NovaAi; }
}

async function openNovaMemory() {
  const path = "/api/assistant/memory";
  try {
    const memory = await api(path);
    if (memory.workspace !== ME.workspace) return toast("Workspace changed. Reload to continue.", "bad");
    openModal("Nova memory", `
      <p class="w-hint">Only you can manage these notes in this workspace. They go to your AI provider with each chat. Keep passwords and keys out.</p>
      <p class="w-hint">In chat, say “Remember that I prefer short emails” or “Show my memories”. Removing a note leaves existing conversations intact.</p>
      <form id="novaMemoryForm">
        <div id="novaNotes"></div>
        <button type="button" class="btn sm" id="novaAddNote">＋ Add note</button>
        <div class="modal-actions"><button type="button" class="btn" id="novaCancel">Cancel</button>
          <button class="btn primary" type="submit">Save changes</button></div>
      </form>`);
    const form = $("#novaMemoryForm"), list = $("#novaNotes"), add = $("#novaAddNote");
    function addNote(value) {
      const row = document.createElement("div");
      row.className = "nova-note";
      row.innerHTML = '<textarea maxlength="300" rows="2" aria-label="Memory" required placeholder="Use short subject lines"></textarea><button type="button" class="btn sm danger">Remove</button>';
      row.querySelector("textarea").value = value;
      row.querySelector("button").onclick = () => { row.remove(); add.disabled = false; };
      list.appendChild(row);
      add.disabled = list.children.length >= 20;
      return row.querySelector("textarea");
    }
    memory.notes.forEach(addNote);
    if (!memory.notes.length) addNote("").focus();
    add.onclick = () => addNote("").focus();
    $("#novaCancel").onclick = closeModal;
    form.onsubmit = async e => {
      e.preventDefault();
      const notes = Array.from(list.querySelectorAll("textarea"), el => el.value.trim());
      e.submitter.disabled = true;
      try {
        await api(path, { method: "PUT", body: { ...memory, notes } });
        if (form.isConnected) closeModal();
        toast("Memory updated");
      } catch (err) { toast(err.message, "bad"); }
      finally { e.submitter.disabled = false; }
    };
  } catch (err) { toast(err.message, "bad"); }
}

// Render Nova text safely: escape first, then allow **bold** and line breaks.
// A compaction marker: older turns of a long chat, folded into one summary.
function novaSummaryHtml(m) {
  const n = parseInt(m.compacted, 10) || 0;
  return `<details class="nova-compact"><summary><span>`
    + (n ? `${n} earlier message${n === 1 ? "" : "s"} compacted` : "Earlier messages compacted")
    + `</span></summary><div class="nova-compact-body">${fmtNova(m.content)}</div></details>`;
}

function fmtNova(text) {
  return esc(String(text || ""))
    .replace(/\*\*(.+?)\*\*/g, "<strong>$1</strong>")
    .replace(/\n/g, "<br>");
}

// Navigation links are the only actions the browser runs itself.
function novaActLabel(a) {
  if (a.type === "find_people") return `🔎 Find people at “${a.company_name}”`;
  if (a.type === "navigate") return `→ ${a.label || a.href}`;
  return a.type;
}

// The dedicated AI page is retired — Nova lives behind the mascot (#/assistant)
// and AI setup now lives in Settings. Keep this route as a redirect so any old
// #/ai link or bookmark still lands somewhere sensible.
NV.ai = async () => { location.hash = "#/settings"; };

/* =====================================================================
   Settings — appearance (view switch) + AI setup + where other tools live
   ===================================================================== */
NV.settings = async (el) => {
  const ai = await api("/api/ai/key").catch(() => ({ configured: false, available: false }));
  const enr = await api("/api/enrich/key").catch(() => ({ configured: false, available: false, providers: ["hunter"], provider_meta: {} }));
  const enrProv = enr.provider || "hunter";
  const enrMeta = enr.provider_meta || {};
  const enrLabel = (p) => (enrMeta[p] && enrMeta[p].label) || p;
  const enrOpts = (enr.providers || ["hunter"]).map((p) =>
    `<option value="${p}"${p === enrProv ? " selected" : ""}>${esc(enrLabel(p))}</option>`).join("");
  const enrKeyUrl = (enrMeta[enrProv] && enrMeta[enrProv].key_url) || "https://hunter.io/api-keys";
  el.innerHTML = wrap(`
    ${wHead("Settings", "Manage AI models, appearance and workspace tools.")}

    ${aiSetupPanelHtml(ai)}

    <div class="w-panel">
      <div class="w-panel-head"><h2>Appearance</h2></div>
      <div class="w-panel-body">
        <label class="w-label">Theme</label>
        <div class="w-theme" id="themePick" role="group" aria-label="Theme">
          <button data-theme-set="light">Light</button>
          <button data-theme-set="dark">Dark</button>
          <button data-theme-set="system">System</button>
        </div>
        <p class="w-hint" style="margin-bottom:0">System follows your device’s appearance.</p>
        <label class="w-label" style="margin-top:16px">Moving background</label>
        <div class="w-theme" id="bgfxPick" role="group" aria-label="Moving background">
          <button type="button" data-bgfx-set="on">On</button>
          <button type="button" data-bgfx-set="off">Off</button>
        </div>
        <p class="w-hint" style="margin-bottom:0">Shown on the login page, Home and a new Nova chat, including the chat window. Saved on this device.</p>
      </div>
    </div>

    <div class="w-panel">
      <div class="w-panel-head"><h2>People enrichment</h2></div>
      <div class="w-panel-body">
        <p class="w-muted" style="margin:0 0 14px">
          Find real contacts (names, titles, verified emails) at a company using your
          own data-provider key. Suggestions always go through review before saving —
          nothing is saved or emailed automatically.</p>
        ${!enr.available ? `
          <div class="w-note warn">${wic("send")}<div>Key storage isn’t configured on this server yet.
            Ask the operator to set an encryption key (<code>OUTREACH_CRED_KEY</code>).</div></div>`
        : `
          ${enr.configured ? `<div class="w-note ok" style="margin-bottom:14px">${wic("check")}<div>Configured —
            <strong>${esc(enrLabel(enrProv))}</strong>, key ending <code>…${esc(enr.hint || "")}</code>.</div></div>` : ""}
          <div class="w-field"><label class="w-label" for="enr_provider">Provider</label>
            <select id="enr_provider">${enrOpts}</select></div>
          <div class="w-field"><label class="w-label" for="enr_key">${enr.configured ? "API key <span class=\"w-faint\">optional</span>" : "API key"}</label>
            <input type="password" id="enr_key" autocomplete="new-password" placeholder="${enr.configured ? "Leave blank to reuse this key" : "your provider API key"}">
            <p class="w-hint" id="enr_hint">Get a key from <a href="${esc(enrKeyUrl)}" target="_blank" rel="noopener noreferrer">${esc(enrLabel(enrProv))} ↗</a> — a free tier is available. Only the company domain and your key are sent; never your own details.</p></div>
          <div class="w-note warn" style="margin-bottom:14px">${wic("review")}<div>You’re responsible for a lawful basis to contact enriched people (e.g. GDPR / CAN-SPAM) and for honoring opt-outs. Suppressed addresses are never emailed.</div></div>
          <div class="w-row">
            <button class="btn primary" id="enr_save">${enr.configured ? "Save changes" : "Save key"}</button>
            ${enr.configured ? `<button class="btn danger" id="enr_remove">Remove key</button>` : ""}
          </div>`}
      </div>
    </div>

    <div class="w-panel">
      <div class="w-panel-head"><h2>More tools</h2>
        <span class="w-faint">Deliverability, safety and your team — worth setting up</span></div>
      <div class="w-panel-body">
        <div class="w-tools">
          <a class="w-tool" href="#/domain">${wic("shield", "w-tool-ic")}
            <span class="w-tool-txt"><span class="w-tool-t">Sending domain</span>
              <span class="w-tool-s">SPF, DKIM &amp; DMARC — land in the inbox, not spam</span></span>
            <span class="w-tool-go">${wic("chevron", "w-tool-arrow")}</span></a>
          <a class="w-tool" href="#/suppressions">${wic("block", "w-tool-ic")}
            <span class="w-tool-txt"><span class="w-tool-t">Suppression list</span>
              <span class="w-tool-s">Addresses &amp; domains that are never emailed</span></span>
            <span class="w-tool-go">${wic("chevron", "w-tool-arrow")}</span></a>
          <a class="w-tool" href="#/data">${wic("download", "w-tool-ic")}
            <span class="w-tool-txt"><span class="w-tool-t">Import / Export</span>
              <span class="w-tool-s">Bulk-load or export contacts &amp; companies by CSV</span></span>
            <span class="w-tool-go">${wic("chevron", "w-tool-arrow")}</span></a>
          <a class="w-tool" href="#/members">${wic("users", "w-tool-ic")}
            <span class="w-tool-txt"><span class="w-tool-t">Workspace</span>
              <span class="w-tool-s">Switch workspace, add people, your account</span></span>
            <span class="w-tool-go">${wic("chevron", "w-tool-arrow")}</span></a>
          <a class="w-tool" href="#/guide">${wic("review", "w-tool-ic")}
            <span class="w-tool-txt"><span class="w-tool-t">Guide</span>
              <span class="w-tool-s">How the workspace works, start to finish</span></span>
            <span class="w-tool-go">${wic("chevron", "w-tool-arrow")}</span></a>
        </div>
      </div>
    </div>
  `);
  $$('[data-legacy]', el).forEach((b) => b.addEventListener("click", () => {
    location.hash = b.dataset.legacy;
  }));
  // Theme picker
  const paint = () => $$("#themePick [data-theme-set]", el).forEach((b) =>
    b.classList.toggle("on", b.dataset.themeSet === window.OutreachUI.theme()));
  $$("#themePick [data-theme-set]", el).forEach((b) => b.addEventListener("click", () => {
    window.OutreachUI.setTheme(b.dataset.themeSet); paint();
  }));
  paint();
  // Moving background picker (per device)
  const paintBgfx = () => {
    const on = !!(window.BgFx && window.BgFx.enabled());
    $$("#bgfxPick [data-bgfx-set]", el).forEach((b) => {
      const current = (b.dataset.bgfxSet === "on") === on;
      b.classList.toggle("on", current);
      b.setAttribute("aria-pressed", String(current));
    });
  };
  $$("#bgfxPick [data-bgfx-set]", el).forEach((b) => b.addEventListener("click", () => {
    window.BgFx.setEnabled(b.dataset.bgfxSet === "on"); paintBgfx();
  }));
  paintBgfx();

  // AI setup (shared panel) lives here in Settings too.
  wireAiSetup(el, ai, () => NV.settings(el));

  // People enrichment provider key (BYOK)
  if ($("#enr_provider")) $("#enr_provider").addEventListener("change", (e) => {
    const m = enrMeta[e.target.value] || {};
    const h = $("#enr_hint");
    if (h && m.key_url) h.innerHTML = `Get a key from <a href="${esc(m.key_url)}" target="_blank" rel="noopener noreferrer">${esc(m.label || e.target.value)} ↗</a> — a free tier is available. Only the company domain and your key are sent; never your own details.`;
  });
  if ($("#enr_save")) $("#enr_save").addEventListener("click", async () => {
    const key = ($("#enr_key") && $("#enr_key").value.trim()) || "";
    const provider = ($("#enr_provider") && $("#enr_provider").value) || "hunter";
    if (!key && !enr.configured) return toast("Enter your API key", "bad");
    try {
      await api("/api/enrich/key", { method: "PUT", body: { api_key: key || undefined, provider } });
      toast("Enrichment provider saved", "ok"); NV.settings(el);
    } catch (e) { toast(e.message, "bad"); }
  });
  if ($("#enr_remove")) $("#enr_remove").addEventListener("click", async () => {
    if (!(await confirmDialog("Remove your saved enrichment key? Enrichment falls back to reading company websites only.",
      { title: "Remove enrichment key", confirmLabel: "Remove", danger: true }))) return;
    try {
      await api("/api/enrich/key", { method: "DELETE" });
      toast("Enrichment key removed", "ok"); NV.settings(el);
    } catch (e) { toast(e.message, "bad"); }
  });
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

        <div class="w-subhead">Mail server settings</div>
        <p class="w-hint" style="margin:0 0 12px">Prefilled for Gmail / Google Workspace. Change these only if your provider differs.</p>
        <div class="w-server-fields">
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
        </div>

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
    <div class="w-sec">
      <div class="w-subhead" style="margin-bottom:4px">Connect another mailbox</div>
      ${mbConnectForm()}
    </div>`;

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
  if (s === "completed") return '<span class="w-status completed">Completed</span>';
  return '<span class="w-status neutral">Draft</span>';
}

// Follow-ups still to come. Their drafts appear in Review on the due date.
function followupCount(n) { return `${n} follow-up${n === 1 ? "" : "s"}`; }
function followupWhen(at, status) {
  if (status !== "active") return "on hold";
  return !at ? "to come" : new Date(at) <= new Date() ? "due now" : "due " + fmtDate(at);
}

// The later emails one approval covers, with their exact words.
function followupPreview(list) {
  return list.map((f) => `<div class="w-email w-fu"><div class="hdr"><span class="k">Follow-up ${f.step - 1}</span>
      <span class="v">${f.wait_days ? `${f.wait_days} day${f.wait_days === 1 ? "" : "s"} after the email before it` : "Right after the email before it"}, if there is no reply</span></div>
    <div class="hdr"><span class="k">Subject</span><span class="v">${esc(f.subject)}</span></div>
    <div class="msgbody">${esc(f.body)}</div></div>`).join("");
}
// Approves exactly the follow-ups shown. Any that changed since wait in Review instead.
async function approveFollowups(cid, list) {
  let approved = 0, changed = 0;
  for (let i = 0; i < list.length; i += 500) {
    const r = await api(`/api/campaigns/${cid}/followups/approve`, { timeout: 60000, body: {
      items: list.slice(i, i + 500).map(({ contact_id, step, recipient, key }) => ({ contact_id, step, recipient, key })) } });
    approved += r.approved; changed += r.changed;
  }
  return { approved, changed };
}
const NO_REPLIES_SEEN = `<strong>Outreach can’t see replies yet.</strong> Until you <a href="#/domain">turn on replies</a> or <a href="#/mailbox">connect an inbox</a>, someone who answers can still get the follow-up. If they do answer, open the campaign and press <strong>They replied</strong>.`;

// Compact per-campaign outcome chips for the list view. Shows what has
// actually happened to this campaign's messages — sent / replied / bounced /
// still needing review — skipping buckets that are zero. Failing emails are
// approved ones too, so they are taken out of "queued".
function campaignOutcome(stats, camp) {
  const s = stats || {};
  const parts = [];
  const add = (n, cls, lbl) => { if (n) parts.push(`<span class="w-status ${cls}">${n} ${lbl}</span>`); };
  add(s.sent || 0, "sent", LIVE ? "sent" : "sent (sim)");
  add(s.replied || 0, "replied", "replied");
  add(s.bounced || 0, "bounced", "bounced");
  add((s.pending_approval || 0), "review", "to review");
  add(s.failed || 0, "bounced", "failed");
  add(s.retrying || 0, "warn", "retrying");
  add(s.unconfirmed || 0, "warn", "not confirmed");
  add((s.scheduled || 0) + (s.approved || 0) - (s.failed || 0) - (s.retrying || 0) - (s.unconfirmed || 0), "scheduled", "queued");
  const f = camp && camp.followups;
  if (f && f.count && camp.status !== "completed")
    parts.push(`<span class="w-status scheduled">${followupCount(f.count)} ${esc(followupWhen(f.next_at, camp.status))}</span>`);
  return parts.length ? `<div class="w-chips">${parts.join("")}</div>` : `<span class="w-faint">—</span>`;
}

// Campaigns whose emails aren't going out: [campaign, what to tell the member].
function campaignProblems(camps) {
  return camps.flatMap((c) => {
    const s = c.stats || {}, waiting = (s.approved || 0) + (s.scheduled || 0);
    if (c.status === "active" && c.send_problem && waiting)
      return [[c, `${waiting} email${waiting === 1 ? " is" : "s are"} waiting. ${c.send_problem}`]];
    if (s.failed) return [[c, `${s.failed} email${s.failed === 1 ? "" : "s"} failed to send.`]];
    if (s.unconfirmed) return [[c, `${s.unconfirmed} email${s.unconfirmed === 1 ? "" : "s"} may or may not have been sent. Please check.`]];
    return [];
  });
}
function paintCampaignAlerts(camps) {
  const n = campaignProblems(camps).length, badge = $("#nvCampaignAlerts");
  if (!badge) return;
  badge.hidden = !n; badge.textContent = n;
  badge.title = `${n} campaign${n === 1 ? " has" : "s have"} emails that aren’t sending`;
}
async function refreshCampaignAlerts() {
  try { paintCampaignAlerts((await api("/api/campaigns")).campaigns || []); } catch { /* next visit */ }
}

NV.campaigns = async (el) => {
  const [cR, sndR] = await Promise.all([
    api("/api/campaigns"),       // must fail loudly: "no campaigns" would look like lost data
    api("/api/senders").catch(() => ({ senders: [], domains: [] })),
  ]);
  const camps = cR.campaigns || [];
  const senders = sndR.senders || [];
  const domains = sndR.domains || [];
  paintCampaignAlerts(camps);

  const head = `<div class="w-row"><div class="w-grow">${wHead("Campaigns", "Each campaign turns contacts into drafts you review before anything sends.")}</div>
    <button class="btn primary" id="cNew">New campaign</button></div>`;

  let body;
  if (!camps.length) {
    body = `<div class="w-panel">${emptyState("send", "No campaigns yet",
      "Create a campaign, then generate email drafts for your contacts. You review and approve every message — nothing sends on its own.",
      '<button class="btn primary" id="cNew2">Create your first campaign</button>')}</div>`;
  } else {
    const rows = camps.map((c) => `
      <tr data-href="#/campaign/${c.id}">
        <td><span class="w-li-main">${esc(c.name)}</span>
          <div class="w-li-sub">${esc(c.from_email || "no sender set")}</div></td>
        <td>${campaignStatusPill(c.status)}</td>
        <td>${c.message_count || 0}</td>
        <td>${campaignOutcome(c.stats, c)}</td>
        <td class="w-date" title="${esc(fmtDate(c.created_at, true))}">${esc(fmtDate(c.created_at))}</td>
        <td style="text-align:right;color:var(--w-accent)">${(c.message_count || 0) === 0 ? "Create drafts →" : "Open →"}</td>
      </tr>`).join("");
    body = `<div class="w-panel w-panel-body flush"><table class="w-table">
      <thead><tr><th>Campaign</th><th>Status</th><th>Drafts</th><th>Outcome</th><th class="w-date">Created</th><th></th></tr></thead>
      <tbody>${rows}</tbody></table></div>
      <div class="w-pager" id="campPager" hidden></div>`;
  }

  el.innerHTML = wrap(head + body);
  wireRowLinks(el);
  pageTableRows(el.querySelector("tbody"), 25, $("#campPager"));
  const open = () => openNewCampaign(senders, domains);
  if ($("#cNew")) $("#cNew").addEventListener("click", open);
  if ($("#cNew2")) $("#cNew2").addEventListener("click", open);
};

/* ---- shared From-address picker -------------------------------------------
   A dropdown of the member's ready-to-send addresses (verified mailboxes +
   connected/verified sending-domain defaults) from /api/senders, with a
   "Custom address…" escape hatch. The current value stays selectable even if
   it isn't one of the known senders. Each dialog has at most one of these, so
   the fixed ids (sndSelect / sndEmail) are safe. */
function senderFieldHtml(senders, selEmail, nameInputId) {
  if (!(senders || []).length) {
    return `<div class="w-field"><label class="w-label">From email</label>
        <input type="email" id="sndEmail" value="${esc(selEmail || "")}" placeholder="you@yourdomain.com"></div>
      <p class="w-hint">No verified sender yet — connect <a href="#/domain">a sending domain</a> or <a href="#/mailbox">a mailbox</a> to send. Until then, approved emails wait.</p>`;
  }
  const e = (selEmail || "").toLowerCase();
  const known = senders.some((s) => (s.email || "").toLowerCase() === e);
  const cur = (selEmail && !known)
    ? `<option value="${esc(selEmail)}" selected>${esc(selEmail)} (current)</option>` : "";
  const opts = senders.map((s) => {
    const via = s.via === "mailbox" ? "verified mailbox" : "sending domain";
    const sel = (s.email || "").toLowerCase() === e ? "selected" : "";
    return `<option value="${esc(s.email)}" ${sel}>${s.name ? esc(s.name) + " · " : ""}${esc(s.email)} — ${via}</option>`;
  }).join("");
  return `<div class="w-field"><label class="w-label">From address</label>
      <select id="sndSelect">${cur}${opts}<option value="__custom__">Custom address…</option></select>
      <input type="email" id="sndEmail" value="${esc(selEmail || "")}" placeholder="you@yourdomain.com" style="margin-top:8px" hidden></div>
    <p class="w-hint">Pick a verified address so sends go out for real. <a href="#/domain">Manage senders</a></p>`;
}
function wireSenderField(senders, nameInputId) {
  const sel = $("#sndSelect"), em = $("#sndEmail");
  if (!sel || !em) return;
  const byEmail = {};
  (senders || []).forEach((s) => { byEmail[(s.email || "").toLowerCase()] = s; });
  const sync = () => {
    const custom = sel.value === "__custom__";
    em.hidden = !custom;
    if (custom) { em.focus(); return; }
    em.value = sel.value;
    const s = byEmail[sel.value.toLowerCase()];   // auto-fill a blank From name
    const nameEl = nameInputId && $("#" + nameInputId);
    if (s && s.name && nameEl && !nameEl.value.trim()) nameEl.value = s.name;
  };
  sel.addEventListener("change", sync);
  if (sel.value !== "__custom__") em.value = sel.value;
}
function senderEmailValue() {
  const sel = $("#sndSelect"), em = $("#sndEmail");
  if (sel && sel.value && sel.value !== "__custom__") return sel.value.trim();
  return em ? em.value.trim() : "";
}
// Is a campaign's From address actually able to put mail ON THE WIRE? That
// needs a real transport: a verified mailbox (SMTP), or a sending domain
// CONNECTED to an email provider (Resend/Postmark) the provider has verified.
// A domain that is only DNS-verified proves ownership but has no transport, so
// the worker can only simulate from it — this must NOT read as ready.
function fromReady(senders, domains, fromEmail) {
  const e = (fromEmail || "").trim().toLowerCase();
  if (!e) return false;
  // A verified mailbox sender can always send over SMTP.
  if ((senders || []).some((s) =>
        (s.email || "").toLowerCase() === e && s.via === "mailbox")) return true;
  const dom = e.split("@")[1] || "";
  return (domains || []).some((d) =>
    (d.domain || "").toLowerCase() === dom && d.connected && d.provider_verified);
}
// DNS-verified (ownership proven) but no email provider connected yet: the
// From looks legitimate but has no way to actually send — worker simulates.
function fromNeedsProvider(domains, fromEmail) {
  const dom = ((fromEmail || "").trim().toLowerCase().split("@")[1]) || "";
  return (domains || []).some((d) =>
    (d.domain || "").toLowerCase() === dom && d.verified &&
    !(d.connected && d.provider_verified));
}
// Plain-language description of where a ready From address actually sends from,
// e.g. "verified mailbox" or "sending domain aiyige.online".
function fromVia(senders, domains, fromEmail) {
  const e = (fromEmail || "").trim().toLowerCase();
  const s = (senders || []).find((x) => (x.email || "").toLowerCase() === e);
  if (s && s.via === "mailbox") return "verified mailbox";
  const dom = e.split("@")[1] || "";
  const d = (domains || []).find((x) =>
    (x.domain || "").toLowerCase() === dom && (x.verified || x.connected));
  if (d) return `sending domain ${esc(d.domain)}`;
  if (s && s.via === "domain") return `sending domain ${esc(dom)}`;
  return dom ? `sending domain ${esc(dom)}` : "";
}
function senderBanner(c, senders, domains) {
  if (!c.from_email) {
    return `<div class="w-note bad w-note-cta" style="margin-bottom:18px">${wic("send")}
      <div><strong>No From address set.</strong> You can draft now. Choose a sender before sending.</div>
      <button class="btn sm" id="cgSetFrom">Set sender</button></div>`;
  }
  if (!fromReady(senders, domains, c.from_email)) {
    // Special-case the most confusing state: domain ownership is verified, but
    // no email provider is connected, so the worker can only simulate.
    if (fromNeedsProvider(domains, c.from_email)) {
      const dom = (c.from_email.split("@")[1] || "");
      return `<div class="w-note warn w-note-cta" style="margin-bottom:18px">${wic("send")}
        <div><strong>Not actually sending yet.</strong> <code>${esc(c.from_email)}</code> — <strong>${esc(dom)}</strong> is DNS-verified but has no email provider connected, so nothing can send from it. Connect a provider (Resend/Postmark) to start sending.</div>
        <a class="btn sm" href="#/domain">Connect provider</a></div>`;
    }
    return `<div class="w-note warn w-note-cta" style="margin-bottom:18px">${wic("send")}
      <div><strong>This From address can’t send yet.</strong> <code>${esc(c.from_email)}</code> You can create drafts. Choose a verified address before sending.</div>
      <button class="btn sm" id="cgSetFrom">Change</button></div>`;
  }
  // Ready to send — show the sending identity plainly so it's visible at a
  // glance without opening Edit.
  const via = fromVia(senders, domains, c.from_email);
  return `<div class="w-note ok w-note-cta" style="margin-bottom:18px">${wic("send")}
      <div><strong>Sends from</strong> ${esc(c.from_name ? c.from_name + " · " : "")}<code>${esc(c.from_email)}</code>${via ? ` <span class="w-faint">via ${via}</span>` : ""}</div>
      <button class="btn sm" id="cgSetFrom">Change</button></div>`;
}

// ---------------------------------------------------------------------------
// Scheduling controls (timezone + quiet hours), shared by the New/Edit campaign
// dialogs. Quiet hours are judged in the campaign's OWN zone on the server, so
// a new campaign defaults to the member's browser zone — never UTC. The old
// UTC default was a trap: at local noon in, say, Asia/Manila the server read
// 04:00 UTC, inside the 20:00–08:00 quiet window, and silently held every send.
function browserZone() {
  try { return Intl.DateTimeFormat().resolvedOptions().timeZone || "UTC"; }
  catch (_) { return "UTC"; }
}
function tzOptions(selected) {
  let zones = [];
  try { zones = Intl.supportedValuesOf("timeZone"); } catch (_) { zones = []; }
  if (!zones.length) {
    zones = ["UTC", "America/New_York", "America/Chicago", "America/Denver",
      "America/Los_Angeles", "Europe/London", "Europe/Paris", "Europe/Berlin",
      "Asia/Kolkata", "Asia/Singapore", "Asia/Manila", "Asia/Tokyo", "Australia/Sydney"];
  }
  if (!zones.includes("UTC")) zones.unshift("UTC");
  const sel = selected || "UTC";
  if (!zones.includes(sel)) zones.unshift(sel);     // preserve a stored odd value
  return zones.map((z) =>
    `<option value="${esc(z)}" ${z === sel ? "selected" : ""}>${esc(z)}</option>`).join("");
}
// "20:30" -> "8:30 PM". Times are stored in 24-hour form and shown like this.
function clock12(v) {
  const m = /^([01]?\d|2[0-3]):([0-5]\d)$/.exec(v || "");
  return m ? `${(+m[1] + 11) % 12 + 1}:${m[2]} ${+m[1] < 12 ? "AM" : "PM"}` : String(v || "");
}
function quietOptions(selected) {
  const opts = ['<option value="">— none —</option>'];
  for (let h = 0; h < 24; h++) {
    const v = String(h).padStart(2, "0") + ":00";
    opts.push(`<option value="${v}" ${selected === v ? "selected" : ""}>${clock12(v)} (${v})</option>`);
  }
  if (selected && !/^\d{2}:00$/.test(selected)) {   // keep a non-hourly stored value
    opts.push(`<option value="${esc(selected)}" selected>${esc(clock12(selected))} (${esc(selected)})</option>`);
  }
  return opts.join("");
}
// `c` is the existing campaign when editing, or null for a new one (which then
// defaults to the browser zone and a sensible 8pm–8am quiet window). Ids are
// prefixed so both dialogs can mount the block without colliding.
function scheduleFieldsHtml(pfx, c) {
  const qs = c ? (c.quiet_start || "") : "20:00";
  const qe = c ? (c.quiet_end || "") : "08:00";
  const tz = (c && c.timezone) || browserZone();
  const here = browserZone();
  // "Auto-detect, but changeable": the select is pre-filled (detected zone for
  // a new campaign, stored zone when editing) and a one-click chip applies the
  // detected device zone whenever it differs — so correcting a UTC campaign is
  // one tap, not a scroll through the whole IANA list.
  const detectBtn = here && here !== tz
    ? `<button type="button" class="btn sm" id="${pfx}_tzhere" style="margin-left:8px">Use my timezone (${esc(here)})</button>`
    : "";
  return `
    <div class="w-field"><label class="w-label">Timezone</label>
      <div class="w-row" style="gap:0"><select id="${pfx}_tz">${tzOptions(tz)}</select>${detectBtn}</div>
      <div class="w-hint">Auto-detected from your device; change it if you want. Quiet hours below are judged in this zone, so if it's wrong, daytime sends can be held as if it were the middle of the night.</div></div>
    <div class="w-field" style="display:grid;grid-template-columns:1fr 1fr;gap:0 12px;margin:0">
      <div><label class="w-label">Quiet from</label><select id="${pfx}_qs">${quietOptions(qs)}</select></div>
      <div><label class="w-label">Quiet until</label><select id="${pfx}_qe">${quietOptions(qe)}</select></div>
    </div>`;
}
// Wire the "Use my timezone" chip (call once after the dialog mounts). Sets the
// select to the detected device zone; if that zone isn't already an <option>
// (rare), add it first so the selection sticks.
function wireScheduleFields(pfx) {
  const btn = $(`#${pfx}_tzhere`), sel = $(`#${pfx}_tz`);
  if (!btn || !sel) return;
  btn.addEventListener("click", () => {
    const here = browserZone();
    if (![...sel.options].some((o) => o.value === here)) {
      sel.insertBefore(new Option(here, here), sel.firstChild);
    }
    sel.value = here;
    btn.style.display = "none";
  });
}
// Read the scheduling fields back into an API body fragment. A quiet window
// needs BOTH bounds, so: both set -> send them; both "— none —" -> send
// 00:00/00:00 (which the scheduler reads as "never quiet"); exactly one set is
// ambiguous, so leave quiet hours unchanged. We never send an empty string —
// the server would store it and the scheduler's HH:MM parse would then crash.
function scheduleFieldsBody(pfx) {
  const out = {};
  const tz = $(`#${pfx}_tz`) && $(`#${pfx}_tz`).value.trim();
  if (tz) out.timezone = tz;
  const qs = ($(`#${pfx}_qs`) && $(`#${pfx}_qs`).value.trim()) || "";
  const qe = ($(`#${pfx}_qe`) && $(`#${pfx}_qe`).value.trim()) || "";
  if (qs && qe) { out.quiet_start = qs; out.quiet_end = qe; }
  else if (!qs && !qe) { out.quiet_start = "00:00"; out.quiet_end = "00:00"; }
  return out;
}
// Always-visible line on the campaign page summarising the schedule that
// governs sending — this is where the "held for quiet hours" trap becomes
// obvious. When the campaign's zone differs from the viewer's device, it flags
// it with a shortcut into Edit, because a UTC campaign viewed from Manila is
// exactly how daytime sends end up silently held.
function scheduleSummary(c) {
  const tz = c.timezone || "UTC";
  const qs = c.quiet_start || "", qe = c.quiet_end || "";
  const quiet = (qs && qe && qs !== qe) ? `Quiet hours ${esc(clock12(qs))} – ${esc(clock12(qe))}` : "No quiet hours";
  const here = browserZone();
  const mismatch = tz !== here
    ? ` · <span class="w-warn">your device is ${esc(here)} — <a id="cgTzFix" href="#">fix timezone</a></span>` : "";
  return `<div class="w-hint" style="margin:-4px 0 14px">Schedule: ${quiet} · timezone <strong>${esc(tz)}</strong>${mismatch}</div>`;
}

function openNewCampaign(senders, domains) {
  const first = (senders || [])[0];
  // Prefer a ready sender; otherwise default onto the member's own verified /
  // connected SENDING DOMAIN — never their personal login address (that can't
  // send and only confuses "it'll go from my personal email?"). Fall back to
  // blank so the "set a sender" guidance shows instead of a bad default.
  const dom = (domains || []).find((d) => d.verified || d.connected);
  const fromEmail = first ? first.email
    : (dom ? (dom.default_from || `hello@${dom.domain}`) : "");
  const fromName = (first && first.name) || (ME && ME.display_name) || "";
  openModal("New campaign", `
    <div class="w-field"><label class="w-label">Campaign name</label>
      <input type="text" id="nc_name" placeholder="e.g. Q1 outreach to agencies"></div>
    <div class="w-field"><label class="w-label">From name</label>
      <input type="text" id="nc_fromname" value="${esc(fromName)}"></div>
    ${senderFieldHtml(senders, fromEmail, "nc_fromname")}
    ${scheduleFieldsHtml("nc", null)}
    <div class="modal-actions"><button class="btn" id="nc_cancel">Cancel</button>
      <button class="btn primary" id="nc_create">Create campaign</button></div>`);
  wireSenderField(senders, "nc_fromname");
  wireScheduleFields("nc");
  $("#nc_cancel").addEventListener("click", closeModal);
  $("#nc_create").addEventListener("click", async () => {
    const name = $("#nc_name").value.trim();
    if (!name) return toast("Name your campaign", "bad");
    try {
      const r = await api("/api/campaigns", { body: {
        name, from_name: $("#nc_fromname").value.trim(), from_email: senderEmailValue(),
        ...scheduleFieldsBody("nc") } });
      closeModal();
      location.hash = `#/campaign/${r.id}`;
    } catch (e) { toast(e.message, "bad"); }
  });
}

const PEOPLE_FALLBACK_VARS = [
  { name: "first_name", label: "First name", builtin: true, filled: 0 },
  { name: "last_name", label: "Last name", builtin: true, filled: 0 },
  { name: "company", label: "Company", builtin: true, filled: 0 },
  { name: "sender_name", label: "Your name", builtin: true, filled: 0 },
  { name: "email", label: "Email", builtin: true, filled: 0 },
  { name: "title", label: "Job title", builtin: true, filled: 0 },
];

NV.campaign = async (el, id) => {
  id = parseInt(id, 10);
  if (!id) { location.hash = "#/campaigns"; return; }
  const [c, fuR, msgsR, listsR, sndR, peopleR] = await Promise.all([
    api(`/api/campaigns/${id}`).catch(() => null),
    api(`/api/campaigns/${id}/followups`).catch(() => ({ items: [], replies_seen: true })),
    api(`/api/messages?campaign_id=${id}`),
    api("/api/lists").catch(() => ({ lists: [] })),
    api("/api/senders").catch(() => ({ senders: [], domains: [] })),
    api(`/api/campaigns/${id}/people`).catch(() => null),
  ]);
  const lists = listsR.lists || [];
  const senders = sndR.senders || [], domains = sndR.domains || [];
  if (!c) { el.innerHTML = wrap(`<div class="w-note bad">${wic("send")}<div>Campaign not found.</div></div>`); return; }
  const msgs = msgsR.messages || [];
  let pplData = (peopleR && Array.isArray(peopleR.people)) ? peopleR : null;
  let ownPeople = pplData ? !!pplData.own_people : !!c.own_people;
  let peopleCount = 0;
  let peopleList = [];
  const by = (s) => msgs.filter((m) => m.status === s).length;
  const pending = by("pending_approval");
  const sent = by("sent"), replied = by("replied"), bounced = by("bounced");
  const scheduled = by("scheduled"), approved = by("approved");
  const total = msgs.length;
  const removed = c.removed || [];

  const stepState = total === 0 ? 0 : (pending > 0 || approved > 0 ? 1 : 2);
  const step = (i, label) => {
    const cls = i < stepState ? "done" : (i === stepState ? "on" : "todo");
    const num = i < stepState ? "✓" : (i + 1);
    return `<div class="w-step ${cls}"><span class="num">${num}</span><span class="lbl">${esc(label)}</span></div>`;
  };

  const aiToggle = AI_DRAFTING
    ? `<label class="w-row" style="gap:7px;margin:0 0 12px;font-size:13px"><input type="checkbox" class="w-ck" id="cgAi" checked> Write first drafts with AI</label>`
    : "";

  // Audience: everyone, or just one contact list / folder. When the campaign
  // has its own people, they are the default audience; "all" widens it.
  const audienceHtml = () => {
    if (ownPeople) {
      return `<div class="w-field" style="max-width:360px"><label class="w-label" for="cgAudience">Audience</label>
        <select id="cgAudience">
          <option value="">People in this campaign (${peopleCount})</option>
          ${lists.map((l) => `<option value="${esc(String(l.id))}">List: ${esc(l.name)} (${esc(String(l.member_count))})</option>`).join("")}
          <option value="all">All eligible contacts</option>
        </select>
        <div class="w-hint" style="margin-top:6px">Drafts go to the people in this campaign unless you pick a list or all eligible contacts. <a href="#/contacts">Manage lists</a></div></div>`;
    }
    if (lists.length) {
      return `<div class="w-field" style="max-width:360px"><label class="w-label" for="cgAudience">Audience</label>
        <select id="cgAudience">
          <option value="">All eligible contacts</option>
          ${lists.map((l) => `<option value="${esc(String(l.id))}">List: ${esc(l.name)} (${esc(String(l.member_count))})</option>`).join("")}
        </select>
        <div class="w-hint" style="margin-top:6px">Pick a list to draft only for those contacts. <a href="#/contacts">Manage lists</a></div></div>`;
    }
    return `<div class="w-hint" style="margin:0 0 12px">Tip: group people into a list in <a href="#/contacts">Contacts</a> to target just that folder.</div>`;
  };

  // People in this campaign — one row per contact who has a draft, with their
  // furthest-along status. Multi-step contacts show a step count.
  const msgChip = (s) => {
    const map = {
      pending_approval: ["review", "Needs review"], approved: ["neutral", "Approved"],
      scheduled: ["scheduled", "Scheduled"], sent: ["sent", LIVE ? "Sent" : "Sent (sim)"],
      replied: ["replied", "Replied"], bounced: ["bounced", "Bounced"],
    };
    const [cls, lbl] = map[s] || ["neutral", s || "—"];
    return `<span class="w-status ${cls}">${esc(lbl)}</span>`;
  };
  // An approved email that isn't going out says so, with the reason.
  const ISSUE = { failed: ["bounced", "Failed to send"], retrying: ["warn", "Failed, will retry"],
    blocked: ["bounced", "Won’t send"], unconfirmed: ["warn", "Not confirmed"] };
  const issueCell = (list) => {
    const m = list.find((x) => x.issue);
    if (!m) {
      // Approved and fine, just not sent yet: say what it is waiting for.
      const w = list.find((x) => x.waiting);
      return w ? `<span class="w-status scheduled">${w.waiting.reason === "scheduled" ? "Scheduled"
        : w.waiting.reason === "inactive" ? "Approved" : "Waiting"}</span><div class="w-why">${esc(w.waiting.text)}</div>` : "";
    }
    const [cls, label] = ISSUE[m.issue.state];
    return `<span class="w-status ${cls}">${label}</span><div class="w-why">${esc(m.issue.text)}</div>`;
  };
  // Who gets another email, and when: {contact_id: {step, due_at}}.
  const owed = c.status === "completed" ? {} : c.followups || {};
  // Later emails for people whose first one is already approved or sent. The
  // others are approved together with their first email, in Review.
  const plan = c.status === "completed" ? [] : fuR.items.filter((f) => !f.waiting_review);
  const planOk = plan.filter((f) => f.approved), planAsk = plan.filter((f) => !f.approved);
  const owedDates = Object.values(owed).map((f) => f.due_at).filter(Boolean).sort();
  const owedCount = Object.keys(owed).length;
  const owedCell = (k) => owed[k]
    ? `<div class="w-why">Follow-up ${owed[k].step - 1} ${esc(followupWhen(owed[k].due_at, c.status))}, ${
      plan.some((f) => f.contact_id === +k && f.step === owed[k].step && f.approved) ? "approved" : "needs approval"}</div>` : "";
  const owedText = !owedCount ? "" : ` <strong>${followupCount(owedCount)}</strong> still to come${
    c.status !== "active" ? ", on hold until you activate the campaign."
      : !owedDates.length ? "."
      : new Date(owedDates[0]) <= new Date() ? ". The next one is due now."
      : `. The next one is due ${esc(fmtDate(owedDates[0], true))}.`}`;
  const followups = !plan.length ? "" : `
    <div class="w-panel" id="cgFollow"><div class="w-panel-body w-actbar">
      <div class="w-grow"><div class="w-li-main">${planAsk.length
        ? `${followupCount(planAsk.length)} need${planAsk.length === 1 ? "s" : ""} your approval` : "Follow-ups are approved"}</div>
        <div class="w-li-sub">${planOk.length ? `<strong>${planOk.length}</strong> approved. ${planOk.length === 1 ? "It sends" : "They send"} automatically when due, while the campaign is active, unless the person replies, bounces or unsubscribes. ` : ""}${
          planAsk.length ? "Approve them now and they send automatically when due. Otherwise each one waits in Review." : ""}</div>
        ${fuR.replies_seen ? "" : `<div class="w-li-sub w-fu-warn">${NO_REPLIES_SEEN}</div>`}</div>
      ${planOk.length ? '<button class="btn sm" id="cgFuUndo">Undo approval</button>' : ""}
      ${planAsk.length ? '<button class="btn primary" id="cgFuApprove">Review follow-ups</button>' : ""}
    </div></div>`;
  const RANK = { replied: 6, bounced: 5, sent: 4, scheduled: 3, approved: 2, pending_approval: 1 };
  const byContact = {};
  msgs.filter((m) => !removed.some((p) => p.contact_id === m.contact_id))
    .forEach((m) => { (byContact[m.contact_id] = byContact[m.contact_id] || []).push(m); });

  // People in this campaign = everyone returned by /people (including people
  // without a draft) plus any contact that only appears in messages.
  const derivePeople = (data) => {
    const map = new Map();
    const removedIds = new Set(removed.map((p) => Number(p.contact_id)));
    const src = data && Array.isArray(data.people) ? data.people : [];
    src.forEach((p) => {
      if (!p || p.contact_id == null) return;
      const cid = Number(p.contact_id);
      if (removedIds.has(cid)) return;
      map.set(cid, {
        contact_id: cid,
        first_name: p.first_name || "", last_name: p.last_name || "",
        email: p.email || "", email_status: p.email_status || "",
        company_name: p.company_name || "", added_at: p.added_at ?? null,
        drafted: !!p.drafted,
      });
    });
    Object.keys(byContact).forEach((k) => {
      const cid = Number(k);
      if (map.has(cid)) return;
      const list = byContact[k];
      const lead = list.slice().sort((a, b) => (a.step_number || 0) - (b.step_number || 0))[0];
      map.set(cid, {
        contact_id: cid,
        first_name: lead.first_name || "", last_name: lead.last_name || "",
        email: lead.email || "", email_status: lead.email_status || "",
        company_name: lead.company_name || "", added_at: null, drafted: true,
      });
    });
    return [...map.values()];
  };
  peopleList = derivePeople(pplData);
  peopleCount = peopleList.length;
  const personById = (cid) => peopleList.find((p) => p.contact_id === Number(cid))
    || msgs.find((m) => m.contact_id === Number(cid)) || {};

  const removePerson = async (contactId) => {
    const who = personById(contactId);
    const whoText = `${who.first_name || ""} ${who.last_name || ""}`.trim() || who.email || "this person";
    if (!(await confirmDialog(`Remove ${whoText} from “${c.name}”? They won’t get any more emails from this campaign. They stay in your contacts, and you can add them back.`,
      { title: "Remove from campaign", confirmLabel: "Remove" }))) return;
    try {
      await api(`/api/campaigns/${id}/people/${contactId}`, { method: "DELETE" });
      closeModal(); toast(`${whoText} removed from this campaign`, "ok");
      refreshReviewBadge(); navigate();
    } catch (e) { toast(e.message, "bad"); }
  };

  const peopleInnerHtml = () => {
    const items = peopleList.map((p, idx) => {
      const k = p.contact_id;
      const list = byContact[k] || [];
      const lead = list.slice().sort((a, b) => (a.step_number || 0) - (b.step_number || 0))[0];
      const best = lead ? list.slice().sort((a, b) => (RANK[b.status] || 0) - (RANK[a.status] || 0))[0] : null;
      const name = `${p.first_name || ""} ${p.last_name || ""}`.trim() || p.email || "(no name)";
      const steps = list.length > 1 ? `<span class="w-faint"> · ${list.length} steps</span>` : "";
      const statusHtml = list.length
        ? (issueCell(list) || msgChip(best.status))
        : `<span class="w-status neutral">No draft yet</span>`;
      let actions = "";
      if (list.length) {
        const sentMsgs = list.filter((x) => x.status === "sent")
          .sort((a, b) => (b.step_number || 0) - (a.step_number || 0));
        const failedIds = list.filter((x) => x.issue?.state === "failed").map((x) => x.id).join();
        const reapprove = list.filter((x) => x.issue?.reapprove).slice(0, 1);
        const unconfirmed = list.filter((x) => x.issue?.state === "unconfirmed").slice(0, 1);
        if (owed[k] && !fuR.replies_seen && sentMsgs.length)
          actions += `<button class="btn sm" data-replied="${sentMsgs[0].id}">They replied</button> `;
        if (failedIds)
          actions += `<button class="btn sm" data-retry="${failedIds}">Retry</button> `;
        if (reapprove.length)
          actions += reapprove.map((x) => `<button class="btn sm" data-reapprove="${x.id}">Approve again</button> `).join("");
        if (unconfirmed.length)
          actions += unconfirmed.map((x) => `<button class="btn sm" data-was-sent="${x.id}">It was sent</button> <button class="btn sm" data-send-again="${x.id}">Send again</button> `).join("");
      }
      actions += `<button class="btn sm" data-edit-contact="${p.contact_id}">Edit</button> <button class="btn sm" data-remove-person="${p.contact_id}">Remove</button>`;
      return {
        stuck: list.some((m) => m.issue) ? 0 : 1,
        idx,
        html: `<tr data-contact-id="${p.contact_id}"><td><div class="ct-name">${avatarFor(p)}<span class="w-li-main">${esc(name)}</span>${steps}</div></td>
          <td>${esc(p.company_name || "—")}</td>
          <td>${esc(p.email || "—")} ${p.email ? emailChip(p.email_status) : ""}</td>
          <td>${statusHtml}${owedCell(p.contact_id)}</td>
          <td class="w-cell-actions">${actions}</td></tr>`,
      };
    });
    // People whose email isn't going out come first; everything else keeps order.
    items.sort((a, b) => a.stuck - b.stuck || a.idx - b.idx);
    const head = `<div class="w-sec-head"><h2>People in this campaign <span class="w-faint">· ${peopleCount}</span></h2>
      <button type="button" class="btn primary sm" id="cgAddPeople">Add people</button></div>`;
    if (!items.length) {
      return head + `<div class="w-panel"><div class="w-empty" id="cgPeopleEmpty">
        <h3>No one is in this campaign yet.</h3>
        <p>Add people to choose exactly who gets these emails.${ownPeople ? "" : " Until you do, drafts go to all eligible contacts."}</p>
      </div></div>`;
    }
    return head + `<div class="w-panel"><div class="w-panel-body flush"><table class="w-table" id="cgPeople">
      <thead><tr><th>Contact</th><th>Company</th><th>Email</th><th>Status</th><th></th></tr></thead>
      <tbody>${items.map((x) => x.html).join("")}</tbody></table></div></div>
      <div class="w-pager" id="cgPeoplePager" hidden></div>`;
  };

  const bindPeopleSection = () => {
    const table = $("#cgPeople");
    if (table) {
      pageTableRows(table.querySelector("tbody"), 25, $("#cgPeoplePager"));
      table.addEventListener("click", async (ev) => {
        const rm = ev.target.closest("[data-remove-person]");
        if (rm) return removePerson(Number(rm.dataset.removePerson));
        const repliedBtn = ev.target.closest("[data-replied]");
        if (repliedBtn) return markReplied(repliedBtn);
        const retryBtn = ev.target.closest("[data-retry]");
        if (retryBtn) return retryRow(retryBtn);
        const wasSentBtn = ev.target.closest("[data-was-sent]");
        if (wasSentBtn) return markWasSent(wasSentBtn);
        const againBtn = ev.target.closest("[data-send-again]");
        if (againBtn) return sendAgain(againBtn);
        const reapproveBtn = ev.target.closest("[data-reapprove]");
        if (reapproveBtn) return openReapprove(reapproveBtn);
        const b = ev.target.closest("[data-edit-contact]");
        if (!b) return;
        openEditContactById(b.dataset.editContact, () => removePerson(Number(b.dataset.editContact)));
      });
    }
    const add = $("#cgAddPeople");
    if (add) add.addEventListener("click", () => {
      openAddPeopleDialog({
        campaignId: id,
        people: peopleList.map((p) => ({ ...p })),
        onDone: refreshAfterAdd,
      });
    });
  };

  function rerenderAudience() {
    const box = $("#cgAudienceBox");
    if (!box) return;
    const oldSel = $("#cgAudience");
    const prev = oldSel ? oldSel.value : null;
    box.innerHTML = audienceHtml();
    const sel = $("#cgAudience");
    if (sel && prev !== null && [...sel.options].some((o) => o.value === prev)) sel.value = prev;
  }

  function draftsIntroHtml() {
    if (total === 0) {
      if (c.steps && c.steps.length) {
        return ownPeople
          ? "Create email drafts for the people in this campaign. Suppressed contacts and those without an email are skipped. You’ll review every draft before anything sends."
          : "Create email drafts for this campaign’s eligible contacts. Suppressed contacts and those without an email are skipped. You’ll review every draft before anything sends.";
      }
      return "Save your sequence above first, then create drafts.";
    }
    return `This campaign has <strong>${total}</strong> draft${total > 1 ? "s" : ""}. Creating again only adds drafts for contacts that don’t have one yet — it never duplicates.`;
  }

  async function refreshAfterAdd() {
    const seqEl = $("#cgSeq");
    if (seqEl && seqEl.dataset.unsaved === "true") {
      try {
        const fresh = await api(`/api/campaigns/${id}/people`);
        if (!fresh || !Array.isArray(fresh.people)) throw new Error("Couldn’t refresh the people list.");
        pplData = fresh;
        ownPeople = !!fresh.own_people;
        c.own_people = ownPeople;
        peopleList = derivePeople(pplData);
        peopleCount = peopleList.length;
        const sec = $("#cgPeopleSec");
        if (sec) { sec.innerHTML = peopleInnerHtml(); bindPeopleSection(); }
        rerenderAudience();
        const intro = $("#cgDraftsIntro");
        if (intro) intro.innerHTML = draftsIntroHtml();
      } catch (e) {
        toast("Added, but the list didn’t refresh. Reload the page to see everyone.", "bad");
      }
    } else {
      navigate();
    }
  }

  const removedPeople = !removed.length ? "" : `<div class="w-sec"><h2>Removed from this campaign <span class="w-faint">· ${removed.length}</span></h2>
      <div class="w-panel"><ul class="w-list" id="cgRemoved">${removed.map((p) => `<li class="w-li"><span class="w-grow">
        <span class="w-li-main">${esc(`${p.first_name || ""} ${p.last_name || ""}`.trim() || p.email || "(unnamed)")}</span>
        <span class="w-li-sub">${esc(p.email || "")}</span></span>
        <button class="btn sm" data-add-back="${p.contact_id}">Add back</button></li>`).join("")}</ul></div>
      <p class="w-hint">They’re still in your contacts and get no more emails from this campaign.</p></div>`;

  const results = total === 0 ? "" : `
    <div class="w-sec"><h2>Results</h2>
      <div class="w-panel"><ul class="w-list">
        ${pending ? resultRow("review", `${pending} need review`, "Approve them in the review queue.", '<a class="btn sm primary" href="#/review">Review</a>') : ""}
        ${scheduled ? resultRow("scheduled", `${scheduled} scheduled`, "Waiting for the send window (e.g. after quiet hours).", "") : ""}
        ${sent ? resultRow("sent", `${sent} ${LIVE ? "sent" : "sent (simulated)"}`, LIVE ? "Handed to your email provider." : "Simulated — no email left this machine.", "") : ""}
        ${owedCount ? resultRow("scheduled", `${followupCount(owedCount)} to come`, "Only for people who haven’t replied, bounced or unsubscribed.", "") : ""}
        ${replied ? resultRow("replied", `${replied} replied`, "Matched from your inbox.", "") : ""}
        ${bounced ? resultRow("bounced", `${bounced} bounced`, "Address suppressed automatically.", "") : ""}
      </ul></div></div>`;

  const isActive = c.status === "active";
  const inState = (s) => msgs.filter((m) => m.issue?.state === s);
  const failed = inState("failed"), retrying = inState("retrying"), blocked = inState("blocked"),
    unconfirmed = inState("unconfirmed");
  const goingOut = msgs.filter((m) => m.status === "approved" && !["failed", "blocked", "unconfirmed"].includes(m.issue?.state)).length;
  // One reason holding the whole campaign back, such as quiet hours.
  const hold = msgs.find((m) => ["quiet_hours", "daily_limit", "replies_unchecked"].includes(m.waiting?.reason))?.waiting.text;
  const reasons = (list) => {
    const n = {};
    list.forEach((m) => { n[m.issue.text] = (n[m.issue.text] || 0) + 1; });
    return `<ul>${Object.entries(n).sort((a, b) => b[1] - a[1]).map(([t, k]) => `<li>${k} × ${esc(t)}</li>`).join("")}</ul>`;
  };
  const problem = [
    isActive && c.send_problem && scheduled + approved ? `<div class="w-note bad w-note-cta" role="status">${wic("send")}
      <div><strong>Sending has stopped.</strong> ${esc(c.send_problem)} Approved emails are safe and wait until this is fixed.</div>
      <a class="btn sm" href="#/mailbox">Fix sender</a></div>` : "",
    failed.length ? `<div class="w-note bad w-note-cta" role="status">${wic("send")}
      <div><strong>${failed.length} email${failed.length === 1 ? "" : "s"} failed to send.</strong> Outreach has stopped trying. Fix the cause, then retry.${reasons(failed)}</div>
      <button class="btn sm primary" id="cgRetry">Retry ${failed.length === 1 ? "it" : "all " + failed.length}</button></div>` : "",
    retrying.length ? `<div class="w-note warn" role="status">${wic("send")}
      <div><strong>${retrying.length} email${retrying.length === 1 ? "" : "s"} didn’t go out yet.</strong> ${isActive ? "They are tried again automatically, up to 3 times." : "They are tried again once the campaign is active."}${reasons(retrying)}</div></div>` : "",
    unconfirmed.length ? `<div class="w-note warn" role="status">${wic("send")}
      <div><strong>${unconfirmed.length} email${unconfirmed.length === 1 ? "" : "s"} may or may not have been sent.</strong> To avoid emailing someone twice, Outreach won’t try again by itself.${reasons(unconfirmed)}
        Then choose <strong>It was sent</strong> or <strong>Send again</strong> next to each person below.</div></div>` : "",
    blocked.length ? `<div class="w-note warn" role="status">${wic("send")}
      <div><strong>${blocked.length} approved email${blocked.length === 1 ? "" : "s"} won’t be sent.</strong>${reasons(blocked)}</div></div>` : "",
  ].join("");
  const isDone = c.status === "completed";
  const actTitle = isActive ? "Active — sending is on"
    : isDone ? "Completed — everything has been sent"
    : (c.status === "paused" ? "Paused — sending is off" : "Draft — sending is off");
  const actSub = isActive
    ? `The worker sends approved emails on schedule.${goingOut ? ` <strong>${goingOut}</strong> approved and waiting to go out.` : ""}${hold ? ` ${esc(hold)}` : ""}${owedText}`
    : isDone
      ? "This campaign sent every approved email with nothing left in flight, so the worker stopped it automatically. Add contacts or drafts and reactivate to send more."
      : "Activate to schedule approved emails. Unapproved drafts stay in Review." + owedText;
  // 'completed' is a real stopping point, not a failure: offer Reactivate (back
  // to active) in case the user adds more contacts/steps later.
  const toggleLabel = isActive ? "Pause" : (isDone ? "Reactivate" : "Activate campaign");
  const activation = `
    <div class="w-panel"><div class="w-panel-body w-actbar w-act-${esc(c.status || "draft")}">
      <span class="w-act-ic">${wic(isActive || isDone ? "check" : "send")}</span>
      <div class="w-grow">
        <div class="w-li-main">${actTitle}</div>
        <div class="w-li-sub">${actSub}</div>
      </div>
      <button class="btn ${isActive ? "" : "primary"}" id="cgActToggle">${toggleLabel}</button>
    </div></div>`;

  el.innerHTML = wrap(`
    <div class="w-row cg-head"><div class="w-grow">${wHead(c.name, esc(c.from_name ? c.from_name + " · " : "") + esc(c.from_email || "no sender set"))}</div>
      ${campaignStatusPill(c.status)}
      ${AI_DRAFTING ? `<button class="btn primary sm" id="cgNova">${wic("spark")} Ask Nova</button>` : ""}
      <button class="btn sm" id="cgEdit">Edit</button>
      <button class="btn sm danger" id="cgDelete">Delete</button></div>
    ${problem ? `<div class="w-problems">${problem}</div>` : ""}
    ${senderBanner(c, senders, domains) || modeNote()}
    ${scheduleSummary(c)}
    ${historyHtml(c.created_at, "Created")}
    <div class="w-panel"><div class="w-steps">
      ${step(0, "Create drafts")}${step(1, "Review & approve")}${step(2, "Results")}</div></div>
    ${total || isActive ? activation : ""}
    ${followups}

    <div class="w-sec"><h2>Sequence</h2>
      <div class="w-panel"><div class="w-panel-body" id="cgSeq"></div></div></div>

    <div class="w-sec" id="cgPeopleSec">${peopleInnerHtml()}</div>

    <div class="w-sec"><h2>Drafts</h2>
      <div class="w-panel"><div class="w-panel-body">
        <p class="w-muted" id="cgDraftsIntro" style="margin:0 0 12px">${draftsIntroHtml()}</p>
        <div id="cgAudienceBox">${audienceHtml()}</div>
        ${aiToggle}
        <div class="w-row"><button class="btn primary" id="cgGen">${total === 0 ? "Create drafts" : "Create drafts for new contacts"}</button>
          <span class="w-faint" id="cgMsg"></span></div>
        <div class="w-progress" id="cgBar" hidden style="margin-top:12px"><span></span></div>
      </div></div>
    </div>
    ${!total && !isActive ? `<div class="w-sec">${activation}</div>` : ""}
    ${removedPeople}
    ${results}
  `);

  const retry = async (button, ids) => {
    button.disabled = true;
    try {
      const { retried } = await api(`/api/campaigns/${id}/retry`, { body: ids ? { ids } : {} });
      toast(`${retried} email${retried === 1 ? "" : "s"} queued again. ${isActive
        ? "They go out on the next sending run." : "Activate the campaign to send."}`, "ok");
      refreshCampaignAlerts();
      navigate();
    } catch (e) { button.disabled = false; toast(e.message, "bad"); }
  };
  if ($("#cgRetry")) $("#cgRetry").onclick = (e) => retry(e.currentTarget);
  const retryRow = (b) => retry(b, b.dataset.retry.split(",").map(Number));
  const markReplied = async (b) => {
    b.disabled = true;
    try {
      await api(`/api/messages/${b.dataset.replied}/replied`, { body: {} });
      toast("Marked as replied. No more follow-ups to this person.", "ok");
      navigate();
    } catch (e) { b.disabled = false; toast(e.message, "bad"); }
  };
  // The mail service never confirmed these, so a person decides.
  const markWasSent = async (b) => {
    b.disabled = true;
    try {
      await api(`/api/messages/${b.dataset.wasSent}/confirm-sent`, { body: {} });
      toast("Marked as sent", "ok"); refreshCampaignAlerts(); navigate();
    } catch (e) { b.disabled = false; toast(e.message, "bad"); }
  };
  const sendAgain = async (b) => {
    if (await confirmDialog("This email may already have been delivered. Send it again only if it isn’t in your Sent folder or your mail service’s activity log.",
      { title: "Send this email again?", confirmLabel: "Send again" })) retry(b, [Number(b.dataset.sendAgain)]);
  };
  // The address changed after approval: show the exact email again, then
  // approve it for the new address.
  const openReapprove = (b) => {
    const m = msgs.find((x) => x.id === Number(b.dataset.reapprove));
    if (!m) return;
    openModal("Approve for the new address", `<div class="w-email">
        <div class="hdr"><span class="k">To</span><span class="v">${esc(m.email)}</span></div>
        <div class="hdr"><span class="k">Was</span><span class="v">${esc(m.approved_recipient || "")}</span></div>
        <div class="hdr"><span class="k">Subject</span><span class="v">${esc(m.subject || "")}</span></div>
        <div class="msgbody">${esc(m.body || "")}</div></div>
      <div class="modal-actions"><button class="btn" id="raCancel">Cancel</button>
        <button class="btn primary" id="raOk">Approve</button></div>`);
    $("#raCancel").onclick = closeModal;
    $("#raOk").onclick = async (e) => {
      e.currentTarget.disabled = true;
      try {
        await api(`/api/messages/${m.id}/approve`, { body: {
          expected_revision: m.revision, expected_recipient: m.email.trim().toLowerCase() } });
        toast("Approved for the new address", "ok");
      } catch (err) { toast(err.message, "bad"); }
      closeModal(); navigate();
    };
  };

  const askNova = $("#cgNova");
  if (askNova) askNova.onclick = () => {
    const list = $("#cgAudience");
    const audience = lists.find(l => String(l.id) === list?.value);
    const who = audience ? "the list “" + audience.name + "”"
      : (list && list.value === "all") ? "all eligible contacts"
      : ownPeople ? "the people in this campaign" : "all eligible contacts";
    // A running/started campaign doesn't need a canned "generate drafts"
    // prompt — just open Nova with an empty box so the user asks their own
    // thing. Only pre-fill as onboarding help for a draft with no drafts yet.
    const prefill = (c.status !== "active" && !total)
      ? (c.steps?.length ? "Generate drafts for " : "Create step 1 and generate drafts for ")
        + "“" + c.name + "”. Use " + who + "."
      : "";
    if (!$("#novaWPanel") || $("#novaWPanel").hidden) $("#novaFab")?.click();
    const field = $("#novaWPanel textarea");
    if (!field) { location.hash = "#/assistant"; return; }
    if (prefill && (!field.value.trim() || field.value === field.dataset.prefill)) {
      field.dataset.prefill = prefill;
      field.value = prefill;
      field.dispatchEvent(new Event("input"));
    }
    field.focus();
  };

  // --- Sequence editor: step 1 (initial) + follow-ups (wait_days). Enables
  // the autonomous follow-up bot: once saved, the worker drafts each follow-up
  // when the prior step was sent wait_days ago to people who haven't replied.
  const DEFAULT_STEP1 = { step_number: 1, wait_days: 0,
    subject: "Quick question, {{first_name}}",
    body: "Hi {{first_name}},\n\nI’ll keep this short — [why you’re reaching out to {{company}}].\n\nWorth a quick chat?\n\n— {{sender_name}}" };
  let seq = (c.steps && c.steps.length)
    ? c.steps.map((s) => ({ step_number: s.step_number, wait_days: s.wait_days || 0,
                            subject: s.subject || "", body: s.body || "" }))
    : [Object.assign({}, DEFAULT_STEP1)];
  const seqSyncFromDom = () => {
    $$("#cgSeq [data-step]").forEach((row) => {
      const i = parseInt(row.dataset.step, 10);
      seq[i].subject = row.querySelector('[data-f="subject"]').value;
      seq[i].body = row.querySelector('[data-f="body"]').value;
      const w = row.querySelector('[data-f="wait"]');
      if (w) seq[i].wait_days = Math.max(0, Number(w.value || 0));
    });
  };
  const seqVariables = () => (pplData && Array.isArray(pplData.variables) && pplData.variables.length)
    ? pplData.variables : PEOPLE_FALLBACK_VARS;

  // Insert-variable menu: ready-made labels then custom names, with counts.
  let activeVarMenu = null;
  function closeVarMenu(refocus) {
    if (!activeVarMenu) return;
    const { menu, btn, onDocDown, onWin } = activeVarMenu;
    document.removeEventListener("mousedown", onDocDown, true);
    window.removeEventListener("resize", onWin);
    window.removeEventListener("scroll", onWin, true);
    menu.remove();
    btn.setAttribute("aria-expanded", "false");
    activeVarMenu = null;
    if (refocus && document.body.contains(btn)) btn.focus();
  }
  function openVarMenu(btn, field) {
    closeVarMenu(false);
    const vars = seqVariables();
    const builtins = vars.filter((v) => v.builtin);
    const customs = vars.filter((v) => !v.builtin);
    const count = peopleCount;
    const itemHtml = (v) => {
      const filled = Number(v.filled) || 0;
      const label = v.builtin ? esc(v.label || v.name) : `<code>{{${esc(v.name)}}}</code>`;
      const cnt = count > 0 ? `<span class="w-vmenu-count">${esc(String(filled))} of ${esc(String(count))}</span>` : "";
      return `<button type="button" class="w-vmenu-item" role="menuitem" data-var="${esc(v.name)}">
        <span class="w-vmenu-label">${label}</span>${cnt}</button>`;
    };
    const menu = document.createElement("div");
    menu.className = "w-vmenu";
    menu.setAttribute("role", "menu");
    menu.setAttribute("aria-label", "Insert variable");
    menu.style.left = "-9999px"; menu.style.top = "-9999px";
    menu.innerHTML =
      (customs.length ? `<div class="w-vmenu-group" role="presentation">Custom variables</div>${customs.map(itemHtml).join("")}` : "")
      + (builtins.length ? `<div class="w-vmenu-group" role="presentation">Ready-made fields</div>${builtins.map(itemHtml).join("")}` : "");
    document.body.appendChild(menu);
    const rect = btn.getBoundingClientRect();
    const mw = menu.offsetWidth, mh = menu.offsetHeight;
    const vw = window.innerWidth || 320, vh = window.innerHeight || 600;
    const left = Math.min(Math.max(8, rect.left), Math.max(8, vw - mw - 8));
    let top = rect.bottom + 4;
    if (top + mh > vh - 8) top = Math.max(8, rect.top - mh - 4);
    menu.style.left = left + "px";
    menu.style.top = top + "px";
    btn.setAttribute("aria-expanded", "true");
    const onDocDown = (ev) => {
      if (!activeVarMenu) return;
      if (menu.contains(ev.target) || btn.contains(ev.target)) return;
      closeVarMenu(false);
    };
    const onWin = (ev) => {
      if (ev && ev.target && menu.contains(ev.target)) return;
      closeVarMenu(false);
    };
    document.addEventListener("mousedown", onDocDown, true);
    window.addEventListener("resize", onWin);
    window.addEventListener("scroll", onWin, true);
    activeVarMenu = { btn, menu, field, onDocDown, onWin };
    menu.addEventListener("click", (ev) => {
      const it = ev.target.closest('[role="menuitem"]');
      if (!it) return;
      const name = it.dataset.var || "";
      const target = activeVarMenu && activeVarMenu.field;
      closeVarMenu(false);
      if (target && name) insertTokenInto(target, name);
    });
    menu.addEventListener("keydown", (ev) => {
      const items = $$('[role="menuitem"]', menu);
      if (!items.length) return;
      const idx = items.indexOf(document.activeElement);
      if (ev.key === "ArrowDown") { ev.preventDefault(); items[(idx + 1 + items.length) % items.length].focus(); }
      else if (ev.key === "ArrowUp") { ev.preventDefault(); items[(idx - 1 + items.length) % items.length].focus(); }
      else if (ev.key === "Home") { ev.preventDefault(); items[0].focus(); }
      else if (ev.key === "End") { ev.preventDefault(); items[items.length - 1].focus(); }
      else if (ev.key === "Escape") { ev.preventDefault(); ev.stopPropagation(); ev.stopImmediatePropagation(); closeVarMenu(true); }
      else if (ev.key === "Tab") { closeVarMenu(true); }
    });
    const first = $('[role="menuitem"]', menu);
    if (first) first.focus();
  }
  function insertTokenInto(field, name) {
    if (!field) return;
    const token = `{{${name}}}`;
    const len = field.value.length;
    const prev = field._lastSel || { start: len, end: len };
    const start = Math.max(0, Math.min(Number.isFinite(prev.start) ? prev.start : len, len));
    const end = Math.max(start, Math.min(Number.isFinite(prev.end) ? prev.end : start, len));
    field.focus();
    try { field.setSelectionRange(start, end); } catch (e) { /* ignore */ }
    const before = field.value;
    let ok = false;
    try { ok = document.execCommand("insertText", false, token); } catch (e) { ok = false; }
    if (!ok && field.value === before) {
      field.setRangeText(token, start, end, "end");
      field.dispatchEvent(new Event("input", { bubbles: true }));
    }
    field._lastSel = { start: field.selectionStart, end: field.selectionEnd };
    const seqEl = $("#cgSeq");
    if (seqEl) seqEl.dataset.unsaved = "true";
    field.focus();
  }

  const wireSeqExtras = () => {
    const root = $("#cgSeq");
    if (!root) return;
    $$('[data-f]', root).forEach((field) => {
      const saveSel = () => { field._lastSel = { start: field.selectionStart, end: field.selectionEnd }; };
      ["focus", "click", "keyup", "input", "select", "mouseup"].forEach((ev) => field.addEventListener(ev, saveSel));
    });
    $$("[data-var-btn]", root).forEach((btn) => {
      const row = btn.closest("[data-step]");
      const field = row && row.querySelector(`[data-f="${btn.dataset.varField}"]`);
      if (!field) return;
      btn.addEventListener("click", (ev) => {
        if (Date.now() - (btn._keyOpenAt || 0) < 400) return;
        ev.preventDefault();
        if (activeVarMenu && activeVarMenu.btn === btn) closeVarMenu(false);
        else openVarMenu(btn, field);
      });
      btn.addEventListener("keydown", (ev) => {
        if (ev.key === "Enter" || ev.key === " " || ev.key === "Spacebar") {
          ev.preventDefault(); ev.stopPropagation();
          btn._keyOpenAt = Date.now();
          if (activeVarMenu && activeVarMenu.btn === btn) {
            const first = $('[role="menuitem"]', activeVarMenu.menu);
            if (first) first.focus();
          } else openVarMenu(btn, field);
        }
      });
    });
    $$("[data-preview]", root).forEach((btn) => btn.addEventListener("click", () => {
      const row = btn.closest("[data-step]");
      if (!row) return;
      const subject = row.querySelector('[data-f="subject"]').value;
      const body = row.querySelector('[data-f="body"]').value;
      closeVarMenu(false);
      openStepPreview({ campaignId: id, subject, body, people: peopleList });
    }));
  };

  const renderSeq = () => {
    closeVarMenu(false);
    const rows = seq.map((s, i) => `
      <div class="w-seqstep" data-step="${i}">
        <div class="w-row" style="justify-content:space-between;margin-bottom:8px">
          <strong>${i === 0 ? "Initial email" : "Follow-up " + i}</strong>
          <span class="w-row" style="gap:6px">
            <button type="button" class="btn sm" data-preview="${i}">Preview</button>
            ${i > 0 ? `<button type="button" class="btn sm danger" data-seqrm="${i}">Remove</button>` : ""}
          </span>
        </div>
        ${i > 0 ? `<div class="w-field"><label class="w-label" for="seq_${i}_wait">Wait days after the previous step is sent (to people who haven’t replied)</label>
          <input type="number" id="seq_${i}_wait" min="0" max="90" data-f="wait" value="${s.wait_days || 0}" style="max-width:130px"></div>` : ""}
        <div class="w-field">
          <div class="w-label-row">
            <label class="w-label" for="seq_${i}_subject">Subject</label>
            <button type="button" class="btn sm w-var-btn" data-var-btn="${i}" data-var-field="subject" aria-haspopup="menu" aria-expanded="false">Insert variable</button>
          </div>
          <input type="text" id="seq_${i}_subject" data-f="subject" maxlength="500" value="${esc(s.subject)}"></div>
        <div class="w-field">
          <div class="w-label-row">
            <label class="w-label" for="seq_${i}_body">Body</label>
            <button type="button" class="btn sm w-var-btn" data-var-btn="${i}" data-var-field="body" aria-haspopup="menu" aria-expanded="false">Insert variable</button>
          </div>
          <textarea id="seq_${i}_body" data-f="body" rows="6">${esc(s.body)}</textarea></div>
      </div>`).join("");
    $("#cgSeq").innerHTML = rows + `
      <div class="w-row">
        <button class="btn sm" id="seqAdd">+ Add follow-up step</button>
        <button class="btn primary sm" id="seqSave">Save sequence</button>
        <span class="w-hint w-seq-hint">Add a backup word for blanks: {{first_name|there}}</span>
      </div>
      <p class="w-hint">Follow-ups are drafted <strong>automatically</strong> once the previous step has been sent and the wait has passed — only for people who haven’t replied or bounced. Approving someone’s first email also approves the follow-ups shown with it. Changing a follow-up here means it needs your approval again.</p>`;
    $("#seqAdd").addEventListener("click", () => {
      seqSyncFromDom();
      seq.push({ step_number: seq.length + 1, wait_days: 3,
                 subject: "Re: Quick question, {{first_name}}",
                 body: "Hi {{first_name}},\n\nJust floating this back to the top of your inbox.\n\n— {{sender_name}}" });
      renderSeq();
    });
    $$("#cgSeq [data-seqrm]").forEach((b) => b.addEventListener("click", () => {
      seqSyncFromDom(); seq.splice(parseInt(b.dataset.seqrm, 10), 1); renderSeq();
    }));
    $("#seqSave").addEventListener("click", async () => {
      seqSyncFromDom();
      const steps = seq.map((s, i) => ({ step_number: i + 1,
        wait_days: i === 0 ? 0 : (s.wait_days || 0),
        subject: s.subject, body: s.body }));
      if (!steps[0].subject.trim() || !steps[0].body.trim())
        return toast("The initial email needs a subject and body", "bad");
      try {
        await api(`/api/campaigns/${id}`, { method: "PUT", body: { steps } });
        toast("Sequence saved", "ok"); navigate();
      } catch (e) { toast(e.message, "bad"); }
    });
    wireSeqExtras();
  };
  renderSeq();
  const markUnsaved = () => { $("#cgSeq").dataset.unsaved = "true"; };
  $("#cgSeq").addEventListener("input", markUnsaved);
  $("#cgSeq").addEventListener("click", e => {
    if (e.target.closest("#seqAdd,[data-seqrm]")) markUnsaved();
  }, true);

  bindPeopleSection();

  $$("[data-add-back]", el).forEach((b) => b.addEventListener("click", async () => {
    b.disabled = true;
    try {
      const { restored } = await api(`/api/campaigns/${id}/people/${b.dataset.addBack}/add-back`, { body: {} });
      toast(restored ? "Added back. Their email is waiting in Review." : "Added back to this campaign", "ok");
      refreshReviewBadge(); navigate();
    } catch (e) { b.disabled = false; toast(e.message, "bad"); }
  }));

  // Activate / pause the campaign. Active campaigns are the only ones the
  // sending worker will send approved emails for.
  $("#cgActToggle").addEventListener("click", async () => {
    const next = isActive ? "paused" : "active";
    const b = $("#cgActToggle"); b.disabled = true;
    try {
      await api(`/api/campaigns/${id}`, { method: "PUT", body: { status: next } });
      toast(next === "active" ? "Campaign activated — approved emails will send on the next worker run" : "Campaign paused", "ok");
      navigate();
    } catch (e) { b.disabled = false; toast(e.message, "bad"); }
  });

  // Edit the campaign's name and sender (From). The "Set sender"/"Change"
  // button in the warning banner opens the same dialog, focused on the sender.
  const openEdit = () => {
    openModal("Edit campaign", `
      <div class="w-field"><label class="w-label">Campaign name</label>
        <input type="text" id="ec_name" value="${esc(c.name)}"></div>
      <div class="w-field"><label class="w-label">From name</label>
        <input type="text" id="ec_fromname" value="${esc(c.from_name || "")}"></div>
      ${senderFieldHtml(senders, c.from_email, "ec_fromname")}
      ${scheduleFieldsHtml("ec", c)}
      <div class="modal-actions"><button class="btn" id="ec_cancel">Cancel</button>
        <button class="btn primary" id="ec_save">Save changes</button></div>`);
    wireSenderField(senders, "ec_fromname");
    wireScheduleFields("ec");
    $("#ec_cancel").addEventListener("click", closeModal);
    $("#ec_save").addEventListener("click", async () => {
      const name = $("#ec_name").value.trim();
      if (!name) return toast("Name your campaign", "bad");
      try {
        const r = await api(`/api/campaigns/${id}`, { method: "PUT", body: {
          name, from_name: $("#ec_fromname").value.trim(), from_email: senderEmailValue(),
          ...scheduleFieldsBody("ec") } });
        closeModal();
        if (r.sender_warning) toast(r.sender_warning, "warn");
        else toast("Campaign updated", "ok");
        navigate();
      } catch (e) { toast(e.message, "bad"); }
    });
  };
  wireHistory(el, `/api/campaigns/${id}`);
  if ($("#cgFuApprove")) $("#cgFuApprove").addEventListener("click", () => {
    const people = {};
    planAsk.forEach((f) => { (people[f.contact_id] = people[f.contact_id] || []).push(f); });
    openModal("Approve follow-ups", `
      <p class="w-hint">These send automatically when due, unless the person replies, bounces or unsubscribes. If you change the sequence later, changed ones wait in Review.</p>
      ${fuR.replies_seen ? "" : `<div class="w-note warn"><div>${NO_REPLIES_SEEN}</div></div>`}
      <div class="nova-rv">${Object.entries(people).map(([k, l]) => `<label class="nova-rv-item">
        <input type="checkbox" data-k="${k}" checked><span><span class="nova-rv-to">To ${l[0].name ? `<strong>${esc(l[0].name)}</strong> ` : ""}&lt;${esc(l[0].recipient)}&gt;</span>${followupPreview(l)}</span></label>`).join("")}</div>
      <div class="modal-actions"><button class="btn" id="fuCancel">Cancel</button>
        <button class="btn primary" id="fuOk"></button></div>`);
    const boxes = $$("#modalBody [data-k]");
    const chosen = () => boxes.filter((b) => b.checked).flatMap((b) => people[b.dataset.k]);
    const count = () => { const n = chosen().length; $("#fuOk").textContent = `Approve ${followupCount(n)}`; $("#fuOk").disabled = !n; };
    boxes.forEach((b) => b.addEventListener("change", count)); count();
    $("#fuCancel").addEventListener("click", closeModal);
    $("#fuOk").addEventListener("click", async (e) => {
      e.currentTarget.disabled = true;
      try {
        const r = await approveFollowups(id, chosen());
        toast(`${followupCount(r.approved)} approved` + (r.changed ? `. ${r.changed} changed, so please check again.` : ""), r.changed ? "warn" : "ok");
        closeModal(); navigate();
      } catch (err) { toast(err.message, "bad"); count(); }
    });
  });
  if ($("#cgFuUndo")) $("#cgFuUndo").addEventListener("click", async () => {
    if (!(await confirmDialog("Undo the approval? Follow-ups that haven’t been written yet will wait in Review when they come due.",
      { title: "Undo approval", confirmLabel: "Undo approval" }))) return;
    try { await api(`/api/campaigns/${id}/followups`, { method: "DELETE" }); toast("Follow-ups will wait for your approval", "ok"); navigate(); }
    catch (e) { toast(e.message, "bad"); }
  });
  $("#cgEdit").addEventListener("click", openEdit);
  if ($("#cgSetFrom")) $("#cgSetFrom").addEventListener("click", openEdit);
  if ($("#cgTzFix")) $("#cgTzFix").addEventListener("click", (e) => { e.preventDefault(); openEdit(); });

  // Delete the campaign and all its drafts/messages (cascades on the server).
  $("#cgDelete").addEventListener("click", async () => {
    const warn = total
      ? `Delete “${c.name}”? This permanently removes the campaign and its ${total} draft${total > 1 ? "s" : ""}/message${total > 1 ? "s" : ""}, including any already sent records. This can’t be undone.`
      : `Delete “${c.name}”? This can’t be undone.`;
    if (!(await confirmDialog(warn, { title: "Delete campaign", confirmLabel: "Delete campaign", danger: true }))) return;
    try {
      await api(`/api/campaigns/${id}`, { method: "DELETE" });
      toast("Campaign deleted", "ok");
      location.hash = "#/campaigns";
    } catch (e) { toast(e.message, "bad"); }
  });

  $("#cgGen").addEventListener("click", async () => {
    if (!c.steps?.length || $("#cgSeq").dataset.unsaved) {
      toast("Save your sequence first, or ask Nova to set it up.", "bad");
      $("#seqSave").focus();
      return;
    }
    const btn = $("#cgGen"); btn.disabled = true;
    const bar = $("#cgBar"); const fill = bar.querySelector("span");
    bar.hidden = false; let p = 8; fill.style.width = p + "%";
    const tick = setInterval(() => { p = Math.min(88, p + 7); fill.style.width = p + "%"; }, 180);
    const useAi = !!($("#cgAi") && $("#cgAi").checked);
    const audSel = $("#cgAudience");
    const reqBody = { use_ai: useAi };
    if (audSel && audSel.value === "all") reqBody.audience = "all";
    else if (audSel && audSel.value) reqBody.list_id = parseInt(audSel.value, 10);
    try {
      const r = await api(`/api/campaigns/${id}/review`, { body: reqBody, timeout: useAi ? 90000 : 30000 });
      clearInterval(tick); fill.style.width = "100%";
      const made = r.drafted || 0;
      const totalItems = (r.items || []).length;
      let msg;
      if (r.note) {
        msg = r.note;
      } else if (made === 0 && totalItems === 0) {
        msg = ownPeople
          ? "No one in this campaign yet — add people, then create drafts."
          : "No eligible contacts yet — add contacts (or import some), then create drafts.";
      } else {
        msg = made === 0
          ? (ownPeople ? "Everyone in this campaign already has a draft." : "All eligible contacts already have a draft.")
          : `Created ${made} draft${made > 1 ? "s" : ""}.`;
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
/* =====================================================================
   Add people straight to a campaign: paste, CSV with column matching, or
   pick from Contacts. Nothing is drafted or sent from here.
   ===================================================================== */
function cleanCsvVarName(value) {
  return String(value || "").toLowerCase()
    .replace(/[^a-z0-9_]+/g, "_").replace(/_+/g, "_").slice(0, 40);
}
function csvVarNameFromHeader(header) {
  return cleanCsvVarName(header).replace(/^_+|_+$/g, "").slice(0, 40).replace(/_+$/g, "");
}
function textByteLength(str) {
  const s = String(str || "");
  if (typeof TextEncoder !== "undefined") return new TextEncoder().encode(s).length;
  return new Blob([s]).size;
}
function decodeCsvBytes(bytes) {
  if (bytes.length >= 2 && bytes[0] === 0xFF && bytes[1] === 0xFE)
    return new TextDecoder("utf-16le").decode(bytes.subarray(2));
  if (bytes.length >= 2 && bytes[0] === 0xFE && bytes[1] === 0xFF)
    return new TextDecoder("utf-16be").decode(bytes.subarray(2));
  try { return new TextDecoder("utf-8", { fatal: true }).decode(bytes); }
  catch (e) { return new TextDecoder("windows-1252").decode(bytes); }
}
function readFileBytes(file) {
  if (file && typeof file.arrayBuffer === "function")
    return file.arrayBuffer().then((b) => new Uint8Array(b));
  return new Promise((resolve, reject) => {
    const r = new FileReader();
    r.onload = () => resolve(new Uint8Array(r.result));
    r.onerror = () => reject(r.error || new Error("read failed"));
    r.readAsArrayBuffer(file);
  });
}

function openAddPeopleDialog(opts) {
  const campaignId = opts.campaignId;
  const campaignIds = new Set((opts.people || []).map((p) => Number(p.contact_id)));
  const state = {
    activeTab: "paste",
    view: "entry",
    pasteText: "",
    csvText: "",
    csvName: "",
    csvMsg: "",
    csvMsgBad: false,
    csvView: "source",
    csvPreview: null,
    csvPreviewText: "",
    csvCols: [],
    contacts: null,
    contactsLoading: false,
    contactsError: "",
    pickQuery: "",
    pickLimit: 100,
    pickSelected: new Set(),
    skipOther: true,
    checkResult: null,
    checkRequest: null,
    checkError: "",
    checkSeq: 0,
    checkBusy: false,
    fileSeq: 0,
    saving: false,
  };
  let dialogActive = true;
  let confirming = false;

  const isDirty = () => !!state.pasteText.trim() || !!state.csvText.trim()
    || !!state.csvPreview || state.pickSelected.size > 0 || state.view === "check";

  const setStatus = (text, kind = "") => {
    const el = document.getElementById("apStatus");
    if (!el) return;
    el.textContent = text || "";
    el.className = "w-add-status" + (kind ? " " + kind : "");
  };
  const invalidateCheck = () => {
    if (state.checkBusy) { state.checkSeq++; state.checkBusy = false; }
  };
  const setCsvMsg = (msg, bad = false) => {
    state.csvMsg = msg || "";
    state.csvMsgBad = !!bad;
    const el = document.getElementById("apFileMsg");
    if (!el) return;
    el.textContent = state.csvMsg;
    el.className = "w-hint" + (state.csvMsgBad ? " w-warn" : "");
  };

  function mappingProblem() {
    const cols = state.csvCols || [];
    if (!cols.length) return "No columns found in that CSV.";
    if (!cols.some((c) => c.target === "email")) return "No column is set to Email.";
    const customs = cols.filter((c) => c.target === "custom");
    const names = customs.map((c) => c.name || "");
    if (names.some((n) => !n)) return "Every custom variable needs a name.";
    const seen = new Set();
    for (const n of names) {
      if (seen.has(n)) return "Two columns use the same custom name.";
      seen.add(n);
    }
    if (customs.length > 50) return "Use 50 or fewer custom variables.";
    return "";
  }

  function makeCheckBody(dryRun) {
    const common = { skip_other_campaigns: state.skipOther, dry_run: dryRun };
    if (state.activeTab === "paste") {
      return { url: `/api/campaigns/${campaignId}/people`, body: { text: state.pasteText, ...common } };
    }
    if (state.activeTab === "pick") {
      const ids = Array.from(state.pickSelected).map((n) => Number(n)).filter(Boolean);
      return { url: `/api/campaigns/${campaignId}/people`, body: { contact_ids: ids, ...common } };
    }
    const mapping = state.csvCols.map((c) => ({
      index: Number(c.index), target: c.target || "skip",
      name: c.target === "custom" ? (c.name || "") : "",
    }));
    const p = state.csvPreview || {};
    return {
      url: `/api/campaigns/${campaignId}/people/import`,
      body: { csv: state.csvText, has_header: !!p.has_header, mapping, ...common },
    };
  }

  function updateFooter() {
    const back = document.getElementById("apBack");
    const cancel = document.getElementById("apCancel");
    const go = document.getElementById("apGo");
    const reasonEl = document.getElementById("apReason");
    if (!go) return;
    let showBack = false, showCancel = true, label = "Continue", disabled = false, why = "";
    const busy = state.checkBusy || state.saving;
    if (state.view === "check") {
      showBack = true;
      showCancel = false;
      const r = state.checkResult;
      if (!r) {
        label = state.checkError ? "Add people" : "Checking…";
        disabled = true;
        if (state.checkError) why = "Check again before adding.";
      } else {
        const added = Number(r.added || 0);
        const updated = Number(r.updated_contacts || 0);
        if (added > 0) label = `Add ${added} ${added === 1 ? "person" : "people"}`;
        else if (updated > 0) label = "Update details";
        else { label = "Add 0 people"; disabled = true; why = "Nobody new to add."; }
      }
      if (state.checkBusy) { label = "Checking…"; disabled = true; why = ""; }
      if (state.saving) disabled = true;
    } else if (state.activeTab === "paste") {
      if (!state.pasteText.trim()) { disabled = true; why = "Type or paste at least one email."; }
    } else if (state.activeTab === "csv") {
      if (state.csvView === "map" && state.csvPreview) {
        showBack = true;
        const prob = mappingProblem();
        if (prob) { disabled = true; why = prob; }
      } else if (!state.csvText.trim()) {
        disabled = true; why = "Choose a file or paste rows.";
      } else if (textByteLength(state.csvText) > 2 * 1024 * 1024) {
        disabled = true; why = "That file is larger than 2 MB. Split it into smaller files.";
      }
    } else {
      if (state.contacts === null) {
        disabled = true;
        why = state.contactsError ? state.contactsError : "Loading contacts…";
      } else if (!state.contacts.length) {
        disabled = true; why = "No contacts yet.";
      } else if (state.pickSelected.size === 0) {
        disabled = true; why = "Pick at least one person.";
      }
    }
    if (busy && state.view !== "check") {
      disabled = true;
      label = state.saving ? "Adding…" : "Checking…";
      why = "";
    }
    if (state.saving) disabled = true;
    if (back) { back.hidden = !showBack; back.disabled = busy; }
    if (cancel) { cancel.hidden = !showCancel; cancel.disabled = busy; }
    go.textContent = label;
    go.disabled = !!(disabled || busy);
    if (reasonEl) {
      reasonEl.textContent = why;
      reasonEl.className = "w-add-reason" + (why ? " bad" : "");
    }
  }

  function renderAll() {
    if (!document.getElementById("apRoot")) return;
    const isCheck = state.view === "check";
    const tabs = document.getElementById("apTabs");
    if (tabs) tabs.hidden = isCheck;
    $$(".w-add-tab").forEach((t) => {
      const on = t.dataset.tab === state.activeTab;
      t.setAttribute("aria-selected", on ? "true" : "false");
      t.tabIndex = on ? 0 : -1;
    });
    const panel = document.getElementById("apPanel");
    const checkWrap = document.getElementById("apCheckWrap");
    if (isCheck) {
      if (panel) panel.hidden = true;
      if (checkWrap) checkWrap.hidden = false;
      renderCheckScreen();
    } else {
      if (checkWrap) { checkWrap.hidden = true; checkWrap.innerHTML = ""; }
      if (panel) {
        panel.hidden = false;
        panel.setAttribute("aria-labelledby", `apTab_${state.activeTab}`);
      }
      renderPanel();
    }
    updateFooter();
  }

  function renderPanel() {
    const panel = document.getElementById("apPanel");
    if (!panel) return;
    if (state.activeTab === "paste") renderPastePanel(panel);
    else if (state.activeTab === "csv") {
      if (state.csvView === "map" && state.csvPreview) renderMapping(panel);
      else renderCsvSource(panel);
    } else renderPickPanel(panel);
  }

  function renderPastePanel(panel) {
    panel.innerHTML = `<div class="w-field">
      <label class="w-label" for="apPaste">Email addresses</label>
      <textarea id="apPaste" rows="7" spellcheck="false" placeholder="ana@acme.com&#10;Ana Cruz &lt;ana@acme.com&gt;">${esc(state.pasteText)}</textarea>
      <div class="w-hint">One per line. Use ana@acme.com or Ana Cruz &lt;ana@acme.com&gt;.</div></div>`;
    const ta = document.getElementById("apPaste");
    ta.addEventListener("input", () => {
      invalidateCheck();
      state.pasteText = ta.value;
      updateFooter();
    });
  }

  function renderCsvSource(panel) {
    panel.innerHTML = `
      <input type="file" id="apFile" accept=".csv,.tsv,.txt" hidden aria-label="Choose a CSV file">
      <button type="button" class="w-drop" id="apDrop" aria-label="Drop a CSV file here or choose one">
        <span class="w-drop-title">Drop a CSV here, or choose a file</span>
        <span class="w-drop-sub">.csv, .tsv or .txt, up to 2 MB</span>
      </button>
      <div class="w-hint" id="apFileMsg" role="status"></div>
      <div class="w-field" style="margin-top:12px">
        <label class="w-label" for="apCsv">Or paste rows</label>
        <textarea id="apCsv" rows="6" spellcheck="false" placeholder="email,first_name,company&#10;ana@acme.com,Ana,Acme">${esc(state.csvText)}</textarea>
        <div class="w-hint">The first row can be column names. You’ll match columns on the next step.</div>
      </div>`;
    const drop = document.getElementById("apDrop");
    const file = document.getElementById("apFile");
    const ta = document.getElementById("apCsv");
    drop.addEventListener("click", () => file.click());
    drop.addEventListener("dragover", (e) => { e.preventDefault(); drop.classList.add("drag-over"); });
    drop.addEventListener("dragleave", () => drop.classList.remove("drag-over"));
    drop.addEventListener("drop", (e) => {
      e.preventDefault(); e.stopPropagation(); drop.classList.remove("drag-over");
      const f = e.dataTransfer && e.dataTransfer.files && e.dataTransfer.files[0];
      if (f) handleFile(f);
    });
    file.addEventListener("change", () => {
      const f = file.files && file.files[0];
      if (f) handleFile(f);
      file.value = "";
    });
    ta.addEventListener("input", () => {
      invalidateCheck();
      state.fileSeq++;
      state.csvText = ta.value;
      state.csvName = "";
      state.csvPreview = null;
      state.csvPreviewText = "";
      state.csvCols = [];
      state.csvView = "source";
      setCsvMsg("");
      updateFooter();
    });
    if (state.csvMsg) {
      const m = document.getElementById("apFileMsg");
      if (m) {
        m.textContent = state.csvMsg;
        m.className = "w-hint" + (state.csvMsgBad ? " w-warn" : "");
      }
    }
  }

  async function handleFile(file) {
    if (!file || state.saving) return;
    invalidateCheck();
    const myFile = ++state.fileSeq;
    const name = file.name || "file";
    state.activeTab = "csv";
    state.view = "entry";
    state.csvView = "source";
    state.csvPreview = null;
    state.csvPreviewText = "";
    state.csvCols = [];
    state.checkResult = null;
    state.checkRequest = null;
    state.checkError = "";
    state.csvMsg = "";
    state.csvMsgBad = false;
    renderAll();
    if (/\.(xlsx|xls)$/i.test(name)) {
      setCsvMsg("Save it as CSV first: in Excel, File > Save As > CSV UTF-8.", true);
      return;
    }
    if (file.size > 2 * 1024 * 1024) {
      setCsvMsg("That file is larger than 2 MB. Split it or remove some rows.", true);
      return;
    }
    let bytes;
    try { bytes = await readFileBytes(file); }
    catch (e) {
      if (!dialogActive || myFile !== state.fileSeq) return;
      setCsvMsg("Couldn’t read that file. Try saving it as CSV UTF-8.", true);
      return;
    }
    if (!dialogActive || myFile !== state.fileSeq) return;
    if (bytes.length > 2 * 1024 * 1024) {
      setCsvMsg("That file is larger than 2 MB. Split it or remove some rows.", true);
      return;
    }
    if (bytes.length >= 2 && bytes[0] === 0x50 && bytes[1] === 0x4B) {
      setCsvMsg("Save it as CSV first: in Excel, File > Save As > CSV UTF-8.", true);
      return;
    }
    let text;
    try { text = decodeCsvBytes(bytes).replace(/^\uFEFF/, ""); }
    catch (e) { setCsvMsg("Couldn’t read that file. Try saving it as CSV UTF-8.", true); return; }
    if (textByteLength(text) > 2 * 1024 * 1024) {
      setCsvMsg("That file is larger than 2 MB. Split it or remove some rows.", true);
      return;
    }
    state.csvText = text;
    state.csvName = name;
    state.csvPreview = null;
    state.csvPreviewText = "";
    state.csvCols = [];
    state.csvView = "source";
    setCsvMsg(`Loaded ${name}.`);
    const panel = document.getElementById("apPanel");
    if (panel && state.activeTab === "csv" && state.view === "entry" && state.csvView === "source") {
      renderCsvSource(panel);
      updateFooter();
    }
  }

  function renderMapping(panel) {
    const p = state.csvPreview || {};
    const cols = state.csvCols || [];
    const targets = Array.isArray(p.targets) ? p.targets : [];
    const ready = targets.filter((t) => t && t.value !== "custom" && t.value !== "skip");
    const optionsFor = (col) => {
      const readyOpts = ready.map((t) => {
        const val = String(t.value);
        return `<option value="${esc(val)}"${col.target === val ? " selected" : ""}>${esc(t.label || val)}</option>`;
      }).join("");
      return `<optgroup label="Ready-made fields">${readyOpts}</optgroup>
        <optgroup label="Custom variable"><option value="custom"${col.target === "custom" ? " selected" : ""}>Custom variable</option></optgroup>
        <optgroup label="Don't import"><option value="skip"${col.target === "skip" || !col.target ? " selected" : ""}>Don't import</option></optgroup>`;
    };
    const rowsHtml = cols.map((col, idx) => {
      const header = col.header != null && String(col.header) !== "" ? String(col.header) : `Column ${idx + 1}`;
      const samples = Array.isArray(col.samples) ? col.samples.slice(0, 3) : [];
      const isCustom = col.target === "custom";
      const samplesHtml = samples.length
        ? samples.map((s) => `<span class="w-map-sample">${esc(s == null || s === "" ? "—" : String(s))}</span>`).join("")
        : `<span class="w-map-sample w-faint">No values</span>`;
      return `<div class="w-map-row" data-map-row="${idx}">
        <div class="w-map-col">
          <div class="w-map-head">${esc(header)}</div>
          <div class="w-map-samples">${samplesHtml}</div>
        </div>
        <div class="w-map-control">
          <label class="w-label" for="apMapTarget_${idx}">Import as</label>
          <select id="apMapTarget_${idx}" data-map-target="${idx}">${optionsFor(col)}</select>
          <div class="w-map-custom" id="apMapCustom_${idx}"${isCustom ? "" : " hidden"}>
            <label class="w-label" for="apMapName_${idx}">Variable name</label>
            <input type="text" id="apMapName_${idx}" data-map-name="${idx}" maxlength="40" autocomplete="off" placeholder="e.g. pain_point" value="${esc(col.name || "")}">
            <div class="w-map-hintline">Use it in an email as <code id="apVarHint_${idx}">{{${esc(col.name || "name")}}}</code></div>
          </div>
          <div class="w-map-note" id="apMapNote_${idx}"${col.note ? "" : " hidden"}>${esc(col.note || "")}</div>
        </div>
      </div>`;
    }).join("");
    const warnings = Array.isArray(p.warnings) ? p.warnings : [];
    const rowsN = Number(p.rows) || 0;
    panel.innerHTML = `
      <div class="w-map-summary"><strong>${esc(String(rowsN))} row${rowsN === 1 ? "" : "s"}</strong> read. Match each column to a field or variable.</div>
      ${warnings.length ? `<div class="w-note warn w-map-warnings" role="status"><ul>${warnings.map((w) => `<li>${esc(w)}</li>`).join("")}</ul></div>` : ""}
      <div class="w-map-list" id="apMapList">${rowsHtml}</div>`;
    $$("[data-map-target]", panel).forEach((sel) => sel.addEventListener("change", () => {
      invalidateCheck();
      const idx = Number(sel.dataset.mapTarget);
      const col = state.csvCols[idx];
      if (!col) return;
      const val = sel.value;
      const prev = col.target;
      col.note = "";
      if (val === "custom") {
        if (prev !== "custom") col.name = csvVarNameFromHeader(col.header);
        else if (!col.name) col.name = csvVarNameFromHeader(col.header);
      } else if (val !== "skip") {
        const other = state.csvCols.find((c, i) => i !== idx && c.target === val);
        if (other) {
          other.target = "skip";
          other.note = `Moved to “${(col.header && String(col.header).trim()) || `column ${idx + 1}`}”`;
        }
      }
      col.target = val;
      renderMapping(panel);
      const refocus = document.getElementById(`apMapTarget_${idx}`);
      if (refocus) refocus.focus();
      updateFooter();
    }));
    $$("[data-map-name]", panel).forEach((inp) => inp.addEventListener("input", () => {
      invalidateCheck();
      const idx = Number(inp.dataset.mapName);
      const col = state.csvCols[idx];
      if (!col) return;
      const cleaned = cleanCsvVarName(inp.value);
      if (inp.value !== cleaned) {
        const pos = Math.min(cleaned.length, inp.selectionStart == null ? cleaned.length : inp.selectionStart);
        inp.value = cleaned;
        try { inp.setSelectionRange(pos, pos); } catch (e) { /* ignore */ }
      }
      col.name = cleaned;
      const hint = document.getElementById(`apVarHint_${idx}`);
      if (hint) hint.textContent = `{{${cleaned}}}`;
      updateFooter();
    }));
  }

  const filteredContacts = () => {
    const list = state.contacts || [];
    const q = state.pickQuery.trim().toLowerCase();
    if (!q) return list;
    return list.filter((c) => (c._hay || "").includes(q));
  };

  function renderPickList() {
    const box = document.getElementById("apPickList");
    if (!box) return;
    const countEl = document.getElementById("apPickCount");
    const moreEl = document.getElementById("apPickMore");
    const allBtn = document.getElementById("apPickAll");
    if (state.contacts === null) {
      if (state.contactsError) {
        box.innerHTML = `<div class="w-pick-item disabled"><div class="w-pick-main">
          <div class="w-pick-name">Couldn’t load contacts</div>
          <div class="w-pick-sub">${esc(state.contactsError)}</div>
          <button type="button" class="btn sm" id="apPickRetry" style="margin-top:8px">Try again</button>
        </div></div>`;
        const retryBtn = document.getElementById("apPickRetry");
        if (retryBtn) retryBtn.addEventListener("click", () => {
          state.contactsError = "";
          state.contactsLoading = false;
          const panel = document.getElementById("apPanel");
          if (panel) renderPickPanel(panel);
          updateFooter();
        });
      } else {
        box.innerHTML = `<div class="w-pick-item disabled"><div class="w-pick-main"><div class="w-pick-sub">Loading contacts…</div></div></div>`;
      }
      if (countEl) countEl.textContent = "";
      if (moreEl) moreEl.innerHTML = "";
      if (allBtn) allBtn.disabled = true;
      return;
    }
    const list = state.contacts || [];
    const matches = filteredContacts();
    const shown = matches.slice(0, state.pickLimit);
    if (countEl) countEl.textContent = `${state.pickSelected.size} selected · ${matches.length} match${matches.length === 1 ? "" : "es"}`;
    if (allBtn) allBtn.disabled = !shown.some((c) => (c.email || "").trim() && !campaignIds.has(Number(c.id)));
    if (!matches.length) {
      box.innerHTML = `<div class="w-pick-item disabled"><div class="w-pick-main"><div class="w-pick-sub">${list.length ? "No contacts match." : "No contacts yet."}</div></div></div>`;
      if (moreEl) moreEl.innerHTML = "";
      return;
    }
    box.innerHTML = shown.map((c) => {
      const cid = Number(c.id);
      const inCampaign = campaignIds.has(cid);
      const noEmail = !(c.email || "").trim();
      const disabled = inCampaign || noEmail;
      const checked = inCampaign || state.pickSelected.has(cid);
      const name = `${c.first_name || ""} ${c.last_name || ""}`.trim() || c.email || "(no name)";
      const subParts = [];
      subParts.push(c.email ? esc(c.email) : "No email");
      if (c.company_name) subParts.push(esc(c.company_name));
      return `<label class="w-pick-item${disabled ? " disabled" : ""}">
        <input type="checkbox" class="w-ck" data-pick-id="${cid}"${checked ? " checked" : ""}${disabled ? " disabled" : ""} aria-label="${esc(name)}">
        ${avatarFor(c)}
        <span class="w-pick-main">
          <span class="w-pick-name">${esc(name)}</span>
          <span class="w-pick-sub">${subParts.join(" · ")}</span>
          ${inCampaign ? `<span class="w-pick-flag">Already in this campaign</span>` : ""}
        </span></label>`;
    }).join("");
    $$("[data-pick-id]", box).forEach((cb) => cb.addEventListener("change", () => {
      invalidateCheck();
      const cid = Number(cb.dataset.pickId);
      if (cb.checked) state.pickSelected.add(cid);
      else state.pickSelected.delete(cid);
      const matchesNow = filteredContacts();
      if (countEl) countEl.textContent = `${state.pickSelected.size} selected · ${matchesNow.length} match${matchesNow.length === 1 ? "" : "es"}`;
      updateFooter();
    }));
    if (moreEl) {
      if (matches.length > shown.length) {
        const left = matches.length - shown.length;
        const step = Math.min(100, left);
        moreEl.innerHTML = `<div class="w-row" style="margin-top:10px"><button type="button" class="btn sm" id="apPickMoreBtn">Show more (${step} of ${left} left)</button></div>`;
        const b = document.getElementById("apPickMoreBtn");
        if (b) b.addEventListener("click", () => {
          state.pickLimit += 100;
          renderPickList();
          updateFooter();
        });
      } else moreEl.innerHTML = "";
    }
  }

  function selectAllShown() {
    if (!state.contacts) return;
    invalidateCheck();
    const shown = filteredContacts().slice(0, state.pickLimit);
    shown.forEach((c) => {
      const cid = Number(c.id);
      if (!(c.email || "").trim() || campaignIds.has(cid)) return;
      state.pickSelected.add(cid);
    });
    const box = document.getElementById("apPickList");
    if (box) {
      $$("[data-pick-id]", box).forEach((cb) => {
        if (!cb.disabled) cb.checked = state.pickSelected.has(Number(cb.dataset.pickId));
      });
    }
    const matches = filteredContacts();
    const countEl = document.getElementById("apPickCount");
    if (countEl) countEl.textContent = `${state.pickSelected.size} selected · ${matches.length} match${matches.length === 1 ? "" : "es"}`;
    updateFooter();
  }

  function renderPickPanel(panel) {
    panel.innerHTML = `<div class="w-field">
        <label class="w-label" for="apPickSearch">Search contacts</label>
        <input type="search" id="apPickSearch" placeholder="Name, email or company" autocomplete="off" value="${esc(state.pickQuery)}">
      </div>
      <div class="w-pick-tools">
        <button type="button" class="btn sm" id="apPickAll">Select all shown</button>
        <span class="w-pick-count" id="apPickCount"></span>
      </div>
      <div class="w-pick-list" id="apPickList" role="group" aria-label="Contacts"></div>
      <div id="apPickMore"></div>`;
    const search = document.getElementById("apPickSearch");
    search.addEventListener("input", () => {
      invalidateCheck();
      state.pickQuery = search.value;
      state.pickLimit = 100;
      renderPickList();
      updateFooter();
    });
    document.getElementById("apPickAll").addEventListener("click", selectAllShown);
    renderPickList();
    if (state.contacts === null && !state.contactsLoading && !state.contactsError) loadContacts();
  }

  function loadContacts() {
    if (state.contacts !== null || state.contactsLoading) return;
    state.contactsLoading = true;
    state.contactsError = "";
    api("/api/contacts?brief=1&limit=20000").then((r) => {
      if (!dialogActive) return;
      state.contactsLoading = false;
      state.contacts = Array.isArray(r.contacts) ? r.contacts : [];
      state.contacts.forEach((c) => {
        c._hay = `${c.first_name || ""} ${c.last_name || ""} ${c.email || ""} ${c.company_name || ""}`.toLowerCase();
      });
      const panel = document.getElementById("apPanel");
      if (panel && state.activeTab === "pick" && state.view === "entry") {
        renderPickPanel(panel);
        updateFooter();
      }
    }).catch((e) => {
      if (!dialogActive) return;
      state.contactsLoading = false;
      state.contacts = null;
      state.contactsError = (e && e.message) || "Couldn’t load contacts.";
      const panel = document.getElementById("apPanel");
      if (panel && state.activeTab === "pick" && state.view === "entry") {
        renderPickPanel(panel);
        updateFooter();
      }
    });
  }

  function renderCheckScreen() {
    const wrapEl = document.getElementById("apCheckWrap");
    if (!wrapEl) return;
    const r = state.checkResult;
    if (!r) {
      if (state.checkError) {
        wrapEl.innerHTML = `<div class="w-note bad" role="alert">${esc(state.checkError)}</div>
          <div class="w-row" style="margin-top:10px"><button type="button" class="btn" id="apCheckRetry">Try again</button></div>`;
        const retryBtn = document.getElementById("apCheckRetry");
        if (retryBtn) retryBtn.addEventListener("click", () => { if (!state.saving) runCheck(); });
      } else {
        wrapEl.innerHTML = `<div class="w-faint">Checking…</div>`;
      }
      return;
    }
    const added = Number(r.added || 0);
    const sk = r.skipped || {};
    const n = (v) => Number(v || 0);
    const lines = [];
    const push = (count, text) => {
      if (count > 0) lines.push(`<li><strong>${esc(String(count))}</strong> ${text}</li>`);
    };
    push(n(r.new_contacts), `new contact${n(r.new_contacts) === 1 ? "" : "s"}`);
    push(n(r.updated_contacts), `existing contact${n(r.updated_contacts) === 1 ? "" : "s"} updated`);
    push(n(r.already_in_campaign), "already in this campaign");
    push(n(sk.duplicate), state.activeTab === "csv" ? "repeated in the file" : "repeated");
    push(n(sk.missing), "missing an email");
    push(n(sk.invalid), "invalid");
    push(n(sk.opted_out), "opted out");
    if (n(sk.removed) > 0)
      lines.push(`<li><strong>${esc(String(n(sk.removed)))}</strong> removed earlier — Use Add back on the campaign page</li>`);
    push(n(sk.other_campaign), "in another campaign");
    push(n(sk.too_long), "too long");
    push(n(sk.not_found), "not found");

    const dups = Array.isArray(r.duplicates) ? r.duplicates : [];
    const probs = Array.isArray(r.problems) ? r.problems : [];
    const problemsTotal = Math.max(probs.length, n(r.problems_total));
    let detailsHtml = "";
    if (dups.length || probs.length) {
      const MAX = 50;
      const dupShown = dups.slice(0, MAX);
      const dupMore = dups.length - dupShown.length;
      const probShown = probs.slice(0, MAX);
      const probMore = Math.max(0, problemsTotal - probShown.length);
      const rowsText = (rows) => {
        const arr = (Array.isArray(rows) ? rows : []).map((x) => String(x));
        if (arr.length <= 1) return arr[0] || "";
        if (arr.length === 2) return `${arr[0]} and ${arr[1]}`;
        return `${arr.slice(0, -1).join(", ")} and ${arr[arr.length - 1]}`;
      };
      const dupLis = dupShown.map((d) => {
        const allRows = [];
        const addRow = (x) => { const v = String(x); if (!allRows.includes(v)) allRows.push(v); };
        if (d.kept_row != null) addRow(d.kept_row);
        (Array.isArray(d.rows) ? d.rows : []).forEach(addRow);
        return `<li>${esc(d.email || "")}: rows ${esc(rowsText(allRows))}, kept row ${esc(String(d.kept_row ?? ""))}</li>`;
      }).join("")
        + (dupMore > 0 ? `<li class="w-faint">and ${dupMore} more</li>` : "");
      const probLis = probShown.map((p) => {
        const reason = String(p.reason || "").replace(/_/g, " ");
        const line = p.text
          ? String(p.text)
          : `Row ${p.row ?? ""}${p.email ? ` (${p.email})` : ""}: ${reason}`;
        return `<li>${esc(line)}</li>`;
      }).join("") + (probMore > 0 ? `<li class="w-faint">and ${probMore} more</li>` : "");
      detailsHtml = `<details class="w-adv w-check-details"><summary>Show details</summary>
        <ul class="w-check-detail-list">
          ${dupShown.length ? dupLis : ""}
          ${probShown.length ? probLis : ""}
        </ul></details>`;
    }
    const vars = Array.isArray(r.variables) ? r.variables : [];
    const varsHtml = vars.length
      ? `<div class="w-check-vars"><span class="w-hint">Variables:</span>${vars.map((v) => `<span class="w-chip">{{${esc(String(v))}}}</span>`).join("")}</div>`
      : "";
    const updatedTotal = n(r.updated_contacts);
    wrapEl.innerHTML = `<h3 class="w-check-title">${esc(String(added))} ${added === 1 ? "person" : "people"} will be added</h3>
      ${lines.length ? `<ul class="w-check-list">${lines.join("")}</ul>` : ((added === 0 && updatedTotal === 0) ? `<p class="w-hint">Nobody new to add.</p>` : "")}
      ${detailsHtml}${varsHtml}`;
  }

  async function runPreview() {
    if (state.checkBusy || state.saving) return;
    const csv = state.csvText;
    if (!csv.trim()) return;
    if (state.csvPreview && state.csvPreviewText === csv && state.csvCols.length) {
      state.csvView = "map";
      setStatus("");
      renderAll();
      return;
    }
    if (textByteLength(csv) > 2 * 1024 * 1024) {
      setStatus("That file is larger than 2 MB. Split it or remove some rows.", "bad");
      return;
    }
    const my = ++state.checkSeq;
    state.checkBusy = true;
    setStatus("Reading columns…");
    updateFooter();
    try {
      const r = await api(`/api/campaigns/${campaignId}/people/preview`, { body: { csv }, timeout: 60000 });
      if (!dialogActive || my !== state.checkSeq) return;
      state.checkBusy = false;
      const cols = Array.isArray(r.columns) ? r.columns : [];
      state.csvPreview = r;
      state.csvPreviewText = csv;
      state.csvCols = cols.map((c) => ({
        index: Number(c.index), header: c.header == null ? "" : c.header,
        samples: Array.isArray(c.samples) ? c.samples : [],
        target: c.target || "skip", name: c.name || "", note: "",
      }));
      if (!state.csvCols.length) {
        state.csvPreviewText = "";
        state.csvView = "source";
        setStatus("No columns were found in that CSV.", "bad");
        renderAll();
        return;
      }
      state.csvView = "map";
      setStatus("");
      renderAll();
    } catch (e) {
      if (!dialogActive || my !== state.checkSeq) return;
      state.checkBusy = false;
      setStatus((e && e.message) || "Couldn’t read that CSV.", "bad");
      updateFooter();
      toast((e && e.message) || "Couldn’t read that CSV.", "bad");
    }
  }

  async function runCheck() {
    if (state.saving) return;
    if (state.activeTab === "paste" && !state.pasteText.trim()) return;
    if (state.activeTab === "pick" && state.pickSelected.size === 0) return;
    if (state.activeTab === "csv") {
      if (!state.csvPreview || !state.csvCols.length) return;
      if (mappingProblem()) return;
    }
    const req = makeCheckBody(true);
    const my = ++state.checkSeq;
    state.checkBusy = true;
    state.checkError = "";
    setStatus("Checking…");
    if (state.view === "check") renderCheckScreen();
    updateFooter();
    try {
      const r = await api(req.url, { body: req.body, timeout: 60000 });
      if (!dialogActive || my !== state.checkSeq) return;
      state.checkBusy = false;
      state.checkError = "";
      state.checkResult = r;
      state.checkRequest = { url: req.url, body: JSON.parse(JSON.stringify(req.body)) };
      state.view = "check";
      setStatus("");
      renderAll();
    } catch (e) {
      if (!dialogActive || my !== state.checkSeq) return;
      state.checkBusy = false;
      state.checkResult = null;
      state.checkRequest = null;
      const msg = (e && e.message) || "Couldn’t check those people.";
      toast(msg, "bad");
      if (state.view === "check") {
        state.checkError = msg;
        setStatus("");
        renderAll();
      } else {
        setStatus(msg, "bad");
        updateFooter();
      }
    }
  }

  async function doFinal() {
    if (state.saving) return;
    if (state.view === "check") {
      const r0 = state.checkResult;
      if (!r0 || !state.checkRequest) return;
      const added0 = Number(r0.added || 0), updated0 = Number(r0.updated_contacts || 0);
      if (!(added0 > 0 || updated0 > 0)) return;
    }
    const checked = state.checkRequest;
    if (!checked) return;
    state.saving = true;
    state.checkBusy = false;
    setStatus("Adding people…");
    updateFooter();
    const body = { ...checked.body, dry_run: false };
    try {
      const r = await api(checked.url, { body, timeout: 60000 });
      if (!dialogActive) return;
      const added = Number(r.added || 0);
      const updated = Number(r.updated_contacts || 0);
      cleanupAll();
      closeModal();
      if (added > 0)
        toast(`Added ${added} ${added === 1 ? "person" : "people"}. Nothing is sent until you create drafts and approve them.`, "ok");
      else if (updated > 0)
        toast(`Updated ${updated} ${updated === 1 ? "person" : "people"}. Nothing is sent until you create drafts and approve them.`, "ok");
      else toast("Nothing new to add.", "ok");
      if (typeof opts.onDone === "function") opts.onDone();
    } catch (e) {
      if (!dialogActive) return;
      state.saving = false;
      setStatus((e && e.message) || "Couldn’t add those people.", "bad");
      updateFooter();
      toast((e && e.message) || "Couldn’t add those people.", "bad");
    }
  }

  function setTab(tab) {
    if (state.saving) return;
    invalidateCheck();
    state.activeTab = tab;
    state.view = "entry";
    state.checkError = "";
    setStatus("");
    renderAll();
  }

  function dialogStale() {
    if (confirming) return false;
    const root = document.getElementById("apRoot");
    const modalEl = document.getElementById("modal");
    return !root || !modalEl || modalEl.hidden;
  }
  function checkStale() {
    if (!dialogActive) return true;
    if (dialogStale()) { cleanupAll(); return true; }
    return false;
  }
  function onHashChange() {
    if (!dialogActive) return;
    const root = document.getElementById("apRoot");
    const wasConfirming = confirming;
    cleanupAll();
    if (root || wasConfirming) {
      const modalEl = document.getElementById("modal");
      if (modalEl && !modalEl.hidden) closeModal();
    }
  }
  function cleanupAll() {
    if (!dialogActive) return;
    dialogActive = false;
    document.removeEventListener("keydown", onDocKey, true);
    document.removeEventListener("click", onDocClick, true);
    window.removeEventListener("hashchange", onHashChange);
    const modal = document.getElementById("modal");
    if (modal) {
      modal.removeEventListener("dragover", onModalDragOver);
      modal.removeEventListener("dragleave", onModalDragLeave);
      modal.removeEventListener("drop", onModalDrop);
    }
  }

  async function requestClose() {
    if (confirming) return;
    if (!isDirty()) { cleanupAll(); closeModal(); return; }
    confirming = true;
    const ok = await confirmDialog("Close without adding these people? What you entered will be lost.", {
      title: "Close without adding?", confirmLabel: "Discard", cancelLabel: "Keep editing", danger: true });
    confirming = false;
    if (!dialogActive) return;
    if (ok) { cleanupAll(); closeModal(); }
    else mountShell();
  }

  const onDocKey = (e) => {
    if (!dialogActive || confirming) return;
    if (checkStale()) return;
    if (e.key === "Escape") {
      e.preventDefault(); e.stopPropagation(); e.stopImmediatePropagation();
      requestClose();
    }
  };
  const onDocClick = (e) => {
    if (!dialogActive || confirming) return;
    if (checkStale()) return;
    const modalEl = document.getElementById("modal");
    const target = e.target;
    const onClose = target && target.closest && target.closest("#modalClose");
    if (onClose || (target === modalEl && modalEl && !modalEl.hidden)) {
      e.preventDefault(); e.stopPropagation(); e.stopImmediatePropagation();
      requestClose();
    }
  };
  const onModalDragOver = (e) => {
    if (!dialogActive) return;
    if (confirming) { e.preventDefault(); return; }
    if (checkStale()) return;
    e.preventDefault();
    if (e.dataTransfer) { try { e.dataTransfer.dropEffect = "copy"; } catch (err) { /* ignore */ } }
    const dz = document.getElementById("apDrop");
    if (dz) dz.classList.add("drag-over");
  };
  const onModalDragLeave = (e) => {
    if (!dialogActive || confirming) return;
    if (checkStale()) return;
    if (e.target !== document.getElementById("modal")) return;
    const dz = document.getElementById("apDrop");
    if (dz) dz.classList.remove("drag-over");
  };
  const onModalDrop = (e) => {
    if (!dialogActive) return;
    if (confirming) { e.preventDefault(); return; }
    if (checkStale()) return;
    e.preventDefault();
    const dz = document.getElementById("apDrop");
    if (dz) dz.classList.remove("drag-over");
    const f = e.dataTransfer && e.dataTransfer.files && e.dataTransfer.files[0];
    if (f) handleFile(f);
  };

  function mountShell() {
    openModal("Add people", `
      <div class="w-add" id="apRoot">
        <div class="w-add-tabs" id="apTabs" role="tablist" aria-label="Ways to add people">
          <button type="button" class="w-add-tab" id="apTab_paste" role="tab" data-tab="paste" aria-selected="true" aria-controls="apPanel">Type or paste</button>
          <button type="button" class="w-add-tab" id="apTab_csv" role="tab" data-tab="csv" aria-selected="false" aria-controls="apPanel" tabindex="-1">Upload CSV</button>
          <button type="button" class="w-add-tab" id="apTab_pick" role="tab" data-tab="pick" aria-selected="false" aria-controls="apPanel" tabindex="-1">Pick from Contacts</button>
        </div>
        <div class="w-tabpanel" id="apPanel" role="tabpanel" aria-labelledby="apTab_paste"></div>
        <div id="apCheckWrap" hidden></div>
        <label class="w-add-skip" for="apSkipOther"><input type="checkbox" class="w-ck" id="apSkipOther"${state.skipOther ? " checked" : ""}> Skip people already in another campaign</label>
        <div class="w-add-status" id="apStatus" role="status" aria-live="polite"></div>
        <div class="modal-actions w-add-actions">
          <span class="w-add-reason" id="apReason" role="status" aria-live="polite"></span>
          <button type="button" class="btn" id="apBack" hidden>Back</button>
          <button type="button" class="btn" id="apCancel">Cancel</button>
          <button type="button" class="btn primary" id="apGo">Continue</button>
        </div>
      </div>`);
    const tabs = $$(".w-add-tab", document.getElementById("apTabs"));
    tabs.forEach((tab) => {
      tab.addEventListener("click", () => {
        if (state.view === "check") return;
        setTab(tab.dataset.tab);
      });
      tab.addEventListener("keydown", (e) => {
        if (state.view === "check") return;
        const idx = tabs.indexOf(tab);
        let next = -1;
        if (e.key === "ArrowRight" || e.key === "ArrowDown") next = (idx + 1) % tabs.length;
        else if (e.key === "ArrowLeft" || e.key === "ArrowUp") next = (idx - 1 + tabs.length) % tabs.length;
        else if (e.key === "Home") next = 0;
        else if (e.key === "End") next = tabs.length - 1;
        if (next >= 0) {
          e.preventDefault();
          const nt = tabs[next];
          setTab(nt.dataset.tab);
          nt.focus();
        }
      });
    });
    document.getElementById("apSkipOther").addEventListener("change", (e) => {
      state.skipOther = !!e.currentTarget.checked;
      if (state.view === "check") runCheck();
    });
    document.getElementById("apCancel").addEventListener("click", requestClose);
    document.getElementById("apBack").addEventListener("click", () => {
      if (state.saving) return;
      if (state.view === "check") {
        state.view = "entry";
        state.checkError = "";
        state.checkResult = null;
        state.checkRequest = null;
        setStatus("");
        renderAll();
      } else if (state.activeTab === "csv" && state.csvView === "map") {
        state.csvView = "source";
        setStatus("");
        renderAll();
      }
    });
    document.getElementById("apGo").addEventListener("click", () => {
      if (state.saving) return;
      if (state.view === "check") { doFinal(); return; }
      if (state.activeTab === "csv" && state.csvView === "source") { runPreview(); return; }
      runCheck();
    });
    renderAll();
  }

  document.addEventListener("keydown", onDocKey, true);
  document.addEventListener("click", onDocClick, true);
  window.addEventListener("hashchange", onHashChange);
  const modal = document.getElementById("modal");
  if (modal) {
    modal.addEventListener("dragover", onModalDragOver);
    modal.addEventListener("dragleave", onModalDragLeave);
    modal.addEventListener("drop", onModalDrop);
  }
  mountShell();
}

/* =====================================================================
   Preview one sequence step for a person in the campaign.
   ===================================================================== */
function openStepPreview(opts) {
  const people = Array.isArray(opts.people) ? opts.people : [];
  const hasPeople = people.length > 0;
  const personLabel = (p) => {
    const name = `${p.first_name || ""} ${p.last_name || ""}`.trim() || p.email || "(no name)";
    return p.email && name !== p.email ? `${name} — ${p.email}` : name;
  };
  const options = people.map((p) =>
    `<option value="${esc(String(p.contact_id))}">${esc(personLabel(p))}</option>`).join("");
  openModal("Preview", `
    ${hasPeople ? `<div class="w-field"><label class="w-label" for="pvContact">Person</label>
      <select id="pvContact">${options}</select></div>` : ""}
    <div class="w-preview-out" id="pvOut"><div class="w-faint">Loading preview…</div></div>
    <div class="modal-actions"><button type="button" class="btn" id="pvClose">Close</button></div>`);
  const closeBtn = document.getElementById("pvClose");
  if (closeBtn) closeBtn.addEventListener("click", closeModal);
  let seq = 0;
  const load = async () => {
    const my = ++seq;
    const out = document.getElementById("pvOut");
    if (!out) return;
    out.innerHTML = `<div class="w-faint">Loading preview…</div>`;
    const sel = document.getElementById("pvContact");
    const cid = hasPeople && sel ? Number(sel.value) : null;
    const body = { subject: opts.subject || "", body: opts.body || "" };
    if (cid) body.contact_id = cid;
    try {
      const r = await api(`/api/campaigns/${opts.campaignId}/preview`, { body, timeout: 60000 });
      if (my !== seq) return;
      const outNow = document.getElementById("pvOut");
      if (!outNow) return;
      const missing = Array.isArray(r.missing) ? r.missing : [];
      const unknown = Array.isArray(r.unknown) ? r.unknown : [];
      const tokenName = (v) => String(v == null ? "" : v)
        .replace(/^\{\{\s*/, "").replace(/\s*\}\}$/, "")
        .replace(/\s+/g, " ").trim();
      const warns = [
        ...missing.map((m) => `<li>No value for this person: ${esc(String(m))}</li>`),
        ...unknown.map((u) => `<li>No such variable: ${esc(tokenName(u))}</li>`),
      ];
      const warnHtml = warns.length
        ? `<div class="w-note warn" role="status"><ul>${warns.join("")}</ul></div>` : "";
      const toParts = [];
      if (r.contact_name) toParts.push(esc(r.contact_name));
      if (r.email) toParts.push(`&lt;${esc(r.email)}&gt;`);
      outNow.innerHTML = `
        ${warnHtml}
        <div class="w-email" style="margin:0">
          <div class="hdr"><span class="k">To</span><span class="v">${toParts.join(" ") || '<span class="w-faint">No person selected</span>'}</span></div>
          <div class="hdr"><span class="k">Subject</span><span class="v w-preview-subj">${esc(r.subject || "")}</span></div>
          <div class="msgbody">${esc(r.body || "")}</div>
        </div>`;
    } catch (e) {
      if (my !== seq) return;
      const outNow = document.getElementById("pvOut");
      if (!outNow) return;
      outNow.innerHTML = `<div class="w-note bad" role="alert">${esc((e && e.message) || "Couldn’t preview this email.")}</div>`;
      toast((e && e.message) || "Couldn’t preview this email.", "bad");
    }
  };
  if (hasPeople) {
    const sel = document.getElementById("pvContact");
    if (sel) sel.addEventListener("change", load);
  }
  load();
}

function resultRow(cls, main, sub, action) {
  return `<li class="w-li"><span class="w-status ${cls}" style="min-width:120px;justify-content:center">${esc(main)}</span>
    <span class="w-grow w-li-sub" style="font-size:13px">${esc(sub)}</span>${action}</li>`;
}

/* =====================================================================
   Review queue — one queue across campaigns; inspect the exact email;
   approve with revision+recipient binding; hold & report changed ones.
   ===================================================================== */
// Run fn over items a few at a time, in order. Hundreds of simultaneous requests
// would exhaust the server's database connections.
async function inBatches(items, size, fn) {
  const out = [];
  for (let i = 0; i < items.length; i += size)
    out.push(...await Promise.all(items.slice(i, i + size).map(fn)));
  return out;
}
NV.review = async (el) => {
  const [mR, skR, cR, sndR] = await Promise.all([
    api("/api/messages?status=pending_approval"),
    api("/api/messages?status=skipped").catch(() => ({ messages: [] })),
    api("/api/campaigns").catch(() => ({ campaigns: [] })),
    api("/api/senders").catch(() => ({ senders: [], domains: [] })),
  ]);
  const msgs = mR.messages || [];
  const skipped = skR.messages || [];
  const campMap = {};
  (cR.campaigns || []).forEach((c) => { campMap[c.id] = c; });
  // Approving an email also approves its follow-ups, so they are shown with it.
  // If they can't be loaded they are not shown, and not approved either.
  const later = {};                 // "campaign:contact" -> its follow-ups
  let repliesSeen = true;
  await inBatches([...new Set(msgs.map((m) => m.campaign_id))].filter((id) => campMap[id]?.step_count > 1), 4, async (id) => {
    try {
      const r = await api(`/api/campaigns/${id}/followups`, { timeout: 30000 });
      r.items.forEach((f) => { (later[`${id}:${f.contact_id}`] = later[`${id}:${f.contact_id}`] || []).push(f); repliesSeen = repliesSeen && r.replies_seen; });
    } catch { /* they will wait in Review when due */ }
  });
  const laterFor = (m) => later[`${m.campaign_id}:${m.contact_id}`] || [];
  // Campaigns waiting here whose From address has no way to send.
  const stuck = [...new Set(msgs.map((m) => m.campaign_id))].map((id) => campMap[id])
    .filter((c) => c && !fromReady(sndR.senders, sndR.domains, c.from_email));

  const emptyHtml = `<div class="w-panel">${emptyState("review", "Nothing to review",
    "When you create drafts in a campaign, they appear here. You’ll see the exact From, To, subject and body before approving.",
    '<a class="btn primary" href="#/campaigns">Go to campaigns</a>')}</div>`;
  if (!msgs.length && !skipped.length) {
    el.innerHTML = wrap(wHead("Review queue", "Every draft waits here for your approval.") + emptyHtml);
    return;
  }
  const who = (m) => `${m.first_name || ""} ${m.last_name || ""}`.trim() || (m.email || "").trim() || "(no name)";
  // Only a first email can be deleted: a deleted follow-up would be re-created
  // by the worker when it comes due, so follow-ups are rejected instead.
  const delBtn = (m) => m.step_number > 1 ? ""
    : `<button class="btn sm danger" data-rv="delete" data-mid="${m.id}" data-name="${esc(who(m))}">Delete</button>`;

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
      <div class="w-draft" data-mid="${m.id}" data-rev="${m.revision}" data-rcpt="${esc(to.toLowerCase())}" data-cid="${cid}" data-co="${m.company_id || 0}">
        <div class="w-draft-head">
          <input type="checkbox" class="w-ck rv-ck" checked onclick="event.stopPropagation()" aria-label="Select the draft to ${esc(name)}">
          <svg viewBox="0 0 24 24" class="ic chev" aria-hidden="true"><path d="M9 6l6 6-6 6"/></svg>
          <span class="w-grow"><span class="w-li-main">${esc(name)}</span>${m.company_name ? ` <span class="w-faint">· ${esc(m.company_name)}</span>` : ""}
            <div class="w-li-sub">${esc(m.subject || "(no subject)")}${laterFor(m).length ? ` <span class="w-faint">+ ${followupCount(laterFor(m).length)}</span>` : ""}</div></span>
          <span class="w-li-sub">${esc(to)}</span>
        </div>
        <div class="w-draft-body"><div><div class="w-email">
          <div class="hdr"><span class="k">From</span><span class="v">${esc(fromName ? fromName + " <" + fromEmail + ">" : fromEmail)}</span></div>
          <div class="hdr"><span class="k">To</span><span class="v">${esc(to || "(no email on contact)")}</span></div>
          <div class="hdr"><span class="k">Subject</span><span class="v">${esc(m.subject || "")}</span></div>
          <div class="msgbody">${esc(m.body || "")}</div>
        </div>${followupPreview(laterFor(m))}
        <div class="w-draft-acts">
          <button class="btn sm" data-rv="reject" data-mid="${m.id}">Reject</button>${delBtn(m)}
        </div></div></div>
      </div>`;
    }).join("");
    return `<div class="w-panel rv-group">
      <div class="w-panel-head"><input type="checkbox" class="w-ck rv-gck" checked aria-label="Select all drafts in ${esc(c.name || "this campaign")}">
        <div class="w-grow"><h2>${esc(c.name || "Campaign")}</h2>
        <div class="w-li-sub">From ${esc(fromName ? fromName + " · " : "")}${esc(fromEmail)}</div></div>
        <span class="w-faint rv-gn"></span></div>
      <div class="w-panel-body flush">${rows}</div></div>`;
  }).join("");

  const senderLine = !stuck.length
    ? `<div class="w-li-sub">Approved emails are sent automatically from the address shown on each campaign, once that campaign is <strong>Active</strong>.</div>`
    : `<div class="w-li-sub">${stuck.map((c) => `<a href="#/campaign/${c.id}">${esc(c.name)}</a>`).join(", ")} ${stuck.length > 1 ? "have" : "has"} no working sender yet. You can approve now; those emails wait until you set one.</div>`;

  // Rejected drafts stay visible so a reject can be undone. Drafts the app
  // skipped itself (the person replied, bounced or opted out) are listed too;
  // restoring those is refused by the server with the reason.
  const SHOWN = 100;
  const rejectedHtml = !skipped.length ? "" : `
    <div class="w-sec"><h2>Rejected · ${skipped.length}</h2>
      <div class="w-panel"><ul class="w-list">${skipped.slice(0, SHOWN).map((m) => `
        <li class="w-li"><span class="w-grow"><span class="w-li-main">${esc(who(m))}</span>
          <div class="w-li-sub">${esc(m.campaign_name || "Campaign")} · ${esc(m.subject || "(no subject)")}</div></span>
          <button class="btn sm" data-rv="restore" data-mid="${m.id}">Restore</button>${delBtn(m)}</li>`).join("")}
      </ul>${skipped.length > SHOWN ? `<div class="w-panel-body w-faint">Showing the ${SHOWN} most recent of ${skipped.length}.</div>` : ""}
      </div>
      <div class="w-hint" style="margin-top:6px">Rejected drafts are never sent, and those people aren’t drafted again in that campaign. Restore one to put it back in the queue.</div></div>`;

  const queueHtml = !msgs.length ? emptyHtml : `
    <div class="w-panel"><div class="w-panel-body">
      <div class="w-row wrap" style="gap:8px">
        <label class="w-row" style="gap:7px;font-size:13px"><input type="checkbox" class="w-ck" id="rvAll" checked> Select all</label>
        ${msgs.some((m) => m.company_id) ? `<select class="w-cosel" id="rvCo" aria-label="Select every draft for a company">${companyOptions(msgs)}</select>` : ""}
        <span class="w-grow" style="flex-basis:0"></span>
        <button class="btn" id="rvReject">Reject selected</button>
        <button class="btn danger" id="rvDelete">Delete selected</button>
        <button class="btn primary" id="rvApprove">Approve <span id="rvN">${msgs.length}</span> selected</button>
      </div>
      ${senderLine}
      ${Object.keys(later).length ? `<div class="w-li-sub">Approving an email also approves its follow-ups. Open an email to read them. They send automatically when due, unless the person replies, bounces or unsubscribes.</div>
        ${repliesSeen ? "" : `<div class="w-li-sub w-fu-warn">${NO_REPLIES_SEEN}</div>`}` : ""}
      <div class="w-note" id="rvResult" hidden style="margin-top:14px"></div>
    </div></div>
    ${groupHtml}`;

  el.innerHTML = wrap(`
    ${wHead("Review queue", "Inspect each email, then approve, reject or delete. Approval binds to the exact wording and recipient you saw — nothing is sent here.")}
    ${modeNote()}
    ${queueHtml}
    ${rejectedHtml}
  `);

  // Reject / restore / delete all go through one bulk endpoint; each draft is
  // handled independently and any that couldn't change come back with a reason.
  const PAST = { reject: "rejected", restore: "restored", delete: "deleted" };
  const actOn = async (action, ids) => {
    try {
      const r = { done: [], failed: [] };     // in parts, so a long queue can't time out
      for (let i = 0; i < ids.length; i += 50) {
        const part = await api("/api/messages/bulk", { body: { action, ids: ids.slice(i, i + 50) }, timeout: 60000 });
        r.done.push(...(part.done || [])); r.failed.push(...(part.failed || []));
      }
      const n = (r.done || []).length, why = {};
      (r.failed || []).forEach((f) => { why[f.reason] = (why[f.reason] || 0) + 1; });
      const problems = Object.keys(why).map((k) => `${why[k]} not ${PAST[action]}: ${k}`).join(" · ");
      toast([n ? `${n} ${PAST[action]}` : "", problems].filter(Boolean).join(" · ") || "Nothing changed",
        n && !problems ? "ok" : "warn");
      if (typeof refreshReviewBadge === "function") refreshReviewBadge();
      navigate();
    } catch (e) { toast(e.message, "bad"); }
  };
  const confirmDelete = (n, name) => confirmDialog(
    (n === 1 ? `Delete the draft to ${name}?` : `Delete ${n} drafts?`) +
    " This can’t be undone. The contact stays, and can be drafted again later." +
    (n > 1 ? "\nFollow-up drafts can’t be deleted; reject those instead." : ""),
    { title: "Delete draft" + (n > 1 ? "s" : ""), confirmLabel: "Delete", danger: true });
  $$("[data-rv]", el).forEach((b) => b.addEventListener("click", async (e) => {
    e.stopPropagation();
    const action = b.dataset.rv, id = parseInt(b.dataset.mid, 10);
    if (action === "delete" && !(await confirmDelete(1, b.dataset.name))) return;
    b.disabled = true;
    actOn(action, [id]);
  }));
  const selectedIds = () => $$(".w-draft", el).filter((d) => d.querySelector(".rv-ck").checked)
    .map((d) => parseInt(d.dataset.mid, 10));
  const bulkBtn = (sel, action, ask) => {
    const btn = $(sel);
    if (btn) btn.addEventListener("click", async () => {
      const ids = selectedIds();
      if (!ids.length) return toast("Select at least one draft", "bad");
      if (!(await ask(ids.length))) return;
      btn.disabled = true;
      actOn(action, ids);
    });
  };
  bulkBtn("#rvReject", "reject", (n) => n === 1 ? true : confirmDialog(
    `Reject ${n} drafts? They won’t be sent, and those people won’t be drafted again in that campaign. You can restore them from the Rejected list.`,
    { title: "Reject drafts", confirmLabel: "Reject" }));
  bulkBtn("#rvDelete", "delete", (n) => confirmDelete(n, "this contact"));

  // expand/collapse a draft to inspect the exact email
  $$(".w-draft-head", el).forEach((h) => h.addEventListener("click", () => {
    h.closest(".w-draft").classList.toggle("open");
  }));
  // The boxes on screen, in the whole queue or in one campaign's panel.
  const cks = (root = el) => $$(".w-draft", root).filter((d) => !d.hidden).map((d) => d.querySelector(".rv-ck"));
  const updateN = () => {
    if (!$("#rvAll")) return;
    $("#rvN").textContent = paintAll($("#rvAll"), cks());
    $$(".rv-group", el).forEach((g) => {
      const boxes = cks(g), on = paintAll(g.querySelector(".rv-gck"), boxes);
      g.hidden = !boxes.length;
      g.querySelector(".rv-gn").textContent = `${on} of ${boxes.length} selected`;
    });
  };
  const tickAll = (root) => (e) => { cks(root).forEach((c) => { c.checked = e.target.checked; }); updateN(); };
  if ($("#rvAll")) $("#rvAll").addEventListener("change", tickAll(el));
  $$(".rv-group", el).forEach((g) => g.querySelector(".rv-gck").addEventListener("change", tickAll(g)));
  $$(".rv-ck", el).forEach((c) => c.addEventListener("change", updateN));
  // Picking a company shows only its drafts, all ticked. A hidden draft is never
  // ticked, so nothing off screen can be approved, rejected or deleted.
  if ($("#rvCo")) $("#rvCo").addEventListener("change", (e) => {
    const co = e.target.value;
    $$(".w-draft", el).forEach((d) => {
      d.hidden = !!co && d.dataset.co !== co;
      if (co) d.querySelector(".rv-ck").checked = !d.hidden;
    });
    updateN();
  });
  updateN();

  // Approve only — never sends. Each approval binds to the exact revision +
  // recipient shown; a draft that changed since the screen loaded is rejected
  // (409) and reported for re-approval. Sending is the worker's job, and only
  // for Active campaigns.
  const runApprove = async () => {
    const chosen = $$(".w-draft", el).filter((d) => d.querySelector(".rv-ck").checked);
    if (!chosen.length) return toast("Select at least one draft", "bad");
    const btn = $("#rvApprove"); btn.disabled = true; const lbl = btn.textContent; btn.textContent = "Approving…";
    const nameById = {}; msgs.forEach((m) => { nameById[m.id] = `${m.first_name || ""} ${m.last_name || ""}`.trim() || m.email; });
    const settled = await inBatches(chosen, 5, (d) => {
      const id = parseInt(d.dataset.mid, 10);
      return api(`/api/messages/${id}/approve`, { body: {
        expected_revision: parseInt(d.dataset.rev, 10),
        expected_recipient: d.dataset.rcpt,
      }}).then(() => ({ id, ok: true }), (e) => ({ id, ok: false, err: e.message }));
    });
    const approved = settled.filter((s) => s.ok).length;
    const failed = settled.filter((s) => !s.ok);
    // Then the follow-ups that were on screen with each approved email.
    const okIds = new Set(settled.filter((s) => s.ok).map((s) => s.id)), perCampaign = {};
    msgs.filter((m) => okIds.has(m.id)).forEach((m) => {
      (perCampaign[m.campaign_id] = perCampaign[m.campaign_id] || []).push(...laterFor(m)); });
    let fuOk = 0, fuLeft = 0;
    for (const [cid, list] of Object.entries(perCampaign)) {
      if (!list.length) continue;
      try { const r = await approveFollowups(cid, list); fuOk += r.approved; fuLeft += r.changed; }
      catch { fuLeft += list.length; }
    }

    const box = $("#rvResult"); box.hidden = false;
    const lines = [];
    if (approved) lines.push(`<strong>${approved}</strong> approved. They’ll send automatically once their campaign is <a href="#/campaigns">Active</a> and the sending worker runs.`);
    if (fuOk) lines.push(`${followupCount(fuOk)} approved too.`);
    if (fuLeft) lines.push(`${followupCount(fuLeft)} couldn’t be approved now and will wait here when due.`);
    if (failed.length) lines.push(`<strong>${failed.length}</strong> couldn’t be approved: ` +
      failed.map((s) => `${esc(nameById[s.id] || ("#" + s.id))} (${esc(s.err || "try again")})`).join(", ") + ".");
    box.className = "w-note " + (approved ? "ok" : "warn");
    box.innerHTML = `${wic("check")}<div>${lines.join(" ") || "Nothing approved."}</div>`;
    toast(approved ? `${approved} approved` : "Nothing approved", approved ? "ok" : "warn");
    btn.disabled = false; btn.textContent = lbl;
    if (typeof refreshReviewBadge === "function") refreshReviewBadge();
    setTimeout(() => navigate(), 1600);   // reload the (now shorter) queue
  };

  if ($("#rvApprove")) $("#rvApprove").addEventListener("click", runApprove);
};

/* =====================================================================
   Replies — answers received through Resend reply domains or mailboxes
   ===================================================================== */
function setRepliesCount(n) {
  const el = document.getElementById("nvRepliesCount");
  if (!el) return;
  const count = Number(n) || 0;
  el.hidden = !count;
  el.textContent = String(count);
}
async function refreshRepliesBadge() {
  try {
    const d = await api("/api/dashboard");
    setRepliesCount(d && d.unread_replies);
  } catch (e) { /* next visit */ }
}
window.refreshRepliesBadge = refreshRepliesBadge;

NV.replies = async (el) => {
  const data = await api("/api/replies?limit=50");
  let replies = Array.isArray(data.replies) ? data.replies.slice() : [];
  let unread = Number(data.unread) || 0;
  let connected = data.connected !== false;
  let hasMore = !!data.has_more;

  el.innerHTML = wrap(`
    <div class="w-row">
      <div class="w-grow">${wHead("Replies", "Answers to your campaign emails.")}</div>
      <div class="w-row wrap">
        <button type="button" class="btn" id="rpCheck">Check now</button>
        <button type="button" class="btn" id="rpReadAll" ${unread > 0 ? "" : "hidden"}>Mark all read</button>
      </div>
    </div>
    <div class="w-panel" id="rpPanel"></div>
    <div class="w-row" style="justify-content:center;margin-top:12px" id="rpMoreWrap" hidden>
      <button type="button" class="btn" id="rpMore">Show more</button>
    </div>`);

  const panel = $("#rpPanel", el);
  const moreWrap = $("#rpMoreWrap", el);
  const moreBtn = $("#rpMore", el);
  const checkBtn = $("#rpCheck", el);
  const readAllBtn = $("#rpReadAll", el);

  const paintUnread = (n) => {
    unread = Math.max(0, Number(n) || 0);
    if (readAllBtn) readAllBtn.hidden = !(unread > 0);
    setRepliesCount(unread);
  };

  const displayName = (r) => r.contact_name || r.from_name || r.from_email || "(no name)";
  const rowHtml = (r) => {
    const isUnread = !r.read;
    return `<button type="button" class="w-reply-row${isUnread ? " is-unread" : ""}" data-reply="${esc(String(r.id))}">
      <span class="w-reply-dot${isUnread ? "" : " is-read"}" aria-hidden="true"></span>
      <span class="w-reply-main">
        <span class="w-reply-top">
          <span class="w-reply-name">${esc(displayName(r))}</span>
          ${r.kind === "auto" ? `<span class="w-reply-tag">Auto-reply</span>` : ""}
          <span class="w-reply-time" title="${esc(fmtDate(r.received_at, true))}">${esc(fmtWhen(r.received_at))}</span>
        </span>
        <span class="w-reply-subj">${esc(r.subject || "(no subject)")}</span>
        ${r.preview ? `<span class="w-reply-prev">${esc(r.preview)}</span>` : ""}
        ${r.campaign_id != null || r.campaign_name ? `<span class="w-reply-camp">${esc(r.campaign_name || "Campaign")}</span>` : ""}
      </span>
    </button>`;
  };

  const paintList = () => {
    if (!replies.length) {
      moreWrap.hidden = true;
      if (!connected) {
        panel.innerHTML = emptyState("mail", "Outreach can't see replies yet",
          `Turn on replies for a Resend domain, or <a href="#/mailbox">connect an inbox</a> to check replies.`,
          '<a class="btn primary" href="#/domain">Turn on replies</a>');
      } else {
        panel.innerHTML = `<div class="w-empty"><div class="w-empty-ic">${wic("inbox", "ic")}</div>
          <h3>No replies yet.</h3> <p>Outreach checks about every 15 minutes.</p></div>`;
      }
      return;
    }
    panel.innerHTML = `<div class="w-reply-list">${replies.map(rowHtml).join("")}</div>`;
    moreWrap.hidden = !hasMore;
  };

  const setLocalRead = (id, read) => {
    const key = String(id);
    replies.forEach((x) => { if (String(x.id) === key) x.read = !!read; });
    const row = Array.from(panel.querySelectorAll("[data-reply]"))
      .find((b) => b.dataset.reply === key);
    if (!row) return;
    row.classList.toggle("is-unread", !read);
    const dot = row.querySelector(".w-reply-dot");
    if (dot) dot.classList.toggle("is-read", !!read);
  };

  const showReplyModal = (r) => {
    const fromHtml = r.from_name
      ? `${esc(r.from_name)}${r.from_email ? ` &lt;${esc(r.from_email)}&gt;` : ""}`
      : esc(r.from_email || "(unknown sender)");
    const campaignHtml = r.campaign_id != null
      ? `<a href="#/campaign/${esc(String(r.campaign_id))}">${esc(r.campaign_name || "Open campaign")}</a>`
      : esc(r.campaign_name || "—");
    const contactHtml = r.contact_id != null
      ? `<a href="#/contact/${esc(String(r.contact_id))}">${esc(r.contact_name || "Open contact")}</a>`
      : "—";
    const target = String(r.reply_to || "").trim() || String(r.from_email || "").trim();
    let subject = String(r.subject || "").trim();
    if (subject && !/^re:/i.test(subject)) subject = "Re: " + subject;
    else if (!subject) subject = "Re:";
    const mailto = target
      ? `mailto:${encodeURIComponent(target)}?subject=${encodeURIComponent(subject)}` : "";
    const atts = Array.isArray(r.attachments) ? r.attachments.filter(Boolean).map(String) : [];
    const attHtml = atts.length ? `
      <div class="w-reply-attach">
        <span class="w-label">Attachments</span>
        <div class="w-reply-attnames">${atts.map((n) => `<span class="w-reply-attname">${esc(n)}</span>`).join("")}</div>
        ${r.source === "resend"
          ? `<a href="https://resend.com/emails" target="_blank" rel="noopener noreferrer">Open attachments in Resend</a>`
          : `<span class="w-hint">Open the attachments in your mailbox.</span>`}
      </div>` : "";
    const note = r.kind === "auto"
      ? "This looks like an automatic reply, so follow-ups were not stopped."
      : "Follow-ups to this person in this campaign were stopped.";
    const ferr = r.forward_error
      ? `<div class="w-note warn">${wic("send")}<div>The email copy couldn't be sent.</div></div>` : "";
    openModal(r.subject ? `Reply: ${r.subject}` : "Reply", `
      <div class="w-reply-detail">
        <div class="w-reply-fields">
          <div><span class="k">From</span><span class="v">${fromHtml}</span></div>
          <div><span class="k">Campaign</span><span class="v">${campaignHtml}</span></div>
          <div><span class="k">Contact</span><span class="v">${contactHtml}</span></div>
          <div><span class="k">Received</span><span class="v">${esc(fmtDate(r.received_at, true))}</span></div>
        </div>
        ${r.kind === "auto" ? `<div><span class="w-reply-tag">Auto-reply</span></div>` : ""}
        <p class="w-hint" style="margin:0">${esc(note)}</p>
        ${ferr}
        <div class="w-reply-subject">${esc(r.subject || "(no subject)")}</div>
        <div class="w-reply-body">${esc(r.body || "")}</div>
        ${attHtml}
      </div>
      <div class="modal-actions">
        ${mailto ? `<a class="btn primary" id="repAnswer" href="${esc(mailto)}">Answer by email</a>` : ""}
        <button type="button" class="btn" id="repUnread">Mark unread</button>
        <button type="button" class="btn danger" id="repDelete">Delete</button>
        <button type="button" class="btn" id="repClose">Close</button>
      </div>`);
    const closeBtn = $("#repClose"), unreadBtn = $("#repUnread"), delBtn = $("#repDelete");
    if (closeBtn) closeBtn.addEventListener("click", closeModal);
    if (unreadBtn) unreadBtn.addEventListener("click", async () => {
      if (unreadBtn.disabled) return;
      unreadBtn.disabled = true;
      const old = unreadBtn.textContent; unreadBtn.textContent = "Saving…";
      try {
        const m = await api(`/api/replies/${encodeURIComponent(String(r.id))}/read`, { body: { read: false } });
        setLocalRead(r.id, false);
        paintUnread(m && typeof m.unread === "number" ? m.unread : unread + 1);
        closeModal();
      } catch (e) {
        toast((e && e.message) || "Something went wrong", "bad");
        if (unreadBtn.isConnected) { unreadBtn.disabled = false; unreadBtn.textContent = old; }
      }
    });
    if (delBtn) delBtn.addEventListener("click", async () => {
      const question = r.source === "resend"
        ? "Delete this reply from Outreach? It stays in Resend."
        : "Delete this reply from Outreach? It stays in your mailbox.";
      const ok = await confirmDialog(question,
        { title: "Delete reply", confirmLabel: "Delete", danger: true });
      if (!ok) { showReplyModal(r); return; }
      try {
        const m = await api(`/api/replies/${encodeURIComponent(String(r.id))}/delete`, { body: {} });
        if (m && typeof m.unread === "number") setRepliesCount(m.unread);
        closeModal();
        toast("Reply deleted", "ok");
        if (window.__navigate) window.__navigate(); else NV.replies(el);
      } catch (e) {
        toast((e && e.message) || "Something went wrong", "bad");
        showReplyModal(r);
      }
    });
  };

  const openReplyDetail = async (id) => {
    let reply;
    try {
      const r = await api(`/api/replies/${encodeURIComponent(String(id))}`);
      reply = r && r.reply ? r.reply : null;
    } catch (e) { toast((e && e.message) || "Couldn’t load this reply", "bad"); return; }
    if (!reply) return toast("Couldn’t load this reply", "bad");
    if (!reply.read) {
      try {
        const m = await api(`/api/replies/${encodeURIComponent(String(id))}/read`, { body: { read: true } });
        reply.read = true;
        setLocalRead(id, true);
        paintUnread(m && typeof m.unread === "number" ? m.unread : Math.max(0, unread - 1));
      } catch (e) { toast((e && e.message) || "Something went wrong", "bad"); }
    }
    showReplyModal(reply);
  };

  panel.addEventListener("click", (e) => {
    const row = e.target.closest("[data-reply]");
    if (!row || !panel.contains(row)) return;
    openReplyDetail(row.dataset.reply);
  });

  if (moreBtn) moreBtn.addEventListener("click", async () => {
    if (moreBtn.disabled || !replies.length) return;
    const before = replies[replies.length - 1].id;
    moreBtn.disabled = true;
    const old = moreBtn.textContent; moreBtn.textContent = "Loading…";
    try {
      const r = await api(`/api/replies?limit=50&before=${encodeURIComponent(String(before))}`);
      const more = Array.isArray(r.replies) ? r.replies : [];
      replies = replies.concat(more);
      hasMore = !!r.has_more;
      if (r.unread != null) paintUnread(r.unread);
      const list = $(".w-reply-list", panel);
      if (list && more.length) list.insertAdjacentHTML("beforeend", more.map(rowHtml).join(""));
      else if (!list) paintList();
      moreWrap.hidden = !hasMore;
    } catch (e) {
      toast((e && e.message) || "Something went wrong", "bad");
    } finally {
      if (moreBtn.isConnected) { moreBtn.disabled = false; moreBtn.textContent = old; }
    }
  });

  if (checkBtn) checkBtn.addEventListener("click", async () => {
    if (checkBtn.disabled) return;
    checkBtn.disabled = true;
    const old = checkBtn.textContent; checkBtn.textContent = "Checking…";
    try {
      const r = await api("/api/replies/check", { body: {} });
      if (r && r.error) toast(r.error, "bad");
      else {
        const n = Number(r && r.new) || 0;
        toast(n > 0 ? `${n} new repl${n === 1 ? "y" : "ies"}` : "No new replies", n > 0 ? "ok" : "");
      }
      if (window.__navigate) window.__navigate(); else NV.replies(el);
    } catch (e) {
      toast((e && e.message) || "Something went wrong", "bad");
      if (checkBtn.isConnected) { checkBtn.disabled = false; checkBtn.textContent = old; }
    }
  });

  if (readAllBtn) readAllBtn.addEventListener("click", async () => {
    if (readAllBtn.disabled) return;
    readAllBtn.disabled = true;
    const old = readAllBtn.textContent; readAllBtn.textContent = "Marking…";
    try {
      await api("/api/replies/read-all", { body: {} });
      toast("All marked read", "ok");
      if (window.__navigate) window.__navigate(); else NV.replies(el);
    } catch (e) {
      toast((e && e.message) || "Something went wrong", "bad");
      if (readAllBtn.isConnected) { readAllBtn.disabled = false; readAllBtn.textContent = old; }
    }
  });

  paintUnread(unread);
  paintList();
};

/* =====================================================================
   Contacts
   ===================================================================== */
function emailChip(status) {
  const map = { valid: ["sent", "valid"], risky: ["sim", "risky"], invalid: ["bounced", "invalid"], unverified: ["neutral", "unverified"] };
  const [cls, lbl] = map[status] || ["neutral", status || "—"];
  return `<span class="w-status ${cls}">${esc(lbl)}</span>`;
}

// Gmail-style avatar: initials on a deterministic color from the name/email.
const AVATAR_COLORS = ["#4254c5", "#1f8a4c", "#b4690e", "#a3344f", "#6a3fb5",
  "#0f7b8a", "#2563a8", "#8a3ab0", "#7a5c00", "#b03a5b", "#2b6d5f", "#5a4bd1"];
function avatarFor(c) {
  const name = `${(c.first_name || "").trim()} ${(c.last_name || "").trim()}`.trim();
  const email = (c.email || "").trim();
  let initials = "?";
  if (name) {
    const p = name.split(/\s+/);
    initials = (p[0][0] + (p.length > 1 ? p[p.length - 1][0] : "")).toUpperCase();
  } else if (email) {
    initials = email.slice(0, 2).toUpperCase();
  }
  const key = (name || email || "?").toLowerCase();
  let h = 0;
  for (let i = 0; i < key.length; i++) h = (h * 31 + key.charCodeAt(i)) >>> 0;
  const color = AVATAR_COLORS[h % AVATAR_COLORS.length];
  return `<span class="w-avatar" style="background:${color}" aria-hidden="true">${esc(initials)}</span>`;
}

NV.contacts = async (el) => {
  const params = new URLSearchParams(location.hash.split("?")[1] || "");
  const q = params.get("q") || "";
  const listId = params.get("list_id") || "";
  // Everyone shows by default. A list_id (or a search) filters the table; the
  // folders stay visible as filters you can also drag people into.
  const qs = [];
  if (q) qs.push("q=" + encodeURIComponent(q));
  if (listId) qs.push("list_id=" + encodeURIComponent(listId));
  const filtered = qs.length > 0;
  const [listData, countData, filtData] = await Promise.all([
    api("/api/lists").catch(() => ({ lists: [] })),
    api("/api/contacts"),            // everyone (+ All badge)
    filtered ? api("/api/contacts?" + qs.join("&"))
             : Promise.resolve(null),
  ]);
  const lists = listData.lists || [];
  const allContacts = countData.contacts || [];
  const allCount = allContacts.length;
  const rows = filtered ? (filtData.contacts || []) : allContacts;
  const activeList = lists.find((l) => String(l.id) === String(listId));
  // Opening a list folder takes you INSIDE it: only that list's contents, with
  // a back button, and the folder strip hidden. The default page (no list) shows
  // everyone plus the folders.
  const inside = !!listId;

  const head = `<div class="w-row"><div class="w-grow">${wHead("Contacts", "Everyone you’ll reach. Open a folder to work inside it, or drag people into one. Target a campaign at a list.")}</div>
    <button class="btn" id="ctListNew">New list</button>
    <button class="btn" data-legacy="#/data">Import CSV</button>
    <button class="btn primary" id="ctNew">Add contact</button></div>`;

  // Folder tiles stay visible as filters. All contacts is the fixed, yellow
  // folder (locked — can't be deleted); user lists are blue drop targets.
  const folder = (href, label, count, on, drop, variant, fixed) =>
    `<a class="w-folder${on ? " on" : ""}" href="${href}"${drop ? ` data-drop="${drop}"` : ""} title="${esc(label)}${fixed ? " (fixed)" : ""}">
      <span class="w-folder-tile">${folderSvg(variant)}${fixed ? `<span class="w-folder-lock" title="Fixed — can’t be deleted">${wic("lock")}</span>` : ""}${count != null ? `<span class="w-folder-badge">${count}</span>` : ""}</span>
      <span class="w-folder-name">${esc(label)}</span></a>`;
  const foldersBar = `${FOLDER_DEFS}<div class="w-folders">
      ${folder("#/contacts", "All contacts", allCount, !listId, "", "yellow", true)}
      ${lists.map((l) => folder("#/contacts?list_id=" + l.id, l.name, l.member_count, String(l.id) === String(listId), String(l.id), "blue", false)).join("")}
    </div>`;

  let body;
  if (!filtered && allCount === 0) {
    body = `<div class="w-panel">${emptyState("users", "No contacts yet",
      "Add the people you want to email — one at a time, by importing a spreadsheet, or by finding companies.",
      '<button class="btn primary" id="ctNew2">Add your first contact</button> <a class="btn" href="#/prospect">Find prospects</a>')}</div>`;
  } else {
    const title = activeList ? activeList.name : (q ? `Search: “${esc(q)}”` : "All contacts");
    const sub = activeList ? activeList.member_count : rows.length;
    const subHead = `<div class="w-row" style="align-items:center;margin:2px 0 12px;gap:12px">
        ${inside ? `<a class="w-backbtn" href="#/contacts">${wic("back")}<span>All contacts</span></a>` : ""}
        <span class="w-grow" style="font-weight:700;font-size:15px">${esc(title)} <span class="w-faint" style="font-weight:500">· ${sub}</span></span>
        ${rows.some((c) => c.company_id) ? `<select class="w-cosel" id="ctCo" aria-label="Select everyone from a company">${companyOptions(rows, params.get("company_id"))}</select>` : ""}
        ${activeList ? `<button class="btn sm ghost danger" id="ctListDel">Delete list</button>` : ""}
      </div>`;
    const trs = rows.map((c) => `
      <tr class="ct-row" draggable="true" data-i="${c.id}" data-co="${c.company_id || 0}" data-name="${esc(`${c.first_name || ""} ${c.last_name || ""}`.trim() || c.email || "contact")}">
        <td style="width:28px"><input type="checkbox" class="w-ck ct-ck" data-i="${c.id}" aria-label="Select ${esc(`${c.first_name || ""} ${c.last_name || ""}`.trim() || c.email || "contact")}"></td>
        <td><div class="ct-name"><span class="w-grip" title="Drag to a folder">${wic("grip")}</span>${avatarFor(c)}<span class="w-li-main">${esc(`${c.first_name || ""} ${c.last_name || ""}`.trim() || "—")}</span></div></td>
        <td>${esc(c.email || "—")} ${c.email ? emailChip(c.email_status) : ""}</td>
        <td>${esc(c.company_name || "—")}</td><td>${esc(c.title || "—")}</td>
        <td class="w-date" title="${esc(fmtDate(c.created_at, true))}">${esc(fmtDate(c.created_at))}</td>
        <td style="text-align:right;white-space:nowrap"><button class="btn sm ghost ct-edit" data-i="${c.id}">Edit</button>${activeList ? ` <button class="btn sm ghost ct-rm" data-i="${c.id}">Remove</button>` : ""}</td></tr>`).join("");
    const emptyMsg = activeList ? "This list has no contacts yet. Drag people from All contacts, or select some and “Add to list”."
      : (q ? `No contacts match “${esc(q)}”.` : "No contacts yet.");
    body = subHead + `<div class="w-panel"><div class="w-panel-body" style="padding-bottom:0">
        <div class="w-row wrap" id="ctBulk" hidden>
          <span class="w-grow"><strong id="ctSelN">0</strong> selected</span>
          <button class="btn sm" id="ctAddToList">Add to list…</button></div>
      </div>
      <div class="w-panel-body flush"><table class="w-table">
      <thead><tr><th><input type="checkbox" class="w-ck" id="ctAll" aria-label="Select everyone shown"></th><th>Name</th><th>Email</th><th>Company</th><th>Title</th><th class="w-date">Added</th><th></th></tr></thead>
      <tbody>${trs || `<tr data-no-page><td colspan="7" class="w-muted" style="padding:20px">${emptyMsg}</td></tr>`}</tbody></table></div>
      <div class="w-pager" id="ctPager" hidden></div></div>`;
  }
  el.innerHTML = wrap(head + (inside ? "" : foldersBar) + body);
  const open = () => openAddContact();
  if ($("#ctNew")) $("#ctNew").addEventListener("click", open);
  if ($("#ctNew2")) $("#ctNew2").addEventListener("click", open);
  if ($("#ctListNew")) $("#ctListNew").addEventListener("click", () => openNewList(lists));
  if ($("#ctFolderNew")) $("#ctFolderNew").addEventListener("click", (e) => { e.preventDefault(); openNewList(lists); });
  $$('[data-legacy]', el).forEach((b) => b.addEventListener("click", () => { location.hash = b.dataset.legacy; }));

  // --- Drag contacts onto a folder to add them to that list. ---
  // When the dragged row is one of the checkbox-selected rows, drag them all.
  let dragIds = [];
  $$(".ct-row", el).forEach((tr) => {
    tr.addEventListener("dragstart", (e) => {
      const id = parseInt(tr.dataset.i, 10);
      const sel = selIds();
      dragIds = sel.includes(id) ? sel : [id];
      tr.classList.add("dragging");
      try {
        e.dataTransfer.effectAllowed = "copy";
        e.dataTransfer.setData("text/plain", dragIds.join(","));
      } catch (_) { /* older browsers */ }
    });
    tr.addEventListener("dragend", () => { tr.classList.remove("dragging"); });
    // Click anywhere on the row (not a control) to edit the contact.
    tr.addEventListener("click", (e) => {
      if (e.target.closest("input, button, a, label, .w-grip")) return;
      const c = byId[tr.dataset.i];
      if (c) openEditContactById(tr.dataset.i);
    });
  });
  $$('[data-drop]', el).forEach((f) => {
    f.addEventListener("dragover", (e) => { e.preventDefault(); f.classList.add("drag-over");
      try { e.dataTransfer.dropEffect = "copy"; } catch (_) {} });
    f.addEventListener("dragleave", () => f.classList.remove("drag-over"));
    f.addEventListener("drop", async (e) => {
      e.preventDefault(); f.classList.remove("drag-over");
      let ids = dragIds;
      if (!ids.length) {
        const raw = (e.dataTransfer.getData("text/plain") || "").split(",").map((n) => parseInt(n, 10)).filter(Boolean);
        ids = raw;
      }
      if (!ids.length) return;
      try {
        const r = await api(`/api/lists/${f.dataset.drop}/contacts`, { body: { contact_ids: ids } });
        const skip = ids.length - (r.added || 0);
        toast(`Added ${r.added || 0}${skip > 0 ? `, ${skip} already in the list` : ""}`, r.added ? "ok" : "");
        navigate();
      } catch (err) { toast(err.message, "bad"); }
    });
  });

  // Selection → bulk "Add to list".
  const selIds = () => $$(".ct-ck", el).filter((c) => c.checked).map((c) => parseInt(c.dataset.i, 10));
  const syncBulk = () => {
    const n = selIds().length; const bar = $("#ctBulk");
    if (!bar) return;
    bar.hidden = n === 0; const t = $("#ctSelN"); if (t) t.textContent = n;
    paintAll($("#ctAll"), shownCks());
  };
  const shownCks = () => $$(".ct-row", el).filter((r) => !r.hidden).map((r) => r.querySelector(".ct-ck"));
  if ($("#ctAll")) $("#ctAll").addEventListener("change", (e) => {
    shownCks().forEach((c) => { c.checked = e.target.checked; });
    syncBulk();
  });
  // Picking a company shows only its people, all ticked. Nobody hidden stays ticked.
  const pickCompany = () => {
    const co = $("#ctCo").value;
    $$(".ct-row", el).forEach((r) => {
      r.hidden = !!co && r.dataset.co !== co;
      if (co) r.querySelector(".ct-ck").checked = !r.hidden;
    });
    pageTableRows(el.querySelector("tbody"), 50, $("#ctPager"));
    syncBulk();
  };
  if ($("#ctCo")) $("#ctCo").addEventListener("change", pickCompany);
  $$(".ct-ck", el).forEach((c) => c.addEventListener("change", syncBulk));
  if ($("#ctAddToList")) $("#ctAddToList").addEventListener("click", () => openAddToList(selIds(), lists));

  // Edit a contact (reuses the contact form in edit mode).
  const byId = {}; rows.forEach((c) => { byId[c.id] = c; });
  $$(".ct-edit", el).forEach((b) => b.addEventListener("click", () => {
    const c = byId[b.dataset.i];
    if (c) openEditContactById(b.dataset.i);
  }));

  // Remove from the active list.
  $$(".ct-rm", el).forEach((b) => b.addEventListener("click", async () => {
    try {
      await api(`/api/lists/${listId}/contacts/${b.dataset.i}`, { method: "DELETE" });
      toast("Removed from list", "ok"); navigate();
    } catch (e) { toast(e.message, "bad"); }
  }));

  // Delete the whole list (not the contacts — they stay in All contacts).
  if ($("#ctListDel")) $("#ctListDel").addEventListener("click", async () => {
    if (!(await confirmDialog(`Delete the list “${activeList.name}”? The contacts stay in All contacts.`))) return;
    try {
      await api(`/api/lists/${listId}`, { method: "DELETE" });
      toast("List deleted", "ok"); location.hash = "#/contacts";
    } catch (e) { toast(e.message, "bad"); }
  });

  // Paginate the (possibly long) contact table.
  if ($("#ctCo") && $("#ctCo").value) pickCompany();
  else pageTableRows(el.querySelector("tbody"), 50, $("#ctPager"));
};

function openNewList(existing) {
  openModal("New list", `
    <div class="w-field"><label class="w-label">List name</label>
      <input type="text" id="nl_name" placeholder="e.g. Warm leads, Austin dentists"></div>
    <div class="modal-actions"><button class="btn" id="nl_cancel">Cancel</button>
      <button class="btn primary" id="nl_save">Create list</button></div>`);
  $("#nl_cancel").addEventListener("click", closeModal);
  $("#nl_save").addEventListener("click", async () => {
    const name = $("#nl_name").value.trim();
    if (!name) return toast("Name the list", "bad");
    try {
      const r = await api("/api/lists", { body: { name } });
      closeModal(); toast("List created", "ok"); location.hash = "#/contacts?list_id=" + r.id;
    } catch (e) { toast(e.message, "bad"); }
  });
}

function openAddToList(ids, lists) {
  if (!ids.length) return toast("Select at least one contact", "bad");
  const opts = (lists || []).map((l) => `<option value="${l.id}">${esc(l.name)} (${l.member_count})</option>`).join("");
  openModal(`Add ${ids.length} contact${ids.length === 1 ? "" : "s"} to a list`, `
    <div class="w-field"><label class="w-label">Existing list</label>
      <select id="al_list" ${lists.length ? "" : "disabled"}>${opts || "<option>No lists yet</option>"}</select></div>
    <div class="w-faint" style="margin:6px 0">or</div>
    <div class="w-field"><label class="w-label">New list</label>
      <input type="text" id="al_new" placeholder="Create a new list instead"></div>
    <div class="modal-actions"><button class="btn" id="al_cancel">Cancel</button>
      <button class="btn primary" id="al_save">Add</button></div>`);
  $("#al_cancel").addEventListener("click", closeModal);
  $("#al_save").addEventListener("click", async () => {
    const newName = $("#al_new").value.trim();
    try {
      let lid;
      if (newName) {
        const r = await api("/api/lists", { body: { name: newName, contact_ids: ids } });
        lid = r.id;
        closeModal(); toast(`Created “${newName}” with ${r.added}`, "ok");
        location.hash = "#/contacts?list_id=" + lid; return;
      }
      lid = $("#al_list").value;
      if (!lid) return toast("Pick a list or name a new one", "bad");
      const r = await api(`/api/lists/${lid}/contacts`, { body: { contact_ids: ids } });
      const skip = ids.length - (r.added || 0);
      closeModal(); toast(`Added ${r.added || 0}${skip > 0 ? `, ${skip} already in the list` : ""}`, "ok"); navigate();
    } catch (e) { toast(e.message, "bad"); }
  });
}

function openAddContact() { openContactForm(); }

async function openEditContactById(contactId, onRemove) {
  try {
    const full = await api(`/api/contacts/${contactId}`);
    openContactForm(full.contact || full, null, onRemove);
  } catch (e) { toast(e.message, "bad"); }
}

// Add or edit a contact. With a contact, it's edit mode (PUT + a Delete
// option); without, it's add mode (POST, then land on All contacts). Given a
// `company`, the new contact is added to it and the page stays where it is.
// `onRemove` (from a campaign) replaces Delete with Remove from campaign.
function openContactForm(contact, company, onRemove) {
  const editing = !!(contact && contact.id);
  const c = contact || {};
  const v = (x) => esc(x || "");
  const customLoaded = editing && c.custom && typeof c.custom === "object";
  const customEntries = customLoaded
    ? Object.entries(c.custom).filter(([k]) => k != null && k !== "") : [];
  const customHtml = customEntries.length ? `<div class="w-field w-custom-vars">
      <div class="w-label">Custom variables</div>
      ${customEntries.map(([name, val], i) => `<div class="w-field w-custom-var">
        <label class="w-label" for="ac_custom_${i}">${esc(name)}</label>
        <input type="text" id="ac_custom_${i}" data-custom-key="${esc(name)}" maxlength="2000" value="${esc(val == null ? "" : val)}">
      </div>`).join("")}
    </div>` : "";
  openModal(editing ? "Edit contact" : company ? `Add contact — ${company.name}` : "Add contact", `
    <div class="w-grid2">
      <div class="w-field"><label class="w-label">First name</label><input type="text" id="ac_first" value="${v(c.first_name)}"></div>
      <div class="w-field"><label class="w-label">Last name</label><input type="text" id="ac_last" value="${v(c.last_name)}"></div>
    </div>
    <div class="w-field"><label class="w-label">Email</label><input type="email" id="ac_email" value="${v(c.email)}"></div>
    <div class="w-field"><label class="w-label">Title</label><input type="text" id="ac_title" placeholder="e.g. Head of Marketing" value="${v(c.title)}"></div>
    ${customHtml}
    ${editing ? historyHtml(c.created_at, "Added", true) : ""}
    <div class="modal-actions">
      ${editing ? `<button class="btn ghost danger" id="ac_delete" style="margin-right:auto">${onRemove ? "Remove from campaign" : "Delete"}</button>` : ""}
      <button class="btn" id="ac_cancel">Cancel</button>
      <button class="btn primary" id="ac_save">${editing ? "Save changes" : "Add contact"}</button></div>`);
  $("#ac_cancel").addEventListener("click", closeModal);
  if (editing) wireHistory($("#modalBody"), `/api/contacts/${c.id}`);

  if (editing) $("#ac_delete").addEventListener("click", async () => {
    if (onRemove) return onRemove();
    if (!(await confirmDialog(`Delete ${`${c.first_name || ""} ${c.last_name || ""}`.trim() || c.email || "this contact"}? This erases them everywhere: contacts, lists and campaigns, with their drafts and email history. This can’t be undone.`,
      { title: "Delete contact", confirmLabel: "Delete", danger: true }))) return;
    try {
      await api(`/api/contacts/${c.id}`, { method: "DELETE" });
      closeModal(); toast("Contact deleted", "ok"); navigate();
    } catch (e) { toast(e.message, "bad"); }
  });

  $("#ac_save").addEventListener("click", async () => {
    const first = $("#ac_first").value.trim();
    const email = $("#ac_email").value.trim();
    if (!first && !email) return toast("Add a first name or an email", "bad");
    const body = {
      first_name: first, last_name: $("#ac_last").value.trim(),
      email, title: $("#ac_title").value.trim() };
    if (editing && customLoaded && customEntries.length) {
      const custom = {};
      $$("#modalBody [data-custom-key]").forEach((inp) => {
        custom[inp.dataset.customKey] = inp.value.slice(0, 2000);
      });
      body.custom = custom;
    }
    try {
      if (editing) {
        await api(`/api/contacts/${c.id}`, { method: "PUT", body });
        closeModal(); toast("Contact updated", "ok"); navigate();
      } else {
        if (company) body.company_id = company.id;
        await api("/api/contacts", { body });
        closeModal(); toast(company ? `Contact added to ${company.name}` : "Contact added", "ok");
        if (company) return navigate();
        // Land on All contacts (the default Contacts view) so it's visible.
        if (location.hash === "#/contacts" || location.hash === "#/contact") navigate();
        else location.hash = "#/contacts";
      }
    } catch (e) { toast(e.message, "bad"); }
  });
}

// "https://www.acme.com/about" -> "acme.com"; "" when it isn't a web address.
function siteDomain(v) {
  try {
    const u = new URL(/^[a-z][a-z0-9+.-]*:/i.test(v) ? v : "https://" + v);
    const host = u.hostname.replace(/^www\./, "");
    return /^https?:$/.test(u.protocol) && /^([a-z0-9-]+\.)+[a-z][a-z0-9-]+$/.test(host) ? host : "";
  } catch (e) { return ""; }
}
const SOCIAL_SITES = /(^|\.)(facebook|fb|instagram|linkedin|twitter|x|tiktok|youtube|linktr)\.(com|ee|me)$/;

// Add or edit a company. `rows` is the loaded list, to catch duplicates.
function openCompanyForm(company, rows) {
  const c = company || {}, editing = !!c.id;
  const v = (x) => esc(x || "");
  const site = c.website || c.domain || "";
  openModal(editing ? "Edit company" : "Add company", `
    <div class="w-field"><label class="w-label" for="co_name">Company name</label><input type="text" id="co_name" maxlength="200" value="${v(c.name)}"></div>
    <div class="w-field"><label class="w-label" for="co_site">Website or domain</label><input type="text" id="co_site" maxlength="300" placeholder="e.g. acme.com" value="${v(site)}">
      <div class="w-hint">Find contacts reads this site to look for people and emails.</div></div>
    <div class="w-field"><label class="w-label" for="co_ind">Industry</label><input type="text" id="co_ind" maxlength="100" value="${v(c.industry)}"></div>
    <div class="w-field"><label class="w-label" for="co_loc">Location</label>${locationPickerHtml("co_loc", c.location)}</div>
    ${editing ? '<div class="w-field"><div class="w-label">Contacts</div><div id="co_people" class="w-hint">Loading…</div></div>' : ""}
    ${editing ? historyHtml(c.created_at) : ""}
    <div class="modal-actions">
      ${editing ? '<button class="btn ghost danger" id="co_delete" style="margin-right:auto">Delete</button>' : ""}
      <button class="btn" id="co_cancel">Cancel</button>
      <button class="btn primary" id="co_save">${editing ? "Save changes" : "Add company"}</button></div>`);
  $("#co_cancel").addEventListener("click", closeModal);
  if (editing) wireHistory($("#modalBody"), `/api/companies/${c.id}`);
  const place = wireLocationPicker("co_loc", c, () => ({
    name: $("#co_name").value.trim(), site: siteDomain($("#co_site").value.trim()) }));
  if (editing) place.detect(true);
  ["co_name", "co_site"].forEach((f) => $("#" + f).addEventListener("change", () => place.detect(true)));

  if (editing) api(`/api/companies/${c.id}`).then((full) => {
    const box = $("#co_people");
    if (!box) return;
    const people = full.contacts || [];
    box.innerHTML = `<div class="w-row" style="gap:8px;margin-bottom:8px">${people.length ? "" : "<span>No contacts yet.</span>"}
        <button type="button" class="btn sm" id="co_addp">Add contact</button>${
        people.length ? `<a class="btn sm" id="co_all" href="#/contacts?company_id=${c.id}">Select all in Contacts</a>` : ""}</div>`
      + people.map((p, i) => `<button type="button" class="w-person" data-i="${i}"><span class="w-li-main">${
      esc(`${p.first_name || ""} ${p.last_name || ""}`.trim() || p.email || "(unnamed)")}</span><span>${
      esc([p.title, p.email].filter(Boolean).join(" · "))}</span></button>`).join("");
    if ($("#co_all")) $("#co_all").addEventListener("click", closeModal);
    $$("[data-i]", box).forEach((b) => b.addEventListener("click", () => {
      const person = people[+b.dataset.i];
      if (person && person.id != null) openEditContactById(person.id);
    }));
    $("#co_addp").addEventListener("click", () => openContactForm(null, c));
  }).catch(() => { const box = $("#co_people"); if (box) box.textContent = "Couldn't load the contacts."; });

  if (editing) $("#co_delete").addEventListener("click", async () => {
    // Its contacts go with it, and so do their drafts and history.
    const n = c.contact_count || 0;
    const what = n ? ` This also deletes its ${n} contact${n === 1 ? "" : "s"}, with their drafts and email history.` : "";
    if (!(await confirmDialog(`Delete ${c.name}?${what} This can't be undone.`,
      { title: "Delete company", confirmLabel: "Delete", danger: true }))) return;
    try {
      await api(`/api/companies/${c.id}`, { method: "DELETE" });
      closeModal(); toast("Company deleted", "ok"); navigate();
    } catch (e) { toast(e.message, "bad"); }
  });

  $("#co_save").addEventListener("click", async () => {
    const name = $("#co_name").value.trim(), typed = $("#co_site").value.trim();
    if (!name) return toast("A company name is required", "bad");
    const btn = $("#co_save");
    btn.disabled = true;
    await place.settled();
    if (!document.contains(btn)) return;        // closed while the address was looked up
    btn.disabled = false;
    const pin = place.pin();
    const body = { name, industry: $("#co_ind").value.trim() || null, location: $("#co_loc").value.trim() || null,
      lat: pin ? pin.lat : null, lon: pin ? pin.lon : null };
    if (!editing || typed !== site) {
      const domain = typed ? siteDomain(typed) : null;
      if (domain === "") return toast("That doesn't look like a web address. Try something like acme.com", "bad");
      if (domain && SOCIAL_SITES.test(domain)) return toast("Use the company's own website. Social pages can't be read for contacts", "bad");
      Object.assign(body, { domain, website: typed || null });
    }
    const domain = "domain" in body ? body.domain : c.domain;
    if (rows.some((r) => r.id !== c.id && r.name.toLowerCase() === name.toLowerCase() && (r.domain || "") === (domain || "")))
      return toast("You already have a company with that name and website", "bad");
    try {
      if (editing) await api(`/api/companies/${c.id}`, { method: "PUT", body });
      else await api("/api/companies", { body });
      closeModal(); toast(editing ? "Company updated" : "Company added", "ok"); navigate();
    } catch (e) { toast(e.message, "bad"); }
  });
}

/* =====================================================================
   Companies — list + website enrichment (review sources before saving)
   ===================================================================== */
NV.companies = async (el) => {
  const data = await api("/api/companies");
  const rows = data.companies || [];
  const head = `<div class="w-row"><div class="w-grow">${wHead("Companies", "Organizations in your workspace. Pull contacts from a company’s website.")}</div>
    <a class="btn" href="#/prospect">Find companies</a>
    <button class="btn primary" id="coNew">Add company</button></div>`;
  let body;
  if (!rows.length) {
    body = `<div class="w-panel">${emptyState("building", "No companies yet",
      "Find companies on the map by what they do and where they are, then add the ones you want.",
      '<a class="btn primary" href="#/prospect">Find prospects</a>')}</div>`;
  } else {
    const trs = rows.map((c) => `
      <tr data-co="${c.id}" class="w-clickrow"><td><button type="button" class="w-rowlink" data-co-edit="${c.id}">${esc(c.name)}</button>
        ${c.domain ? `<div class="w-li-sub" style="font-family:var(--w-mono)">${esc(c.domain)}</div>` : ""}</td>
        <td data-l="Industry">${esc(c.industry || "—")}</td><td data-l="Location">${esc(c.location || "—")}</td><td data-l="Contacts">${c.contact_count || 0}</td>
        <td data-l="Added" class="w-date" title="${esc(fmtDate(c.created_at, true))}">${esc(fmtDate(c.created_at))}</td>
        <td class="w-cell-actions">${c.domain || c.website
          ? `<button class="btn sm" data-enrich="${c.id}" data-name="${esc(c.name)}">Find contacts</button>`
          : `<button class="btn sm" data-co-edit="${c.id}" data-focus="co_site">Add website</button>`}
          <button class="btn sm" data-co-contact="${c.id}">Add contact</button>
          <button class="btn sm" data-co-edit="${c.id}" aria-label="Edit ${esc(c.name)}">Edit</button></td></tr>`).join("");
    body = `<div class="w-panel w-panel-body flush"><table class="w-table w-cotable">
      <thead><tr><th>Company</th><th>Industry</th><th>Location</th><th>Contacts</th><th class="w-date">Added</th><th></th></tr></thead>
      <tbody>${trs}</tbody></table></div>
      <div class="w-pager" id="coPager" hidden></div>`;
  }
  el.innerHTML = wrap(head + body);
  $$("[data-enrich]", el).forEach((b) => b.addEventListener("click", () => enrichCompany(parseInt(b.dataset.enrich, 10), b.dataset.name)));
  const byId = (id) => rows.find((c) => c.id === parseInt(id, 10));
  $("#coNew").addEventListener("click", () => openCompanyForm(null, rows));
  $$("[data-co-contact]", el).forEach((b) => b.addEventListener("click", () => openContactForm(null, byId(b.dataset.coContact))));
  $$("[data-co-edit]", el).forEach((b) => b.addEventListener("click", () => {
    openCompanyForm(byId(b.dataset.coEdit), rows);
    if (b.dataset.focus) $("#" + b.dataset.focus).focus();
  }));
  // The rest of the row opens the company too, unless text is being selected.
  $$("tr[data-co]", el).forEach((tr) => tr.addEventListener("click", (e) => {
    if (!e.target.closest("button, a") && !String(getSelection())) openCompanyForm(byId(tr.dataset.co), rows);
  }));
  pageTableRows(el.querySelector("tbody"), 50, $("#coPager"));
};

async function enrichCompany(id, name) {
  openModal(`Find contacts — ${name}`, `<div class="w-note">${wic("search")}<div>Finding contacts…</div></div>`);
  let r;
  try { r = await api(`/api/companies/${id}/enrich`, { body: {}, timeout: 60000 }); }
  catch (e) { $("#modalBody").innerHTML = `<div class="w-note bad">${wic("search")}<div>${esc(e.message)}</div></div>
    <div class="modal-actions"><button class="btn" onclick="closeModal()">Close</button></div>`; return; }
  const sugg = r.suggestions || [];
  const pages = (r.pages_read || []).length;
  // A shared address such as info@ is offered too, but only saved if ticked.
  const inbox = r.company_inbox;
  if (!sugg.length && !inbox) {
    $("#modalBody").innerHTML = `<p class="w-muted">No people found on the site (${pages} page(s) read). ${esc(r.disclaimer || "")}</p>
      <div class="modal-actions"><button class="btn" id="en_close">Close</button></div>`;
    $("#en_close").addEventListener("click", closeModal); return;
  }
  const items = sugg.map((p, i) => {
    const nm = `${p.first_name || ""} ${p.last_name || ""}`.trim() || p.email || "(unnamed)";
    const src = p.source || "";
    const isUrl = /^https?:\/\//i.test(src);
    const host = isUrl ? ((() => { try { return new URL(src).hostname; } catch (e) { return src; } })()) : "";
    const conf = (p.confidence != null && p.confidence !== "") ? ` · ${esc(String(p.confidence))}% confidence` : "";
    const srcLine = isUrl
      ? `Found on <a href="${esc(src)}" target="_blank" rel="noopener noreferrer">${esc(host)} ↗</a>`
      : `Via ${esc(src || "provider")}${conf}`;
    return `<label class="w-li" style="align-items:flex-start;cursor:pointer">
      <input type="checkbox" class="w-ck en-ck" data-i="${i}" ${p.existing ? "disabled" : "checked"} style="margin-top:3px">
      <span class="w-grow"><span class="w-li-main">${esc(nm)}${p.existing ? ' <span class="w-faint">(already saved)</span>' : ""}</span>
        <div class="w-li-sub">${esc(p.title || "—")}${p.email ? " · " + esc(p.email) : ""}</div>
        <div class="w-li-sub">${srcLine}</div></span></label>`;
  }).join("");
  const provNote = r.provider ? ` Includes ${esc(String(r.provider_added || 0))} from ${esc(r.provider)} (your key).` : "";
  $("#modalBody").innerHTML = `
    <div class="w-note warn" style="margin-bottom:12px">${wic("search")}<div>${esc(r.disclaimer || "Review before saving.")}${provNote}</div></div>
    <div class="w-panel w-panel-body flush" style="margin-bottom:14px"><div class="w-list">${items}${inbox ? `
      <label class="w-li" style="align-items:flex-start;cursor:pointer">
        <input type="checkbox" class="w-ck" id="en_inbox" style="margin-top:3px">
        <span class="w-grow"><span class="w-li-main">${esc(inbox)}</span>
          <div class="w-li-sub">Company’s shared inbox, not a particular person.</div></span></label>` : ""}</div></div>
    <div class="modal-actions"><button class="btn" id="en_cancel">Cancel</button>
      <button class="btn primary" id="en_save">Save selected</button></div>`;
  $("#en_cancel").addEventListener("click", closeModal);
  $("#en_save").addEventListener("click", async () => {
    const people = $$(".en-ck", $("#modalBody")).filter((c) => c.checked && !c.disabled).map((c) => sugg[parseInt(c.dataset.i, 10)]);
    if ($("#en_inbox")?.checked) people.push({ email: inbox });
    if (!people.length) return toast("Select at least one person", "bad");
    try {
      const res = await api(`/api/companies/${id}/enrich/save`, { body: { people } });
      closeModal();
      toast(`Saved ${(res.created || []).length} contact(s)` + (res.skipped && res.skipped.length ? `, ${res.skipped.length} skipped` : ""), "ok");
      navigate();
    } catch (e) { toast(e.message, "bad"); }
  });
}

/* =====================================================================
   Find prospects (OpenStreetMap) — light-theme mirror of the legacy flow
   ===================================================================== */
NV.prospect = async (el) => {
  const aiBox = AI_DRAFTING ? `
    <div class="w-panel"><div class="w-panel-body">
      <label class="w-label" for="pr_desc">Describe your ideal customer <span class="w-faint">AI</span></label>
      <textarea id="pr_desc" rows="2" placeholder="e.g. cosmetic dental clinics in Austin, Texas"></textarea>
      <div class="w-row" style="margin-top:10px"><button class="btn sm" id="pr_plan">Plan with AI</button>
        <span class="w-faint" id="pr_plan_note">AI fills the search below and can pick the best matches after you search.</span></div>
    </div></div>` : "";
  el.innerHTML = wrap(`
    ${wHead("Find prospects", "Search OpenStreetMap for companies by what they do and where they are, then add the ones you want. Free, no API key.")}
    ${aiBox}
    <div class="w-panel"><div class="w-panel-body">
      <div class="w-grid2">
        <div class="w-field"><label class="w-label">What (keyword)</label><input type="text" id="pr_kw" placeholder="e.g. dentist, law firm, agency"></div>
        <div class="w-field"><label class="w-label">Where</label><input type="text" id="pr_loc" placeholder="e.g. Austin, Texas"></div>
      </div>
      <div class="w-row"><button class="btn primary" id="pr_go">Search</button>
        <span class="w-faint">Big areas can be slow — narrow the location if it times out.</span></div>
    </div></div>
    <div id="pr_out"></div>`);
  if (window.NOVA_ICP) {
    const icp = window.NOVA_ICP;
    window.NOVA_ICP = null;
    const desc = $("#pr_desc");
    if (desc && typeof icp.description === "string") desc.value = icp.description;
    if ($("#pr_kw") && typeof icp.keyword === "string") $("#pr_kw").value = icp.keyword;
    if ($("#pr_loc") && typeof icp.location === "string") $("#pr_loc").value = icp.location;
  }
  const out = $("#pr_out");
  let currentCands = [];
  const describe = () => ($("#pr_desc") && $("#pr_desc").value.trim()) || "";

  if ($("#pr_plan")) $("#pr_plan").addEventListener("click", async () => {
    const description = describe();
    if (!description) return toast("Describe who you want to find first", "bad");
    const b = $("#pr_plan"); b.disabled = true; const l = b.textContent; b.textContent = "Thinking…";
    try {
      const r = await api("/api/prospect/ai-plan", { body: { description } });
      if (r.keyword) $("#pr_kw").value = r.keyword;
      if (r.location) $("#pr_loc").value = r.location;
      if (r.note) $("#pr_plan_note").textContent = r.note;
      toast("AI filled the search — review and search", "ok");
    } catch (e) { toast(e.message, "bad"); }
    finally { b.disabled = false; b.textContent = l; }
  });

  $("#pr_go").addEventListener("click", async () => {
    const keyword = $("#pr_kw").value.trim();
    const location = $("#pr_loc").value.trim();
    if (!location) return toast("Enter a location", "bad");
    const btn = $("#pr_go"); btn.disabled = true; const lbl = btn.textContent; btn.textContent = "Searching…";
    out.innerHTML = `<div class="w-sec"><div class="w-note">${wic("search")}<div>Searching OpenStreetMap…</div></div></div>`;
    try {
      const r = await api("/api/prospect/search", { body: { keyword, location, limit: 25 }, timeout: 70000 });
      currentCands = r.candidates || [];
      renderProspects(currentCands, {});
    } catch (e) { out.innerHTML = ""; toast(e.message, "bad"); }
    finally { btn.disabled = false; btn.textContent = lbl; }
  });

  function renderProspects(cands, reasons) {
    reasons = reasons || {};
    if (!cands.length) { out.innerHTML = `<div class="w-sec"><div class="w-panel">${emptyState("search", "No companies found", "Try a broader keyword or a different location.", "")}</div></div>`; return; }
    const anyPick = Object.keys(reasons).length > 0;
    const rows = cands.map((c, i) => {
      const reason = reasons[i];
      const checked = anyPick ? (reason != null ? "checked" : "") : "checked";
      return `<label class="w-li" style="cursor:pointer;align-items:flex-start">
        <input type="checkbox" class="w-ck pr-ck" data-i="${i}" ${checked} style="margin-top:3px">
        <span class="w-grow"><span class="w-li-main">${esc(c.name)}${reason != null ? ' <span class="w-status review" style="margin-left:6px">AI pick</span>' : ""}</span>
          <div class="w-li-sub">${c.domain ? `<span style="font-family:var(--w-mono)">${esc(c.domain)}</span> · ` : ""}${esc(c.industry || "—")}${c.location ? " · " + esc(c.location) : ""}</div>
          ${reason ? `<div class="w-li-sub" style="color:var(--w-accent)">${esc(reason)}</div>` : ""}</span></label>`;
    }).join("");
    const pickBtn = AI_DRAFTING ? `<button class="btn sm" id="pr_pick">Pick best with AI</button>` : "";
    out.innerHTML = `<div class="w-sec"><div class="w-panel">
      <div class="w-panel-head"><div class="w-grow"><h2>${cands.length} found${anyPick ? ` · ${Object.keys(reasons).length} AI-picked` : ""}</h2></div>
        ${pickBtn}<button class="btn primary sm" id="pr_add">Add selected to Companies</button></div>
      <div class="w-list">${rows}</div></div></div>`;
    if ($("#pr_pick")) $("#pr_pick").addEventListener("click", async () => {
      const description = describe();
      if (!description) return toast("Describe your ideal customer (top of page) so AI can pick", "bad");
      const b = $("#pr_pick"); b.disabled = true; const l = b.textContent; b.textContent = "Picking…";
      try {
        const r = await api("/api/prospect/ai-pick", { body: { description, candidates: cands } });
        const picks = r.picks || [];
        if (!picks.length) { toast("AI found no strong matches — select manually", "warn"); return; }
        const rmap = {}; picks.forEach((p) => { rmap[p.index] = p.reason || "good fit"; });
        // Picked first, in the AI's order, then the rest.
        const order = picks.map((p) => p.index).concat(
          cands.map((_, i) => i).filter((i) => rmap[i] == null));
        const reordered = order.map((i) => cands[i]);
        const remap = {}; order.forEach((orig, newIdx) => { if (rmap[orig] != null) remap[newIdx] = rmap[orig]; });
        currentCands = reordered;
        renderProspects(reordered, remap);
        toast(`AI picked ${picks.length} of ${r.evaluated}`, "ok");
      } catch (e) { toast(e.message, "bad"); }
      finally { if ($("#pr_pick")) { b.disabled = false; b.textContent = l; } }
    });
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

/* =====================================================================
   Remaining screens ported into the new view (so nothing falls back to
   the legacy page): Guide, Suppressions, Import/Export, Members, Domain.
   ===================================================================== */

NV.__notfound = async (el) => {
  el.innerHTML = wrap(`<div class="w-panel">${emptyState("search", "This page isn’t here",
    "That link doesn’t match a screen in the workspace.",
    '<a class="btn primary" href="#/home">Back to Home</a>')}</div>`);
};
NV.company = (el) => NV.companies(el);     // legacy deep links → company list
NV.contact = (el) => NV.contacts(el);
NV.roadmap = (el) => NV.home(el);

/* ---- Guide ---- */
NV.guide = async (el) => {
  const step = (n, title, body) => `<li class="w-li" style="align-items:flex-start">
    <span class="w-next-ic" style="width:30px;height:30px;border-radius:8px">${n}</span>
    <span class="w-grow"><span class="w-li-main">${esc(title)}</span><div class="w-li-sub">${body}</div></span></li>`;
  el.innerHTML = wrap(`
    ${wHead("Guide", "The short version: connect your mailbox, add who you’re emailing, create drafts, review, send. Nothing is ever emailed until you approve it.")}
    <div class="w-panel"><ul class="w-list">
      ${step(1, "Connect your mailbox", 'In <a href="#/mailbox">My Mailbox</a>, add the email you send from. Gmail/Workspace use an app password (explained there). Verify it so you can send and check replies.')}
      ${step(2, "Add contacts", 'Add people in <a href="#/contacts">Contacts</a>, import a CSV in <a href="#/data">Import/Export</a>, or discover companies in <a href="#/prospect">Find prospects</a>.')}
      ${step(3, "Create a campaign", 'In <a href="#/campaigns">Campaigns</a>, make a campaign and generate drafts for eligible contacts. Suppressed or email-less contacts are skipped.')}
      ${step(4, "Review & approve", 'The <a href="#/review">Review queue</a> shows the exact From, To, subject and body. Approving does NOT send — it only marks the email safe to go. Approval binds to what you saw; if a draft changes, it’s held for re-approval.')}
      ${step(5, "Activate & let it send", 'On the campaign, click <strong>Activate</strong>. The sending worker then sends approved, due emails automatically — paced, within quiet hours, with follow-ups. Run the worker on a schedule (cron / n8n). Statuses show Needs review, Scheduled, Sent, Replied, Bounced.')}
    </ul></div>
    <div class="w-sec"><div class="w-note">${wic("check")}<div><strong>Safety rails, always on:</strong> opt-outs and your <a href="#/suppressions">suppression list</a> are never emailed, quiet hours and daily limits are enforced, and bounces auto-suppress. “Sent” only shows once the mail server accepts the message.</div></div></div>
  `);
};

/* ---- Suppressions ---- */
NV.suppressions = async (el) => {
  const data = await api("/api/suppressions").catch(() => ({ suppressions: [] }));
  const rows = (data.suppressions || []).map((s) => `
    <tr><td><span class="w-li-main">${esc(s.email || "@" + s.domain)}</span>
      ${s.note ? `<div class="w-li-sub">${esc(s.note)}</div>` : ""}</td>
      <td><span class="w-status ${s.reason === "bounce" ? "bounced" : s.reason === "opt_out" ? "sim" : "neutral"}">${esc(s.reason)}</span></td>
      <td class="w-muted">${esc(fmtWhen(s.created_at))}</td>
      <td><button class="btn sm" data-del="${s.id}">Remove</button></td></tr>`).join("")
    || `<tr><td colspan="4" class="w-muted" style="padding:20px">Suppression list is empty.</td></tr>`;
  el.innerHTML = wrap(`
    <div class="w-row"><div class="w-grow">${wHead("Suppressions", "Addresses and domains that are never emailed — enforced on draft generation and every send.")}</div>
      <button class="btn primary" id="supAdd">Suppress an address</button></div>
    <div class="w-note warn" style="margin-bottom:16px">${wic("send")}<div><strong>Opt-outs are permanent in spirit.</strong> Removing one is possible for data hygiene, but the honorable default is to leave it. Bounces are auto-suppressed and stop that contact’s other pending drafts.</div></div>
    <div class="w-panel w-panel-body flush"><table class="w-table">
      <thead><tr><th>Email / domain</th><th>Reason</th><th>Added</th><th></th></tr></thead>
      <tbody>${rows}</tbody></table></div>`);
  $("#supAdd").addEventListener("click", () => {
    openModal("Suppress an address", `
      <div class="w-field"><label class="w-label">Email address</label><input type="text" id="sup_email" placeholder="person@company.com"></div>
      <div class="w-field"><label class="w-label">…or a whole domain</label><input type="text" id="sup_domain" placeholder="company.com"></div>
      <div class="w-field"><label class="w-label">Reason</label>
        <select id="sup_reason"><option value="opt_out">opt_out</option><option value="manual">manual</option><option value="bounce">bounce</option><option value="complaint">complaint</option></select></div>
      <div class="w-field"><label class="w-label">Note</label><input type="text" id="sup_note"></div>
      <div class="modal-actions"><button class="btn" id="sup_cancel">Cancel</button><button class="btn primary" id="sup_save">Suppress</button></div>`);
    $("#sup_cancel").addEventListener("click", closeModal);
    $("#sup_save").addEventListener("click", async () => {
      try {
        await api("/api/suppressions", { body: {
          email: $("#sup_email").value.trim(), domain: $("#sup_domain").value.trim(),
          reason: $("#sup_reason").value, note: $("#sup_note").value.trim() } });
        closeModal(); toast("Suppression added", "ok"); navigate();
      } catch (e) { toast(e.message, "bad"); }
    });
  });
  $$("[data-del]", el).forEach((b) => b.addEventListener("click", async () => {
    if (!(await confirmDialog("Remove this suppression? Opt-outs should generally stay.",
      { title: "Remove suppression", confirmLabel: "Remove", danger: true }))) return;
    try { await api(`/api/suppressions/${b.dataset.del}`, { method: "DELETE" }); toast("Removed"); navigate(); }
    catch (e) { toast(e.message, "bad"); }
  }));
};

/* ---- Import / Export ---- */
function importResultNew(r) {
  return `<div class="w-note ok" style="margin-top:10px">${wic("check")}<div>
    <strong>${r.created} created · ${r.updated} updated · ${r.skipped.length} skipped.</strong>
    ${r.warnings && r.warnings.length ? "<br>Warnings: " + esc(r.warnings.join("; ")) : ""}
    ${r.skipped.length ? "<br>" + r.skipped.slice(0, 5).map((s) => `row ${s.line}: ${esc(s.reason)}`).join("<br>") +
      (r.skipped.length > 5 ? `<br>…and ${r.skipped.length - 5} more` : "") : ""}</div></div>`;
}
NV.data = async (el) => {
  el.innerHTML = wrap(`
    ${wHead("Import / Export", "Bulk-load or export your contacts and companies by CSV.")}
    <div class="w-panel"><div class="w-panel-head"><h2>Import contacts</h2></div><div class="w-panel-body">
      <p class="w-hint" style="margin-top:0">Headers: first_name, last_name, title, email, company_name, company_domain. Duplicate emails update the existing contact. Max 5,000 rows.</p>
      <textarea id="imp_contacts" rows="6" placeholder="first_name,last_name,title,email,company_name,company_domain"></textarea>
      <div class="w-row" style="margin-top:10px"><button class="btn sm" id="loadSample">Load example rows</button>
        <button class="btn sm primary" id="runContacts">Import contacts</button></div>
      <div id="resContacts"></div></div></div>
    <div class="w-panel"><div class="w-panel-head"><h2>Import companies</h2></div><div class="w-panel-body">
      <p class="w-hint" style="margin-top:0">Headers: name, domain, industry, size, location, website, signals, notes. Duplicate name+domain updates the company.</p>
      <textarea id="imp_companies" rows="4" placeholder="name,domain,industry,size,location"></textarea>
      <div class="w-row" style="margin-top:10px"><button class="btn sm primary" id="runCompanies">Import companies</button></div>
      <div id="resCompanies"></div></div></div>
    <div class="w-panel"><div class="w-panel-head"><h2>Export</h2></div><div class="w-panel-body">
      <p class="w-hint" style="margin-top:0">Cells are sanitized against spreadsheet formula injection.</p>
      <div class="w-row"><a class="btn sm" href="/api/export/contacts?download=1" download>Export contacts CSV</a>
        <a class="btn sm" href="/api/export/companies?download=1" download>Export companies CSV</a></div></div></div>`);
  $("#loadSample").addEventListener("click", () => {
    $("#imp_contacts").value = "first_name,last_name,title,email,company_name,company_domain\n" +
      "Jordan,Fields,Ops Manager,jordan.fields@brightline.example,Brightline Co,brightline.example\n" +
      "Casey,Rivera,VP Sales,casey.rivera@brightline.example,Brightline Co,brightline.example";
  });
  $("#runContacts").addEventListener("click", async () => {
    try { const r = await api("/api/import/contacts", { body: { csv: $("#imp_contacts").value }, timeout: 120000 });
      $("#resContacts").innerHTML = importResultNew(r);
      toast(`${r.created} created, ${r.updated} updated, ${r.skipped.length} skipped`, "ok"); }
    catch (e) { toast(e.message, "bad"); }
  });
  $("#runCompanies").addEventListener("click", async () => {
    try { const r = await api("/api/import/companies", { body: { csv: $("#imp_companies").value }, timeout: 120000 });
      $("#resCompanies").innerHTML = importResultNew(r);
      toast(`${r.created} created, ${r.updated} updated, ${r.skipped.length} skipped`, "ok"); }
    catch (e) { toast(e.message, "bad"); }
  });
};

/* ---- Members ---- */
NV.members = async (el) => {
  const [wsData, wm, acct] = await Promise.all([
    api("/api/workspaces").catch(() => ({ workspaces: [], active: "", me: "" })),
    api("/api/workspace/members").catch(() => ({ members: [], workspace: "", is_owner: false })),
    api("/api/members").catch(() => ({ members: [] })),   // your own account (id for edit)
  ]);
  const workspaces = wsData.workspaces || [];
  const active = wsData.active || wm.workspace || "";
  const isOwner = !!wm.is_owner;
  const members = wm.members || [];
  const me = (acct.members || [])[0] || null;
  const activeWs = workspaces.find((w) => w.owner === active)
    || { name: active, owned: isOwner, role: isOwner ? "owner" : "member" };

  const banner = `<div class="w-actbar w-panel w-act-active" style="padding:16px 20px;margin-bottom:4px">
      <span class="w-act-ic">${wic(activeWs.owned ? "home" : "users")}</span>
      <span class="w-grow"><span class="w-li-main" style="font-size:15px">${esc(activeWs.name || active)}</span>
        <div class="w-li-sub">${activeWs.owned ? "Your workspace" : "Shared with you"} · you’re the ${esc(activeWs.role || (isOwner ? "owner" : "member"))}</div></span>
    </div>`;

  const switcher = workspaces.length > 1 ? `<div class="w-sec"><h2>Switch workspace</h2>
      <div class="w-panel w-panel-body flush"><ul class="w-list">
      ${workspaces.map((w) => `<li class="w-li"><span class="w-act-ic" style="width:32px;height:32px">${wic(w.owned ? "home" : "users")}</span>
        <span class="w-grow"><span class="w-li-main">${esc(w.name)}</span>
          <span class="w-li-sub">${w.owned ? "Your workspace" : "Shared · " + esc(w.role)}</span></span>
        ${w.owner === active ? `<span class="w-status sent">active</span>`
          : `<button class="btn sm" data-ws="${esc(w.owner)}">Open</button>`}</li>`).join("")}
      </ul></div></div>` : "";

  const mRows = members.map((m) => `<tr>
      <td><div class="ct-name">${avatarFor({ first_name: m.name, email: m.email })}<span class="w-li-main">${esc(m.name || m.email)}</span></div>
        <div class="w-li-sub" style="margin-left:39px">${esc(m.email)}</div></td>
      <td>${m.owner ? '<span class="w-status sent">owner</span>' : esc(m.role || "member")}</td>
      <td style="text-align:right">${(isOwner && !m.owner) ? `<button class="btn sm ghost danger ct-rm" data-rm="${esc(m.email)}">Remove</button>` : ""}</td></tr>`).join("");
  const peoplePanel = `<div class="w-sec">
      <div class="w-row"><div class="w-grow"><h2 style="margin:0">People in this workspace</h2></div>
        ${isOwner ? `<button class="btn primary" id="wsAdd">Add user</button>` : ""}</div>
      <div class="w-panel w-panel-body flush" style="margin-top:10px"><table class="w-table">
        <thead><tr><th>Person</th><th>Role</th><th></th></tr></thead><tbody>${mRows}</tbody></table></div>
      ${isOwner ? `<p class="w-hint">Add anyone who already has an Outreach account — they’ll see this workspace in their switcher and share its contacts, companies and campaigns.</p>`
        : `<p class="w-hint">You were added to this workspace. <a href="#" id="wsLeave">Leave this workspace</a> to stop seeing its data.</p>`}</div>`;

  const acctPanel = me ? `<div class="w-sec"><h2>Your account</h2>
      <div class="w-panel w-panel-body flush"><table class="w-table"><tbody>
        <tr><td><span class="w-li-main">${esc(me.display_name || "—")}</span><div class="w-li-sub">${esc(me.email)}</div></td>
          <td style="text-align:right"><button class="btn sm" id="acctEdit">Edit name / password</button></td></tr>
      </tbody></table></div></div>` : "";

  el.innerHTML = wrap(wHead("Workspace", "Your workspace, the people in it, and any others you’ve been added to.")
    + banner + switcher + peoplePanel + acctPanel);

  $$("[data-ws]", el).forEach((b) => b.addEventListener("click", async () => {
    b.disabled = true;
    try { await api("/api/workspace/switch", { body: { workspace: b.dataset.ws } });
      toast("Switched workspace", "ok"); location.reload(); }
    catch (e) { b.disabled = false; toast(e.message, "bad"); }
  }));
  if ($("#wsAdd")) $("#wsAdd").addEventListener("click", workspaceAddForm);
  $$(".ct-rm", el).forEach((b) => b.addEventListener("click", async () => {
    if (!(await confirmDialog(`Remove ${b.dataset.rm} from this workspace? They’ll lose access to its data.`,
      { title: "Remove from workspace", confirmLabel: "Remove", danger: true }))) return;
    try { await api("/api/workspace/members/remove", { body: { email: b.dataset.rm } }); toast("Removed", "ok"); navigate(); }
    catch (e) { toast(e.message, "bad"); }
  }));
  if ($("#wsLeave")) $("#wsLeave").addEventListener("click", async (e) => {
    e.preventDefault();
    if (!(await confirmDialog("Leave this workspace? You’ll go back to your own.",
      { title: "Leave workspace", confirmLabel: "Leave", danger: true }))) return;
    try { await api("/api/workspace/members/remove", { body: { email: (ME && ME.email) || "" } });
      toast("Left workspace", "ok"); location.reload(); }
    catch (err) { toast(err.message, "bad"); }
  });
  if ($("#acctEdit") && me) $("#acctEdit").addEventListener("click", () => memberEditForm(me.id, me));
};
function workspaceAddForm() {
  openModal("Add someone to your workspace", `
    <p class="w-muted" style="margin:0 0 12px">They need an Outreach account already. Enter the email they signed up with — it’ll appear in their workspace switcher and they’ll share this workspace’s data.</p>
    <div class="w-field"><label class="w-label">Their email</label><input type="email" id="ws_email" autocomplete="off"></div>
    <div class="modal-actions"><button class="btn" id="ws_cancel">Cancel</button><button class="btn primary" id="ws_save">Add to workspace</button></div>`);
  $("#ws_cancel").addEventListener("click", closeModal);
  $("#ws_save").addEventListener("click", async () => {
    const email = $("#ws_email").value.trim();
    if (!email) return toast("Enter an email", "bad");
    try { await api("/api/workspace/members", { body: { email } });
      closeModal(); toast("Added to workspace", "ok"); navigate(); }
    catch (e) { toast(e.message, "bad"); }
  });
}
async function memberViewModal(id) {
  let m; try { m = (await api(`/api/members/${id}`)).member; } catch (e) { return toast(e.message, "bad"); }
  openModal("Member", `
    <div class="w-field"><div class="w-li-sub">Display name</div><div class="w-li-main">${esc(m.display_name || "—")}</div></div>
    <div class="w-field"><div class="w-li-sub">Email</div><div style="font-family:var(--w-mono)">${esc(m.email)}</div></div>
    <div class="w-field"><div class="w-li-sub">Status</div>${m.locked ? '<span class="w-status paused">locked</span>' : '<span class="w-status sent">active</span>'}</div>
    <div class="w-field"><div class="w-li-sub">Owns</div><div>${m.companies_count} companies · ${m.contacts_count} contacts · ${m.campaigns_count} campaigns</div></div>
    <div class="modal-actions"><button class="btn" id="mv_close">Close</button><button class="btn primary" id="mv_edit">Edit</button></div>`);
  $("#mv_close").addEventListener("click", closeModal);
  $("#mv_edit").addEventListener("click", () => memberEditForm(id, m));
}
async function memberEditForm(id, prefetched) {
  let m = prefetched; if (!m) { try { m = (await api(`/api/members/${id}`)).member; } catch (e) { return toast(e.message, "bad"); } }
  openModal("Edit member", `
    <div class="w-field"><label class="w-label">Email</label><input type="email" value="${esc(m.email)}" disabled><p class="w-hint">Email can’t be changed.</p></div>
    <div class="w-field"><label class="w-label">Display name</label><input type="text" id="me_name" value="${esc(m.display_name || "")}"></div>
    <div class="w-field"><label class="w-label">New password <span class="w-faint">optional</span></label><input type="password" id="me_pass" autocomplete="new-password"><p class="w-hint">Leave blank to keep it. At least 10 characters.</p></div>
    <div class="w-field"><label class="w-label">Confirm new password</label><input type="password" id="me_confirm" autocomplete="new-password"></div>
    <div class="modal-actions"><button class="btn" id="me_cancel">Cancel</button><button class="btn primary" id="me_save">Save</button></div>`);
  $("#me_cancel").addEventListener("click", closeModal);
  $("#me_save").addEventListener("click", async () => {
    const body = { display_name: $("#me_name").value.trim() };
    const pw = $("#me_pass").value;
    if (pw) { if (pw.length < 10) return toast("Password must be at least 10 characters", "bad");
      if (pw !== $("#me_confirm").value) return toast("Passwords do not match", "bad"); body.password = pw; }
    try { await api(`/api/members/${id}`, { method: "PUT", body }); closeModal(); toast("Member updated", "ok"); navigate(); }
    catch (e) { toast(e.message, "bad"); }
  });
}

/* ---- Sending domain ---- */
NV.domain = async (el) => {
  const [data, pcat] = await Promise.all([
    api("/api/domains").catch(() => ({ domains: [] })),
    api("/api/providers").catch(() => ({ providers: [], secrets_available: false })),
  ]);
  const saved = data.domains || [];
  const CAT = pcat.providers || [];
  const catById = (id) => CAT.find((p) => p.id === id) || null;
  const provLabel = (id) => (catById(id) || {}).label || id;
  const byId = (id) => saved.find((d) => String(d.id) === String(id));
  const statusCell = (d) => d.verified_at
    ? `<span class="w-status sent">connected</span><div class="w-li-sub">checked ${esc(fmtWhen(d.last_checked_at || d.verified_at))}</div>`
    : `<span class="w-status neutral">not verified</span>`;
  const provCell = (d) => d.provider
    ? `<div class="w-li-sub">via ${esc(provLabel(d.provider))} · ${esc(d.provider_status || "pending")}</div>`
    : "";
  const rows = saved.map((d) => `
    <tr data-domrow="${d.id}"><td style="font-family:var(--w-mono)">${esc(d.domain)}</td>
      <td><span class="w-status ${d.role === "sending" ? "review" : "neutral"}">${esc(d.role)}</span></td>
      <td>${statusCell(d)}${provCell(d)}${repliesRowHtml(d)}</td>
      <td style="text-align:right;white-space:nowrap"><button class="btn sm" data-prov="${d.id}">${d.provider ? "Manage provider" : "Connect provider"}</button>
        <button class="btn sm primary" data-verify="${d.id}" data-domain="${esc(d.domain)}">Check DNS</button>
        <button class="btn sm ghost" data-del-domain="${d.id}">Remove</button></td></tr>`).join("")
    || `<tr><td colspan="4" class="w-muted" style="padding:20px">No domains saved yet.</td></tr>`;
  el.innerHTML = wrap(`
    ${wHead("Sending domain", "Save the domains you send from. Verify SPF / DKIM / DMARC in DNS, or connect an email provider (Resend, Postmark, SendGrid, SES) to send from any address on the domain.")}
    <div class="w-panel"><div class="w-panel-head"><h2>Your domains</h2></div>
      <div class="w-panel-body flush"><table class="w-table"><thead><tr><th>Domain</th><th>Role</th><th>Status</th><th></th></tr></thead><tbody>${rows}</tbody></table></div>
      <div class="w-panel-body">
        <label class="w-label">Add a domain</label>
        <div class="w-row wrap">
          <input type="text" id="dm_domain" placeholder="example.com" style="max-width:220px">
          <select id="dm_role" style="width:auto"><option value="sending">sending domain</option><option value="email">email domain</option></select>
          <input type="text" id="dm_selector" placeholder="DKIM selector (optional)" style="max-width:190px">
          <button class="btn primary sm" id="dm_add">Save domain</button></div>
        <p class="w-hint">“Check DNS” connects a domain by confirming its SPF &amp; DMARC (and DKIM, if you give the selector) are published. Add the records below first, then check.</p></div></div>
    ${saved.some(d => d.provider === "resend") ? `<div class="w-note" style="margin-bottom:14px">${wic("mail")}<div>${replyNoteHtml()}</div></div>` : ""}
    <div class="w-panel"><div class="w-panel-head"><h2>DNS record guidance</h2></div><div class="w-panel-body">
      <div class="w-row wrap">
        <input type="text" id="dr_domain" placeholder="example.com" style="max-width:220px" list="dm_saved">
        <datalist id="dm_saved">${saved.map((d) => `<option value="${esc(d.domain)}">`).join("")}</datalist>
        <input type="email" id="dr_rua" placeholder="reports@example.com (DMARC)" style="max-width:240px">
        <select id="dr_provider" style="width:auto">
          <option value="">No provider</option><option value="google_workspace">Google Workspace</option>
          <option value="microsoft_365">Microsoft 365</option><option value="sendgrid">SendGrid</option>
          <option value="mailgun">Mailgun</option><option value="zoho">Zoho</option></select>
        <button class="btn primary sm" id="dr_go">Generate records</button></div>
      ${dnsHostGuideHtml("dr", "")}
      <div id="dr_out"></div></div></div>`);
  wireDnsHostGuide("dr", "");
  $("#dm_add").addEventListener("click", async () => {
    try { await api("/api/domains", { body: { domain: $("#dm_domain").value.trim(), role: $("#dm_role").value,
        dkim_selector: $("#dm_selector").value.trim() || undefined } });
      toast("Domain saved", "ok"); navigate(); }
    catch (e) { toast(e.message, "bad"); }
  });
  $$("[data-verify]", el).forEach((b) => b.addEventListener("click", async () => {
    const label = b.textContent; b.disabled = true; b.textContent = "Checking…";
    try {
      const r = await api(`/api/domains/${b.dataset.verify}/verify`, { body: {} });
      // Update this row's status badge in place (no full re-render — keeps the modal).
      const row = el.querySelector(`tr[data-domrow="${b.dataset.verify}"]`);
      const domain = byId(b.dataset.verify);
      if (domain) { domain.verified_at = r.verified_at; domain.last_checked_at = r.last_checked_at; }
      if (row && row.children[2]) row.children[2].innerHTML = statusCell(r) + provCell(domain) + repliesRowHtml(domain);
      domainVerifyModal(b.dataset.domain, r, domain.provider);
    } catch (e) { toast(e.message, "bad"); }
    finally { b.disabled = false; b.textContent = label; }
  }));
  $$("[data-del-domain]", el).forEach((b) => b.addEventListener("click", async () => {
    if (!(await confirmDialog("Remove this sending domain?", { title: "Remove domain", confirmLabel: "Remove", danger: true }))) return;
    try { await api(`/api/domains/${b.dataset.delDomain}`, { method: "DELETE" }); toast("Removed"); navigate(); }
    catch (e) { toast(e.message, "bad"); }
  }));
  $$("[data-prov]", el).forEach((b) => b.addEventListener("click", () =>
    domainProviderModal(byId(b.dataset.prov), CAT, pcat.secrets_available !== false)));
  el.addEventListener("click", (e) => {
    const b = e.target.closest("[data-replies]");
    if (!b || !el.contains(b)) return;
    const d = byId(b.dataset.replies);
    if (d) openDomainRepliesModal(d);
  });
  $("#dr_go").addEventListener("click", async () => {
    const p = new URLSearchParams();
    p.set("domain", $("#dr_domain").value.trim());
    if ($("#dr_rua").value.trim()) p.set("rua", $("#dr_rua").value.trim());
    if ($("#dr_provider").value) p.set("provider", $("#dr_provider").value);
    try {
      const r = await api(`/api/domain-records?${p.toString()}`);
      const rec = (key, title) => {
        const x = r.records[key];
        return `<div class="w-panel" style="margin-top:12px"><div class="w-panel-head"><h2>${esc(title)}</h2></div><div class="w-panel-body">
          <div style="font-family:var(--w-mono);font-size:12.5px;background:var(--w-email);border:1px solid var(--w-line);border-radius:7px;padding:10px 12px;overflow-x:auto;white-space:pre">${esc(x.record)}</div>
          ${(x.warnings || []).map((w) => `<p class="w-hint" style="color:var(--w-warn)">${esc(w)}</p>`).join("")}
          ${x.note ? `<p class="w-hint">${esc(x.note)}</p>` : ""}</div></div>`;
      };
      $("#dr_out").innerHTML = rec("spf", "SPF") + rec("dkim", "DKIM") + rec("dmarc", "DMARC");
    } catch (e) { toast(e.message, "bad"); }
  });
};
function replyNoteHtml() {
  return `To track replies, turn on replies for a verified Resend domain with <strong>Turn on replies</strong>, or connect a mailbox in <a href="#/mailbox" data-reply-mailbox>My Mailbox</a>.`;
}

function replyMxStatus(mx) {
  if (mx.error || typeof mx.found !== "boolean") return "Lookup unavailable. Check again later.";
  if (!mx.found) return "No incoming MX record found. Check your reply setup.";
  if (!(mx.hosts || []).some(Boolean)) return "This domain declares that it does not accept mail.";
  return "MX found. Send a test message to confirm delivery.";
}

function recRows(recs) {
  return (recs && recs.length)
    ? `<div class="w-provrecs">${recs.map((r) => {
        const name = r.name == null ? "" : String(r.name);
        const value = r.value == null ? "" : String(r.value);
        const copy = (text, label) => text !== ""
          ? `<button type="button" class="btn sm w-copy" data-copy="${esc(text)}" aria-label="Copy ${esc(label)}">Copy</button>` : "";
        return `<div class="w-provrec">
          <span class="w-provrec-tag">${esc(r.label || r.type || "Record")} · ${esc(r.type || "")}${r.status ? ` <span class="w-status ${r.status === "verified" ? "sent" : (r.status === "failed" ? "warn" : "neutral")}" style="margin-left:6px">${esc(r.status)}</span>` : ""}</span>
          <div class="w-provrec-kv"><span class="w-muted">Name</span><code>${esc(name)}</code>${copy(name, "name")}</div>
          <div class="w-provrec-kv"><span class="w-muted">Value</span><code>${esc(value)}</code>${copy(value, "value")}</div>
          ${r.priority != null ? `<div class="w-provrec-kv"><span class="w-muted">Priority</span><code>${esc(String(r.priority))}</code>${copy(String(r.priority), "priority")}</div>` : ""}
        </div>`;
      }).join("")}</div>`
    : `<p class="w-hint">No DNS records returned yet.</p>`;
}

async function copyToClipboard(text) {
  const value = String(text == null ? "" : text);
  try {
    if (navigator.clipboard && navigator.clipboard.writeText) {
      await navigator.clipboard.writeText(value);
      return true;
    }
  } catch (e) { /* try the fallback below */ }
  try {
    const ta = document.createElement("textarea");
    ta.value = value;
    ta.setAttribute("readonly", "");
    ta.style.position = "fixed";
    ta.style.opacity = "0";
    document.body.appendChild(ta);
    ta.select();
    const ok = document.execCommand("copy");
    ta.remove();
    return ok;
  } catch (e) { return false; }
}

function wireCopyButtons(root) {
  if (!root) return;
  root.querySelectorAll("[data-copy]").forEach((b) => {
    if (b.dataset.copyWired) return;
    b.dataset.copyWired = "1";
    b.addEventListener("click", async () => {
      const ok = await copyToClipboard(b.dataset.copy || "");
      const old = b.textContent;
      b.textContent = ok ? "Copied" : "Copy failed";
      if (!ok) toast("Couldn’t copy. Select the text instead.", "bad");
      setTimeout(() => { if (b.isConnected) b.textContent = old; }, 1400);
    });
  });
}

function repliesStatusInfo(r) {
  const s = (r && r.status) || "off";
  if (s === "verified") return { s, label: "On", cls: "sent" };
  if (s === "pending") return { s, label: "Waiting for DNS", cls: "scheduled" };
  if (s === "failed") return { s, label: "Problem", cls: "bounced" };
  return { s: "off", label: "Off", cls: "neutral" };
}

function repliesRowHtml(d) {
  if (!d || d.provider !== "resend" || d.provider_status !== "verified") return "";
  const info = repliesStatusInfo(d.replies);
  const sid = esc(String(d.id));
  return `<div class="w-replies-row" data-replies-for="${sid}">
    <span class="w-status ${info.cls}">Replies: ${esc(info.label)}</span>
    <button type="button" class="btn sm" data-replies="${sid}">${info.s === "off" ? "Turn on replies" : "Replies"}</button>
  </div>`;
}

function refreshDomainRepliesRow(dom) {
  if (!dom) return;
  const row = Array.from(document.querySelectorAll("tr[data-domrow]"))
    .find((tr) => tr.dataset.domrow === String(dom.id));
  if (!row) return;
  const old = row.querySelector("[data-replies-for]");
  const html = repliesRowHtml(dom);
  if (old) {
    if (html) old.outerHTML = html; else old.remove();
  } else if (html && row.children[2]) {
    row.children[2].insertAdjacentHTML("beforeend", html);
  }
}

function openDomainRepliesModal(dom) {
  if (!dom) return;
  const idPart = encodeURIComponent(String(dom.id));

  const finish = (next) => {
    dom.replies = next || {};
    refreshDomainRepliesRow(dom);
    render();
  };

  const busy = (pressed, label) => {
    const all = $$("#modalBody button");
    const saved = all.map((b) => ({ b, text: b.textContent, disabled: b.disabled }));
    all.forEach((b) => { b.disabled = true; });
    if (pressed) pressed.textContent = label;
    return () => saved.forEach(({ b, text, disabled }) => {
      if (b.isConnected) { b.disabled = disabled; b.textContent = text; }
    });
  };

  const runBtn = async (btn, busyLabel, path, payload, after) => {
    if (!btn || btn.disabled) return;
    const restore = busy(btn, busyLabel);
    try {
      const r = await api(path, { body: payload || {} });
      finish(r && r.replies);
      if (after) after(r && r.replies || {});
    } catch (e) {
      restore();
      toast((e && e.message) || "Something went wrong", "bad");
    }
  };

  function render() {
    const body = $("#modalBody");
    if (!body) return;
    const r = Object.assign({
      status: "off", records: [], forward_to: null, checked_at: null, error: null,
    }, dom.replies || {});
    const status = r.status || "off";

    if (status === "pending" || status === "failed") {
      const recs = Array.isArray(r.records) ? r.records : [];
      const intro = r.checked_at
        ? "Replies stopped working because the DNS records can't be found. Check these records."
        : status === "failed"
          ? "Replies still need DNS records before they will work."
          : "Add these DNS records to finish turning on replies.";
      body.innerHTML = `
        <p style="margin:0 0 12px">${intro}</p>
        ${r.error ? `<div class="w-note ${status === "failed" ? "bad" : "warn"}" style="margin-bottom:12px">${wic("send")}<div>${esc(r.error)}</div></div>` : ""}
        <label class="w-label">DNS records to publish</label>
        ${recs.length ? recRows(recs)
          : `<p class="w-hint">Open <a href="https://resend.com/domains" target="_blank" rel="noopener noreferrer">Resend Domains</a> and copy the records from there.</p>`}
        <label class="w-label" style="margin-top:14px">Where to add these</label>
        ${dnsHostGuideHtml("rp", dom.domain)}
        <p class="w-hint">DNS changes can take a few minutes to a few hours.</p>
        <div class="modal-actions">
          <button type="button" class="btn" id="rp_close">Close</button>
          <button type="button" class="btn primary" id="rp_check">Check again</button>
        </div>`;
      wireDnsHostGuide("rp", dom.domain);
      $("#rp_close", body).addEventListener("click", closeModal);
      $("#rp_check", body).addEventListener("click", (e) => {
        runBtn(e.currentTarget, "Checking…", `/api/domains/${idPart}/replies/refresh`, {}, (next) => {
          if (next.status === "verified") toast("Replies are on", "ok");
          else if (next.status === "failed") toast(next.error || "Replies aren’t working yet", "bad");
          else toast("Still waiting for DNS", "warn");
        });
      });
      wireCopyButtons(body);
      return;
    }

    if (status === "verified") {
      const replyAddr = r.domain || (dom.domain ? "reply." + dom.domain : "");
      body.innerHTML = `
        <div class="w-note ok" style="margin:0 0 14px">${wic("check")}<div><strong>Replies are on</strong>${replyAddr ? `<br><span class="w-li-sub">Answers go to <code>${esc(replyAddr)}</code></span>` : ""}${r.checked_at ? `<br><span class="w-li-sub">Checked ${esc(fmtWhen(r.checked_at))}</span>` : ""}</div></div>
        ${r.error ? `<div class="w-note bad" style="margin-bottom:14px">${wic("send")}<div>${esc(r.error)}</div></div>` : ""}
        <div class="w-field">
          <label class="w-label" for="rp_forward">Send me a copy at</label>
          <input type="email" id="rp_forward" value="${esc(r.forward_to || "")}" placeholder="you@example.com" autocomplete="email">
          <p class="w-hint">Answer the copy and it goes straight to the person. Leave empty for no copy.</p>
        </div>
        <div class="modal-actions">
          <button type="button" class="btn danger" id="rp_off">Turn off</button>
          <span class="w-grow"></span>
          <button type="button" class="btn" id="rp_close">Close</button>
          <button type="button" class="btn primary" id="rp_save">Save</button>
        </div>`;
      $("#rp_close", body).addEventListener("click", closeModal);
      $("#rp_save", body).addEventListener("click", (e) => {
        const forward = $("#rp_forward", body).value.trim();
        runBtn(e.currentTarget, "Saving…", `/api/domains/${idPart}/replies/update`, { forward_to: forward },
          () => toast("Saved", "ok"));
      });
      $("#rp_off", body).addEventListener("click", async () => {
        const ok = await confirmDialog("Replies to emails you already sent won't be tracked any more, and those people can still get follow-ups.",
          { title: "Turn off replies", confirmLabel: "Turn off", danger: true });
        if (!ok) { openDomainRepliesModal(dom); return; }
        try {
          const res = await api(`/api/domains/${idPart}/replies/disable`, { body: {} });
          dom.replies = (res && res.replies) || {};
          refreshDomainRepliesRow(dom);
          closeModal();
          toast("Replies turned off", "ok");
        } catch (e) {
          toast((e && e.message) || "Something went wrong", "bad");
          openDomainRepliesModal(dom);
        }
      });
      return;
    }

    { // off
      body.innerHTML = `
        <p style="margin:0 0 14px">People's answers will go to <code>reply.${esc(dom.domain)}</code>. Outreach reads them, stops that person's follow-ups in the campaign and shows them on the Replies page. Your current email and sending records stay as they are.</p>
        <div class="w-field">
          <label class="w-label" for="rp_forward">Send me a copy at</label>
          <input type="email" id="rp_forward" value="${esc((ME && ME.email) || "")}" placeholder="you@example.com" autocomplete="email">
          <p class="w-hint">Answer the copy and it goes straight to the person. Leave empty for no copy.</p>
        </div>
        <p class="w-hint">Uses one of your Resend domains (3 on the free plan). Your Resend key needs Full access.</p>
        <p class="w-hint">Only emails sent after this is on are covered.</p>
        <div class="modal-actions">
          <button type="button" class="btn" id="rp_close">Cancel</button>
          <button type="button" class="btn primary" id="rp_enable">Turn on replies</button>
        </div>`;
      $("#rp_close", body).addEventListener("click", closeModal);
      $("#rp_enable", body).addEventListener("click", (e) => {
        const forward = $("#rp_forward", body).value.trim();
        runBtn(e.currentTarget, "Turning on…", `/api/domains/${idPart}/replies/enable`, { forward_to: forward }, (next) => {
          if (next.status === "verified") toast("Replies are on", "ok");
          else if (next.status === "failed") toast(next.error || "Couldn’t turn on replies yet", "bad");
          else toast("Add the DNS records to finish", "ok");
        });
      });
    }
  }

  openModal(`Replies for ${dom.domain}`, "");
  render();
}

function domainVerifyModal(domain, r, provider) {
  const line = (label, obj, needed = true) => {
    if (!obj) return "";
    const ok = !!obj.found;
    const detail = obj.value || obj.error || obj.note || "";
    const ic = ok ? "check" : (needed ? "x" : "x");
    const col = ok ? "var(--w-ok)" : "var(--w-bad)";
    const bg = ok ? "var(--w-ok-soft)" : "var(--w-bad-soft)";
    return `<li class="w-li"><span class="w-act-ic" style="width:30px;height:30px;background:${bg};color:${col}">${wic(ic)}</span>
      <span class="w-grow"><span class="w-li-main">${esc(label)} — ${ok ? "found" : "missing"}</span>
      ${detail ? `<span class="w-li-sub" style="font-family:var(--w-mono);word-break:break-all">${esc(detail)}</span>` : ""}</span></li>`;
  };
  const mx = r.mx || {};
  const hosts = (mx.hosts || []).filter(Boolean);
  const mxLine = `<li class="w-li"><span class="w-grow">
    <span class="w-li-main">Incoming mail (MX)</span>
    <span class="w-li-sub">${replyMxStatus(mx)}</span>
    ${hosts.length ? `<span class="w-li-sub" style="overflow-wrap:anywhere">${esc(hosts.join(", "))}</span>` : ""}</span></li>`;
  const items = [line("SPF", r.spf), line("DMARC", r.dmarc), r.dkim ? line("DKIM", r.dkim) : "", mxLine].join("");
  openModal("DNS check", `
    <p class="w-muted" style="margin:0 0 12px">${r.connected
      ? `<strong>${esc(domain)}</strong> passed the sending DNS checks. Check your provider status separately.`
      : `<strong>${esc(domain)}</strong> is missing one or more records. Generate them below, add them at your DNS host, wait for DNS to propagate (minutes to a few hours), then check again.`}</p>
    <ul class="w-list" style="border:1px solid var(--w-line);border-radius:8px;overflow:hidden">${items}</ul>
    <p class="w-hint">Checked live in DNS via ${esc(r.via || "lookup")}.${r.dkim ? "" : " Add a DKIM selector on the domain to check DKIM too."}</p>
    ${provider === "resend" ? `<div class="w-note" style="margin:12px 0 0">${wic("mail")}<div>${replyNoteHtml()}</div></div>` : ""}
    <div class="modal-actions"><button class="btn primary" id="dv_close">Close</button></div>`);
  $("#dv_close").addEventListener("click", closeModal);
  $("#modalBody [data-reply-mailbox]")?.addEventListener("click", closeModal);
}

/* Connect a sending domain to an email provider: pick one, follow its guided
   steps, paste the key(s), and we register the domain + verify via the API.
   Resend/Postmark are API-connected here; SendGrid/SES are guided to My Mailbox. */
function domainProviderModal(dom, catalog, secretsOk) {
  if (!dom) return;
  // `cur` is the live connection state; connect/refresh update it in place.
  let cur = Object.assign({}, dom);
  let picked = cur.provider || null;

  const steps = (p) => `<ol class="w-steps">${(p.steps || []).map((s) => `<li>${esc(s)}</li>`).join("")}</ol>`;

  function renderConnected() {
    const p = catalog.find((c) => c.id === cur.provider) || { label: cur.provider };
    const verified = cur.provider_status === "verified";
    const repliesOn = ((cur.replies && cur.replies.status) || "off") === "verified";
    const showNextReplies = verified && cur.provider === "resend" && !repliesOn;
    $("#modalBody").innerHTML = `
      <div class="w-note ${verified ? "ok" : "warn"}" style="margin:0 0 14px">${wic(verified ? "check" : "mail")}
        <div><strong>${esc(p.label)} — ${verified ? "verified" : (cur.provider_status || "pending")}.</strong>
        ${verified
          ? `Sends from <code>${esc(cur.from_email || dom.domain)}</code> go through ${esc(p.label)}.`
          : `Add the records below at your DNS host, then click Re-check. ${esc(p.label)} verifies them on its side (minutes to a few hours).`}</div></div>
      <label class="w-label">DNS records to publish${cur.return_path_domain ? ` (Return-Path: ${esc(cur.return_path_domain)})` : ""}</label>
      ${recRows(cur.provider_records)}
      ${(!verified && cur.provider_records && cur.provider_records.length) ? `
        <label class="w-label" style="margin-top:14px">Where to add these</label>
        ${dnsHostGuideHtml("prov", dom.domain)}
        <p class="w-hint">DNS changes take a few minutes to a couple of hours; click Re-check until it verifies.${p.verify_note ? " " + esc(p.verify_note) : ""}</p>` : ""}
      <p class="w-hint" style="margin-top:12px">From address for this domain: <code>${esc(cur.from_email || "—")}</code>${cur.from_name ? ` (${esc(cur.from_name)})` : ""}</p>
      ${showNextReplies ? `<div class="w-row" style="margin-top:12px">
        <span class="w-grow w-hint" style="margin:0">Next, let Outreach receive replies for this domain.</span>
        <button type="button" class="btn sm primary" id="prov_next_replies">Next: turn on replies</button></div>` : ""}
      <div class="modal-actions">
        <button class="btn" id="prov_disc">Disconnect</button>
        <button class="btn primary" id="prov_recheck">Re-check verification</button>
      </div>`;
    wireDnsHostGuide("prov", dom.domain);
    wireCopyButtons($("#modalBody"));
    const nextReplies = $("#prov_next_replies");
    if (nextReplies) nextReplies.addEventListener("click", () => {
      Object.assign(dom, {
        provider: cur.provider, provider_status: cur.provider_status,
        verified_at: cur.verified_at, provider_records: cur.provider_records,
        from_email: cur.from_email || dom.from_email, from_name: cur.from_name || dom.from_name,
      });
      closeModal();
      openDomainRepliesModal(dom);
    });
    $("#prov_recheck").addEventListener("click", async (e) => {
      const btn = e.currentTarget; btn.disabled = true; btn.textContent = "Checking…";
      try {
        const r = await api(`/api/domains/${dom.id}/provider/refresh`, { body: {} });
        cur.provider_status = r.status;
        cur.provider_records = r.records || cur.provider_records;
        cur.verified_at = r.verified_at;
        refreshLive();
        toast(r.status === "verified" ? "Verified ✓" : `Status: ${r.status}`,
              r.status === "verified" ? "ok" : "");
        renderConnected();
      } catch (err) { toast(err.message, "bad"); btn.disabled = false; btn.textContent = "Re-check verification"; }
    });
    $("#prov_disc").addEventListener("click", async () => {
      if (!(await confirmDialog(`Disconnect ${esc(dom.domain)} from ${esc(p.label)}? The saved API key is deleted.`,
        { title: "Disconnect provider", confirmLabel: "Disconnect", danger: true }))) return;
      try { await api(`/api/domains/${dom.id}/provider/disconnect`, { body: {} }); await refreshLive(); toast("Disconnected"); closeModal(); navigate(); }
      catch (err) { toast(err.message, "bad"); }
    });
  }

  function renderApiForm(p) {
    $("#modalBody").innerHTML = `
      <button class="w-backbtn" id="prov_back">${wic("back")}<span>All providers</span></button>
      <h3 style="margin:10px 0 2px">${esc(p.label)}</h3>
      <p class="w-muted" style="margin:0 0 10px">${esc(p.blurb || "")}
        ${p.keys_url ? `<a href="${esc(p.keys_url)}" target="_blank" rel="noopener">Get your key →</a>` : ""}</p>
      ${steps(p)}
      ${!secretsOk ? `<div class="w-note warn" style="margin:10px 0">${wic("lock")}<div>Key encryption isn’t available on the server, so API connect is disabled. Use the SMTP route (SendGrid/SES) or ask the admin to install <code>cryptography</code>.</div></div>` : ""}
      <div class="w-provform">
        ${(p.key_fields || []).map((f) => `
          <label class="w-label">${esc(f.label)}</label>
          <input type="password" data-pk="${esc(f.name)}" placeholder="${esc(f.placeholder || "")}"
            autocomplete="new-password" autocorrect="off" autocapitalize="off" spellcheck="false"
            data-1p-ignore data-lpignore="true" data-bwignore data-form-type="other">
          ${f.help ? `<p class="w-hint">${esc(f.help)}</p>` : ""}`).join("")}
        ${p.needs_region ? `<label class="w-label">Region</label>
          <select data-pk="region" style="width:auto">${(p.regions || []).map((r) => `<option value="${esc(r)}">${esc(r)}</option>`).join("")}</select>` : ""}
        <label class="w-label">From address on this domain</label>
        <input type="email" id="prov_from" placeholder="you@${esc(dom.domain)}" autocomplete="off" data-1p-ignore data-lpignore="true">
        <input type="text" id="prov_fromname" placeholder="From name (optional)" autocomplete="off">
      </div>
      <div class="modal-actions">
        <button class="btn" id="prov_back2">Back</button>
        <button class="btn primary" id="prov_connect" ${secretsOk ? "" : "disabled"}>Connect ${esc(dom.domain)}</button>
      </div>`;
    const back = () => { picked = null; renderPick(); };
    $("#prov_back").addEventListener("click", back);
    $("#prov_back2").addEventListener("click", back);
    $("#prov_connect").addEventListener("click", async (e) => {
      const btn = e.currentTarget;
      const body = { provider: p.id };
      let ok = true;
      $$("[data-pk]", $("#modalBody")).forEach((inp) => {
        const v = inp.value.trim();
        if (inp.type === "password" && !v) ok = false;
        if (v) body[inp.dataset.pk] = v;
      });
      const from = $("#prov_from").value.trim();
      if (!ok) return toast("Enter the API key field(s)", "bad");
      if (!from) return toast("Enter a From address on this domain", "bad");
      body.from_email = from;
      if ($("#prov_fromname").value.trim()) body.from_name = $("#prov_fromname").value.trim();
      btn.disabled = true; btn.textContent = "Connecting…";
      try {
        const r = await api(`/api/domains/${dom.id}/provider/connect`, { body });
        cur = Object.assign({}, cur, { provider: p.id, provider_status: r.status,
          provider_records: r.records, return_path_domain: r.return_path_domain,
          from_email: from, from_name: body.from_name || null });
        toast("Connected — add the DNS records, then re-check", "ok");
        renderConnected();
      } catch (err) { toast(err.message, "bad"); btn.disabled = false; btn.textContent = `Connect ${dom.domain}`; }
    });
  }

  function renderSmtp(p) {
    const s = p.smtp || {};
    $("#modalBody").innerHTML = `
      <button class="w-backbtn" id="prov_back">${wic("back")}<span>All providers</span></button>
      <h3 style="margin:10px 0 2px">${esc(p.label)}</h3>
      <p class="w-muted" style="margin:0 0 10px">${esc(p.blurb || "")}
        ${p.docs_url ? `<a href="${esc(p.docs_url)}" target="_blank" rel="noopener">Setup guide →</a>` : ""}</p>
      ${steps(p)}
      <label class="w-label">SMTP settings for My Mailbox</label>
      <div class="w-provrecs"><div class="w-provrec">
        <div class="w-provrec-kv"><span class="w-muted">Host</span><code>${esc(s.host || "")}</code></div>
        <div class="w-provrec-kv"><span class="w-muted">Port</span><code>${esc(String(s.port || 587))} (${esc(s.security || "starttls")})</code></div>
        ${s.user ? `<div class="w-provrec-kv"><span class="w-muted">Username</span><code>${esc(s.user)}</code></div>` : ""}
        <div class="w-provrec-kv"><span class="w-muted">Password</span><span>${esc(s.password_help || "")}</span></div>
      </div></div>
      <div class="modal-actions">
        <button class="btn" id="prov_back2">Back</button>
        <a class="btn primary" href="#/mailbox" id="prov_mbx">Open My Mailbox</a>
      </div>`;
    const back = () => { picked = null; renderPick(); };
    $("#prov_back").addEventListener("click", back);
    $("#prov_back2").addEventListener("click", back);
    $("#prov_mbx").addEventListener("click", closeModal);
  }

  function renderPick() {
    $("#modalBody").innerHTML = `
      <p class="w-muted" style="margin:0 0 14px">Connect <strong>${esc(dom.domain)}</strong> to a provider so you can send from any address on it. Pick the one you use (or Resend if you’re starting fresh).</p>
      <div class="w-provgrid">${catalog.map((p) => `
        <button class="w-provcard" data-pick="${esc(p.id)}">
          <span class="w-provcard-top"><strong>${esc(p.label)}</strong>
            <span class="w-status ${p.kind === "api" ? "sent" : "neutral"}">${p.kind === "api" ? "API" : "SMTP"}</span></span>
          <span class="w-provcard-blurb">${esc(p.blurb || "")}</span></button>`).join("")}</div>`;
    $$("[data-pick]", $("#modalBody")).forEach((b) => b.addEventListener("click", () => {
      picked = b.dataset.pick;
      const p = catalog.find((c) => c.id === picked);
      if (!p) return;
      (p.kind === "api" ? renderApiForm : renderSmtp)(p);
    }));
  }

  openModal(cur.provider ? `${provLabelOf(catalog, cur.provider)} connection` : "Connect a provider", "<div></div>");
  if (cur.provider) renderConnected(); else renderPick();
}

function provLabelOf(catalog, id) {
  const p = (catalog || []).find((c) => c.id === id);
  return p ? p.label : id;
}

/* Per-registrar DNS guidance. The record VALUES come from the provider / the
   generator; this just tells you how THIS host wants the Name/host entered,
   where the record editor lives, and its gotchas. `tips` are static authored
   HTML; only {d} (the domain) is interpolated and escaped. */
const DNS_HOSTS = [
  { id: "godaddy", label: "GoDaddy",
    where: "Domain Portfolio → your domain → DNS → Manage DNS (Add New Record).",
    tips: [
      "In <b>Name</b>, enter only the host part (e.g. <code>resend._domainkey</code>, <code>send</code>) — GoDaddy appends your domain. Use <code>@</code> for the root.",
      "Paste TXT values as-is, no surrounding quotes. TTL: 1 hour / default is fine."] },
  { id: "cloudflare", label: "Cloudflare",
    where: "Pick your domain → DNS → Records → Add record.",
    tips: [
      "In <b>Name</b>, enter the host (or <code>@</code> for the root); Cloudflare shows the full name but stores just the host.",
      "For any CNAME/MX used for email auth, set <b>Proxy status to “DNS only” (grey cloud)</b> — an orange cloud breaks verification.",
      "Paste the value exactly; TTL Auto is fine."] },
  { id: "namecheap", label: "Namecheap",
    where: "Domain List → Manage → Advanced DNS → Add New Record.",
    tips: [
      "In <b>Host</b>, enter the subdomain (e.g. <code>resend._domainkey</code>) or <code>@</code> for the root — don’t include your domain.",
      "Put the record value in <b>Value</b>; TTL Automatic."] },
  { id: "porkbun", label: "Porkbun",
    where: "Domain → Details → DNS Records.",
    tips: [
      "In <b>Host</b>, enter the subdomain, or leave it blank for the root.",
      "Set Type, then paste the value in <b>Answer/Value</b>; default TTL."] },
  { id: "hostinger", label: "Hostinger",
    where: "hPanel → Domains → DNS / Nameservers → Manage DNS records.",
    tips: [
      "In <b>Name</b>, enter the host, or <code>@</code> for the root.",
      "Paste the value in <b>Points to / Content</b>; leave TTL default."] },
  { id: "squarespace", label: "Google Domains / Squarespace",
    where: "Domains → your domain → DNS → Custom records.",
    tips: [
      "Enter the host in <b>Host</b> (or <code>@</code> for the root) and the value under <b>Data</b>.",
      "Google Domains moved to Squarespace — the fields are the same."] },
  { id: "route53", label: "AWS Route 53",
    where: "Hosted zones → your zone → Create record.",
    tips: [
      "Record name takes the <b>full</b> name (e.g. <code>resend._domainkey.{d}</code>) — Route 53 does <b>not</b> auto-append your domain.",
      "For TXT, wrap the value in quotes exactly as the console shows."] },
  { id: "other", label: "Other / generic",
    where: "Open your DNS host’s record editor and add each record by type.",
    tips: [
      "Most hosts want only the host/subdomain in the Name field and append your domain automatically; use <code>@</code> for the root.",
      "If a record won’t verify, try the fully-qualified name (<code>…{d}</code>) instead, and paste TXT values exactly."] },
];

function dnsHostGuideHtml(prefix, domain) {
  let saved = "godaddy";
  try { saved = localStorage.getItem("dns_host") || "godaddy"; } catch (e) { /* ignore */ }
  const opts = DNS_HOSTS.map((h) =>
    `<option value="${h.id}"${h.id === saved ? " selected" : ""}>${esc(h.label)}</option>`).join("");
  return `<div class="w-dnsguide">
    <div class="w-row" style="align-items:center;gap:8px;margin-bottom:6px">
      <span class="w-label" style="margin:0">Your DNS host</span>
      <select id="${prefix}_dnshost" style="width:auto">${opts}</select>
    </div>
    <div id="${prefix}_dnstip"></div></div>`;
}

function dnsHostTipHtml(hostId, domain) {
  const h = DNS_HOSTS.find((x) => x.id === hostId) || DNS_HOSTS[0];
  const d = esc(domain || "yourdomain.com");
  const tips = h.tips.map((t) => `<li>${t.replace(/\{d\}/g, d)}</li>`).join("");
  return `<div class="w-note"><div><strong>${esc(h.label)}:</strong> ${esc(h.where)}
    <ul class="w-steps" style="margin:6px 0 0">${tips}</ul></div></div>`;
}

function wireDnsHostGuide(prefix, domain) {
  const sel = $(`#${prefix}_dnshost`), tip = $(`#${prefix}_dnstip`);
  if (!sel || !tip) return;
  const paint = () => { tip.innerHTML = dnsHostTipHtml(sel.value, domain); };
  sel.addEventListener("change", () => {
    try { localStorage.setItem("dns_host", sel.value); } catch (e) { /* ignore */ }
    paint();
  });
  paint();
}
