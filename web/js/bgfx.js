/* Moving background: a slow, domain-warped gradient behind the login page,
   Home and an empty Nova chat. Off in Settings (or when the reduced-motion
   preference is on and no choice was saved). Per device, not per member.
   Never throws into the app; without WebGL it leaves a CSS still gradient. */
(function () {
  "use strict";

  const KEY = "outreach.ui.bgfx";
  let mem = null;          // in-memory copy when localStorage is blocked
  let page = "";           // last route name passed to sync()
  let stopBtn = null;

  let mql = null;
  try {
    mql = (window.matchMedia && window.matchMedia("(prefers-reduced-motion: reduce)")) || null;
  } catch (e) { mql = null; }

  // ---- engine state ----
  let canvas = null, gl = null, program = null, buffer = null, attrib = -1, uniforms = null;
  let observer = null;
  let raf = 0;
  let running = false;
  let frozen = false;
  let slow = false;
  let failed = false;
  let activeScreen = "";
  let lastTheme = "";
  let resizePending = false;
  let pendingDraw = false;
  let time = 0;
  let lastDraw = 0;
  let perfCount = 0, perfSum = 0, perfN = 0, prevDrawnAt = 0;
  let costDone = false;
  let costCount = 0;
  let costSamples = [];
  let costBuf = null;

  const VERT_SRC = `attribute vec2 a_pos;
void main() {
  gl_Position = vec4(a_pos, 0.0, 1.0);
}
`;

  const FRAG_SRC = `#ifdef GL_FRAGMENT_PRECISION_HIGH
precision highp float;
#else
precision mediump float;
#endif
uniform vec2 u_res; uniform float u_time; uniform float u_mix;
uniform vec3 u_base; uniform vec3 u_a; uniform vec3 u_b; uniform vec3 u_c;
float hash(vec2 p){ vec3 q = fract(vec3(p.xyx) * .1031); q += dot(q, q.yzx + 33.33); return fract((q.x + q.y) * q.z); }
float noise(vec2 p){ vec2 i = floor(p), f = fract(p); vec2 u = f*f*f*(f*(f*6.-15.)+10.);
  return mix(mix(hash(i), hash(i+vec2(1,0)), u.x), mix(hash(i+vec2(0,1)), hash(i+vec2(1,1)), u.x), u.y); }
float fbm(vec2 p){ float v = 0., a = .5; for (int i = 0; i < 3; i++) { v += a*noise(p); p = mat2(.8,.6,-.6,.8)*p*2.03; a *= .5; } return v / .875; }
void main(){
  vec2 p = (gl_FragCoord.xy - .5*u_res) / min(u_res.x, u_res.y) * 1.3;
  float t = u_time * .045;
  vec2 q = vec2(fbm(p + vec2(0., t)), fbm(p + vec2(5.2, 1.3 - t)));
  vec2 r = vec2(fbm(p + 2.6*q + vec2(1.7 + t, 9.2)), fbm(p + 2.6*q + vec2(8.3, 2.8 - t)));
  float f = fbm(p + 2.8*r);
  vec3 col = mix(u_base, u_a, smoothstep(.30, .68, f));
  col = mix(col, u_b, smoothstep(.36, .64, r.x) * .85);
  col = mix(col, u_c, smoothstep(.50, .78, q.y) * .7);
  col = mix(u_base, col, u_mix);
  col += (hash(gl_FragCoord.xy + fract(u_time)*61.) - .5) * .022;
  gl_FragColor = vec4(col, 1.);
}
`;

  // Palettes as 0-1 values, no gamma conversion.
  const DARK = {
    base: [15 / 255, 20 / 255, 32 / 255],
    a: [39 / 255, 66 / 255, 184 / 255],
    b: [91 / 255, 52 / 255, 201 / 255],
    c: [10 / 255, 14 / 255, 26 / 255],
  };
  const LIGHT = {
    base: [246 / 255, 247 / 255, 249 / 255],
    a: [185 / 255, 200 / 255, 251 / 255],
    b: [207 / 255, 188 / 255, 250 / 255],
    c: [238 / 255, 241 / 255, 254 / 255],
  };
  const LOGIN_BASE = [14 / 255, 17 / 255, 22 / 255];

  // ---- setting ----
  function storedValue() {
    try {
      const v = window.localStorage.getItem(KEY);
      if (v === "on" || v === "off") { mem = v; return v; }
    } catch (e) { /* blocked: use the in-memory copy */ }
    return mem;
  }

  function enabled() {
    try {
      const v = storedValue();
      if (v === "on") return true;
      if (v === "off") return false;
      try {
        if (mql && mql.matches) return false;
      } catch (e) {}
      return true;
    } catch (e) {
      return false;
    }
  }

  function setEnabled(on) {
    slow = false;
    costDone = false;
    costCount = 0;
    costSamples.length = 0;
    const v = on ? "on" : "off";
    mem = v;
    try { window.localStorage.setItem(KEY, v); } catch (e) {}
    sync();
  }

  // ---- which screen ----
  function computeScreen(pg) {
    if (pg === "login") return "login";
    if (pg === "home" || pg === "dashboard") return "home";
    if (pg === "assistant") {
      try {
        if (document.querySelector(".nova-shell .nova-intro")) return "nova";
      } catch (e) {}
    }
    return "";
  }

  function readTheme() {
    try {
      return (document.body && document.body.dataset.theme === "dark") ? "dark" : "light";
    } catch (e) { return "light"; }
  }

  function paletteFor(screen, theme) {
    if (screen === "login") {
      return { base: LOGIN_BASE, a: DARK.a, b: DARK.b, c: DARK.c, mix: 0.85 };
    }
    const dark = theme === "dark";
    const p = dark ? DARK : LIGHT;
    const mix = screen === "nova" ? 0.8 : (dark ? 0.5 : 0.32);
    return { base: p.base, a: p.a, b: p.b, c: p.c, mix };
  }

  function applyPalette(screen, theme) {
    const p = paletteFor(screen, theme);
    lastTheme = theme;
    if (!gl || !uniforms) return;
    try {
      gl.uniform1f(uniforms.mix, p.mix);
      gl.uniform3f(uniforms.base, p.base[0], p.base[1], p.base[2]);
      gl.uniform3f(uniforms.a, p.a[0], p.a[1], p.a[2]);
      gl.uniform3f(uniforms.b, p.b[0], p.b[1], p.b[2]);
      gl.uniform3f(uniforms.c, p.c[0], p.c[1], p.c[2]);
    } catch (e) {}
  }

  // ---- login stop/show button ----
  function syncButton(screen, en) {
    try {
      const show = screen === "login" || (page === "login" && !en);
      let b = (stopBtn && stopBtn.isConnected) ? stopBtn : null;
      if (!b) {
        try { b = document.getElementById("bgfxStop"); } catch (e) {}
      }
      if (!show) {
        if (b) { try { b.remove(); } catch (e) {} }
        if (stopBtn) { try { stopBtn.remove(); } catch (e) {} }
        stopBtn = null;
        try { document.querySelectorAll("#bgfxStop").forEach((x) => x.remove()); } catch (e) {}
        return;
      }
      if (!b) {
        b = document.createElement("button");
        b.type = "button";
        b.id = "bgfxStop";
        b.className = "bgfx-stop";
        b.addEventListener("click", function () {
          try {
            setEnabled(!enabled());
            const cur = document.getElementById("bgfxStop");
            if (cur && cur.focus) cur.focus();
          } catch (e) {}
        });
        try { document.body.appendChild(b); } catch (e) {}
      }
      stopBtn = b;
      try {
        const label = en ? "Stop moving background" : "Show moving background";
        if (b.textContent !== label) b.textContent = label;
      } catch (e) {}
      try {
        document.querySelectorAll("#bgfxStop").forEach((x) => { if (x !== b) x.remove(); });
      } catch (e) {}
    } catch (e) {}
  }

  // ---- WebGL ----
  function compileShader(ctx, type, src) {
    const sh = ctx.createShader(type);
    if (!sh) return null;
    ctx.shaderSource(sh, src);
    ctx.compileShader(sh);
    if (!ctx.getShaderParameter(sh, ctx.COMPILE_STATUS)) {
      try { ctx.deleteShader(sh); } catch (e) {}
      return null;
    }
    return sh;
  }

  function updateSize() {
    if (!canvas) return;
    try {
      const w = Math.max(1, window.innerWidth || 1);
      const h = Math.max(1, window.innerHeight || 1);
      const scale = Math.min(1, Math.sqrt(480000 / (w * h)));
      const cw = Math.max(1, Math.round(w * scale));
      const ch = Math.max(1, Math.round(h * scale));
      if (canvas.width !== cw) canvas.width = cw;
      if (canvas.height !== ch) canvas.height = ch;
    } catch (e) {}
  }

  function drawFrame() {
    if (!canvas || !gl || !program) return;
    try {
      if (resizePending) {
        updateSize();
        resizePending = false;
      }
      gl.viewport(0, 0, canvas.width, canvas.height);
      gl.useProgram(program);
      gl.bindBuffer(gl.ARRAY_BUFFER, buffer);
      gl.enableVertexAttribArray(attrib);
      gl.vertexAttribPointer(attrib, 2, gl.FLOAT, false, 0, 0);
      if (uniforms && uniforms.res) gl.uniform2f(uniforms.res, canvas.width, canvas.height);
      if (uniforms && uniforms.time) gl.uniform1f(uniforms.time, time);
      let measure = false;
      let t0 = 0;
      if (!costDone && !frozen && running && !slow && !document.hidden) {
        costCount++;
        if (costCount > 10 && costCount <= 15) {
          try {
            if (!costBuf) costBuf = new Uint8Array(4);
            measure = true;
          } catch (e) {
            costDone = true;
            costSamples.length = 0;
          }
        }
      }
      if (measure) {
        try {
          t0 = window.performance.now();
        } catch (e) {
          measure = false;
          costDone = true;
          costSamples.length = 0;
        }
      }
      gl.drawArrays(gl.TRIANGLES, 0, 3);
      if (measure) {
        try {
          gl.readPixels(0, 0, 1, 1, gl.RGBA, gl.UNSIGNED_BYTE, costBuf);
          const elapsed = window.performance.now() - t0;
          costSamples.push(elapsed);
          if (costSamples.length >= 5) {
            costDone = true;
            const sorted = costSamples.slice().sort((a, b) => a - b);
            const median = sorted[2];
            costSamples.length = 0;
            if (median > 20) {
              slow = true;
              frozen = true;
              running = false;
              pendingDraw = false;
            }
          }
        } catch (e) {
          costDone = true;
          costSamples.length = 0;
        }
      }
    } catch (e) {}
  }

  function resetPerf() {
    perfCount = 0;
    perfSum = 0;
    perfN = 0;
    prevDrawnAt = 0;
    costCount = 0;
    costSamples.length = 0;
  }

  function schedule() {
    try {
      if (!canvas || !gl || failed || document.hidden) return;
      if (raf) return;
      raf = window.requestAnimationFrame(onFrame);
    } catch (e) { raf = 0; }
  }

  function requestOneShot() {
    if (!canvas || !gl || failed) return;
    pendingDraw = true;
    if (document.hidden) return;
    schedule();
  }

  function onFrame(now) {
    raf = 0;
    try {
      if (!canvas || !gl || failed) return;
      if (document.hidden) return;
      if (typeof now !== "number") {
        now = (window.performance && performance.now) ? performance.now() : Date.now();
      }
      if (frozen) {
        if (!pendingDraw) return;
        pendingDraw = false;
        drawFrame();
        return;
      }
      if (!running) return;
      const wasResize = resizePending;
      if (!wasResize && lastDraw && (now - lastDraw) < 32) {
        schedule();
        return;
      }
      const delta = lastDraw ? (now - lastDraw) / 1000 : 0;
      time += Math.min(Math.max(delta, 0), 0.1);
      drawFrame();
      lastDraw = now;
      if (frozen || !running) return;
      if (prevDrawnAt) {
        perfCount++;
        if (perfCount > 10 && perfN < 40) {
          perfSum += (now - prevDrawnAt);
          perfN++;
          if (perfN >= 40) {
            const avg = perfSum / perfN;
            if (avg > 90) {
              slow = true;
              frozen = true;
              running = false;
              pendingDraw = false;
              return;
            }
          }
        }
      }
      prevDrawnAt = now;
      schedule();
    } catch (e) {}
  }

  function observeTheme() {
    if (observer) {
      try { observer.disconnect(); } catch (e) {}
      observer = null;
    }
    if (typeof MutationObserver === "undefined") return;
    try {
      observer = new MutationObserver(function () {
        try {
          if (!canvas || !gl || failed) return;
          const theme = readTheme();
          if (theme === lastTheme) return;
          applyPalette(activeScreen, theme);
          if (frozen) requestOneShot();
          else if (running && !document.hidden) schedule();
        } catch (e) {}
      });
      observer.observe(document.body, { attributes: true, attributeFilter: ["data-theme"] });
    } catch (e) { observer = null; }
  }

  function cleanupEngine(release) {
    running = false;
    if (raf) {
      try { cancelAnimationFrame(raf); } catch (e) {}
      raf = 0;
    }
    if (observer) {
      try { observer.disconnect(); } catch (e) {}
      observer = null;
    }
    const c = canvas, g = gl;
    canvas = null; gl = null; program = null; buffer = null; attrib = -1; uniforms = null;
    resizePending = false;
    pendingDraw = false;
    frozen = false;
    lastDraw = 0;
    if (c) {
      try { c._bgfxReleasing = true; } catch (e) {}
      try {
        if (release !== false && g) {
          const ext = g.getExtension("WEBGL_lose_context");
          if (ext) ext.loseContext();
        }
      } catch (e) {}
      try { c.remove(); } catch (e) {}
    }
  }

  function failToStill() {
    cleanupEngine(false);
    failed = true;
    running = false;
    frozen = false;
    try { document.body.dataset.bgfxStill = "1"; } catch (e) {}
  }

  function onContextLost(e) {
    try {
      const c = e && e.currentTarget;
      if (c && c._bgfxReleasing) return;     // our own release
      if (e && e.preventDefault) e.preventDefault();
      failToStill();
    } catch (err) {}
  }

  function start(screen, theme) {
    cleanupEngine(true);
    failed = false;

    const c = document.createElement("canvas");
    c.id = "bgfx";
    c.setAttribute("aria-hidden", "true");

    let ctx = null, vs = null, fs = null, prog = null, buf = null;
    try {
      ctx = c.getContext("webgl", {
        alpha: false,
        antialias: false,
        depth: false,
        stencil: false,
        powerPreference: "low-power",
        failIfMajorPerformanceCaveat: true,
      });
      if (!ctx) throw new Error("WebGL unavailable");

      vs = compileShader(ctx, ctx.VERTEX_SHADER, VERT_SRC);
      if (!vs) throw new Error("vertex shader failed");
      fs = compileShader(ctx, ctx.FRAGMENT_SHADER, FRAG_SRC);
      if (!fs) throw new Error("fragment shader failed");

      prog = ctx.createProgram();
      if (!prog) throw new Error("program failed");
      ctx.attachShader(prog, vs);
      ctx.attachShader(prog, fs);
      ctx.linkProgram(prog);
      if (!ctx.getProgramParameter(prog, ctx.LINK_STATUS)) throw new Error("link failed");
      ctx.deleteShader(vs); vs = null;
      ctx.deleteShader(fs); fs = null;
      ctx.useProgram(prog);

      buf = ctx.createBuffer();
      if (!buf) throw new Error("buffer failed");
      ctx.bindBuffer(ctx.ARRAY_BUFFER, buf);
      ctx.bufferData(ctx.ARRAY_BUFFER, new Float32Array([-1, -1, 3, -1, -1, 3]), ctx.STATIC_DRAW);
      const loc = ctx.getAttribLocation(prog, "a_pos");
      if (loc < 0) throw new Error("attribute failed");
      ctx.enableVertexAttribArray(loc);
      ctx.vertexAttribPointer(loc, 2, ctx.FLOAT, false, 0, 0);

      const uni = {
        res: ctx.getUniformLocation(prog, "u_res"),
        time: ctx.getUniformLocation(prog, "u_time"),
        mix: ctx.getUniformLocation(prog, "u_mix"),
        base: ctx.getUniformLocation(prog, "u_base"),
        a: ctx.getUniformLocation(prog, "u_a"),
        b: ctx.getUniformLocation(prog, "u_b"),
        c: ctx.getUniformLocation(prog, "u_c"),
      };

      c.addEventListener("webglcontextlost", onContextLost, false);
      if (document.body.firstChild) document.body.insertBefore(c, document.body.firstChild);
      else document.body.appendChild(c);

      canvas = c;
      gl = ctx;
      program = prog;
      buffer = buf;
      attrib = loc;
      uniforms = uni;
      activeScreen = screen;
      time = Math.random() * 100;
      lastDraw = 0;
      resizePending = true;
      failed = false;
      resetPerf();
      try { delete document.body.dataset.bgfxStill; } catch (e) {}
      applyPalette(screen, theme);
      observeTheme();
      if (slow) {
        frozen = true;
        running = false;
        pendingDraw = false;
        requestOneShot();
      } else {
        frozen = false;
        pendingDraw = false;
        running = true;
        schedule();
      }
    } catch (err) {
      try { if (vs && ctx) ctx.deleteShader(vs); } catch (e) {}
      try { if (fs && ctx) ctx.deleteShader(fs); } catch (e) {}
      try { if (prog && ctx) ctx.deleteProgram(prog); } catch (e) {}
      try { if (buf && ctx) ctx.deleteBuffer(buf); } catch (e) {}
      try { c._bgfxReleasing = true; } catch (e) {}
      try {
        if (ctx) {
          const ext = ctx.getExtension("WEBGL_lose_context");
          if (ext) ext.loseContext();
        }
      } catch (e) {}
      try { c.remove(); } catch (e) {}
      canvas = null; gl = null; program = null; buffer = null; attrib = -1; uniforms = null;
      if (raf) { try { cancelAnimationFrame(raf); } catch (e) {} raf = 0; }
      if (observer) { try { observer.disconnect(); } catch (e) {} observer = null; }
      running = false;
      frozen = false;
      failed = true;
      resizePending = false;
      pendingDraw = false;
      activeScreen = screen;
      try { document.body.dataset.bgfxStill = "1"; } catch (e) {}
    }
  }

  function stop() {
    cleanupEngine(true);
    failed = false;
    activeScreen = "";
    try { delete document.body.dataset.bgfx; } catch (e) {}
    try { delete document.body.dataset.bgfxStill; } catch (e) {}
  }

  function sync(nextPage) {
    try {
      if (typeof nextPage === "string") page = nextPage;
      const en = enabled();
      const screen = computeScreen(page);
      syncButton(screen, en);

      if (en && screen) {
        try { document.body.dataset.bgfx = screen; } catch (e) {}

        if (failed && activeScreen === screen) {
          try { document.body.dataset.bgfxStill = "1"; } catch (e) {}
          return;
        }
        if (failed && activeScreen !== screen) failed = false;

        const theme = readTheme();
        if (canvas && gl && canvas.isConnected) {
          if (activeScreen !== screen) {
            activeScreen = screen;
            applyPalette(screen, theme);
            if (frozen) requestOneShot();
            else if (running && !document.hidden) schedule();
          } else if (theme !== lastTheme) {
            applyPalette(screen, theme);
            if (frozen) requestOneShot();
          }
          try { delete document.body.dataset.bgfxStill; } catch (e) {}
          return;
        }
        activeScreen = screen;
        start(screen, theme);
        return;
      }

      stop();
    } catch (e) {}
  }

  // ---- events ----
  function onResize() {
    try {
      if (!canvas || !gl || failed) return;
      resizePending = true;
      if (frozen) requestOneShot();
      else if (running) schedule();
    } catch (e) {}
  }

  function onVisibility() {
    try {
      if (document.hidden) {
        if (raf) {
          try { cancelAnimationFrame(raf); } catch (e) {}
          raf = 0;
        }
        return;
      }
      if (!canvas || !gl || failed) return;
      if (frozen) {
        if (pendingDraw) schedule();
        return;
      }
      if (running) {
        resetPerf();
        schedule();
      }
    } catch (e) {}
  }

  try { window.addEventListener("resize", onResize); } catch (e) {}
  try { document.addEventListener("visibilitychange", onVisibility); } catch (e) {}

  try {
    window.addEventListener("storage", function (e) {
      try {
        if (e && e.key !== null && e.key !== KEY) return;
        if (e && e.key === KEY) {
          if (e.newValue === "on" || e.newValue === "off") mem = e.newValue;
          else mem = null;
        } else if (e && e.key === null) {
          mem = null;
        }
        sync();
      } catch (err) {}
    });
  } catch (e) {}

  try {
    if (mql) {
      const onMotion = function () { try { sync(); } catch (e) {} };
      if (mql.addEventListener) mql.addEventListener("change", onMotion);
      else if (mql.addListener) mql.addListener(onMotion);
    }
  } catch (e) {}

  try {
    window.BgFx = { sync: sync, enabled: enabled, setEnabled: setEnabled };
  } catch (e) {}
})();
