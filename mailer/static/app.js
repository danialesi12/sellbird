"use strict";
// Mailer UI: plain JS, no build step, mobile first. Every value from the database goes through esc().

const $ = (s, el = document) => el.querySelector(s);
const $$ = (s, el = document) => [...el.querySelectorAll(s)];
const esc = (v) => String(v ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
const fmt = (n) => Number(n || 0).toLocaleString("it-IT");
const STATUS_LABEL = { confirmed: "attivo", unsubscribed: "disiscritto", blacklisted: "blacklist", bounced: "bounce", complained: "spam",
  draft: "bozza", sending: "in invio", paused: "in pausa", done: "completata", cancelled: "annullata", sent: "inviata", pending: "in coda", failed: "fallita", skipped: "saltata" };
const pill = (s) => `<span class="pill ${esc(s)}">${esc(STATUS_LABEL[s] || s)}</span>`;
let META = null;

// Bumped on every navigation: a GET that answers after the user moved on is dropped,
// so a slow page never draws over the one now on screen.
let navToken = 0;
class Stale extends Error {}
async function api(path, opts = {}) {
  const token = navToken;
  const init = { method: opts.method || "GET", headers: {} };
  if (opts.body !== undefined) {
    if (opts.raw) init.body = opts.body;
    else { init.body = JSON.stringify(opts.body); init.headers["Content-Type"] = "application/json"; }
  }
  const r = await fetch(path, init);
  const data = (r.headers.get("content-type") || "").includes("json") ? await r.json() : await r.text();
  if (r.status === 401) { location.href = "/login"; throw new Stale(); }
  if (init.method === "GET" && token !== navToken) throw new Stale();
  if (!r.ok) {
    const d = data && (data.error || data.detail);
    throw new Error(typeof d === "string" ? d : d ? JSON.stringify(d) : `Errore ${r.status}`);
  }
  return data;
}
function toast(msg, bad = false) {
  const t = $("#toast"); t.textContent = msg; t.className = "toast" + (bad ? " bad" : ""); t.hidden = false;
  clearTimeout(toast._t); toast._t = setTimeout(() => (t.hidden = true), bad ? 6000 : 2500);
}
// Wraps an async loader so that only the most recent call draws its result (filters fire on every keystroke).
function latest(fn) {
  let seq = 0;
  return async (...args) => { const my = ++seq; const draw = () => my === seq; return fn(draw, ...args); };
}
async function guard(fn) { try { return await fn(); } catch (e) { if (!(e instanceof Stale)) toast(e.message, true); } }
function modal(html) { $("#modal-box").innerHTML = html; $("#modal").hidden = false; $("#modal-box").scrollTop = 0; return $("#modal-box"); }
function closeModal() { $("#modal").hidden = true; $("#modal-box").innerHTML = ""; }
$("#modal").addEventListener("mousedown", (e) => { if (e.target.id === "modal") closeModal(); });
document.addEventListener("keydown", (e) => { if (e.key === "Escape") closeModal(); });
const footer = (ok = "Salva", extra = "") => `<div class="actions">${extra}<span class="spacer"></span><button onclick="closeModal()">Annulla</button><button class="primary" id="ok">${ok}</button></div>`;
function sheet(title, actions) {
  const box = modal(`<h2>${esc(title)}</h2><div class="sheet">${actions.map((a, i) => `<button data-i="${i}" class="${a.danger ? "danger" : ""}">${esc(a.label)}</button>`).join("")}</div>`);
  $$("button", box).forEach((b) => (b.onclick = () => { closeModal(); actions[+b.dataset.i].run(); }));
}

async function loadMeta() {
  META = await api("/api/meta");
  $("#counts").textContent = `${fmt(META.counts.sendable)} contattabili`;
}
const fieldLabel = (k) => (META.fields.find((f) => f.key === k) || {}).label || k;
const fieldOptions = (sel, skip = []) => META.fields.filter((f) => !skip.includes(f.key)).map((f) => `<option value="${esc(f.key)}" ${f.key === sel ? "selected" : ""}>${esc(f.label)}</option>`).join("");
const firstCustom = () => (META.fields.find((f) => !["EMAIL", "STATUS"].includes(f.key)) || { key: "EMAIL" }).key;

// ---------------------------------------------------------------- rules editor (segmentation)
const emptyRules = () => ({ match: "all", rules: [] });
function rulesEditor(container, rules, onChange) {
  const changed = () => onChange && onChange(rules);
  const render = () => { container.innerHTML = ""; container.appendChild(groupEl(rules, true)); };
  function groupEl(g, top) {
    const el = document.createElement("div");
    el.className = "rules" + (top ? "" : " nested");
    const head = document.createElement("div");
    head.className = "row small";
    head.innerHTML = `<select class="m"><option value="all" ${g.match === "all" ? "selected" : ""}>Tutte le condizioni</option><option value="any" ${g.match === "any" ? "selected" : ""}>Almeno una condizione</option></select>
      <span class="spacer"></span><button class="small add-r">+ Condizione</button><button class="small add-g" title="Gruppo di condizioni">+ Gruppo</button>${top ? "" : '<button class="small danger del-g">✕</button>'}`;
    $(".m", head).onchange = (e) => { g.match = e.target.value; changed(); };
    $(".add-r", head).onclick = () => { g.rules.push({ field: firstCustom(), op: "eq", value: "" }); render(); changed(); };
    $(".add-g", head).onclick = () => { g.rules.push({ match: "any", rules: [{ field: firstCustom(), op: "eq", value: "" }] }); render(); changed(); };
    if (!top) $(".del-g", head).onclick = () => el._remove();
    if (g.rules.length > 1 || !top) el.appendChild(head);
    g.rules.forEach((r, i) => {
      const child = r.rules ? groupEl(r, false) : ruleEl(r);
      child._remove = () => { g.rules.splice(i, 1); render(); changed(); };
      el.appendChild(child);
    });
    if (top && g.rules.length <= 1) {
      const add = document.createElement("div");
      add.className = "row";
      add.innerHTML = `<button class="small add-r">+ Condizione</button>${g.rules.length ? '<button class="small add-g">+ Gruppo</button>' : '<span class="muted small">Nessun filtro: tutti i contatti.</span>'}`;
      $(".add-r", add).onclick = () => { g.rules.push({ field: firstCustom(), op: "eq", value: "" }); render(); changed(); };
      if ($(".add-g", add)) $(".add-g", add).onclick = () => { g.rules.push({ match: "any", rules: [{ field: firstCustom(), op: "eq", value: "" }] }); render(); changed(); };
      el.appendChild(add);
    }
    return el;
  }
  function ruleEl(r) {
    const el = document.createElement("div");
    el.className = "rule";
    const ops = Object.entries(META.operators).map(([k, v]) => `<option value="${k}" ${k === r.op ? "selected" : ""}>${esc(v)}</option>`).join("");
    const listId = "dl" + Math.random().toString(36).slice(2);
    el.innerHTML = `<select class="f">${fieldOptions(r.field)}</select><select class="o">${ops}</select>
      <input class="v" list="${listId}" value="${esc(r.value)}" placeholder="valore (tocca per i suggerimenti)"><datalist id="${listId}"></datalist>
      <button class="small icon danger del" title="Rimuovi">✕</button>`;
    const v = $(".v", el);
    const sync = () => { v.style.visibility = META.no_value_ops.includes(r.op) ? "hidden" : "visible"; };
    sync();
    $(".f", el).onchange = (e) => { r.field = e.target.value; loadVals(); changed(); };
    $(".o", el).onchange = (e) => { r.op = e.target.value; sync(); changed(); };
    let t; v.oninput = (e) => { r.value = e.target.value; clearTimeout(t); t = setTimeout(changed, 350); };
    $(".del", el).onclick = () => el._remove();
    async function loadVals() {
      try {
        const d = await api(`/api/fields/${encodeURIComponent(r.field)}/values?limit=200`);
        $("datalist", el).innerHTML = d.values.filter((x) => x.value).map((x) => `<option value="${esc(x.value)}">${fmt(x.count)}</option>`).join("");
      } catch (_) {}
    }
    loadVals();
    return el;
  }
  render();
}
const ruleFields = (g) => (g.rules || []).flatMap((r) => (r.rules ? ruleFields(r) : [r.field]));

// ---------------------------------------------------------------- navigation
const views = {};
let current = "contacts", refreshTimer = null;
function go(view, arg) {
  current = view; navToken++; clearInterval(refreshTimer); closeModal();
  $$("#nav button").forEach((b) => b.classList.toggle("on", b.dataset.view === view));
  $("#main").innerHTML = '<p class="muted">Caricamento…</p>';
  window.scrollTo(0, 0);
  guard(() => views[view](arg));
}
$$("#nav button").forEach((b) => (b.onclick = () => go(b.dataset.view)));

// ---------------------------------------------------------------- contacts
const cs = { rules: emptyRules(), q: "", page: 1, items: [], total: 0, showFilter: false };
views.contacts = async () => {
  $("#main").innerHTML = `<div class="head"><h1>Contatti</h1><button class="icon" id="cmenu" title="Altro">⋯</button><button class="primary icon" id="cadd" title="Nuovo contatto">+</button></div>
    <div class="row"><input id="cq" class="grow" type="search" placeholder="Cerca…" value="${esc(cs.q)}"><button id="cfbtn">Filtra${cs.rules.rules.length ? ` (${cs.rules.rules.length})` : ""}</button></div>
    <div class="card" id="cfilter" style="margin-top:10px" ${cs.showFilter ? "" : "hidden"}><div id="crules"></div>
      <div class="row" style="margin-top:6px"><button class="small" id="csave">Salva come segmento</button><span class="spacer"></span>${cs.rules.rules.length ? '<button class="small" id="cclear">Azzera</button>' : ""}</div></div>
    <p class="small muted" id="ctotal" style="margin:10px 2px"></p>
    <div class="list" id="clist"></div>
    <div class="row" style="margin-top:12px;justify-content:center"><button id="cmore" hidden>Carica altri</button></div>`;
  rulesEditor($("#crules"), cs.rules, () => { $("#cfbtn").textContent = `Filtra${cs.rules.rules.length ? ` (${cs.rules.rules.length})` : ""}`; reload(); });
  $("#cfbtn").onclick = () => { cs.showFilter = !cs.showFilter; $("#cfilter").hidden = !cs.showFilter; };
  if ($("#cclear")) $("#cclear").onclick = () => { cs.rules = emptyRules(); views.contacts(); };
  let t; $("#cq").oninput = (e) => { cs.q = e.target.value; clearTimeout(t); t = setTimeout(reload, 300); };
  $("#cadd").onclick = () => editContact(null);
  $("#csave").onclick = () => guard(async () => {
    const name = prompt("Nome del segmento"); if (!name) return;
    await api("/api/segments", { method: "POST", body: { name, rules: cs.rules } }); toast("Segmento salvato");
  });
  $("#cmore").onclick = () => { cs.page++; loadContacts(true); };
  $("#cmenu").onclick = () => sheet("Contatti", [
    { label: "📥  Importa CSV", run: importDialog },
    { label: "📤  Esporta questi contatti (CSV)", run: () => (location.href = `/api/contacts/export?rules=${encodeURIComponent(JSON.stringify(cs.rules))}&q=${encodeURIComponent(cs.q)}`) },
    { label: "✏️  Cambia un campo su questi contatti", run: bulkDialog },
    { label: "🗑  Elimina questi contatti", danger: true, run: bulkDelete },
  ]);
  const reload = () => { cs.page = 1; loadContacts(false); };
  await loadContacts(false);
};
const loadContacts = latest(async (current, append) => {
  const p = new URLSearchParams({ rules: JSON.stringify(cs.rules), q: cs.q, page: cs.page, per_page: 50 });
  let d;
  try { d = await api("/api/contacts?" + p); } catch (e) { if (current() && !(e instanceof Stale)) $("#ctotal").innerHTML = `<span class="err">${esc(e.message)}</span>`; return; }
  if (!current()) return;
  cs.total = d.total;
  cs.items = append ? cs.items.concat(d.contacts) : d.contacts;
  $("#ctotal").textContent = `${fmt(d.total)} contatti`;
  const extra = [...new Set(ruleFields(cs.rules))].filter((k) => !["EMAIL", "STATUS"].includes(k));
  const line = (c) => {
    const keys = extra.length ? extra : META.fields.map((f) => f.key).filter((k) => !["EMAIL", "STATUS"].includes(k) && c.fields[k]).slice(0, 3);
    return keys.map((k) => esc(c.fields[k] || "—")).join(" · ");
  };
  $("#clist").innerHTML = cs.items.map((c) => `<div class="item" data-id="${c.id}"><div class="main"><div class="t">${esc(c.email)}</div><div class="s">${line(c)}</div></div>${c.status !== "confirmed" ? pill(c.status) : ""}</div>`).join("")
    || '<div class="empty">Nessun contatto. Usa ⋯ → Importa CSV.</div>';
  $$("#clist .item").forEach((el) => (el.onclick = () => editContact(+el.dataset.id)));
  $("#cmore").hidden = cs.items.length >= d.total;
});
async function editContact(id) {
  const c = id ? await api(`/api/contacts/${id}`) : { fields: { STATUS: "confirmed" } };
  const statuses = ["confirmed", "unsubscribed", "blacklisted", "bounced", "complained"];
  if (!statuses.includes(c.fields.STATUS)) statuses.push(c.fields.STATUS);
  const box = modal(`<h2>${id ? esc(c.email) : "Nuovo contatto"}</h2>
    ${META.fields.map((f) => `<label class="f">${esc(f.label)}</label>${f.key === "STATUS"
      ? `<select data-k="STATUS" class="full">${statuses.map((s) => `<option value="${esc(s)}" ${s === c.fields.STATUS ? "selected" : ""}>${esc(STATUS_LABEL[s] || s)}</option>`).join("")}</select>`
      : String(c.fields[f.key] || "").length > 70 ? `<textarea data-k="${esc(f.key)}" rows="3">${esc(c.fields[f.key])}</textarea>`
      : `<input data-k="${esc(f.key)}" class="full" value="${esc(c.fields[f.key])}" ${f.key === "EMAIL" ? 'type="email"' : ""}>`}`).join("")}
    ${footer("Salva", id ? '<button class="danger" id="del">Elimina</button>' : "")}`);
  $("#ok", box).onclick = () => guard(async () => {
    const fields = {}; $$("[data-k]", box).forEach((el) => (fields[el.dataset.k] = el.value));
    if (id) await api(`/api/contacts/${id}`, { method: "PATCH", body: { fields } });
    else await api("/api/contacts", { method: "POST", body: { fields } });
    closeModal(); toast("Salvato"); await loadMeta(); cs.page = 1; loadContacts(false);
  });
  if (id) $("#del", box).onclick = () => guard(async () => {
    if (!confirm("Eliminare questo contatto?")) return;
    await api(`/api/contacts/${id}`, { method: "DELETE" }); closeModal(); toast("Eliminato"); await loadMeta(); cs.page = 1; loadContacts(false);
  });
}
function importDialog() {
  const box = modal(`<h2>Importa contatti</h2>
    <p class="muted small">File CSV (anche .csv.gz) con una colonna EMAIL. Ogni colonna diventa un campo. Chi c'è già viene aggiornato; chi si è disiscritto resta disiscritto.</p>
    <input type="file" id="file" accept=".csv,.gz,.txt,text/csv" class="full">
    <div id="res" style="margin-top:10px"></div>${footer("Importa")}`);
  $("#ok", box).onclick = () => guard(async () => {
    const f = $("#file", box).files[0]; if (!f) return toast("Scegli un file", true);
    $("#ok", box).disabled = true; $("#res", box).textContent = "Importazione in corso…";
    try {
      const r = await api("/api/contacts/import", { method: "POST", body: f, raw: true });
      $("#res", box).innerHTML = `<p class="ok">${fmt(r.created)} nuovi, ${fmt(r.updated)} aggiornati${r.invalid ? `, ${fmt(r.invalid)} scartati` : ""}.</p>
        ${r.created_fields.length ? `<p class="small">${r.created_fields.length} campi creati.</p>` : ""}${r.errors.length ? `<p class="small err">${r.errors.map(esc).join("<br>")}</p>` : ""}`;
      $("#ok", box).textContent = "Chiudi"; $("#ok", box).onclick = () => { closeModal(); views.contacts(); };
      await loadMeta();
    } finally { $("#ok", box).disabled = false; }
  });
}
function bulkDialog() {
  const box = modal(`<h2>Cambia un campo</h2><p class="muted small">Su tutti i ${fmt(cs.total)} contatti mostrati (filtro e ricerca attuali).</p>
    <label class="f">Campo</label><select id="bf" class="full">${fieldOptions("", ["EMAIL"])}</select>
    <label class="f">Nuovo valore</label><input id="bv" class="full">${footer("Applica")}`);
  $("#ok", box).onclick = () => guard(async () => {
    const r = await api("/api/contacts/bulk_set", { method: "POST", body: { rules: cs.rules, q: cs.q, field: $("#bf", box).value, value: $("#bv", box).value } });
    closeModal(); toast(`${fmt(r.updated)} contatti aggiornati`); await loadMeta(); cs.page = 1; loadContacts(false);
  });
}
function bulkDelete() {
  guard(async () => {
    const c = prompt(`Eliminare ${fmt(cs.total)} contatti? Scrivi ELIMINA per confermare`); if (c !== "ELIMINA") return;
    const r = await api("/api/contacts/bulk_delete", { method: "POST", body: { rules: cs.rules, q: cs.q, confirm: c } });
    toast(`${fmt(r.deleted)} contatti eliminati`); await loadMeta(); cs.page = 1; loadContacts(false);
  });
}

// ---------------------------------------------------------------- segments
views.segments = async () => {
  const segs = await api("/api/segments");
  $("#main").innerHTML = `<div class="head"><h1>Segmenti</h1><button class="primary icon" id="snew">+</button></div>
    <div class="list">${segs.map((s) => `<div class="item" data-id="${s.id}"><div class="main"><div class="t">${esc(s.name)}</div><div class="s ${s.error ? "err" : ""}">${esc(s.error || s.description)}</div></div><div class="n">${fmt(s.sendable)}</div></div>`).join("")
      || '<div class="empty">Nessun segmento. Un segmento è un gruppo di contatti scelto con regole su qualsiasi campo.</div>'}</div>`;
  $("#snew").onclick = () => editSegment(null);
  $$(".item").forEach((el) => (el.onclick = () => editSegment(segs.find((s) => s.id === +el.dataset.id))));
};
function editSegment(seg) {
  const rules = seg ? JSON.parse(JSON.stringify(seg.rules)) : emptyRules();
  if (!seg) rules.rules.push({ field: firstCustom(), op: "eq", value: "" });
  $("#main").innerHTML = `<div class="head"><button class="icon" id="sback">‹</button><h1>${seg ? "Segmento" : "Nuovo segmento"}</h1></div>
    <div class="card"><input id="sname" class="full" placeholder="Nome del segmento" value="${esc(seg ? seg.name : "")}">
    <label class="f">Chi ne fa parte</label><div id="srules"></div>
    <p id="scount" style="margin:12px 0 0"></p>
    <div class="actions">${seg ? '<button class="danger" id="sdel">Elimina</button>' : ""}<button class="primary" id="ssave">Salva</button></div></div>
    <h2>Esempi</h2><div class="list" id="ssample"></div>`;
  const preview = latest(async (current) => {
    try {
      const d = await api("/api/segments/preview", { method: "POST", body: { rules } });
      if (!current()) return;
      $("#scount").innerHTML = `<b>${fmt(d.sendable)}</b> contatti raggiungibili <span class="muted small">(${fmt(d.total)} corrispondono, esclusi disiscritti e blacklist)</span>`;
      const keys = [...new Set(ruleFields(rules))].filter((k) => k !== "EMAIL");
      $("#ssample").innerHTML = d.sample.map((c) => `<div class="item"><div class="main"><div class="t">${esc(c.email)}</div><div class="s">${keys.map((k) => esc(c.fields[k] || "—")).join(" · ")}</div></div></div>`).join("") || '<div class="empty">Nessun contatto corrisponde.</div>';
    } catch (e) { if (current()) $("#scount").innerHTML = `<span class="err">${esc(e.message)}</span>`; }
  });
  rulesEditor($("#srules"), rules, preview);
  preview();
  $("#sback").onclick = () => go("segments");
  if (seg) $("#sdel").onclick = () => guard(async () => { if (!confirm("Eliminare il segmento?")) return; await api(`/api/segments/${seg.id}`, { method: "DELETE" }); go("segments"); });
  $("#ssave").onclick = () => guard(async () => {
    const body = { name: $("#sname").value, rules };
    if (seg) await api(`/api/segments/${seg.id}`, { method: "PUT", body }); else await api("/api/segments", { method: "POST", body });
    toast("Segmento salvato"); go("segments");
  });
}

// ---------------------------------------------------------------- campaigns
views.campaigns = async () => {
  const camps = await api("/api/campaigns");
  $("#main").innerHTML = `<div class="head"><h1>Campagne</h1><button class="primary icon" id="cnew">+</button></div>
    <div class="list">${camps.map((c) => `<div class="item" data-id="${c.id}"><div class="main"><div class="t">${esc(c.name)}</div><div class="s">${c.status === "draft" ? `${fmt(c.audience)} destinatari` : `${fmt(c.stats.sent)} inviate su ${fmt(c.stats.total)}`}</div></div>${pill(c.status)}</div>`).join("")
      || '<div class="empty">Nessuna campagna. Prima aggiungi un fornitore in Impostazioni.</div>'}</div>`;
  $("#cnew").onclick = () => guard(async () => { const c = await api("/api/campaigns", { method: "POST", body: { name: "Nuova campagna" } }); openCampaign(c.id); });
  $$(".item").forEach((el) => (el.onclick = () => openCampaign(+el.dataset.id)));
};
async function openCampaign(id) {
  clearInterval(refreshTimer);
  const [c, segs, provs] = await Promise.all([api(`/api/campaigns/${id}`), api("/api/segments"), api("/api/providers")]);
  return c.status === "draft" ? editCampaign(c, segs, provs) : campaignProgress(c, provs);
}
const isHtml = (s) => /<[a-z][\s\S]*>/i.test(s || "");
// only &, <, > are escaped so that quotes inside merge tags ({{FNAME|L'amico}}) survive
const textToHtml = (t) => t.split(/\n{2,}/).map((p) => `<p>${p.replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;").replace(/\n/g, "<br>")}</p>`).join("\n");
function editCampaign(c, segs, provs) {
  const bodyValue = c.text && c.html === textToHtml(c.text) ? c.text : c.html;
  const tagOpts = META.fields.map((f) => `<option value="{{${esc(f.key)}}}">${esc(f.label)}</option>`).join("")
    + `<option value="{{UNSUBSCRIBE_URL}}">Link disiscrizione</option><option value="{{TODAY}}">Data di oggi</option>`;
  $("#main").innerHTML = `<div class="head"><button class="icon" id="cback">‹</button><h1 class="grow">${esc(c.name)}</h1><button class="icon" id="cmenu">⋯</button></div>
  <div class="split">
   <div class="card">
    <input id="cname" class="full" value="${esc(c.name)}" placeholder="Nome campagna">
    <label class="f">A chi</label><select id="cseg" class="full"><option value="">Tutti i contatti</option>${segs.map((s) => `<option value="${s.id}" ${s.id === c.segment_id ? "selected" : ""}>${esc(s.name)} (${fmt(s.sendable)})</option>`).join("")}</select>
    <label class="f">Invia con</label><select id="cprov" class="full"><option value="">— scegli un fornitore —</option>${provs.map((p) => `<option value="${p.id}" ${p.id === c.provider_id ? "selected" : ""}>${esc(p.name)} · ${esc(p.from_email)}</option>`).join("")}</select>
    <label class="f">Oggetto</label><input id="csubj" class="mt full" value="${esc(c.subject)}">
    <label class="f">Messaggio (HTML o testo)</label><textarea id="chtml" class="mt" rows="12">${esc(bodyValue)}</textarea>
    <div class="row" style="margin-top:8px"><select id="ctag" class="grow"><option value="">＋ Inserisci un campo personalizzato…</option>${tagOpts}</select></div>
    <details class="small" style="margin-top:10px"><summary>Come funzionano i campi personalizzati</summary>
      <p><code>{{FNAME}}</code> mette il valore del campo.<br><code>{{FNAME|Gentile cliente}}</code> usa “Gentile cliente” se il campo è vuoto.<br>
      <code>{{FNAME:title}}</code> Iniziali Maiuscole (anche <code>upper</code>, <code>lower</code>, <code>capitalize</code>).<br>
      <code>{{#if BENEFICIO}}…{{/if}}</code> mostra il blocco solo se il campo ha un valore (con <code>{{else}}</code> opzionale).<br>
      <code>{{#if LINGUA = it}}Ciao{{else}}Hello{{/if}}</code> confronta con un valore.</p></details>
    <p id="cwarn" class="err small"></p>
    <div class="actions"><button id="ctest">Invia prova</button><button class="primary" id="cstart">Invia…</button></div>
   </div>
   <div class="card">
    <div class="row"><b class="grow">Anteprima</b><button class="small icon" id="vprev">‹</button><button class="small icon" id="vnext">›</button></div>
    <p class="small muted" id="vwho" style="margin:4px 0"></p>
    <p style="margin:6px 0"><b id="vsubj"></b></p>
    <iframe class="preview-frame" id="vframe" sandbox=""></iframe>
   </div>
  </div>`;
  let lastField = $("#chtml"), offset = 0;
  $$(".mt").forEach((el) => el.addEventListener("focus", () => (lastField = el)));
  $("#ctag").onchange = (e) => {
    const t = e.target.value; e.target.value = ""; if (!t) return;
    const el = lastField, s = el.selectionStart ?? el.value.length, en = el.selectionEnd ?? s;
    el.value = el.value.slice(0, s) + t + el.value.slice(en); el.focus(); el.selectionStart = el.selectionEnd = s + t.length; schedule();
  };
  const body = () => ({ name: $("#cname").value, segment_id: +$("#cseg").value || null, provider_id: +$("#cprov").value || null, subject: $("#csubj").value, html: $("#chtml").value, text: "" });
  const preview = latest(async (current) => {
    try {
      const d = await api("/api/preview", { method: "POST", body: { ...body(), offset } });
      if (!current()) return;
      $("#vsubj").textContent = d.subject || "(senza oggetto)";
      $("#vframe").srcdoc = isHtml($("#chtml").value) ? d.html : `<pre style="font:15px/1.5 system-ui;white-space:pre-wrap">${esc(d.text)}</pre>`;
      $("#vwho").textContent = d.contact.email ? `Come la vede ${d.contact.email}` : "Nessun contatto nel segmento";
      $("#cwarn").textContent = d.unknown_tags.length ? "Campi inesistenti: " + d.unknown_tags.join(", ") : "";
    } catch (e) { if (current()) $("#cwarn").textContent = e.message; }
  });
  let t; const schedule = () => { clearTimeout(t); t = setTimeout(preview, 400); };
  ["#csubj", "#chtml"].forEach((s) => ($(s).oninput = schedule));
  $("#cseg").onchange = () => { offset = 0; schedule(); };
  $("#vprev").onclick = () => { offset = Math.max(0, offset - 1); preview(); };
  $("#vnext").onclick = () => { offset++; preview(); };
  preview();
  // plain text written without HTML tags becomes simple HTML paragraphs on save
  const save = async () => {
    const b = body();
    if (b.html && !isHtml(b.html)) { b.text = b.html; b.html = textToHtml(b.html); }
    await api(`/api/campaigns/${c.id}`, { method: "PUT", body: b });
  };
  let dirty = false; $$("#main input, #main textarea, #main select").forEach((el) => el.addEventListener("input", () => (dirty = true)));
  $("#cback").onclick = () => guard(async () => { if (dirty) await save(); go("campaigns"); });
  $("#cmenu").onclick = () => sheet("Campagna", [
    { label: "💾  Salva bozza", run: () => guard(async () => { await save(); dirty = false; toast("Salvata"); }) },
    { label: "📄  Duplica", run: () => guard(async () => { await save(); const d = await api(`/api/campaigns/${c.id}/duplicate`, { method: "POST" }); openCampaign(d.id); }) },
    { label: "🗑  Elimina", danger: true, run: () => guard(async () => { if (!confirm("Eliminare la campagna?")) return; await api(`/api/campaigns/${c.id}`, { method: "DELETE" }); go("campaigns"); }) },
  ]);
  $("#ctest").onclick = () => guard(async () => {
    await save(); dirty = false;
    const to = prompt("Invia una prova a:", localStorage.getItem("mailer.testto") || ""); if (!to) return;
    localStorage.setItem("mailer.testto", to);
    const d = await api("/api/preview", { method: "POST", body: { ...body(), offset } });
    const r = await api(`/api/campaigns/${c.id}/test`, { method: "POST", body: { to, contact_id: d.contact.id || null } });
    r.ok ? toast("Prova inviata") : toast(r.error, true);
  });
  $("#cstart").onclick = () => guard(async () => {
    await save(); dirty = false;
    const fresh = await api(`/api/campaigns/${c.id}`);
    if (!fresh.provider_id) return toast("Scegli con quale fornitore inviare", true);
    if (fresh.unknown_tags.length) return toast("Campi inesistenti: " + fresh.unknown_tags.join(", "), true);
    const prov = provs.find((p) => p.id === fresh.provider_id) || {};
    const box = modal(`<h2>Inviare la campagna?</h2><p><b>${fmt(fresh.audience)}</b> email con <b>${esc(prov.name)}</b>, al ritmo di ${esc(prov.rate_per_second)} al secondo${prov.daily_limit ? `, al massimo ${fmt(prov.daily_limit)} al giorno` : ""}.</p>
      <p class="muted small">Disiscritti e blacklist sono esclusi. Puoi mettere in pausa quando vuoi.</p>
      <label class="f">Scrivi INVIA per confermare</label><input id="conf" class="full" autocapitalize="characters">${footer("Invia")}`);
    $("#ok", box).onclick = () => guard(async () => {
      await api(`/api/campaigns/${c.id}/start`, { method: "POST", body: { confirm: $("#conf", box).value.trim().toUpperCase() } });
      closeModal(); toast("Invio avviato"); openCampaign(c.id);
    });
  });
}
function campaignProgress(c, provs) {
  let filter = "";
  const draw = () => {
    const s = c.stats, total = s.total || 0, done = (s.sent || 0) + (s.failed || 0) + (s.skipped || 0) + (s.cancelled || 0);
    $("#main").innerHTML = `<div class="head"><button class="icon" id="cback">‹</button><h1 class="grow">${esc(c.name)}</h1>${pill(c.status)}</div>
    <div class="card"><div class="stats"><div><b>${fmt(s.sent)}</b><span>inviate</span></div><div><b>${fmt(s.pending)}</b><span>in coda</span></div><div><b>${fmt(s.failed)}</b><span>fallite</span></div><div><b>${fmt(s.skipped)}</b><span>saltate</span></div></div>
      <div class="bar"><span style="width:${total ? (100 * done) / total : 0}%"></span></div>
      <p class="small muted" style="margin:0">${esc(c.subject)}</p>
      ${c.last_error ? `<p class="err small">${esc(c.last_error)}</p>` : ""}
      <div class="actions">
        ${c.status === "sending" ? '<button id="bpause">⏸ Pausa</button>' : ""}
        ${["sending", "paused"].includes(c.status) ? '<button class="danger" id="bcancel">Annulla</button>' : ""}
        ${s.failed ? '<button id="bretry">Riprova le fallite</button>' : ""}
        ${c.status === "paused" ? `<select id="bprov">${provs.map((p) => `<option value="${p.id}" ${p.id === c.provider_id ? "selected" : ""}>${esc(p.name)}</option>`).join("")}</select><button class="primary" id="bresume">▶ Riprendi</button>` : ""}
        ${!["sending", "paused"].includes(c.status) ? '<button id="bdup">Duplica come bozza</button>' : ""}
      </div></div>
    <div class="row"><h2 class="grow">Destinatari</h2><select id="sfilter"><option value="">tutti</option>${["sent", "pending", "failed", "skipped", "cancelled"].map((x) => `<option value="${x}" ${x === filter ? "selected" : ""}>${STATUS_LABEL[x] || x}</option>`).join("")}</select></div>
    <div class="list" id="slist"></div>`;
    $("#cback").onclick = () => go("campaigns");
    const act = (path) => guard(async () => { await api(`/api/campaigns/${c.id}/${path}`, { method: "POST" }); refresh(); });
    if ($("#bpause")) $("#bpause").onclick = () => act("pause");
    if ($("#bcancel")) $("#bcancel").onclick = () => { if (confirm("Annullare gli invii ancora in coda?")) act("cancel"); };
    if ($("#bretry")) $("#bretry").onclick = () => act("retry_failed");
    if ($("#bresume")) $("#bresume").onclick = () => guard(async () => {
      await api(`/api/campaigns/${c.id}`, { method: "PUT", body: { provider_id: +$("#bprov").value } });
      await api(`/api/campaigns/${c.id}/start`, { method: "POST", body: {} }); refresh();
    });
    if ($("#bdup")) $("#bdup").onclick = () => guard(async () => { const d = await api(`/api/campaigns/${c.id}/duplicate`, { method: "POST" }); openCampaign(d.id); });
    $("#sfilter").onchange = (e) => { filter = e.target.value; loadSends(); };
    loadSends();
  };
  const loadSends = async () => {
    const d = await api(`/api/campaigns/${c.id}/sends?status=${filter}&per_page=100`);
    $("#slist").innerHTML = d.sends.map((s) => `<div class="item"><div class="main"><div class="t">${esc(s.email)}</div>${s.error ? `<div class="s err" title="${esc(s.error)}">${esc(s.error)}</div>` : `<div class="s">${esc(s.sent_at || "")}</div>`}</div>${pill(s.status)}</div>`).join("")
      + (d.total > 100 ? `<div class="empty small">primi 100 di ${fmt(d.total)}</div>` : "") || '<div class="empty">Nessuno.</div>';
  };
  const refresh = async () => { c = await api(`/api/campaigns/${c.id}`); draw(); };
  draw();
  refreshTimer = setInterval(() => { if (current === "campaigns" && c.status === "sending") guard(refresh); }, 3000);
}

// ---------------------------------------------------------------- settings: providers, fields, general
let settingsTab = "providers";
views.settings = async () => {
  await loadMeta();
  $("#main").innerHTML = `<div class="head"><h1>Impostazioni</h1></div>
    <div class="seg">${[["providers", "Fornitori"], ["fields", "Campi"], ["general", "Generale"]].map(([k, l]) => `<button data-t="${k}" class="${k === settingsTab ? "on" : ""}">${l}</button>`).join("")}</div><div id="stab"></div>`;
  $$(".seg button").forEach((b) => (b.onclick = () => { settingsTab = b.dataset.t; views.settings(); }));
  await { providers: providersTab, fields: fieldsTab, general: generalTab }[settingsTab]($("#stab"));
};
async function providersTab(el) {
  const provs = await api("/api/providers");
  el.innerHTML = `<div class="list">${provs.map((p) => `<div class="item" data-id="${p.id}"><div class="main"><div class="t">${esc(p.name)}</div><div class="s">${esc(META.provider_types[p.type]?.label || p.type)} · ${esc(p.from_email)} · oggi ${fmt(p.sent_today)}${p.daily_limit ? "/" + fmt(p.daily_limit) : ""}</div></div></div>`).join("")
    || '<div class="empty">Nessun fornitore: aggiungi Resend, Telnyx o MailSenpai per poter inviare.</div>'}</div>
    <div class="actions"><button class="primary" id="pnew">+ Aggiungi fornitore</button></div>`;
  $("#pnew").onclick = () => editProvider(null);
  $$(".item", el).forEach((it) => (it.onclick = () => editProvider(provs.find((p) => p.id === +it.dataset.id))));
}
function editProvider(p) {
  const type = p ? p.type : "resend";
  const box = modal(`<h2>${p ? esc(p.name) : "Nuovo fornitore"}</h2>
    <label class="f">Servizio</label><select id="ptype" class="full" ${p ? "disabled" : ""}>${Object.entries(META.provider_types).map(([k, v]) => `<option value="${k}" ${k === type ? "selected" : ""}>${esc(v.label)}</option>`).join("")}</select>
    <div id="pcfg"></div>
    <label class="f">Email mittente (sul dominio verificato)</label><input id="pfrom" class="full" type="email" value="${esc(p ? p.from_email : "")}">
    <label class="f">Nome mittente</label><input id="pfname" class="full" value="${esc(p ? p.from_name : "")}">
    <details style="margin-top:12px"><summary>Opzioni avanzate</summary>
      <label class="f">Nome di questo account</label><input id="pname" class="full" value="${esc(p ? p.name : "")}">
      <label class="f">Rispondi a</label><input id="preply" class="full" type="email" value="${esc(p ? p.reply_to : "")}">
      <label class="f">Email al secondo</label><input id="prate" class="full" type="number" step="0.1" min="0.1" value="${esc(p ? p.rate_per_second : 2)}">
      <label class="f">Massimo al giorno (0 = nessun limite)</label><input id="plimit" class="full" type="number" min="0" value="${esc(p ? p.daily_limit : 0)}">
      <div id="padv"></div></details>
    ${footer("Salva", p ? '<button class="danger" id="pdel">Elimina</button><button id="ptest">Prova</button>' : "")}`);
  const renderCfg = () => {
    const t = $("#ptype", box).value, spec = META.provider_types[t];
    const input = (f) => {
      const val = p && p.type === t ? (p.config[f.key] ?? "") : "";
      return `<label class="f">${esc(f.label)}</label>` + (f.multiline
        ? `<textarea data-c="${f.key}" rows="5" placeholder='{"from": "{{from}}", "to": ["{{to}}"], "subject": "{{subject}}", "html": "{{html}}"}'>${esc(val)}</textarea>`
        : `<input data-c="${f.key}" class="full" ${f.secret ? 'type="password" autocomplete="new-password"' : ""} value="${esc(val)}" placeholder="${esc(f.default || "")}">`);
    };
    const basic = spec.config.filter((f) => f.required || !f.default && !f.multiline);
    $("#pcfg", box).innerHTML = basic.map(input).join("") + (spec.docs ? `<p class="small muted">Guida: <a href="${esc(spec.docs)}" target="_blank" rel="noopener">documentazione ${esc(spec.label)}</a></p>` : "");
    $("#padv", box).innerHTML = spec.config.filter((f) => !basic.includes(f)).map(input).join("");
  };
  renderCfg();
  $("#ptype", box).onchange = renderCfg;
  $("#ok", box).onclick = () => guard(async () => {
    const config = {}; $$("[data-c]", box).forEach((el) => (config[el.dataset.c] = el.value));
    const body = { type: $("#ptype", box).value, name: $("#pname", box).value, from_email: $("#pfrom", box).value, from_name: $("#pfname", box).value, reply_to: $("#preply", box).value, rate_per_second: $("#prate", box).value, daily_limit: $("#plimit", box).value, config };
    if (p) await api(`/api/providers/${p.id}`, { method: "PUT", body }); else await api("/api/providers", { method: "POST", body });
    closeModal(); toast("Fornitore salvato"); views.settings();
  });
  if (p) {
    $("#pdel", box).onclick = () => guard(async () => { if (!confirm("Eliminare il fornitore?")) return; await api(`/api/providers/${p.id}`, { method: "DELETE" }); closeModal(); views.settings(); });
    $("#ptest", box).onclick = () => guard(async () => {
      const to = prompt("Invia un'email di prova a:", localStorage.getItem("mailer.testto") || ""); if (!to) return;
      localStorage.setItem("mailer.testto", to);
      const r = await api(`/api/providers/${p.id}/test`, { method: "POST", body: { to } });
      r.ok ? toast("Inviata") : toast(r.error, true);
    });
  }
}
async function fieldsTab(el) {
  el.innerHTML = `<p class="small muted">Ogni campo si usa nelle email come <code>{{CHIAVE}}</code> e nei filtri dei segmenti.</p>
    <div class="list">${META.fields.map((f) => `<div class="item" data-k="${esc(f.key)}"><div class="main"><div class="t">${esc(f.label)}</div><div class="s"><code>{{${esc(f.key)}}}</code> · ${esc({ text: "testo", number: "numero", date: "data", boolean: "sì/no" }[f.type] || f.type)}</div></div></div>`).join("")}</div>
    <div class="actions"><button class="primary" id="fnew">+ Nuovo campo</button></div>`;
  $("#fnew").onclick = () => editField(null);
  $$(".item", el).forEach((it) => (it.onclick = () => editField(META.fields.find((f) => f.key === it.dataset.k))));
}
async function editField(f) {
  const core = f && ["EMAIL", "STATUS"].includes(f.key);
  const types = [["text", "Testo"], ["number", "Numero"], ["date", "Data (AAAA-MM-GG)"], ["boolean", "Sì/No"]];
  const box = modal(`<h2>${f ? esc(f.label) : "Nuovo campo"}</h2>
    ${f ? `<p><code>{{${esc(f.key)}}}</code></p>` : '<label class="f">Chiave (diventa il merge tag)</label><input id="fk" class="full" placeholder="CITTA" autocapitalize="characters">'}
    <label class="f">Nome visibile</label><input id="fl" class="full" value="${esc(f ? f.label : "")}">
    <label class="f">Tipo</label><select id="ft" class="full" ${core ? "disabled" : ""}>${types.map(([k, l]) => `<option value="${k}" ${f && f.type === k ? "selected" : ""}>${l}</option>`).join("")}</select>
    ${f ? '<h2>Valori più frequenti</h2><div class="values" id="fvals"><p class="muted">…</p></div>' : ""}
    ${footer("Salva", f && !core ? '<button class="danger" id="fdel">Elimina</button>' : "")}`);
  if (f) api(`/api/fields/${encodeURIComponent(f.key)}/values?limit=30`).then((d) => {
    $("#fvals", box).innerHTML = d.values.map((x) => `<div><span>${x.value === "" ? '<i class="muted">(vuoto)</i>' : esc(x.value)}</span><span class="muted">${fmt(x.count)}</span></div>`).join("") + (d.distinct > 30 ? `<p class="small muted">${fmt(d.distinct)} valori diversi in totale</p>` : "");
  }).catch(() => {});
  $("#ok", box).onclick = () => guard(async () => {
    if (f) await api(`/api/fields/${f.key}`, { method: "PATCH", body: { label: $("#fl", box).value, ...(core ? {} : { type: $("#ft", box).value }) } });
    else await api("/api/fields", { method: "POST", body: { key: $("#fk", box).value, label: $("#fl", box).value, type: $("#ft", box).value } });
    closeModal(); toast("Salvato"); views.settings();
  });
  if ($("#fdel", box)) $("#fdel", box).onclick = () => guard(async () => {
    if (!confirm(`Eliminare il campo ${f.key} e i suoi valori da tutti i contatti?`)) return;
    await api(`/api/fields/${f.key}`, { method: "DELETE" }); closeModal(); toast("Eliminato"); views.settings();
  });
}
async function generalTab(el) {
  el.innerHTML = `<div class="card"><label class="f" style="margin-top:0">Indirizzo pubblico dell'app</label>
    <input id="purl" class="full" value="${esc(META.settings.public_url)}" placeholder="https://mailer.tuodominio.it">
    <p class="small muted">Serve al link di disiscrizione <code>{{UNSUBSCRIBE_URL}}</code>, che viene messo anche nell'intestazione List-Unsubscribe di ogni email. Deve essere un indirizzo raggiungibile da Internet.</p>
    <div class="actions"><button class="primary" id="gsave">Salva</button></div></div>
    <p class="small muted">${fmt(META.counts.contacts)} contatti in totale, ${fmt(META.counts.sendable)} contattabili.</p>
    <form method="post" action="/logout" class="actions"><button type="submit">Esci</button></form>`;
  $("#gsave").onclick = () => guard(async () => { await api("/api/settings", { method: "PUT", body: { public_url: $("#purl").value } }); toast("Salvato"); });
}

loadMeta().then(() => go("contacts")).catch((e) => toast(e.message, true));
