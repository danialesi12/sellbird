"use strict";
// Mailer UI: plain JS, no build step, mobile first. Every value from the database goes through esc().

const $ = (s, el = document) => el.querySelector(s);
const $$ = (s, el = document) => [...el.querySelectorAll(s)];
const esc = (v) => String(v ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
const fmt = (n) => Number(n || 0).toLocaleString("it-IT");
const STATUS_LABEL = { confirmed: "attivo", unsubscribed: "disiscritto", blacklisted: "blacklist", bounced: "bounce", complained: "spam", invalid: "non valida",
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
  if (init.method === "GET" && !opts.keep && token !== navToken) throw new Stale();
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
  META = await api("/api/meta", { keep: true }); // shared by every page: never dropped on navigation
  $("#counts").textContent = `${fmt(META.counts.sendable)} contattabili`;
}
const fieldLabel = (k) => (META.fields.find((f) => f.key === k) || {}).label || k;
const fieldOptions = (sel, skip = [], only = null) => META.fields.filter((f) => !skip.includes(f.key) && (!only || only.includes(f.key) || f.key === sel)).map((f) => `<option value="${esc(f.key)}" ${f.key === sel ? "selected" : ""}>${esc(f.label)}</option>`).join("");
const firstCustom = (only = null) => (META.fields.find((f) => !["EMAIL", "STATUS"].includes(f.key) && (!only || only.includes(f.key))) || { key: "EMAIL" }).key;

// ---------------------------------------------------------------- rules editor (segmentation)
const emptyRules = () => ({ match: "all", rules: [] });
function rulesEditor(container, rules, onChange, keys = null) {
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
    $(".add-r", head).onclick = () => { g.rules.push({ field: firstCustom(keys), op: "eq", value: "" }); render(); changed(); };
    $(".add-g", head).onclick = () => { g.rules.push({ match: "any", rules: [{ field: firstCustom(keys), op: "eq", value: "" }] }); render(); changed(); };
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
      $(".add-r", add).onclick = () => { g.rules.push({ field: firstCustom(keys), op: "eq", value: "" }); render(); changed(); };
      if ($(".add-g", add)) $(".add-g", add).onclick = () => { g.rules.push({ match: "any", rules: [{ field: firstCustom(keys), op: "eq", value: "" }] }); render(); changed(); };
      el.appendChild(add);
    }
    return el;
  }
  function ruleEl(r) {
    const el = document.createElement("div");
    el.className = "rule";
    const ops = Object.entries(META.operators).map(([k, v]) => `<option value="${k}" ${k === r.op ? "selected" : ""}>${esc(v)}</option>`).join("");
    const listId = "dl" + Math.random().toString(36).slice(2);
    el.innerHTML = `<select class="f">${fieldOptions(r.field, [], keys)}</select><select class="o">${ops}</select>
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
  const tab = ["list", "exclusions"].includes(view) ? "lists" : view === "opens" ? "campaigns" : view;
  $$("#nav button").forEach((b) => b.classList.toggle("on", b.dataset.view === tab));
  $("#main").innerHTML = '<p class="muted">Caricamento…</p>';
  window.scrollTo(0, 0);
  if (!views[view]) return location.reload(); // page and script out of step: load the new version
  const token = navToken;
  // a tab tapped while the app is still starting waits for it, and startup never overrides it
  guard(async () => { await metaReady; if (token === navToken) await views[view](arg); });
}
$$("#nav button").forEach((b) => (b.onclick = () => go(b.dataset.view)));

// ---------------------------------------------------------------- lists (groups) helpers
let GROUPS = [];
async function loadGroups() { GROUPS = await api("/api/groups"); }
const grp = (id) => GROUPS.find((g) => g.id === +id);
// fields a list works with: its own columns plus email and status (null = every field)
const listKeys = (gid) => { const g = grp(gid); return g && g.fields.length ? ["EMAIL", "STATUS", ...g.fields] : null; };
const listOptions = (sel, none = "Tutti i contatti") => `<option value="0">${esc(none)}</option>` + GROUPS.map((g) => `<option value="${g.id}" ${g.id === +sel ? "selected" : ""}>${esc(g.name)} (${fmt(g.total)})</option>`).join("");
// asks for a list: an existing one or a new name; resolves to its id (or null)
function pickList(title, text, okLabel, sel = 0) {
  return new Promise((resolve) => {
    const box = modal(`<h2>${esc(title)}</h2>${text ? `<p class="muted small">${text}</p>` : ""}
      <select id="pl" class="full">${listOptions(sel, "— scegli —").replace('value="0"', 'value=""')}<option value="new">＋ Nuova lista…</option></select>
      <input id="pn" class="full" placeholder="Nome della nuova lista" style="margin-top:8px" hidden>${footer(okLabel)}`);
    $("#pl", box).onchange = (e) => { $("#pn", box).hidden = e.target.value !== "new"; if (e.target.value === "new") $("#pn", box).focus(); };
    $("#ok", box).onclick = () => guard(async () => {
      const v = $("#pl", box).value;
      if (!v) return toast("Scegli una lista", true);
      let id = +v;
      if (v === "new") { const g = await api("/api/groups", { method: "POST", body: { name: $("#pn", box).value } }); id = g.id; }
      closeModal(); await loadGroups(); resolve(id);
    });
  });
}

// ---------------------------------------------------------------- contacts
// sort choices: fixed ones, then the list's columns (or every field)
function sortOptions(gid) {
  const keys = (listKeys(gid) || META.fields.map((f) => f.key)).filter((k) => !["EMAIL", "STATUS"].includes(k));
  if (cs.sort !== "id" && !["status", "email"].includes(cs.sort) && !keys.includes(cs.sort)) cs.sort = "id";
  const o = (v, l) => `<option value="${esc(v)}" ${v === cs.sort ? "selected" : ""}>${esc(l)}</option>`;
  return o("id", "Ordine di arrivo") + o("status", "Stato (attivi prima)") + o("email", "Email")
    + (keys.length ? `<optgroup label="Colonne">${keys.map((k) => o(k, fieldLabel(k))).join("")}</optgroup>` : "");
}
const cs = { rules: emptyRules(), q: "", page: 1, items: [], total: 0, showFilter: false, group: 0, sort: "id", desc: false };
views.contacts = async (gid) => {
  await loadGroups();
  if (gid !== undefined && +gid !== cs.group) { cs.group = +gid; cs.rules = emptyRules(); cs.q = ""; }
  if (cs.group && !grp(cs.group)) cs.group = 0;
  const g = grp(cs.group);
  $("#main").innerHTML = `<div class="head"><h1>Contatti</h1><button class="icon" id="cmenu" title="Altro">⋯</button><button class="primary icon" id="cadd" title="Nuovo contatto">+</button></div>
    <select id="cgrp" class="full" style="margin-bottom:8px">${listOptions(cs.group)}</select>
    <div class="row"><input id="cq" class="grow" type="search" placeholder="Cerca…" value="${esc(cs.q)}"><button id="cfbtn">Filtra${cs.rules.rules.length ? ` (${cs.rules.rules.length})` : ""}</button></div>
    <div class="card" id="cfilter" style="margin-top:10px" ${cs.showFilter ? "" : "hidden"}><div id="crules"></div>
      <div class="row" style="margin-top:6px"><button class="small" id="csave">Salva come segmento${g ? ` di ${esc(g.name)}` : ""}</button><span class="spacer"></span>${cs.rules.rules.length ? '<button class="small" id="cclear">Azzera</button>' : ""}</div></div>
    <div class="row" style="margin-top:8px"><span class="small muted">Ordina per</span><select id="csort" class="grow">${sortOptions(cs.group)}</select>
      <button class="icon" id="cdir" title="Inverti l'ordine">${cs.desc ? "↓" : "↑"}</button></div>
    <p class="small muted" id="ctotal" style="margin:10px 2px"></p>
    <div class="list" id="clist"></div>
    <div class="row" style="margin-top:12px;justify-content:center"><button id="cmore" hidden>Carica altri</button></div>`;
  rulesEditor($("#crules"), cs.rules, () => { $("#cfbtn").textContent = `Filtra${cs.rules.rules.length ? ` (${cs.rules.rules.length})` : ""}`; reload(); }, listKeys(cs.group));
  $("#cgrp").onchange = (e) => { cs.group = +e.target.value; cs.rules = emptyRules(); cs.page = 1; views.contacts(); };
  $("#csort").onchange = (e) => { cs.sort = e.target.value; reload(); };
  $("#cdir").onclick = (e) => { cs.desc = !cs.desc; e.target.textContent = cs.desc ? "↓" : "↑"; reload(); };
  $("#cfbtn").onclick = () => { cs.showFilter = !cs.showFilter; $("#cfilter").hidden = !cs.showFilter; };
  if ($("#cclear")) $("#cclear").onclick = () => { cs.rules = emptyRules(); views.contacts(); };
  let t; $("#cq").oninput = (e) => { cs.q = e.target.value; clearTimeout(t); t = setTimeout(reload, 300); };
  $("#cadd").onclick = () => editContact(null);
  $("#csave").onclick = () => guard(async () => {
    const name = prompt("Nome del segmento"); if (!name) return;
    await api("/api/segments", { method: "POST", body: { name, rules: cs.rules, group_id: cs.group || null } }); toast("Segmento salvato");
  });
  $("#cmore").onclick = () => { cs.page++; loadContacts(true); };
  const scope = () => ({ rules: cs.rules, q: cs.q, group_id: cs.group || null });
  $("#cmenu").onclick = () => sheet("Contatti", [
    { label: "📥  Importa CSV", run: () => importDialog(cs.group) },
    { label: "➕  Metti questi contatti in una lista…", run: () => guard(async () => {
      const id = await pickList("Metti in una lista", `I ${fmt(cs.total)} contatti mostrati vengono aggiunti alla lista. Restano anche nelle altre.`, "Aggiungi");
      const r = await api(`/api/groups/${id}/add`, { method: "POST", body: { rules: cs.rules, q: cs.q, from_group_id: cs.group || null } });
      toast(`${fmt(r.added)} aggiunti a ${r.group.name}`);
    }) },
    ...(g ? [{ label: `➖  Togli questi contatti da ${g.name}`, run: () => guard(async () => {
      if (!confirm(`Togliere ${fmt(cs.total)} contatti dalla lista ${g.name}? Restano nel database.`)) return;
      const r = await api(`/api/groups/${g.id}/remove`, { method: "POST", body: { rules: cs.rules, q: cs.q, from_group_id: g.id } });
      toast(`${fmt(r.removed)} tolti`); views.contacts();
    }) }] : []),
    { label: "✅  Verifica questi indirizzi email", run: () => verifyDialog(scope()) },
    { label: "📤  Esporta questi contatti (CSV)", run: () => (location.href = `/api/contacts/export?rules=${encodeURIComponent(JSON.stringify(cs.rules))}&q=${encodeURIComponent(cs.q)}&group_id=${cs.group}`) },
    { label: "✏️  Cambia un campo su questi contatti", run: () => bulkDialog(scope()) },
    { label: "🗑  Elimina questi contatti", danger: true, run: () => bulkDelete(scope()) },
    { label: "🚫  Lista di esclusione (blacklist, disiscritti)", run: () => go("exclusions") },
  ]);
  const reload = () => { cs.page = 1; loadContacts(false); };
  await loadContacts(false);
};
const loadContacts = latest(async (current, append) => {
  const p = new URLSearchParams({ rules: JSON.stringify(cs.rules), q: cs.q, page: cs.page, per_page: 50, group_id: cs.group, sort: cs.sort, desc: cs.desc });
  let d;
  try { d = await api("/api/contacts?" + p); } catch (e) { if (current() && !(e instanceof Stale)) $("#ctotal").innerHTML = `<span class="err">${esc(e.message)}</span>`; return; }
  if (!current()) return;
  cs.total = d.total;
  cs.items = append ? cs.items.concat(d.contacts) : d.contacts;
  $("#ctotal").textContent = `${fmt(d.total)} contatti`;
  const g = grp(cs.group);
  const extra = [...new Set(ruleFields(cs.rules))].filter((k) => !["EMAIL", "STATUS"].includes(k));
  const cols = extra.length ? extra : g && g.fields.length ? g.fields.slice(0, 4) : null;
  const line = (c) => {
    const keys = cols || META.fields.map((f) => f.key).filter((k) => !["EMAIL", "STATUS"].includes(k) && c.fields[k]).slice(0, 3);
    return keys.map((k) => esc(c.fields[k] || "—")).join(" · ");
  };
  $("#clist").innerHTML = cs.items.map((c) => `<div class="item" data-id="${c.id}"><div class="main"><div class="t">${esc(c.email)}</div><div class="s">${line(c)}</div></div>${c.status !== "confirmed" || cs.sort === "status" ? pill(c.status) : ""}</div>`).join("")
    || '<div class="empty">Nessun contatto. Usa ⋯ → Importa CSV.</div>';
  $$("#clist .item").forEach((el) => (el.onclick = () => editContact(+el.dataset.id)));
  $("#cmore").hidden = cs.items.length >= d.total;
});
async function editContact(id) {
  const c = id ? await api(`/api/contacts/${id}`) : { fields: { STATUS: "confirmed" }, groups: cs.group ? [cs.group] : [] };
  const statuses = ["confirmed", "unsubscribed", "blacklisted", "bounced", "complained", "invalid"];
  if (!statuses.includes(c.fields.STATUS)) statuses.push(c.fields.STATUS);
  // show the columns of the contact's lists and any field with a value; the rest behind a toggle
  const mine = new Set(["EMAIL", "STATUS", ...c.groups.flatMap((gid) => (grp(gid) || { fields: [] }).fields)]);
  const shown = (f) => mine.has(f.key) || String(c.fields[f.key] ?? "") !== "" || !c.groups.length;
  const input = (f) => `<label class="f">${esc(f.label)}</label>${f.key === "STATUS"
      ? `<select data-k="STATUS" class="full">${statuses.map((s) => `<option value="${esc(s)}" ${s === c.fields.STATUS ? "selected" : ""}>${esc(STATUS_LABEL[s] || s)}</option>`).join("")}</select>`
      : String(c.fields[f.key] || "").length > 70 ? `<textarea data-k="${esc(f.key)}" rows="3">${esc(c.fields[f.key])}</textarea>`
      : `<input data-k="${esc(f.key)}" class="full" value="${esc(c.fields[f.key])}" ${f.key === "EMAIL" ? 'type="email"' : ""}>`}`;
  const hidden = META.fields.filter((f) => !shown(f));
  const box = modal(`<h2>${id ? esc(c.email) : "Nuovo contatto"}</h2>
    ${META.fields.filter(shown).map(input).join("")}
    ${hidden.length ? `<div id="moref" hidden>${hidden.map(input).join("")}</div><button class="small" id="moreb" style="margin-top:10px">Mostra tutti i campi (${hidden.length})</button>` : ""}
    ${GROUPS.length ? `<label class="f">Liste</label><div class="checks">${GROUPS.map((g) => `<label><input type="checkbox" data-g="${g.id}" ${c.groups.includes(g.id) ? "checked" : ""}> ${esc(g.name)}</label>`).join("")}</div>` : ""}
    ${footer("Salva", id ? '<button class="danger" id="del">Elimina</button><button id="vfy">✅ Verifica</button>' : "")}`);
  if (id) $("#vfy", box).onclick = () => guard(async () => {
    const svc = (await api("/api/verify")).services.find((x) => x.key);
    if (!svc) return toast("Inserisci prima una chiave API in Impostazioni → Verifica", true);
    $("#vfy", box).disabled = true; $("#vfy", box).textContent = "…";
    try { const r = await api(`/api/contacts/${id}/verify`, { method: "POST", body: { service: svc.type } }); toast(`${c.email}: ${r.verdict} (${r.detail})${r.excluded ? " → spostato nella lista di esclusione" : ""}`); closeModal(); await loadMeta(); loadContacts(false); }
    finally { if ($("#vfy", box)) { $("#vfy", box).disabled = false; $("#vfy", box).textContent = "✅ Verifica"; } }
  });
  if ($("#moreb", box)) $("#moreb", box).onclick = (e) => { $("#moref", box).hidden = false; e.target.remove(); };
  $("#ok", box).onclick = () => guard(async () => {
    const fields = {}; $$("[data-k]", box).forEach((el) => (fields[el.dataset.k] = el.value));
    const groups = $$("[data-g]", box).filter((el) => el.checked).map((el) => +el.dataset.g);
    if (id) await api(`/api/contacts/${id}`, { method: "PATCH", body: { fields, groups } });
    else await api("/api/contacts", { method: "POST", body: { fields, groups } });
    closeModal(); toast("Salvato"); await loadMeta(); cs.page = 1; loadContacts(false);
  });
  if (id) $("#del", box).onclick = () => guard(async () => {
    if (!confirm("Eliminare questo contatto?")) return;
    await api(`/api/contacts/${id}`, { method: "DELETE" }); closeModal(); toast("Eliminato"); await loadMeta(); cs.page = 1; loadContacts(false);
  });
}
function importDialog(gid = 0, after = () => views.contacts()) {
  const box = modal(`<h2>Importa contatti</h2>
    <p class="muted small">File CSV (anche .csv.gz) con una colonna EMAIL. Ogni colonna diventa un campo e una colonna della lista. Chi c'è già viene aggiornato; chi si è disiscritto resta disiscritto.</p>
    <input type="file" id="file" accept=".csv,.gz,.txt,text/csv" class="full">
    <label class="f">Nella lista</label><select id="ilist" class="full">${listOptions(gid, "Nessuna lista")}<option value="new">＋ Nuova lista…</option></select>
    <input id="iname" class="full" placeholder="Nome della nuova lista" style="margin-top:8px" hidden>
    <div id="res" style="margin-top:10px"></div>${footer("Importa")}`);
  $("#ilist", box).onchange = (e) => ($("#iname", box).hidden = e.target.value !== "new");
  $("#ok", box).onclick = () => guard(async () => {
    const f = $("#file", box).files[0]; if (!f) return toast("Scegli un file", true);
    const v = $("#ilist", box).value, name = $("#iname", box).value.trim();
    if (v === "new" && !name) return toast("Scrivi il nome della lista", true);
    const q = v === "new" ? `?group_name=${encodeURIComponent(name)}` : +v ? `?group_id=${+v}` : "";
    $("#ok", box).disabled = true; $("#res", box).textContent = "Importazione in corso…";
    try {
      const r = await api("/api/contacts/import" + q, { method: "POST", body: f, raw: true });
      $("#res", box).innerHTML = `<p class="ok">${fmt(r.created)} nuovi, ${fmt(r.updated)} aggiornati${r.invalid ? `, ${fmt(r.invalid)} scartati` : ""}${r.excluded ? `, ${fmt(r.excluded)} saltati perché nella lista di esclusione` : ""}.</p>
        ${r.created_fields.length ? `<p class="small">${r.created_fields.length} campi creati.</p>` : ""}${r.errors.length ? `<p class="small err">${r.errors.map(esc).join("<br>")}</p>` : ""}`;
      $("#ok", box).textContent = "Chiudi"; $("#ok", box).onclick = () => { closeModal(); after(); };
      await loadMeta();
    } finally { $("#ok", box).disabled = false; }
  });
}
function bulkDialog(scope) {
  const box = modal(`<h2>Cambia un campo</h2><p class="muted small">Su tutti i ${fmt(cs.total)} contatti mostrati (lista, filtro e ricerca attuali).</p>
    <label class="f">Campo</label><select id="bf" class="full">${fieldOptions("", ["EMAIL"], listKeys(cs.group))}</select>
    <label class="f">Nuovo valore</label><input id="bv" class="full">${footer("Applica")}`);
  $("#ok", box).onclick = () => guard(async () => {
    const r = await api("/api/contacts/bulk_set", { method: "POST", body: { ...scope, field: $("#bf", box).value, value: $("#bv", box).value } });
    closeModal(); toast(`${fmt(r.updated)} contatti aggiornati`); await loadMeta(); cs.page = 1; loadContacts(false);
  });
}
function bulkDelete(scope) {
  guard(async () => {
    const c = prompt(`Eliminare ${fmt(cs.total)} contatti dal database (da tutte le liste)? Scrivi ELIMINA per confermare`); if (c !== "ELIMINA") return;
    const r = await api("/api/contacts/bulk_delete", { method: "POST", body: { ...scope, confirm: c } });
    toast(`${fmt(r.deleted)} contatti eliminati`); await loadMeta(); cs.page = 1; loadContacts(false);
  });
}

// ---------------------------------------------------------------- lists and their segments
views.lists = async () => {
  const [, segs] = await Promise.all([loadGroups(), api("/api/segments"), loadMeta()]);
  const loose = segs.filter((s) => !s.group_id);
  const segItem = (s) => `<div class="item" data-seg="${s.id}"><div class="main"><div class="t">${esc(s.name)}</div><div class="s ${s.error ? "err" : ""}">${esc(s.error || s.description)}</div></div><div class="n">${fmt(s.sendable)}</div></div>`;
  $("#main").innerHTML = `<div class="head"><h1>Liste</h1><button class="primary icon" id="lnew" title="Nuova lista">+</button></div>
    <div class="list">${GROUPS.map((g) => { const n = segs.filter((s) => s.group_id === g.id).length;
      return `<div class="item" data-id="${g.id}"><div class="main"><div class="t">${esc(g.name)}</div><div class="s">${fmt(g.total)} contatti${n ? ` · ${n} segment${n === 1 ? "o" : "i"}` : ""}</div></div><div class="n">›</div></div>`; }).join("")
      || '<div class="empty">Nessuna lista. Una lista è un gruppo di contatti con le sue colonne; dentro ci crei i segmenti.</div>'}</div>
    <h2>Esclusioni</h2><div class="list"><div class="item" id="lexcl"><div class="main"><div class="t">🚫 Lista di esclusione</div><div class="s">Blacklist, disiscritti e indirizzi da non contattare mai</div></div><div class="n">${fmt(META.counts.excluded)} ›</div></div></div>
    ${loose.length ? `<h2>Segmenti su tutti i contatti</h2><div class="list">${loose.map(segItem).join("")}</div>` : ""}`;
  $("#lexcl").onclick = () => go("exclusions");
  $("#lnew").onclick = () => guard(async () => {
    const name = prompt("Nome della lista"); if (!name) return;
    const g = await api("/api/groups", { method: "POST", body: { name } }); go("list", g.id);
  });
  $$("[data-id]").forEach((el) => (el.onclick = () => go("list", +el.dataset.id)));
  $$("[data-seg]").forEach((el) => (el.onclick = () => editSegment(segs.find((s) => s.id === +el.dataset.seg), 0)));
};
views.list = async (gid) => {
  const [, all] = await Promise.all([loadGroups(), api("/api/segments")]);
  const g = grp(gid); if (!g) return go("lists");
  const segs = all.filter((s) => s.group_id === g.id);
  $("#main").innerHTML = `<div class="head"><button class="icon" id="lback">‹</button><h1 class="grow">${esc(g.name)}</h1><button class="icon" id="lmenu">⋯</button></div>
    <div class="card"><div class="stats" style="grid-template-columns:1fr 1fr"><div><b>${fmt(g.total)}</b><span>contatti</span></div><div><b>${fmt(g.sendable)}</b><span>contattabili</span></div></div>
      <div class="actions two"><button id="lcont">👥 Vedi i contatti</button><button class="primary" id="lcamp">✉️ Nuova campagna</button></div></div>
    <div class="row"><h2 class="grow">Segmenti</h2><button class="small" id="snew">+ Nuovo segmento</button></div>
    <div class="list">${segs.map((s) => `<div class="item" data-seg="${s.id}"><div class="main"><div class="t">${esc(s.name)}</div><div class="s ${s.error ? "err" : ""}">${esc(s.error || s.description)}</div></div><div class="n">${fmt(s.sendable)}</div></div>`).join("")
      || '<div class="empty small">Nessun segmento. Un segmento è una parte di questa lista scelta con un filtro (es. CITTÀ è Roma).</div>'}</div>
    <div class="row"><h2 class="grow">Colonne</h2><button class="small" id="lcols">Modifica</button></div>
    <p class="small">${g.fields.length ? g.fields.map((k) => `<code>${esc(fieldLabel(k))}</code>`).join(" ") : '<span class="muted">Nessuna colonna scelta: si vedono tutti i campi.</span>'}</p>`;
  $("#lback").onclick = () => go("lists");
  $("#lcont").onclick = () => go("contacts", g.id);
  $("#lcamp").onclick = () => guard(async () => { const c = await api("/api/campaigns", { method: "POST", body: { name: `Campagna ${g.name}`, targets: [{ type: "group", id: g.id }] } }); go("campaigns"); openCampaign(c.id); });
  $("#snew").onclick = () => editSegment(null, g.id);
  $$("[data-seg]").forEach((el) => (el.onclick = () => editSegment(segs.find((s) => s.id === +el.dataset.seg), g.id)));
  $("#lcols").onclick = () => columnsDialog(g);
  $("#lmenu").onclick = () => sheet(g.name, [
    { label: "✏️  Rinomina", run: () => guard(async () => { const name = prompt("Nuovo nome", g.name); if (!name) return; await api(`/api/groups/${g.id}`, { method: "PUT", body: { name } }); views.list(g.id); }) },
    { label: "📥  Importa CSV in questa lista", run: () => importDialog(g.id, () => views.list(g.id)) },
    { label: "➕  Aggiungi contatti con un filtro", run: () => addByFilter(g) },
    { label: "🧱  Colonne", run: () => columnsDialog(g) },
    { label: "🗑  Elimina lista", danger: true, run: () => guard(async () => {
      if (!confirm(`Eliminare la lista ${g.name} e i suoi ${segs.length} segmenti? I contatti restano nel database.`)) return;
      await api(`/api/groups/${g.id}`, { method: "DELETE" }); toast("Lista eliminata"); go("lists");
    }) },
  ]);
};
function columnsDialog(g) {
  const keys = META.fields.map((f) => f.key).filter((k) => !["EMAIL", "STATUS"].includes(k));
  const order = [...g.fields, ...keys.filter((k) => !g.fields.includes(k))];
  const box = modal(`<h2>Colonne di ${esc(g.name)}</h2><p class="muted small">Le colonne si vedono nei contatti di questa lista, nei suoi filtri e nei campi personalizzati delle email. Email e stato ci sono sempre.</p>
    <div class="checks">${order.map((k) => `<label><input type="checkbox" data-k="${esc(k)}" ${g.fields.includes(k) ? "checked" : ""}> ${esc(fieldLabel(k))} <code>${esc(k)}</code></label>`).join("")}</div>
    <label class="f">Nuova colonna</label><input id="ncol" class="full" placeholder="es. REFERENTE" autocapitalize="characters">${footer("Salva")}`);
  $("#ok", box).onclick = () => guard(async () => {
    const fields = $$("[data-k]", box).filter((el) => el.checked).map((el) => el.dataset.k);
    const extra = $("#ncol", box).value.trim().toUpperCase().replace(/[^A-Z0-9_]+/g, "_").replace(/^_+|_+$/g, "");
    if (extra) fields.push(extra);
    await api(`/api/groups/${g.id}/fields`, { method: "PUT", body: { fields, create: extra ? [extra] : [] } });
    closeModal(); toast("Colonne salvate"); await loadMeta(); views.list(g.id);
  });
}
function addByFilter(g) {
  const rules = { match: "all", rules: [{ field: firstCustom(keys), op: "eq", value: "" }] };
  const box = modal(`<h2>Aggiungi a ${esc(g.name)}</h2>
    <label class="f">Prendi i contatti da</label><select id="afrom" class="full">${listOptions(0)}</select>
    <label class="f">Che corrispondono a</label><div id="arules"></div><p id="acount" class="small"></p>${footer("Aggiungi")}`);
  const from = () => +$("#afrom", box).value;
  const count = latest(async (current) => {
    try {
      const d = await api("/api/contacts?" + new URLSearchParams({ rules: JSON.stringify(rules), per_page: 1, group_id: from() }));
      if (current()) $("#acount", box).innerHTML = `<b>${fmt(d.total)}</b> contatti corrispondono`;
    } catch (e) { if (current() && !(e instanceof Stale)) $("#acount", box).innerHTML = `<span class="err">${esc(e.message)}</span>`; }
  });
  rulesEditor($("#arules", box), rules, count);
  $("#afrom", box).onchange = count; count();
  $("#ok", box).onclick = () => guard(async () => {
    const r = await api(`/api/groups/${g.id}/add`, { method: "POST", body: { rules, from_group_id: from() || null } });
    closeModal(); toast(`${fmt(r.added)} aggiunti`); views.list(g.id);
  });
}
function editSegment(seg, gid) {
  const g = grp(gid);
  const keys = listKeys(gid);
  const rules = seg ? JSON.parse(JSON.stringify(seg.rules)) : emptyRules();
  if (!seg) rules.rules.push({ field: firstCustom(keys), op: "eq", value: "" });
  const back = () => (g ? go("list", g.id) : go("lists"));
  $("#main").innerHTML = `<div class="head"><button class="icon" id="sback">‹</button><h1>${seg ? "Segmento" : "Nuovo segmento"}${g ? ` <span class="muted small">di ${esc(g.name)}</span>` : ""}</h1></div>
    <div class="card"><input id="sname" class="full" placeholder="Nome del segmento" value="${esc(seg ? seg.name : "")}">
    <label class="f">Chi ne fa parte${g ? `, tra i contatti di ${esc(g.name)}` : ""}</label><div id="srules"></div>
    <p id="scount" style="margin:12px 0 0"></p>
    <div class="actions">${seg ? '<button class="danger" id="sdel">Elimina</button>' : ""}<button class="primary" id="ssave">Salva</button></div></div>
    <h2>Esempi</h2><div class="list" id="ssample"></div>`;
  const preview = latest(async (current) => {
    try {
      const d = await api("/api/segments/preview", { method: "POST", body: { rules, group_id: gid || null } });
      if (!current()) return;
      $("#scount").innerHTML = `<b>${fmt(d.sendable)}</b> contatti raggiungibili <span class="muted small">(${fmt(d.total)} corrispondono, esclusi disiscritti e blacklist)</span>`;
      const ks = [...new Set(ruleFields(rules))].filter((k) => k !== "EMAIL");
      $("#ssample").innerHTML = d.sample.map((c) => `<div class="item"><div class="main"><div class="t">${esc(c.email)}</div><div class="s">${ks.map((k) => esc(c.fields[k] || "—")).join(" · ")}</div></div></div>`).join("") || '<div class="empty">Nessun contatto corrisponde.</div>';
    } catch (e) { if (current()) $("#scount").innerHTML = `<span class="err">${esc(e.message)}</span>`; }
  });
  rulesEditor($("#srules"), rules, preview, keys);
  preview();
  $("#sback").onclick = back;
  if (seg) $("#sdel").onclick = () => guard(async () => { if (!confirm("Eliminare il segmento?")) return; await api(`/api/segments/${seg.id}`, { method: "DELETE" }); back(); });
  $("#ssave").onclick = () => guard(async () => {
    const body = { name: $("#sname").value, rules, group_id: gid || null };
    if (seg) await api(`/api/segments/${seg.id}`, { method: "PUT", body }); else await api("/api/segments", { method: "POST", body });
    toast("Segmento salvato"); back();
  });
}

// ---------------------------------------------------------------- campaigns
views.campaigns = async () => {
  const camps = await api("/api/campaigns");
  $("#main").innerHTML = `<div class="head"><h1>Campagne</h1><button id="copens">👁 Aperture</button><button class="primary icon" id="cnew">+</button></div>
    <div class="list">${camps.map((c) => `<div class="item" data-id="${c.id}"><div class="main"><div class="t">${esc(c.name)}</div><div class="s">${c.status === "draft" ? `${fmt(c.audience)} destinatari${c.targets.length ? "" : " · scegli a chi"}` : `${fmt(c.stats.sent)} inviate su ${fmt(c.stats.total)} · ${fmt(c.stats.opened)} aperte`}</div></div>${pill(c.status)}</div>`).join("")
      || '<div class="empty">Nessuna campagna. Prima aggiungi un fornitore in Impostazioni.</div>'}</div>`;
  $("#copens").onclick = () => go("opens");
  $("#cnew").onclick = () => guard(async () => { const c = await api("/api/campaigns", { method: "POST", body: { name: "Nuova campagna", targets: [] } }); openCampaign(c.id); });
  $$(".item").forEach((el) => (el.onclick = () => openCampaign(+el.dataset.id)));
};
async function openCampaign(id) {
  clearInterval(refreshTimer);
  const [c, segs, provs] = await Promise.all([api(`/api/campaigns/${id}`), api("/api/segments"), api("/api/providers"), loadGroups()]);
  return c.status === "draft" ? editCampaign(c, segs, provs) : campaignProgress(c, provs);
}
const isHtml = (s) => /<[a-z][\s\S]*>/i.test(s || "");
// only &, <, > are escaped so that quotes inside merge tags ({{FNAME|L'amico}}) survive
const textToHtml = (t) => t.split(/\n{2,}/).map((p) => `<p>${p.replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;").replace(/\n/g, "<br>")}</p>`).join("\n");
function editCampaign(c, segs, provs) {
  const bodyValue = c.text && c.html === textToHtml(c.text) ? c.text : c.html;
  const targets = (c.targets || []).map((t) => ({ ...t }));
  const segById = (id) => segs.find((s) => s.id === id);
  const targetLabel = (t) => t.type === "all" ? "Tutti i contatti" : t.type === "group" ? `Lista ${(grp(t.id) || { name: "?" }).name}`
    : (() => { const s = segById(t.id) || { name: "?" }; return `${s.group_name ? s.group_name + " › " : ""}${s.name}`; })();
  const addOpts = () => `<option value="">＋ Aggiungi una lista o un segmento…</option><option value="all">Tutti i contatti</option>`
    + GROUPS.map((g) => `<optgroup label="${esc(g.name)}"><option value="group:${g.id}">Tutta la lista (${fmt(g.sendable)})</option>${segs.filter((s) => s.group_id === g.id).map((s) => `<option value="segment:${s.id}">${esc(s.name)} (${fmt(s.sendable)})</option>`).join("")}</optgroup>`).join("")
    + (segs.some((s) => !s.group_id) ? `<optgroup label="Segmenti su tutti i contatti">${segs.filter((s) => !s.group_id).map((s) => `<option value="segment:${s.id}">${esc(s.name)} (${fmt(s.sendable)})</option>`).join("")}</optgroup>` : "");
  // merge tags: the columns of the chosen lists come first
  const tagOpts = () => {
    const gids = targets.map((t) => t.type === "group" ? t.id : t.type === "segment" ? (segById(t.id) || {}).group_id : null).filter(Boolean);
    const mine = [...new Set(gids.flatMap((id) => (grp(id) || { fields: [] }).fields))];
    const opt = (k) => `<option value="{{${esc(k)}}}">${esc(fieldLabel(k))}</option>`;
    const rest = META.fields.map((f) => f.key).filter((k) => !mine.includes(k));
    return `<option value="">＋ Inserisci un campo personalizzato…</option>`
      + (mine.length ? `<optgroup label="Colonne delle liste scelte">${["EMAIL", ...mine].map(opt).join("")}</optgroup><optgroup label="Altri campi">${rest.filter((k) => k !== "EMAIL").map(opt).join("")}` : rest.map(opt).join(""))
      + `<option value="{{UNSUBSCRIBE_URL}}">Link disiscrizione</option><option value="{{TODAY}}">Data di oggi</option>${mine.length ? "</optgroup>" : ""}`;
  };
  $("#main").innerHTML = `<div class="head"><button class="icon" id="cback">‹</button><h1 class="grow">${esc(c.name)}</h1><button class="icon" id="cmenu">⋯</button></div>
  <div class="split">
   <div class="card">
    <input id="cname" class="full" value="${esc(c.name)}" placeholder="Nome campagna">
    <label class="f">A chi (liste e segmenti, anche di liste diverse: chi è in più di uno riceve una sola email)</label>
    <div class="chips" id="ctargets"></div><select id="caddt" class="full">${addOpts()}</select><p class="small" id="caud" style="margin:6px 2px 0"></p>
    <label class="f">Invia con</label><select id="cprov" class="full"><option value="">— scegli un fornitore —</option>${provs.map((p) => `<option value="${p.id}" ${p.id === c.provider_id ? "selected" : ""}>${esc(p.name)} · ${esc(p.from_email)}</option>`).join("")}</select>
    <label class="f">Oggetto</label><input id="csubj" class="mt full" value="${esc(c.subject)}">
    <label class="f">Messaggio (HTML o testo)</label><textarea id="chtml" class="mt" rows="12">${esc(bodyValue)}</textarea>
    <div class="row" style="margin-top:8px"><select id="ctag" class="grow">${tagOpts()}</select></div>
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
  let lastField = $("#chtml"), offset = 0, dirty = false;
  $$(".mt").forEach((el) => el.addEventListener("focus", () => (lastField = el)));
  $("#ctag").onchange = (e) => {
    const t = e.target.value; e.target.value = ""; if (!t) return;
    const el = lastField, s = el.selectionStart ?? el.value.length, en = el.selectionEnd ?? s;
    el.value = el.value.slice(0, s) + t + el.value.slice(en); el.focus(); el.selectionStart = el.selectionEnd = s + t.length; schedule();
  };
  const body = () => ({ name: $("#cname").value, targets, provider_id: +$("#cprov").value || null, subject: $("#csubj").value, html: $("#chtml").value, text: "" });
  const preview = latest(async (current) => {
    try {
      const d = await api("/api/preview", { method: "POST", body: { ...body(), offset } });
      if (!current()) return;
      $("#vsubj").textContent = d.subject || "(senza oggetto)";
      $("#vframe").srcdoc = isHtml($("#chtml").value) ? d.html : `<pre style="font:15px/1.5 system-ui;white-space:pre-wrap">${esc(d.text)}</pre>`;
      $("#vwho").textContent = d.contact.email ? `Come la vede ${d.contact.email}` : "Nessun destinatario scelto";
      $("#cwarn").textContent = d.unknown_tags.length ? "Campi inesistenti: " + d.unknown_tags.join(", ") : "";
    } catch (e) { if (current()) $("#cwarn").textContent = e.message; }
  });
  let t; const schedule = () => { clearTimeout(t); t = setTimeout(preview, 400); };
  ["#csubj", "#chtml"].forEach((s) => ($(s).oninput = schedule));
  const audience = latest(async (current) => {
    try { const d = await api("/api/audience", { method: "POST", body: { targets } }); if (current()) $("#caud").innerHTML = targets.length ? `<b>${fmt(d.count)}</b> destinatari` : '<span class="err">Aggiungi almeno una lista o un segmento</span>'; }
    catch (e) { if (current()) $("#caud").innerHTML = `<span class="err">${esc(e.message)}</span>`; }
  });
  const drawTargets = () => {
    $("#ctargets").innerHTML = targets.map((t, i) => `<span class="chip">${esc(targetLabel(t))}<button data-i="${i}" title="Togli">✕</button></span>`).join("");
    $$("#ctargets button").forEach((b) => (b.onclick = () => { targets.splice(+b.dataset.i, 1); changedTargets(); }));
    $("#ctag").innerHTML = tagOpts();
    audience();
  };
  const changedTargets = () => { dirty = true; offset = 0; drawTargets(); schedule(); };
  $("#caddt").onchange = (e) => {
    const v = e.target.value; e.target.value = ""; if (!v) return;
    const [type, id] = v.split(":"); const t = type === "all" ? { type } : { type, id: +id };
    if (type === "all") targets.length = 0;
    else { const i = targets.findIndex((x) => x.type === "all"); if (i >= 0) targets.splice(i, 1); }
    if (!targets.some((x) => x.type === t.type && x.id === t.id)) targets.push(t);
    changedTargets();
  };
  drawTargets();
  $("#vprev").onclick = () => { offset = Math.max(0, offset - 1); preview(); };
  $("#vnext").onclick = () => { offset++; preview(); };
  preview();
  // plain text written without HTML tags becomes simple HTML paragraphs on save
  const save = async () => {
    const b = body();
    if (b.html && !isHtml(b.html)) { b.text = b.html; b.html = textToHtml(b.html); }
    await api(`/api/campaigns/${c.id}`, { method: "PUT", body: b });
  };
  $$("#main input, #main textarea, #main select").forEach((el) => el.addEventListener("input", () => (dirty = true)));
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
    if (!fresh.targets.length) return toast("Scegli a chi inviare: aggiungi una lista o un segmento", true);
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
    <div class="card"><div class="stats"><div><b>${fmt(s.sent)}</b><span>inviate</span></div><div><b>${fmt(s.opened)}</b><span>aperte${s.sent ? ` (${Math.round((100 * (s.opened || 0)) / s.sent)}%)` : ""}</span></div><div><b>${fmt(s.pending)}</b><span>in coda</span></div><div><b>${fmt(s.failed)}</b><span>fallite</span></div><div><b>${fmt(s.skipped)}</b><span>saltate</span></div></div>
      <div class="bar"><span style="width:${total ? (100 * done) / total : 0}%"></span></div>
      <p class="small muted" style="margin:0">${esc(c.subject)}</p>
      ${c.last_error ? `<p class="err small">${esc(c.last_error)}</p>` : ""}
      <div class="actions">
        ${c.status === "sending" ? '<button id="bpause">⏸ Pausa</button>' : ""}
        ${["sending", "paused"].includes(c.status) ? '<button class="danger" id="bcancel">Annulla</button>' : ""}
        ${s.failed ? '<button id="bretry">Riprova le fallite</button>' : ""}
        ${c.status === "paused" ? `<select id="bprov">${provs.map((p) => `<option value="${p.id}" ${p.id === c.provider_id ? "selected" : ""}>${esc(p.name)}</option>`).join("")}</select><button class="primary" id="bresume">▶ Riprendi</button>` : ""}
        ${!["sending", "paused"].includes(c.status) ? '<button id="bdup">Duplica come bozza</button>' : ""}
        ${s.opened ? '<button id="bopens">👁 Chi ha aperto</button>' : ""}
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
    if ($("#bopens")) $("#bopens").onclick = () => go("opens", c.id);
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

// ---------------------------------------------------------------- opens
const when = (t) => (t ? new Date(t.replace(" ", "T") + "Z") : null);
const dayStr = (t) => when(t)?.toLocaleDateString("it-IT", { weekday: "short", day: "numeric", month: "short", year: "numeric" }) || "";
const timeStr = (t) => when(t)?.toLocaleTimeString("it-IT", { hour: "2-digit", minute: "2-digit" }) || "";
const op = { campaign: 0, q: "", page: 1, items: [] };
views.opens = async (cid) => {
  if (cid !== undefined) { op.campaign = +cid; op.q = ""; }
  const d = await api("/api/opens?" + new URLSearchParams({ campaign_id: op.campaign, q: op.q, page: 1, per_page: 50 }));
  op.page = 1; op.items = d.items;
  const warn = !d.tracking ? "Le aperture non vengono registrate: attivale in Impostazioni → Generale."
    : !/^https?:/.test(d.public_url) ? "Manca l'indirizzo pubblico dell'app (Impostazioni → Generale): senza, le aperture non si registrano." : "";
  $("#main").innerHTML = `<div class="head"><button class="icon" id="oback">‹</button><h1 class="grow">Aperture</h1><button id="oexp">📤 CSV</button></div>
    ${warn ? `<p class="err small">${esc(warn)}</p>` : ""}
    <select id="ocamp" class="full" style="margin-bottom:8px"><option value="0">Tutte le campagne</option>${d.campaigns.map((c) => `<option value="${c.id}" ${c.id === op.campaign ? "selected" : ""}>${esc(c.name)} · ${fmt(c.opened)} su ${fmt(c.sent)}</option>`).join("")}</select>
    <input id="oq" class="full" type="search" placeholder="Cerca email o campagna…" value="${esc(op.q)}">
    <p class="small muted" id="ototal" style="margin:10px 2px"></p>
    <div class="list" id="olist"></div><div class="row" style="margin-top:12px;justify-content:center"><button id="omore" hidden>Carica altri</button></div>
    <p class="small muted">Una riga per contatto e campagna: giorno e ora della prima apertura. Alcuni programmi di posta (es. Apple Mail) aprono le immagini da soli, quindi i numeri sono indicativi.</p>`;
  const draw = (total) => {
    $("#ototal").textContent = `${fmt(total)} aperture uniche`;
    $("#olist").innerHTML = op.items.map((o) => `<div class="item" data-c="${o.contact_id}"><div class="main"><div class="t">${esc(o.email)}</div>
      <div class="s">${esc(o.campaign)} · ${esc(dayStr(o.opened_at))} alle ${esc(timeStr(o.opened_at))}</div></div><div class="n small" title="volte">${o.opens > 1 ? `${fmt(o.opens)}×` : ""}</div></div>`).join("")
      || '<div class="empty">Nessuna apertura ancora.</div>';
    $$("#olist .item").forEach((el) => (el.onclick = () => guard(async () => { try { await editContact(+el.dataset.c); } catch (e) { toast("Contatto non più presente", true); } })));
    $("#omore").hidden = op.items.length >= total;
  };
  draw(d.total);
  $("#oback").onclick = () => go("campaigns");
  $("#ocamp").onchange = (e) => views.opens(+e.target.value);
  const search = latest(async (current) => {
    const r = await api("/api/opens?" + new URLSearchParams({ campaign_id: op.campaign, q: op.q, page: 1, per_page: 50 }));
    if (current()) { op.page = 1; op.items = r.items; draw(r.total); }
  });
  let t; $("#oq").oninput = (e) => { op.q = e.target.value; clearTimeout(t); t = setTimeout(() => guard(search), 300); };
  $("#omore").onclick = () => guard(async () => {
    op.page++; const r = await api("/api/opens?" + new URLSearchParams({ campaign_id: op.campaign, q: op.q, page: op.page, per_page: 50 }));
    op.items = op.items.concat(r.items); draw(r.total);
  });
  $("#oexp").onclick = () => (location.href = "/api/opens/export?" + new URLSearchParams({ campaign_id: op.campaign, q: op.q, tz: Intl.DateTimeFormat().resolvedOptions().timeZone || "Europe/Rome" }));
};

// ---------------------------------------------------------------- settings: providers, fields, general
let settingsTab = "providers";
// the exclusion list lives under Liste: its own page with a back button
views.exclusions = async () => {
  $("#main").innerHTML = `<div class="head"><button class="icon" id="xback">‹</button><h1 class="grow">🚫 Lista di esclusione</h1></div><div id="stab"></div>`;
  $("#xback").onclick = () => go("lists");
  await exclusionsTab($("#stab"));
};
views.settings = async () => {
  await loadMeta();
  $("#main").innerHTML = `<div class="head"><h1>Impostazioni</h1></div>
    <div class="seg">${[["providers", "Fornitori"], ["verify", "Verifica"], ["fields", "Campi"], ["general", "Generale"]].map(([k, l]) => `<button data-t="${k}" class="${k === settingsTab ? "on" : ""}">${l}</button>`).join("")}</div><div id="stab"></div>`;
  $$(".seg button").forEach((b) => (b.onclick = () => { settingsTab = b.dataset.t; views.settings(); }));
  await { providers: providersTab, verify: verifyTab, fields: fieldsTab, general: generalTab }[settingsTab]($("#stab"));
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
  el.innerHTML = `<p class="small muted">Ogni campo si usa nelle email come <code>{{CHIAVE}}</code> e nei filtri dei segmenti. Ogni lista sceglie quali campi usare come sue colonne (Liste → lista → Colonne).</p>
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
// ---------------------------------------------------------------- email verification
const VERDICT_CLASS = { valid: "sent", risky: "pending", invalid: "failed", unknown: "draft" };
async function verifyDialog(scope) {
  const [info, est] = await Promise.all([api("/api/verify"), api("/api/verify/estimate", { method: "POST", body: scope })]);
  const ready = info.services.filter((x) => x.key);
  if (!ready.length) { toast("Prima inserisci la chiave API del servizio di verifica", true); settingsTab = "verify"; return go("settings"); }
  const box = modal(`<h2>Verifica gli indirizzi</h2>
    <p class="muted small">Contatti mostrati (lista, filtro e ricerca attuali). Disiscritti e blacklist sono esclusi. Ogni indirizzo usa 1 credito del servizio.</p>
    <label class="f">Servizio</label><select id="vs" class="full">${ready.map((x) => `<option value="${x.type}">${esc(x.label)}</option>`).join("")}</select>
    <div class="checks" style="margin-top:8px">
      <label><input type="checkbox" id="vnew" checked> Solo quelli mai verificati <span class="n" style="margin-left:auto">${fmt(est.new)}</span></label>
      </div>
    <label class="f">Chi risulta non valido</label><select id="vact" class="full">
      <option value="exclude">va nella lista di esclusione (consigliato)</option>
      <option value="mark">resta nei contatti come “non valida” (non riceve email)</option>
      <option value="none">nessuna azione, salva solo il risultato</option></select>
    <p id="vcount" style="margin:12px 0 0"></p>${footer("Avvia la verifica")}`);
  const count = () => { const n = $("#vnew", box).checked ? est.new : est.all; $("#vcount", box).innerHTML = `<b>${fmt(n)}</b> indirizzi da verificare = circa <b>${fmt(n)}</b> crediti`; };
  $("#vnew", box).onchange = count; count();
  $("#ok", box).onclick = () => guard(async () => {
    await api("/api/verify/jobs", { method: "POST", body: { ...scope, service: $("#vs", box).value, only_new: $("#vnew", box).checked, invalid_action: $("#vact", box).value } });
    closeModal(); toast("Verifica avviata"); settingsTab = "verify"; go("settings");
  });
}
async function verifyTab(el) {
  const d = await api("/api/verify");
  const totals = Object.values(d.verdicts).map((l) => `<div><b>${fmt(d.contacts[l])}</b><span>${esc(l)}</span></div>`).join("")
    + `<div><b>${fmt(d.contacts[""])}</b><span>da verificare</span></div>`;
  const jobs = d.jobs.map((j) => {
    const pct = j.total ? Math.round((100 * j.done) / j.total) : 100;
    const c = Object.entries(j.counts).map(([k, n]) => `<span class="pill ${VERDICT_CLASS[k] || "failed"}">${esc(k === "excluded" ? "→ esclusi" : d.verdicts[k] || "errori")} ${fmt(n)}</span>`).join(" ");
    return `<div class="card"><div class="row"><b class="grow">${esc(j.label)} · ${fmt(j.done)} / ${fmt(j.total)}</b>${pill(j.status === "running" ? "sending" : j.status)}</div>
      <div class="bar"><span style="width:${pct}%"></span></div><div class="row small">${c || '<span class="muted">nessun risultato ancora</span>'}</div>
      ${j.last_error ? `<p class="err small">${esc(j.last_error)}</p>` : ""}
      <div class="actions">${j.status === "running" ? `<button data-a="pause" data-j="${j.id}">⏸ Pausa</button>` : ""}${j.status === "paused" ? `<button class="primary" data-a="resume" data-j="${j.id}">▶ Riprendi</button>` : ""}${["running", "paused"].includes(j.status) ? `<button class="danger" data-a="cancel" data-j="${j.id}">Annulla</button>` : ""}</div></div>`;
  }).join("");
  el.innerHTML = `<p class="small muted">Controlla se gli indirizzi esistono prima di inviare. Il risultato va nel campo <code>VERIFICA</code> (${Object.values(d.verdicts).map(esc).join(", ")}): lo puoi usare nei filtri e nei segmenti. Per avviare: Contatti → ⋯ → Verifica questi indirizzi.</p>
    <div class="card"><div class="stats">${totals}</div></div>
    ${jobs ? `<h2>Verifiche</h2>${jobs}` : ""}
    <h2>Servizi</h2>
    ${d.services.map((x) => `<div class="card"><div class="row"><b class="grow">${esc(x.label)}</b>${x.key ? '<span class="pill confirmed">collegato</span>' : ""}</div>
      <label class="f">Chiave API</label><input data-k="${x.type}" class="full" type="password" autocomplete="new-password" value="${esc(x.key)}" placeholder="incolla qui la chiave">
      <p class="small muted">La trovi qui: <a href="${esc(x.key_page)}" target="_blank" rel="noopener">${esc(x.key_page)}</a></p>
      <div class="actions"><button data-t="${x.type}" ${x.key ? "" : "disabled"}>Prova</button><button class="primary" data-s="${x.type}">Salva</button></div></div>`).join("")}`;
  $$("[data-s]", el).forEach((b) => (b.onclick = () => guard(async () => {
    await api("/api/verify/keys", { method: "PUT", body: { service: b.dataset.s, api_key: $(`[data-k="${b.dataset.s}"]`, el).value } });
    toast("Chiave salvata"); views.settings();
  })));
  $$("[data-t]", el).forEach((b) => (b.onclick = () => guard(async () => {
    const email = prompt("Indirizzo da provare (usa 1 credito):", localStorage.getItem("mailer.testto") || ""); if (!email) return;
    const r = await api("/api/verify/test", { method: "POST", body: { service: b.dataset.t, email } });
    r.ok ? toast(`${email}: ${r.verdict} (${r.detail})${r.credits != null ? ` · crediti rimasti ${fmt(r.credits)}` : ""}`) : toast(r.error, true);
  })));
  $$("[data-a]", el).forEach((b) => (b.onclick = () => guard(async () => {
    if (b.dataset.a === "cancel" && !confirm("Annullare la verifica? I risultati già ottenuti restano.")) return;
    await api(`/api/verify/jobs/${b.dataset.j}/${b.dataset.a}`, { method: "POST" }); views.settings();
  })));
  clearInterval(refreshTimer);
  if (d.jobs.some((j) => j.status === "running")) refreshTimer = setInterval(() => { if (current === "settings" && settingsTab === "verify" && $("#modal").hidden && !el.contains(document.activeElement)) guard(() => views.settings()); }, 4000);
}

const ex = { q: "", page: 1 };
async function exclusionsTab(el) {
  const d = await api("/api/exclusions?" + new URLSearchParams({ q: ex.q, page: 1, per_page: 50 }));
  const kinds = [["blacklisted", "Blacklist"], ["unsubscribed", "Disiscritti"], ["bounced", "Bounce"], ["complained", "Spam"], ["invalid", "Non valide"]];
  const pre = ["blacklisted", "unsubscribed", "invalid"];
  el.innerHTML = `<p class="small muted">Gli indirizzi qui non sono più contatti: non ricevono email e un nuovo import non li fa tornare. Puoi sempre ripristinarli.</p>
    <div class="card"><b>Sposta qui dai contatti</b>
      <div class="checks">${kinds.map(([k, l]) => `<label><input type="checkbox" data-s="${k}" ${pre.includes(k) && d.movable[k] ? "checked" : ""} ${d.movable[k] ? "" : "disabled"}> ${l} <span class="n" style="margin-left:auto">${fmt(d.movable[k])}</span></label>`).join("")}</div>
      <div class="actions"><button class="primary" id="xmove">Sposta</button></div></div>
    <div class="card"><b>Aggiungi indirizzi a mano</b>
      <textarea id="xadd" rows="3" placeholder="uno o più indirizzi, separati da a capo, virgola o spazio" style="margin-top:8px;font-family:inherit"></textarea>
      <div class="actions"><button id="xaddb">Aggiungi</button></div></div>
    <div class="row"><h2 class="grow">${fmt(d.total)} esclusi</h2><button class="small" id="xexp">📤 Esporta</button></div>
    <input id="xq" class="full" type="search" placeholder="Cerca un indirizzo…" value="${esc(ex.q)}" style="margin-bottom:8px">
    <div class="list" id="xlist"></div><div class="row" style="margin-top:12px;justify-content:center"><button id="xmore" hidden>Carica altri</button></div>`;
  let items = d.items;
  const draw = (total) => {
    $("#xlist", el).innerHTML = items.map((x, i) => `<div class="item" data-i="${i}"><div class="main"><div class="t">${esc(x.email)}</div><div class="s">${esc((x.added_at || "").slice(0, 10))}</div></div>${pill(x.status)}</div>`).join("")
      || `<div class="empty">${ex.q ? "Nessun indirizzo trovato." : "La lista di esclusione è vuota."}</div>`;
    $("#xmore", el).hidden = items.length >= total;
    $$("#xlist .item", el).forEach((it) => (it.onclick = () => { const x = items[+it.dataset.i]; sheet(x.email, [
      ...(x.restorable ? [{ label: "↩️  Ripristina nei contatti (con i suoi dati e liste)", run: () => unexclude(x.email, true) }] : []),
      { label: "🗑  Togli dalla lista di esclusione", danger: true, run: () => unexclude(x.email, false) },
    ]); }));
  };
  draw(d.total);
  const unexclude = (email, restore) => guard(async () => {
    if (!restore && !confirm(`Togliere ${email} dalla lista? Potrà ricevere di nuovo email se lo reimporti.`)) return;
    await api("/api/exclusions?" + new URLSearchParams({ email, restore }), { method: "DELETE" });
    toast(restore ? "Ripristinato nei contatti" : "Tolto dalla lista"); await loadMeta(); views.exclusions();
  });
  const search = latest(async (current) => {
    ex.page = 1;
    const r = await api("/api/exclusions?" + new URLSearchParams({ q: ex.q, page: 1, per_page: 50 }));
    if (current()) { items = r.items; draw(r.total); }
  });
  let t; $("#xq", el).oninput = (e) => { ex.q = e.target.value; clearTimeout(t); t = setTimeout(() => guard(search), 300); };
  $("#xmore", el).onclick = () => guard(async () => {
    ex.page++; const r = await api("/api/exclusions?" + new URLSearchParams({ q: ex.q, page: ex.page, per_page: 50 }));
    items = items.concat(r.items); draw(r.total);
  });
  $("#xexp", el).onclick = () => (location.href = "/api/exclusions/export");
  $("#xmove", el).onclick = () => guard(async () => {
    const statuses = $$("[data-s]", el).filter((c) => c.checked).map((c) => c.dataset.s);
    if (!statuses.length) return toast("Scegli cosa spostare", true);
    const n = statuses.reduce((a, k) => a + (d.movable[k] || 0), 0);
    const c = prompt(`Spostare ${fmt(n)} contatti nella lista di esclusione? Spariscono dai contatti e dalle liste. Scrivi ESCLUDI per confermare`);
    if (c === null) return;
    const r = await api("/api/exclusions/move", { method: "POST", body: { statuses, confirm: c.trim().toUpperCase() } });
    toast(`${fmt(r.moved)} contatti spostati`); await loadMeta(); views.exclusions();
  });
  $("#xaddb", el).onclick = () => guard(async () => {
    const r = await api("/api/exclusions", { method: "POST", body: { emails: $("#xadd", el).value } });
    toast(`${fmt(r.added)} aggiunti${r.invalid ? `, ${fmt(r.invalid)} non validi` : ""}`, !!r.invalid); await loadMeta(); views.exclusions();
  });
}
async function generalTab(el) {
  el.innerHTML = `<div class="card"><label class="f" style="margin-top:0">Indirizzo pubblico dell'app</label>
    <input id="purl" class="full" value="${esc(META.settings.public_url)}" placeholder="https://mailer.tuodominio.it">
    <p class="small muted">Serve al link di disiscrizione <code>{{UNSUBSCRIBE_URL}}</code>, che viene messo anche nell'intestazione List-Unsubscribe di ogni email. Deve essere un indirizzo raggiungibile da Internet.</p>
    <div class="checks"><label><input type="checkbox" id="gtrack" ${META.settings.track_opens ? "checked" : ""}> <span>Registra le aperture delle email<br><span class="small muted">Mette un'immagine invisibile nelle email inviate da ora in poi.</span></span></label></div>
    <div class="actions"><button class="primary" id="gsave">Salva</button></div></div>
    <p class="small muted">${fmt(META.counts.contacts)} contatti in totale, ${fmt(META.counts.sendable)} contattabili.</p>
    <form method="post" action="/logout" class="actions"><button type="submit">Esci</button></form>`;
  $("#gsave").onclick = () => guard(async () => { await api("/api/settings", { method: "PUT", body: { public_url: $("#purl").value, track_opens: $("#gtrack").checked } }); await loadMeta(); toast("Salvato"); });
}

const metaReady = loadMeta();
metaReady.catch((e) => toast(e.message, true));
go("contacts");
