/* Location picker: an address box with suggestions and a map with a movable pin.
   Typing suggests places. Pasting an address, coordinates or a Google Maps link
   drops the pin. Lookups go through our server; map tiles come from OpenStreetMap. */
let leafletLoading;
function loadLeaflet() {
  return leafletLoading ||= new Promise((done, fail) => {
    const css = document.createElement("link");
    css.rel = "stylesheet"; css.href = "/vendor/leaflet/leaflet.css";
    const js = document.createElement("script");
    js.src = "/vendor/leaflet/leaflet.js";
    js.onload = () => done(window.L);
    js.onerror = () => { leafletLoading = null; fail(new Error("The map couldn't load")); };
    document.head.append(css, js);
  });
}

// "14.55, 121.02" or a full map link -> {lat, lon}. A link's !3d!4d is the place
// itself; its @ is only where the map was centred.
function readCoords(text) {
  const n = "(-?\\d{1,3}(?:\\.\\d+)?)";
  const m = text.match(new RegExp(`^\\s*${n}\\s*,\\s*${n}\\s*$`))
    || (/^https?:/i.test(text.trim()) && (text.match(new RegExp(`!3d${n}!4d${n}`))
      || text.match(new RegExp(`[?&](?:q|query|ll)=${n}(?:,|%2C)${n}`, "i"))
      || text.match(new RegExp(`@${n},${n}`))));
  if (!m) return null;
  const lat = +m[1], lon = +m[2];
  return Math.abs(lat) <= 90 && Math.abs(lon) <= 180 ? { lat, lon } : null;
}

const locationPickerHtml = (id, value) => `
  <div class="w-place"><input type="text" id="${id}" maxlength="200" autocomplete="off" role="combobox"
      aria-expanded="false" aria-autocomplete="list" aria-controls="${id}_list"
      placeholder="Search or paste an address" value="${esc(value || "")}">
    <div class="w-place-list" id="${id}_list" role="listbox" hidden></div></div>
  <div class="w-place-map" id="${id}_map"></div>
  <div class="w-hint" id="${id}_note" aria-live="polite"></div>
  <button type="button" class="btn sm" id="${id}_find" style="margin-top:6px">Detect address</button>`;

// Returns { pin(), settled(), detect() }. `start` is a saved {lat, lon}, if there
// is one. `who()` gives the {name, site} that "Detect address" looks for.
function wireLocationPicker(id, start, who) {
  const input = $("#" + id), list = $(`#${id}_list`), note = $(`#${id}_note`), box = $(`#${id}_map`);
  const HELP = "Paste an address or a map link, or click the map to place the pin.";
  let pin = start && start.lat != null && start.lon != null ? { lat: +start.lat, lon: +start.lon } : null;
  let L, map, marker, seq = 0, timer, found = [], at = -1, looked = input.value.trim(), busy = Promise.resolve(), pending = false, detecting = false;
  const alive = () => document.contains(input);
  const say = (text, offer) => {
    note.classList.remove("w-place-many");
    note.textContent = text;
    if (offer) button("Use this address", () => { looked = input.value = offer; say("Pinned."); });
  };
  function button(text, run) {
    const b = document.createElement("button");
    b.type = "button"; b.className = "w-place-use"; b.textContent = text;
    b.addEventListener("click", run);
    note.append(" ", b);
  }
  const hide = () => { list.hidden = true; at = -1; input.setAttribute("aria-expanded", "false"); input.removeAttribute("aria-activedescendant"); };

  function draw(zoom) {
    if (!map || !alive()) return;
    if (!pin) { if (marker) { marker.remove(); marker = null; } return; }
    if (marker) marker.setLatLng([pin.lat, pin.lon]);
    else {
      marker = L.marker([pin.lat, pin.lon], { draggable: true, title: "Drag to move the pin", icon: L.divIcon({
        className: "w-place-pin", iconSize: [30, 38], iconAnchor: [15, 36],
        html: '<svg viewBox="0 0 30 38" aria-hidden="true"><path d="M15 1a13 13 0 00-13 13c0 9.5 13 23 13 23s13-13.5 13-23A13 13 0 0015 1z"/><circle cx="15" cy="14" r="5"/></svg>' }) }).addTo(map);
      marker.on("dragend", () => moved(marker.getLatLng()));
    }
    if (zoom) map.setView([pin.lat, pin.lon], zoom);
  }
  // The person chose a spot: that wins over any lookup still on its way.
  function moved(p) {
    const w = p.wrap ? p.wrap() : { lat: p.lat, lng: p.lon };
    pin = { lat: +w.lat.toFixed(6), lon: +w.lng.toFixed(6) };
    draw(); hide(); clearTimeout(timer);
    const mine = ++seq;
    say("Looking up this spot…");
    return busy = api(`/api/places/reverse?lat=${pin.lat}&lon=${pin.lon}`).then((r) => {
      if (mine !== seq || !alive()) return;
      const label = r.place && r.place.label;
      if (!label) return say("Pinned. No address is known for this spot.");
      if (!input.value.trim()) { looked = input.value = label; return say("Pinned. Drag the pin to adjust it."); }
      if (label !== input.value.trim()) say(`Pin moved near ${label}.`, label);
      else say("Pinned.");
    }).catch(() => { if (mine === seq && alive()) say("Pinned. The address couldn't be looked up."); });
  }
  function choose(p, text) {
    ++seq; clearTimeout(timer);
    looked = input.value = p.label.slice(0, 200); pin = { lat: p.lat, lon: p.lon };
    hide(); draw(16); say(text || "Pinned. Drag the pin to adjust it.");
  }
  // Look for the company's own address. It fills the form; nothing is saved yet.
  // `quiet` runs by itself, so it never replaces an address or reports a miss.
  function detect(quiet) {
    const { name, site } = who();
    if (quiet && (input.value.trim() || pin || detecting)) return;
    if (!name && !site) return say("Enter the company's name or website first.");
    const mine = ++seq;
    clearTimeout(timer); hide(); detecting = true;
    say("Looking for this company's address…");
    api(`/api/places/company?name=${encodeURIComponent(name)}&site=${encodeURIComponent(site)}`).then((r) => {
      if (mine !== seq || !alive()) return;
      const from = r.source === "website" ? "Found on the company's website" : "Found on the map";
      if (r.address) {
        const p = r.places[0];
        if (p) return choose({ label: r.address, lat: p.lat, lon: p.lon }, `${from}. Check it, then save.`);
        looked = input.value = r.address; pin = null; draw();
        return say(`${from}, but we couldn't pin it. Click the map to place the pin.`);
      }
      if (r.places.length === 1) return choose(r.places[0], `${from}. Check it, then save.`);
      if (!r.places.length) return say(quiet ? HELP : "We couldn't find this company's address. Paste it here, or place the pin yourself.");
      say("Several places have this name. Is it one of these?");
      r.places.forEach((p) => button(p.label, () => choose(p)));
      note.classList.add("w-place-many");
    }).catch((e) => { if (mine === seq && alive()) say(quiet ? HELP : e.message); })
      .finally(() => { detecting = false; });
  }
  $(`#${id}_find`).addEventListener("click", () => detect(false));
  // A whole address: keep it as written and pin the best match.
  function lookUp() {
    const text = input.value.trim();
    clearTimeout(timer); hide();
    if (text === looked) return busy;
    looked = text;
    const mine = ++seq;
    if (!text) { pin = null; draw(); say(HELP); return busy; }
    const spot = readCoords(text);
    if (spot) { looked = input.value = ""; const r = moved({ ...spot }); draw(16); return r; }
    pin = null; draw();
    if (/^https?:/i.test(text)) { say("That link has no position in it. Paste the address, or the full link from your browser's address bar."); return busy; }
    say("Finding this address…"); pending = true;
    return busy = api(`/api/places?full=1&q=${encodeURIComponent(text)}`).then((r) => {
      if (mine !== seq || !alive()) return;
      pending = false;
      const p = r.places[0];
      if (!p) return say("We couldn't find that address. Click the map to place the pin yourself.");
      pin = { lat: p.lat, lon: p.lon }; draw(r.approximate ? 14 : 16);
      say(`${r.approximate ? "Closest match" : "Pinned"}: ${p.label}. Drag the pin if it's not quite right.`);
    }).catch((e) => { if (mine === seq && alive()) { pending = false; looked = null; say(e.message); } });
  }
  function suggest() {
    const text = input.value.trim();
    if (text.length < 3 || readCoords(text) || /^https?:/i.test(text)) return hide();
    const mine = ++seq;
    api(`/api/places?q=${encodeURIComponent(text)}`).then((r) => {
      if (mine !== seq || !alive() || document.activeElement !== input) return;
      found = r.places; at = -1;
      list.innerHTML = found.map((p, i) => `<div role="option" id="${id}_o${i}" data-i="${i}">${esc(p.label)}</div>`).join("");
      list.hidden = !found.length; input.setAttribute("aria-expanded", String(!!found.length));
    }).catch(() => {});         // suggestions are a bonus; leaving the box still looks it up
  }

  input.addEventListener("input", (e) => {
    clearTimeout(timer); hide(); ++seq;
    if (pending) { pending = false; looked = null; }     // that lookup was dropped
    if (e.inputType === "insertFromPaste") lookUp();
    else timer = setTimeout(suggest, 350);
  });
  // Leaving the box for one of these buttons isn't a request to look it up.
  input.addEventListener("blur", (e) => { if (!e.relatedTarget?.closest(`#${id}_find, #${id}_note`)) lookUp(); });
  input.addEventListener("keydown", (e) => {
    if (e.key === "Enter") { e.preventDefault(); if (!list.hidden && at >= 0) choose(found[at]); else lookUp(); }
    else if (e.key === "Escape" && !list.hidden) { e.stopPropagation(); hide(); }
    else if ((e.key === "ArrowDown" || e.key === "ArrowUp") && !list.hidden) {
      e.preventDefault();
      at = (at + (e.key === "ArrowDown" ? 1 : -1) + found.length + (at < 0 && e.key === "ArrowUp" ? 1 : 0)) % found.length;
      [...list.children].forEach((o, i) => o.setAttribute("aria-selected", String(i === at)));
      input.setAttribute("aria-activedescendant", `${id}_o${at}`); list.children[at].scrollIntoView({ block: "nearest" });
    }
  });
  // mousedown, so the box keeps focus and its blur lookup doesn't run first
  list.addEventListener("mousedown", (e) => {
    e.preventDefault();
    const o = e.target.closest("[data-i]");
    if (o) choose(found[+o.dataset.i]);
  });

  say(pin ? "Drag the pin to adjust it." : HELP);
  loadLeaflet().then((lib) => {
    if (!alive()) return;
    L = lib; map = L.map(box, { scrollWheelZoom: false }).setView([15, 20], 1);
    map.attributionControl.setPrefix(false);
    L.tileLayer("https://tile.openstreetmap.org/{z}/{x}/{y}.png", { maxZoom: 19,
      attribution: '&copy; <a href="https://www.openstreetmap.org/copyright" target="_blank" rel="noopener">OpenStreetMap</a>' }).addTo(map);
    // Zoomed out, one pixel is many kilometres: a click there only zooms in.
    map.on("click", (e) => {
      if (map.getZoom() >= 13) return moved(e.latlng);
      map.setView(e.latlng, Math.min(map.getZoom() + 4, 14));
      if (!pin) say("Keep clicking to zoom in, then click the exact spot to place the pin.");
    });
    draw(16);
    // An address saved before pins existed: find it now, saved only on Save.
    if (!pin && looked && looked === input.value.trim()) { looked = null; lookUp(); }
    else if (pin && !input.value.trim()) moved(pin);        // a pin from a map search, no text yet
  }).catch(() => { if (alive()) { box.hidden = true; say("The map couldn't load. You can still type an address."); } });

  // Wait (briefly) for a lookup in progress, so a quick Save keeps the pin.
  return { pin: () => pin, detect,
    settled: () => {
      if (detecting) ++seq;             // never save an address nobody has seen
      return Promise.race([lookUp(), new Promise((r) => setTimeout(r, 8000))]);
    } };
}
