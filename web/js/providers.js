/* AI provider picker: every provider as a card, click one to configure it. */
"use strict";

const AI_PROVIDERS = {     // name, the company or product people know it by, what it costs
  google: ["Google", "Gemini", "Free tier"],
  groq: ["Groq", "Open models", "Free tier"],
  openrouter: ["OpenRouter", "Many models", "Free models"],
  openai: ["OpenAI", "GPT models", "Pay per use"],
  anthropic: ["Anthropic", "Claude", "Pay per use"],
  xai: ["xAI", "Grok", "Pay per use"],
  deepseek: ["DeepSeek", "DeepSeek models", "Low cost"],
};
const aiLogo = (p) => `<span class="ai-logo"><img src="/img/ai/${esc(p)}.svg" alt="" width="24" height="24"></span>`;

// Saved keys; one from before profiles existed has no profile row yet.
function aiSaved(ai) {
  if (ai.profiles?.length) return ai.profiles;
  return ai.configured ? [{ provider: ai.provider, model: ai.model, hint: ai.hint, active: true }] : [];
}

function aiGridHtml(ai) {
  const saved = aiSaved(ai), known = ai.providers || Object.keys(AI_PROVIDERS);
  const order = Object.keys(AI_PROVIDERS).filter((p) => known.includes(p));
  return `<div class="ai-grid">${order.map((p) => {
    const [name, about, cost] = AI_PROVIDERS[p];
    const mine = saved.filter((s) => s.provider === p), active = mine.find((s) => s.active);
    return `<button type="button" class="ai-card${active ? " is-active" : ""}" data-provider="${p}">
      ${aiLogo(p)}<span class="ai-card-txt"><strong>${name}</strong>
        <span>${esc(active ? active.model : about)}</span></span>
      <span class="ai-tag${active ? " on" : mine.length ? " saved" : ""}">${active ? "In use" : mine.length ? "Connected" : cost}</span></button>`;
  }).join("")}</div>`;
}

function aiSetupPanelHtml(ai) {
  return `
    <div class="w-panel" id="aiSetupPanel" data-profile="${ai.profiles?.find((p) => p.active)?.id || ""}">
      <div class="w-panel-head"><h2>AI provider</h2>
        ${ai.configured ? `<a class="btn sm" href="#/assistant">${wic("spark")} Chat with Nova</a>` : ""}</div>
      <div class="w-panel-body">
        ${ai.available ? `<p class="w-muted" style="margin:0 0 14px">Pick a provider and add your key. Nova and AI drafts use the one marked In use.</p>
          ${aiGridHtml(ai)}` : `
          <div class="w-note warn">${wic("send")}<div>Key storage isn’t configured on this server yet.
            Ask the operator to set an encryption key (<code>OUTREACH_CRED_KEY</code>).</div></div>`}
        ${ai.usage?.length ? `<details class="nova-usage"><summary>Usage · ${ai.usage.reduce((sum, u) => sum + Number(u.requests), 0)} requests</summary>
          ${ai.usage.map((u) => `<p>${esc(u.provider)} · ${esc(u.model)}<br>${novaUsage(u)}</p>`).join("")}
          <p>All-time model requests including retries. Token totals include only reported counts.</p></details>` : ""}
        <details class="nova-usage"><summary>What your AI provider receives</summary>
          <p>With each message: your chat, your saved memories, and names and counts from this workspace (campaigns, lists, companies, up to about 150 contacts), plus your sending addresses and domains.</p>
          <p>Contacts’ email addresses are included only when your message is about addresses, and unsent draft text only when it’s about an email or draft.</p>
          <p>AI drafting sends each recipient’s first name, title and company. Your keys and passwords are never included.</p></details>
      </div>
    </div>`;
}

// `rerender` repaints the host view after a change.
function wireAiSetup(el, ai, rerender) {
  $$("[data-provider]", el).forEach((b) => {
    b.onclick = () => openAiProvider(b.dataset.provider, ai, rerender);
  });
}

/* The same cards in a dialog, for places without the settings panel. */
async function openAiPicker(rerender) {
  let ai;
  try { ai = await api("/api/ai/key"); } catch (e) { return toast(e.message, "bad"); }
  if (!ai.available) { location.hash = "#/settings"; return; }
  openModal("Choose an AI provider", aiGridHtml(ai));
  wireAiSetup($("#modalBody"), ai, rerender);
  $("#modalBody .ai-card").focus();
}

function openAiProvider(provider, ai, rerender) {
  const [name, about, cost] = AI_PROVIDERS[provider];
  const mine = aiSaved(ai).filter((s) => s.provider === provider);
  const active = mine.find((s) => s.active);
  const model = active?.model || AI_DEFAULT_MODEL[provider];
  openModal(mine.length ? name : `Connect ${name}`, `
    <div class="ai-head">${aiLogo(provider)}<span><strong>${name}</strong><span>${about} · ${cost}</span></span></div>
    ${mine.length ? `<div class="ai-keys">${mine.map((s) => `<div class="ai-key">
      <span><strong>${esc(s.model)}</strong><span>Key ending ${esc(s.hint || "")}</span></span>
      ${s.active ? '<span class="ai-tag on">In use</span>'
        : `<button type="button" class="btn sm" data-use="${s.id}">Use this</button>`}</div>`).join("")}</div>
      <h3 class="ai-sub">${active ? "Change model or key" : "Add another key"}</h3>` : ""}
    <form id="aiForm" autocomplete="off">
      <div class="w-field"><label class="w-label" for="ai_key">API key${active ? ' <span class="w-faint">optional</span>' : ""}</label>
        <input type="password" id="ai_key" autocomplete="new-password" placeholder="${active ? "Leave blank to keep this key" : "Paste your key"}">
        <p class="w-hint">${AI_PROVIDER_HINT[provider]} Stored encrypted and never shown again.</p></div>
      <div class="w-field"><label class="w-label" for="ai_model_select">Model</label>
        <select id="ai_model_select">${aiModelOptions(provider, model)}</select>
        <input type="text" id="ai_model_custom" aria-label="Model id" placeholder="Type a model id" style="margin-top:6px" value="${esc(model)}">
        <p class="w-hint" id="ai_models_msg" role="status"></p></div>
      <p class="ai-error" id="aiError" role="alert" hidden></p>
      <div class="modal-actions">
        ${active ? '<button type="button" class="btn danger" id="ai_remove">Remove</button><button type="button" class="btn" id="ai_add">Save as another</button>' : ""}
        <button type="submit" class="btn primary" id="ai_save">${active ? "Save changes" : "Connect"}</button></div>
    </form>`);
  const form = $("#aiForm"), key = $("#ai_key"), sel = $("#ai_model_select"), custom = $("#ai_model_custom");
  const msg = $("#ai_models_msg"), error = $("#aiError");
  key.focus();
  const chosen = () => (sel.value === "__custom__" ? custom.value.trim() : sel.value);
  const toggle = () => { custom.hidden = sel.value !== "__custom__"; };
  sel.onchange = toggle;
  toggle();

  // Offer the models this key can really use.
  let asked = 0;
  async function loadModels() {
    const k = key.value.trim(), turn = ++asked;
    if (!k && !active) return;
    msg.textContent = "Loading available models…";
    try {
      const { models = [] } = await api("/api/ai/models", { body: { provider, api_key: k || undefined } });
      if (turn !== asked || !form.isConnected) return;
      if (!models.length) { msg.textContent = ""; return; }
      const cur = chosen();
      sel.innerHTML = (cur && !models.includes(cur) ? [cur, ...models] : models)
        .map((m) => `<option value="${esc(m)}"${m === cur ? " selected" : ""}>${esc(m)}</option>`).join("")
        + '<option value="__custom__">Custom…</option>';
      toggle();
      msg.textContent = cur && !models.includes(cur) ? `${cur} isn’t in this key’s list. Pick another if it fails.`
        : `${models.length} models available`;
    } catch (e) { if (turn === asked && form.isConnected) msg.textContent = `Couldn’t load models: ${e.message}`; }
  }
  key.oninput = () => { error.hidden = true; };
  key.onchange = loadModels;
  if (active) loadModels();

  async function change(work, done) {
    const buttons = $$("#modalBody button");
    error.hidden = true;
    buttons.forEach((b) => { b.disabled = true; });
    try {
      await work();
      await refreshAiStatus();
      if (form.isConnected) closeModal();
      toast(done, "ok");
      refreshNovaModels();
      rerender();
    } catch (e) {
      error.textContent = e.message; error.hidden = false;
      buttons.forEach((b) => { b.disabled = false; });
    }
  }
  const save = (add) => change(async () => {
    if (!key.value.trim() && !active) throw new Error("Paste your API key first.");
    if (!chosen()) throw new Error("Type a model id, or pick one from the list.");
    await api("/api/ai/key", { method: "PUT", body: {
      add, provider, model: chosen(), api_key: key.value.trim() || undefined } });
  }, `Nova now uses ${name}`);
  // Never overwrite another provider's key: only the one in use is edited in place.
  form.onsubmit = (e) => { e.preventDefault(); save(!active); };
  if (active) {
    $("#ai_add").onclick = () => save(true);
    $("#ai_remove").onclick = async () => {
      if (await confirmDialog(`Remove this ${name} key? Another connected provider is used next, if you have one.`,
        { title: "Remove key", confirmLabel: "Remove", danger: true }))
        try {
          await api("/api/ai/key", { method: "DELETE" });
          await refreshAiStatus(); toast("Key removed", "ok"); refreshNovaModels(); rerender();
        } catch (e) { toast(e.message, "bad"); }
    };
  }
  $$("[data-use]").forEach((b) => {
    b.onclick = () => change(() => api("/api/ai/key", { method: "PUT", body: { profile_id: Number(b.dataset.use) } }),
      `Nova now uses ${name}`);
  });
}
