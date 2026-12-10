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
  const tab = ["list", "exclusions"].includes(view) ? "lists" : ["campaignStats", "activity", "opens"].includes(view) ? "analytics"
    : ["templates", "template"].includes(view) ? "campaigns" : view === "footer" ? "settings" : view;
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
const PER_PAGE = [25, 50, 100, 200, 500];
const cs = { rules: emptyRules(), q: "", page: 1, items: [], total: 0, showFilter: false, group: 0, sort: "id", desc: false,
  sel: new Set(), all: false, except: new Set(), perPage: PER_PAGE.includes(+localStorage.getItem("perPage")) ? +localStorage.getItem("perPage") : 50 };
views.contacts = async (gid) => {
  await loadGroups();
  if (gid !== undefined && +gid !== cs.group) { cs.group = +gid; cs.rules = emptyRules(); cs.q = ""; cs.page = 1; clearSel(); }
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
    <div class="selbar" id="csel" hidden></div>
    <div class="list" id="clist"></div>
    <div class="pager" id="cpager"></div>`;
  rulesEditor($("#crules"), cs.rules, () => { $("#cfbtn").textContent = `Filtra${cs.rules.rules.length ? ` (${cs.rules.rules.length})` : ""}`; reload(); }, listKeys(cs.group));
  $("#cgrp").onchange = (e) => { cs.group = +e.target.value; cs.rules = emptyRules(); cs.page = 1; clearSel(); views.contacts(); };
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
  $("#cmenu").onclick = () => sheet("Contatti", [
    { label: "📥  Importa o aggiorna da CSV", run: () => importDialog(cs.group) },
    { label: "🧹  Trova duplicati", run: () => dupDialog(cs.group) },
    ...contactActions(false),
    { label: "🚫  Lista di esclusione (blacklist, disiscritti)", run: () => go("exclusions") },
  ]);
  const reload = () => { cs.page = 1; clearSel(); loadContacts(false); };
  await loadContacts(false);
};
// The selection: some contacts picked one by one (sel), or every contact matching the list,
// filter and search (all) except the ones unticked afterwards (except).
const isSel = (id) => (cs.all ? !cs.except.has(id) : cs.sel.has(id));
const selCount = () => (cs.all ? Math.max(0, cs.total - cs.except.size) : cs.sel.size);
function clearSel() { cs.sel.clear(); cs.except.clear(); cs.all = false; }
function setSel(id, on) {
  if (cs.all) { if (on) cs.except.delete(id); else cs.except.add(id); } else if (on) cs.sel.add(id); else cs.sel.delete(id);
  if (!selCount()) clearSel();
}
function selectAll() { cs.sel.clear(); cs.except.clear(); cs.all = true; }
// The bulk actions, on the contacts shown (list + filter + search, every page) or only on the ones selected.
function contactActions(picked) {
  const g = grp(cs.group);
  const ids = [...cs.sel];
  const skip = [...cs.except];
  const n = picked ? selCount() : cs.total;
  const shown = { rules: cs.rules, q: cs.q };
  const byIds = picked && !cs.all;
  const scope = byIds ? { contact_ids: ids } : { ...shown, group_id: cs.group || null, ...(picked ? { except_ids: skip } : {}) };
  const from = byIds ? { contact_ids: ids } : { ...shown, from_group_id: cs.group || null, ...(picked ? { except_ids: skip } : {}) };
  const what = picked ? (n === 1 ? "il contatto selezionato" : `i ${fmt(n)} contatti selezionati`) : `i ${fmt(n)} contatti mostrati`;
  const these = picked ? "i selezionati" : "questi contatti";
  const exportUrl = byIds ? `/api/contacts/export?ids=${ids.join(",")}`
    : `/api/contacts/export?rules=${encodeURIComponent(JSON.stringify(cs.rules))}&q=${encodeURIComponent(cs.q)}&group_id=${cs.group}${picked && skip.length ? `&skip=${skip.join(",")}` : ""}`;
  return [
    { label: `➕  Metti ${these} in una lista…`, run: () => guard(async () => {
      const id = await pickList("Metti in una lista", `${cap(what)} vengono aggiunti alla lista. Restano anche nelle altre.`, "Aggiungi");
      const r = await api(`/api/groups/${id}/add`, { method: "POST", body: from });
      toast(`${fmt(r.added)} aggiunti a ${r.group.name}`); clearSel(); renderSel();
    }) },
    ...(g ? [{ label: `➖  Togli ${these} da ${g.name}`, run: () => guard(async () => {
      if (!confirm(`Togliere ${what} dalla lista ${g.name}? Restano nel database.`)) return;
      const r = await api(`/api/groups/${g.id}/remove`, { method: "POST", body: { ...from, from_group_id: g.id } });
      toast(`${fmt(r.removed)} tolti`); clearSel(); views.contacts();
    }) }] : []),
    { label: `✅  Verifica ${these}`, run: () => verifyDialog(scope) },
    { label: `📤  Esporta ${these} (CSV)`, run: () => (location.href = exportUrl) },
    { label: `✏️  Cambia un campo ${picked ? "sui selezionati" : "su questi contatti"}`, run: () => bulkDialog(scope, what, !picked) },
    { label: `🗑  Elimina ${these}`, danger: true, run: () => bulkDelete(scope, n) },
  ];
}
const cap = (t) => t.charAt(0).toUpperCase() + t.slice(1);
const selWord = (n) => `${fmt(n)} selezionat${n === 1 ? "o" : "i"}`;
// the bar shown while some contacts are selected; the selection stays when changing page
function renderSel() {
  const bar = $("#csel"); if (!bar) return;
  $$("#clist [data-pick]").forEach((el) => { el.checked = isSel(+el.dataset.pick); el.closest(".item").classList.toggle("on", el.checked); });
  const n = selCount();
  bar.hidden = !n;
  if (!n) return;
  const pageDone = cs.items.length && cs.items.every((c) => isSel(c.id));
  const everyone = n >= cs.total;
  bar.innerHTML = `<b>${everyone && cs.total > 1 ? `Tutti i ${fmt(n)} selezionati` : selWord(n)}</b><span class="spacer"></span>
    ${pageDone ? "" : `<button class="small" id="spage">Tutta la pagina (${fmt(cs.items.length)})</button>`}
    ${everyone ? "" : `<button class="small" id="sall">Seleziona tutti (${fmt(cs.total)})</button>`}
    <button class="small" id="snone">Deseleziona</button><button class="small primary" id="sact">Azioni…</button>`;
  if ($("#spage")) $("#spage").onclick = () => { cs.items.forEach((c) => setSel(c.id, true)); renderSel(); };
  if ($("#sall")) $("#sall").onclick = () => { selectAll(); renderSel(); };
  $("#snone").onclick = () => { clearSel(); renderSel(); };
  $("#sact").onclick = () => sheet(selWord(n), contactActions(true));
}
// page numbers and rows per page
function renderPager() {
  const el = $("#cpager"); if (!el) return;
  const pages = Math.max(1, Math.ceil(cs.total / cs.perPage));
  const first = cs.total ? (cs.page - 1) * cs.perPage + 1 : 0;
  const last = Math.min(cs.total, cs.page * cs.perPage);
  el.innerHTML = `<div class="row">
      <button class="icon" id="pfirst" title="Prima pagina" ${cs.page <= 1 ? "disabled" : ""}>«</button>
      <button class="icon" id="pprev" title="Pagina precedente" ${cs.page <= 1 ? "disabled" : ""}>‹</button>
      <span class="small">Pagina <input id="ppage" type="number" min="1" max="${pages}" value="${cs.page}" aria-label="Pagina"> di ${fmt(pages)}</span>
      <button class="icon" id="pnext" title="Pagina successiva" ${cs.page >= pages ? "disabled" : ""}>›</button>
      <button class="icon" id="plast" title="Ultima pagina" ${cs.page >= pages ? "disabled" : ""}>»</button>
    </div>
    <div class="row small muted"><span>${fmt(first)}–${fmt(last)} di ${fmt(cs.total)}</span><span class="spacer"></span>
      <label for="pper">Righe per pagina</label><select id="pper">${PER_PAGE.map((n) => `<option ${n === cs.perPage ? "selected" : ""}>${n}</option>`).join("")}</select></div>`;
  const goPage = (n) => { n = Math.min(pages, Math.max(1, n | 0)); if (n === cs.page) return renderPager(); cs.page = n; loadContacts(); $("#clist").scrollIntoView({ block: "nearest" }); };
  $("#pfirst").onclick = () => goPage(1);
  $("#pprev").onclick = () => goPage(cs.page - 1);
  $("#pnext").onclick = () => goPage(cs.page + 1);
  $("#plast").onclick = () => goPage(pages);
  $("#ppage").onchange = (e) => goPage(+e.target.value);
  $("#pper").onchange = (e) => { cs.perPage = +e.target.value; localStorage.setItem("perPage", cs.perPage); cs.page = 1; loadContacts(); };
}
const loadContacts = latest(async (current) => {
  if (!$("#clist")) return; // a contact opened from another page (e.g. Analisi)
  const p = new URLSearchParams({ rules: JSON.stringify(cs.rules), q: cs.q, page: cs.page, per_page: cs.perPage, group_id: cs.group, sort: cs.sort, desc: cs.desc });
  let d;
  try { d = await api("/api/contacts?" + p); } catch (e) { if (current() && !(e instanceof Stale)) $("#ctotal").innerHTML = `<span class="err">${esc(e.message)}</span>`; return; }
  if (!current()) return;
  cs.total = d.total;
  // the page may no longer exist (contacts deleted, fewer rows per page): go to the last one
  const pages = Math.max(1, Math.ceil(d.total / cs.perPage));
  if (cs.page > pages) { cs.page = pages; return loadContacts(); }
  cs.items = d.contacts;
  $("#ctotal").textContent = `${fmt(d.total)} contatti`;
  const g = grp(cs.group);
  const extra = [...new Set(ruleFields(cs.rules))].filter((k) => !["EMAIL", "STATUS"].includes(k));
  const cols = extra.length ? extra : g && g.fields.length ? g.fields.slice(0, 4) : null;
  const line = (c) => {
    const keys = cols || META.fields.map((f) => f.key).filter((k) => !["EMAIL", "STATUS"].includes(k) && c.fields[k]).slice(0, 3);
    return keys.map((k) => esc(c.fields[k] || "—")).join(" · ");
  };
  $("#clist").innerHTML = cs.items.map((c) => `<div class="item" data-id="${c.id}"><input type="checkbox" class="pick" data-pick="${c.id}" title="Seleziona" aria-label="Seleziona ${esc(c.email)}"><div class="main"><div class="t">${esc(c.email)}</div><div class="s">${line(c)}</div></div>${c.status !== "confirmed" || cs.sort === "status" ? pill(c.status) : ""}</div>`).join("")
    || '<div class="empty">Nessun contatto. Usa ⋯ → Importa CSV.</div>';
  $$("#clist .item").forEach((el) => (el.onclick = (e) => {
    if (e.target.matches("[data-pick]")) return;
    // while selecting, a tap on a row picks it too
    if (selCount()) { const id = +el.dataset.id; setSel(id, !isSel(id)); return renderSel(); }
    editContact(+el.dataset.id);
  }));
  $$("#clist [data-pick]").forEach((el) => (el.onchange = () => { setSel(+el.dataset.pick, el.checked); renderSel(); }));
  renderSel();
  renderPager();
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
    ${id ? '<div id="cact"></div>' : ""}
    ${footer("Salva", id ? '<button class="danger" id="del">Elimina</button><button id="vfy">✅ Verifica</button>' : "")}`);
  if (id) $("#vfy", box).onclick = () => guard(async () => {
    const svc = (await api("/api/verify")).services.find((x) => x.key);
    if (!svc) return toast("Inserisci prima una chiave API in Impostazioni → Verifica", true);
    $("#vfy", box).disabled = true; $("#vfy", box).textContent = "…";
    try { const r = await api(`/api/contacts/${id}/verify`, { method: "POST", body: { service: svc.type } }); toast(`${c.email}: ${r.verdict} (${r.detail})${r.excluded ? " → spostato nella lista di esclusione" : ""}`); closeModal(); await Promise.all([loadMeta(), loadGroups()]); loadContacts(false); if (!r.excluded) editContact(id); }
    finally { if ($("#vfy", box)) { $("#vfy", box).disabled = false; $("#vfy", box).textContent = "✅ Verifica"; } }
  });
  if ($("#moreb", box)) $("#moreb", box).onclick = (e) => { $("#moref", box).hidden = false; e.target.remove(); };
  if (id) contactActivity(id, box);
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
  const box = modal(`<h2>Importa o aggiorna contatti</h2>
    <p class="muted small">File CSV (anche .csv.gz) con una colonna EMAIL: i contatti si riconoscono dall'email. Ogni colonna diventa un campo. Chi si è disiscritto resta disiscritto.</p>
    <input type="file" id="file" accept=".csv,.gz,.txt,text/csv" class="full">
    <label class="f">Cosa fare</label><select id="imode" class="full">
      <option value="upsert">Aggiungi i nuovi e aggiorna chi c'è già</option>
      <option value="update">Aggiorna solo chi c'è già (non aggiunge nessuno)</option>
      <option value="add">Aggiungi solo i nuovi (non tocca chi c'è già)</option></select>
    <label class="f">Nella lista</label><select id="ilist" class="full">${listOptions(gid, "Nessuna lista")}<option value="new">＋ Nuova lista…</option></select>
    <input id="iname" class="full" placeholder="Nome della nuova lista" style="margin-top:8px" hidden>
    <div class="checks" style="margin-top:8px">
      <label><input type="checkbox" id="iclear"> Le celle vuote cancellano il valore che c'è <span class="small muted">(di solito una cella vuota lascia il valore com'è)</span></label>
      <label id="isyncl"><input type="checkbox" id="isync"> Togli dalla lista chi non è nel file <span class="small muted">(restano nel database)</span></label>
    </div>
    <div id="iover"></div>
    <div id="res" style="margin-top:10px"></div>
    <div class="actions"><span class="spacer"></span><button onclick="closeModal()">Annulla</button><button id="iprev">Anteprima</button><button class="primary" id="ok">Importa</button></div>`);
  // contacts of the file already in other lists: keep them in both, move them here, or leave them where they are
  const ov = { choice: "keep", lists: [], off: new Set(), n: 0, key: "" };
  const targeted = () => $("#ilist", box).value === "new" || +$("#ilist", box).value > 0;
  const fileKey = () => { const f = $("#file", box).files[0]; return f && [f.name, f.size, f.lastModified, $("#ilist", box).value, $("#iname", box).value.trim(), $("#imode", box).value].join("|"); };
  const OV = { keep: ["Tienili in entrambe", "Restano nelle liste dove sono ed entrano anche in questa."],
    move: ["Spostali qui", "Entrano in questa lista ed escono dalle altre."],
    skip: ["Lasciali dove sono", "Restano nelle loro liste e non entrano in questa. Gli altri contatti del file entrano normalmente."] };
  const drawOver = () => {
    const el = $("#iover", box);
    if (!ov.n || !targeted()) return (el.innerHTML = "");
    const many = ov.lists.length > 1;
    el.innerHTML = `<div class="overlap"><p><b>${fmt(ov.n)} ${ov.n === 1 ? "contatto" : "contatti"}</b> del file ${ov.n === 1 ? "è" : "sono"} già in ${many ? "altre liste" : "un'altra lista"}: ${ov.lists.map((l) => `${esc(l.name)} <span class="muted">(${fmt(l.count)})</span>`).join(", ")}</p>
      <div class="seg">${Object.entries(OV).map(([k, [l]]) => `<button data-o="${k}" class="${k === ov.choice ? "on" : ""}">${l}</button>`).join("")}</div>
      ${ov.choice === "move" && many ? `<div class="from small">Toglili da ${ov.lists.map((l) => `<label><input type="checkbox" data-from="${l.id}" ${ov.off.has(l.id) ? "" : "checked"}> ${esc(l.name)}</label>`).join("")}</div>` : ""}
      <p class="small muted">${OV[ov.choice][1]}</p></div>`;
    $$("[data-o]", el).forEach((b) => (b.onclick = () => { ov.choice = b.dataset.o; drawOver(); run(true); }));
    $$("[data-from]", el).forEach((c) => (c.onchange = () => { c.checked ? ov.off.delete(+c.dataset.from) : ov.off.add(+c.dataset.from); run(true); }));
  };
  const syncVis = () => ($("#isyncl", box).hidden = !(+$("#ilist", box).value) && $("#ilist", box).value !== "new");
  $("#ilist", box).onchange = (e) => { $("#iname", box).hidden = e.target.value !== "new"; syncVis(); ov.n = 0; drawOver(); };
  $("#file", box).onchange = () => { ov.n = 0; drawOver(); $("#res", box).innerHTML = ""; };
  syncVis();
  const overParams = (q) => {
    if (!ov.n || !targeted()) return;
    const from = ov.lists.map((l) => l.id).filter((id) => !ov.off.has(id));
    if (ov.choice === "move" && !from.length) return;  // nothing ticked: nobody leaves a list
    q.set("overlap", ov.choice);
    if (ov.choice === "move" && ov.off.size) q.set("move_from", from.join(","));
  };
  const params = (dry) => {
    const v = $("#ilist", box).value, name = $("#iname", box).value.trim();
    if (v === "new" && !name) throw new Error("Scrivi il nome della lista");
    const q = new URLSearchParams({ mode: $("#imode", box).value, empty_clears: $("#iclear", box).checked, sync_group: $("#isync", box).checked && !$("#isyncl", box).hidden, dry_run: dry });
    if (v === "new") q.set("group_name", name); else if (+v) q.set("group_id", +v);
    overParams(q);
    return q;
  };
  const report = (r) => {
    const n = (v, l) => (v ? `<div><b>${fmt(v)}</b><span>${l}</span></div>` : "");
    const ch = Object.entries(r.field_changes);
    return `${r.dry_run ? '<p class="small"><b>Anteprima</b>: non è stato scritto niente.</p>' : '<p class="ok">Fatto.</p>'}
      <div class="stats">${n(r.created, "nuovi")}${n(r.updated, "aggiornati")}${n(r.unchanged, "già uguali")}${n(r.not_found, "non nel database")}${n(r.skipped, "già presenti, saltati")}${n(r.added_to_list, "entrano nella lista")}${n(r.removed_from_list, "escono dalla lista")}${n(r.moved, "escono dalle altre liste")}${n(r.kept_out, "restano nelle loro liste")}${n(r.invalid, "email non valide")}${n(r.excluded, "in esclusione")}</div>
      ${r.duplicates_in_file ? `<p class="small">${fmt(r.duplicates_in_file)} email ripetute nel file: vale l'ultima riga.</p>` : ""}
      ${r.created_fields.length ? `<p class="small">Campi nuovi: ${r.created_fields.map(esc).join(", ")}</p>` : ""}
      ${ch.length ? `<p class="small">Campi che cambiano: ${ch.map(([k, v]) => `${esc(fieldLabel(k))} (${fmt(v)})`).join(", ")}</p>
        <details class="small"><summary>Esempi di modifiche</summary><table class="diff">${r.samples.map((x) => `<tr><td>${esc(x.email)}</td><td>${esc(fieldLabel(x.field))}</td><td class="old">${esc(x.old) || "<i>vuoto</i>"}</td><td>→ ${esc(x.new) || "<i>vuoto</i>"}</td></tr>`).join("")}</table></details>` : ""}
      ${r.errors.length ? `<p class="small err">${r.errors.map(esc).join("<br>")}</p>` : ""}`;
  };
  const run = (dry) => guard(async () => {
    const f = $("#file", box).files[0]; if (!f) return toast("Scegli un file", true);
    // before writing, check the file once: if some contacts are in other lists, the user chooses first
    if (!dry && targeted() && ov.key !== fileKey()) {
      await run(true);
      if (ov.n) return toast("Alcuni contatti sono già in altre liste: scegli cosa farne, poi premi Importa");
    }
    const q = params(dry);
    $("#ok", box).disabled = $("#iprev", box).disabled = true; $("#res", box).textContent = dry ? "Controllo il file…" : "Importazione in corso…";
    try {
      const r = await api("/api/contacts/import?" + q, { method: "POST", body: f, raw: true });
      $("#res", box).innerHTML = report(r);
      if (dry) {
        const k = fileKey();
        if (ov.key !== k) ov.off.clear();
        Object.assign(ov, { key: k, n: r.overlap || 0, lists: r.other_lists || [] });
        drawOver();
      }
      if (!dry) { $("#iover", box).innerHTML = ""; $("#iprev", box).hidden = true; $("#ok", box).textContent = "Chiudi"; $("#ok", box).onclick = () => { closeModal(); after(); }; await Promise.all([loadMeta(), loadGroups()]); }
    } catch (e) { $("#res", box).textContent = ""; throw e; }
    finally { $("#ok", box).disabled = $("#iprev", box).disabled = false; }
  });
  $("#iprev", box).onclick = () => run(true);
  $("#ok", box).onclick = () => run(false);
}
// duplicates: the same person saved more than once (address written differently, or same phone/name…)
function dupDialog(gid = 0, after = () => views.contacts()) {
  const keys = (listKeys(gid) || META.fields.map((f) => f.key)).filter((k) => !["EMAIL", "STATUS"].includes(k));
  const box = modal(`<h2>Trova duplicati</h2>
    <p class="muted small">${gid ? `Nella lista <b>${esc(grp(gid).name)}</b>.` : "In tutti i contatti."} Due contatti sono la stessa persona se coincidono in tutto ciò che scegli (maiuscole, spazi e punteggiatura non contano; i valori vuoti non contano mai).</p>
    <div class="checks"><label><input type="checkbox" data-by="EMAIL" checked> Stesso indirizzo scritto in modo diverso <span class="small muted">(Mario.Rossi@gmail.com = mariorossi+news@gmail.com)</span></label>
    ${keys.map((k) => `<label><input type="checkbox" data-by="${esc(k)}"> ${esc(fieldLabel(k))}</label>`).join("")}</div>
    <label class="f">Quale tenere</label><select id="dkeep" class="full"><option value="complete">Il più completo (più campi compilati)</option><option value="oldest">Il più vecchio</option><option value="newest">Il più recente</option></select>
    <p class="small muted">Unendo: i campi vuoti si riempiono dagli altri, le liste si sommano, lo storico delle email passa al contatto tenuto, e vince lo stato più restrittivo (se uno è disiscritto, resta disiscritto).</p>
    <div id="dres"></div>
    <div class="actions"><span class="spacer"></span><button onclick="closeModal()">Chiudi</button><button class="primary" id="dfind">Cerca</button></div>`);
  const body = () => ({ by: $$("[data-by]", box).filter((x) => x.checked).map((x) => x.dataset.by), group_id: gid || null, keep: $("#dkeep", box).value });
  const find = () => guard(async () => {
    const b = body(); if (!b.by.length) return toast("Scegli almeno un criterio", true);
    const r = await api("/api/contacts/duplicates", { method: "POST", body: b });
    if (!r.total_groups) { $("#dres", box).innerHTML = '<p class="ok">Nessun duplicato trovato.</p>'; return; }
    $("#dres", box).innerHTML = `<p><b>${fmt(r.total_groups)}</b> gruppi, <b>${fmt(r.extra_contacts)}</b> contatti in più da unire.</p>
      <div class="dups">${r.groups.map((g, i) => `<div class="dup"><div class="small muted">${esc(g.key)}</div>${g.contacts.map((c) => `<label class="row small"><input type="radio" name="k${i}" value="${c.id}" ${c.id === g.keep ? "checked" : ""}> <span class="grow">${esc(c.email)} ${c.status !== "confirmed" ? pill(c.status) : ""}</span><span class="muted">${fmt(c.filled)} campi · ${esc(c.created_at.slice(0, 10))}</span></label>`).join("")}
        <button class="small" data-g="${i}">Unisci solo questo</button></div>`).join("")}</div>
      ${r.total_groups > r.groups.length ? `<p class="small muted">Mostrati i primi ${fmt(r.groups.length)}.</p>` : ""}
      <div class="actions"><button class="danger" id="dall">Unisci tutti (${fmt(r.total_groups)} gruppi)</button></div>`;
    $$("[data-g]", box).forEach((btn) => (btn.onclick = () => guard(async () => {
      const g = r.groups[+btn.dataset.g], keep = +$(`input[name=k${btn.dataset.g}]:checked`, box).value;
      await api("/api/contacts/merge", { method: "POST", body: { keep, others: g.contacts.map((c) => c.id).filter((id) => id !== keep) } });
      toast("Uniti"); await loadMeta(); find();
    })));
    $("#dall", box).onclick = () => guard(async () => {
      const c = prompt(`Unire ${fmt(r.extra_contacts)} contatti nei rispettivi ${fmt(r.total_groups)} contatti da tenere? Non si può annullare. Scrivi UNISCI per confermare`);
      if (c !== "UNISCI") return;
      const out = await api("/api/contacts/duplicates", { method: "POST", body: { ...body(), merge: true, confirm: c } });
      closeModal(); toast(`${fmt(out.merged)} duplicati uniti`); await Promise.all([loadMeta(), loadGroups()]); after();
    });
  });
  $("#dfind", box).onclick = find;
}
function bulkDialog(scope, what, everyShown = false) {
  const box = modal(`<h2>Cambia un campo</h2><p class="muted small">${esc(cap(what.replace(/^i /, "sui ").replace(/^il /, "sul ")))}${everyShown ? " (lista, filtro e ricerca attuali, tutte le pagine)" : ""}.</p>
    <label class="f">Campo</label><select id="bf" class="full">${fieldOptions("", ["EMAIL"], listKeys(cs.group))}</select>
    <label class="f">Nuovo valore</label><input id="bv" class="full">${footer("Applica")}`);
  $("#ok", box).onclick = () => guard(async () => {
    const r = await api("/api/contacts/bulk_set", { method: "POST", body: { ...scope, field: $("#bf", box).value, value: $("#bv", box).value } });
    closeModal(); toast(`${fmt(r.updated)} contatti aggiornati`); await loadMeta(); clearSel(); loadContacts();
  });
}
function bulkDelete(scope, n) {
  guard(async () => {
    const c = prompt(`Eliminare ${fmt(n)} contatt${n === 1 ? "o" : "i"} dal database (da tutte le liste)? Scrivi ELIMINA per confermare`); if (c !== "ELIMINA") return;
    const r = await api("/api/contacts/bulk_delete", { method: "POST", body: { ...scope, confirm: c } });
    toast(`${fmt(r.deleted)} contatti eliminati`); await loadMeta(); clearSel(); loadContacts();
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
    { label: "📥  Importa o aggiorna da CSV", run: () => importDialog(g.id, () => views.list(g.id)) },
    { label: "🧹  Trova duplicati in questa lista", run: () => dupDialog(g.id, () => views.list(g.id)) },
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
  $("#main").innerHTML = `<div class="head"><h1>Campagne</h1><button id="ctpl" title="I tuoi template">📑 Template</button><button class="primary icon" id="cnew">+</button></div>
    <div class="list">${camps.map((c) => `<div class="item" data-id="${c.id}"><div class="main"><div class="t">${esc(c.name)}</div><div class="s">${c.status === "draft" ? `${fmt(c.audience)} destinatari${c.targets.length ? "" : " · scegli a chi"}` : `${fmt(c.stats.sent)} inviate su ${fmt(c.stats.total)}`}</div></div>${pill(c.status)}</div>`).join("")
      || '<div class="empty">Nessuna campagna. Prima aggiungi un fornitore in Impostazioni.</div>'}</div>`;
  $("#cnew").onclick = () => guard(async () => { const c = await api("/api/campaigns", { method: "POST", body: { name: "Nuova campagna", targets: [] } }); openCampaign(c.id); });
  $("#ctpl").onclick = () => go("templates");
  $$(".item").forEach((el) => (el.onclick = () => openCampaign(+el.dataset.id)));
};
// ---------------------------------------------------------------- text editor (visual / HTML)
// One editor for campaigns, templates and footers. "Visuale" edits the email like a document
// (the toolbar works as in a word processor); "HTML" shows the code, and the same toolbar writes the tags.
const isHtml = (s) => /<[a-z][\s\S]*>/i.test(s || "");
// only &, <, > are escaped so that quotes inside merge tags ({{FNAME|L'amico}}) survive
const textToHtml = (t) => t.split(/\n{2,}/).map((p) => `<p>${p.replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;").replace(/\n/g, "<br>")}</p>`).join("\n");
const ico = (d) => `<svg viewBox="0 0 20 20" width="18" height="18" aria-hidden="true"><path d="${d}" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round"/></svg>`;
const RTE_TOOLS = [
  ["bold", "<b>B</b>", "Grassetto (Ctrl+B)"], ["italic", "<i>I</i>", "Corsivo (Ctrl+I)"], ["underline", "<u>U</u>", "Sottolineato (Ctrl+U)"], ["strikeThrough", "<s>S</s>", "Barrato"],
  ["|"], ["color"], ["|"],
  ["insertUnorderedList", ico("M8 5h9M8 10h9M8 15h9M3.5 5h.01M3.5 10h.01M3.5 15h.01"), "Elenco puntato"],
  ["insertOrderedList", ico("M8 5h9M8 10h9M8 15h9M3 4l1-1v4M3 13h2l-2 3h2"), "Elenco numerato"],
  ["|"],
  ["justifyLeft", ico("M3 5h14M3 10h9M3 15h12"), "Allinea a sinistra"], ["justifyCenter", ico("M3 5h14M5.5 10h9M4 15h12"), "Centra"], ["justifyRight", ico("M3 5h14M8 10h9M5 15h12"), "Allinea a destra"],
  ["|"],
  ["link", ico("M8.5 11.5a3 3 0 0 0 4.2 0l2.6-2.6a3 3 0 0 0-4.2-4.2l-1 1M11.5 8.5a3 3 0 0 0-4.2 0l-2.6 2.6a3 3 0 0 0 4.2 4.2l1-1"), "Link"],
  ["unlink", ico("M8.5 11.5l3-3M5 5l10 10"), "Togli il link"],
  ["button", "▭ Pulsante", "Pulsante (call to action)"], ["image", ico("M3 4h14v12H3zM3 13l4-4 4 4 2-2 4 4M13 7.5h.01"), "Immagine"], ["hr", "―", "Linea di separazione"],
  ["|"], ["removeFormat", ico("M4 4h10M9 4l-3 12M12 12l5 5M17 12l-5 5"), "Togli la formattazione"],
  ["undo", "↶", "Annulla (Ctrl+Z)"], ["redo", "↷", "Ripeti"],
];
const RTE_BLOCKS = [["p", "Paragrafo"], ["h1", "Titolo grande"], ["h2", "Titolo"], ["h3", "Sottotitolo"]];
// the merge-tag blocks and table tags in order: if the browser would move them (e.g. {{#if}} between table rows), the visual editor would break the email
const structure = (s) => ((s || "").match(/\{\{[^{}]*\}\}|<(table|tr|td|th)\b/gi) || []).map((x) => x.toLowerCase()).join("·");

function richEditor(host, value, { onChange = () => {}, onFocus = () => {}, rows = 14 } = {}) {
  let mode = localStorage.getItem("mailer.editor") === "html" ? "html" : "visual";
  let doctype = "", full = false, doc = null, saved = null, cur = value || "";
  host.innerHTML = `<div class="rte">
    <div class="rte-bar">
      <div class="seg rte-mode"><button type="button" data-m="visual">Visuale</button><button type="button" data-m="html">HTML</button></div>
      <select class="rte-block" title="Stile del paragrafo"><option value="">Stile…</option>${RTE_BLOCKS.map(([k, l]) => `<option value="${k}">${l}</option>`).join("")}</select>
      ${RTE_TOOLS.map(([k, label, title]) => k === "|" ? '<span class="rte-sep"></span>'
        : k === "color" ? `<label class="rte-color" title="Colore del testo"><span>A</span><input type="color" value="#6c3cf5"></label>`
        : `<button type="button" data-cmd="${k}" title="${esc(title)}" aria-label="${esc(title)}">${label}</button>`).join("")}
    </div>
    <iframe class="rte-visual" sandbox="allow-same-origin" title="Editor visuale"></iframe>
    <textarea class="rte-html" rows="${rows}" spellcheck="false"></textarea>
    <p class="small muted rte-note" hidden></p>
  </div>`;
  const frame = $(".rte-visual", host), ta = $(".rte-html", host), note = $(".rte-note", host);
  if (rows < 10) frame.style.height = "260px";
  ta.value = cur;
  const changed = () => { onChange(cur); };
  // ---- visual mode: the email in an iframe in design mode (no scripts run: sandbox without allow-scripts)
  const serialize = () => {
    if (!doc) return cur;
    if (full) return (doctype ? doctype + "\n" : "") + doc.documentElement.outerHTML.replace(/<style data-rte="">[\s\S]*?<\/style>/, "");
    const b = doc.body.innerHTML;
    return b === "<br>" ? "" : b;
  };
  const syncFromVisual = () => { cur = serialize(); ta.value = cur; changed(); };
  const loadVisual = () => new Promise((resolve) => {
    let src = cur;
    if (src.trim() && !isHtml(src)) src = textToHtml(src);
    full = /<html[\s>]|<body[\s>]/i.test(src);
    doctype = (src.match(/^\s*(<!doctype[^>]*>)/i) || ["", ""])[1];
    const helper = '<style data-rte="">html{min-height:100%}body{min-height:calc(100vh - 24px)}img{max-width:100%}</style>';
    frame.onload = () => {
      doc = frame.contentDocument;
      if (!doc) { resolve(false); return; }
      doc.designMode = "on";
      doc.addEventListener("input", syncFromVisual);
      doc.addEventListener("focus", onFocus, true);
      doc.addEventListener("mousedown", onFocus);
      doc.addEventListener("keydown", (e) => {
        if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "k") { e.preventDefault(); run("link"); }
      });
      // links must not navigate away while editing
      doc.addEventListener("click", (e) => { if (e.target.closest && e.target.closest("a")) e.preventDefault(); });
      resolve(true);
    };
    frame.srcdoc = full ? src.replace(/<\/head\s*>/i, helper + "</head>")
      : `<!doctype html><html><head><meta charset="utf-8"><style>body{font:16px/1.55 -apple-system,system-ui,sans-serif;color:#222;margin:14px;}</style>${helper}</head><body>${src}</body></html>`;
  });
  const setMode = async (m, quiet = false) => {
    if (m === "visual") {
      await loadVisual();
      // the browser would move merge tags or tables: keep the code untouched
      if (cur.trim() && structure(serialize()) !== structure(isHtml(cur) ? cur : textToHtml(cur))) {
        if (!quiet) toast("Questo HTML ha campi personalizzati o tabelle che l'editor visuale cambierebbe: modificalo in modalità HTML", true);
        note.textContent = "L'editor visuale non è disponibile per questo HTML (blocchi {{#if}} tra le righe di una tabella o codice non standard): usa la modalità HTML.";
        note.hidden = false; m = "html";
      } else note.hidden = true;
    }
    mode = m;
    if (!quiet) localStorage.setItem("mailer.editor", m);
    $$(".rte-mode button", host).forEach((b) => b.classList.toggle("on", b.dataset.m === m));
    frame.hidden = m !== "visual"; ta.hidden = m !== "html";
    $(".rte-bar", host).classList.toggle("code", m === "html");
  };
  $$(".rte-mode button", host).forEach((b) => (b.onclick = () => { if (b.dataset.m !== mode) setMode(b.dataset.m); }));
  ta.addEventListener("input", () => { cur = ta.value; changed(); });
  ta.addEventListener("focus", onFocus);
  // ---- the selection, kept while a dialog is open
  const remember = () => {
    if (mode === "visual" && doc) { const sel = doc.getSelection(); saved = sel && sel.rangeCount ? sel.getRangeAt(0).cloneRange() : null; }
    else saved = [ta.selectionStart, ta.selectionEnd];
  };
  const restore = () => {
    if (mode === "visual" && doc) {
      frame.contentWindow.focus();
      if (saved) { const sel = doc.getSelection(); sel.removeAllRanges(); sel.addRange(saved); }
    } else { ta.focus(); if (saved) ta.setSelectionRange(saved[0], saved[1]); }
  };
  const selectedText = () => (mode === "visual" && doc ? String(doc.getSelection() || "") : ta.value.slice(ta.selectionStart, ta.selectionEnd));
  // ---- HTML mode: the toolbar writes tags around the selection
  const replaceSel = (text, selectInner = null) => {
    ta.focus();
    const s = ta.selectionStart;
    // execCommand keeps Ctrl+Z working in the textarea; setRangeText when the browser refuses
    if (!document.execCommand("insertText", false, text)) ta.setRangeText(text, ta.selectionStart, ta.selectionEnd, "end");
    if (selectInner) ta.setSelectionRange(s + selectInner[0], s + selectInner[1]);
    cur = ta.value; changed();
  };
  // plain text (no tags) becomes paragraphs first, so its line breaks survive the first tag
  const ensureHtml = () => {
    if (!ta.value.trim() || isHtml(ta.value)) return;
    const s = ta.selectionStart, e = ta.selectionEnd, v = ta.value;
    const marked = textToHtml(v.slice(0, s) + "\u0001" + v.slice(s, e) + "\u0002" + v.slice(e));
    const a = marked.indexOf("\u0001"), b = marked.indexOf("\u0002") - 1;
    ta.value = marked.replace("\u0001", "").replace("\u0002", "");
    ta.setSelectionRange(a, b);
  };
  const wrap = (open, close, placeholder = "testo") => {
    ensureHtml();
    const sel = ta.value.slice(ta.selectionStart, ta.selectionEnd) || placeholder;
    replaceSel(open + sel + close, [open.length, open.length + sel.length]);
  };
  const stripTags = (s, only = null) => s.replace(only ? new RegExp(`</?(${only})\\b[^>]*>`, "gi") : /<\/?(?!br\b)[a-z][^>]*>/gi, "");
  const codeCmd = {
    bold: () => wrap("<strong>", "</strong>"), italic: () => wrap("<em>", "</em>"), underline: () => wrap("<u>", "</u>"), strikeThrough: () => wrap("<s>", "</s>"),
    insertUnorderedList: () => { ensureHtml(); const items = (selectedText() || "voce").split(/\n|<br\s*\/?>/).filter((l) => l.trim()); replaceSel(`<ul>\n${items.map((l) => `  <li>${l.trim()}</li>`).join("\n")}\n</ul>`); },
    insertOrderedList: () => { ensureHtml(); const items = (selectedText() || "voce").split(/\n|<br\s*\/?>/).filter((l) => l.trim()); replaceSel(`<ol>\n${items.map((l) => `  <li>${l.trim()}</li>`).join("\n")}\n</ol>`); },
    justifyLeft: () => wrap('<p style="text-align:left">', "</p>"), justifyCenter: () => wrap('<p style="text-align:center">', "</p>"), justifyRight: () => wrap('<p style="text-align:right">', "</p>"),
    unlink: () => replaceSel(stripTags(selectedText(), "a")), removeFormat: () => replaceSel(stripTags(selectedText())),
    hr: () => { ensureHtml(); replaceSel('\n<hr style="border:0;border-top:1px solid #dddddd;margin:24px 0">\n'); },
    undo: () => { ta.focus(); document.execCommand("undo"); cur = ta.value; changed(); }, redo: () => { ta.focus(); document.execCommand("redo"); cur = ta.value; changed(); },
  };
  // ---- one command, in either mode
  const insertHtml = (html) => {
    restore();
    if (mode === "visual") {
      // a Range, not execCommand("insertHTML"): the browser would rewrite the styles of buttons and images
      const sel = doc.getSelection();
      let r = sel.rangeCount ? sel.getRangeAt(0) : null;
      if (!r || !doc.body.contains(r.commonAncestorContainer)) { r = doc.createRange(); r.selectNodeContents(doc.body); r.collapse(false); }
      r.deleteContents();
      const tpl = doc.createElement("template"); tpl.innerHTML = html;
      const last = tpl.content.lastChild, frag = tpl.content;
      // block content (a table) must not end up inside a paragraph
      const block = frag.querySelector && frag.querySelector("table,hr,p,div");
      const host = r.startContainer.nodeType === 1 ? r.startContainer : r.startContainer.parentElement;
      const para = block && host && host.closest && host.closest("p,h1,h2,h3");
      if (para && doc.body.contains(para)) { para.after(frag); } else r.insertNode(frag);
      if (last) { const after = doc.createRange(); after.setStartAfter(last); after.collapse(true); sel.removeAllRanges(); sel.addRange(after); }
      syncFromVisual();
    }
    else { ensureHtml(); replaceSel(html); }
  };
  const run = (cmd, arg) => {
    if (cmd === "link") return linkDialog();
    if (cmd === "button") return buttonDialog();
    if (cmd === "image") return imageDialog();
    if (mode === "html") {
      if (cmd === "block") return wrap(`<${arg}>`, `</${arg}>`);
      if (cmd === "color") return wrap(`<span style="color:${arg}">`, "</span>");
      return codeCmd[cmd] && codeCmd[cmd]();
    }
    if (!doc) return;
    frame.contentWindow.focus();
    if (cmd === "block") doc.execCommand("formatBlock", false, `<${arg}>`);
    else if (cmd === "color") { doc.execCommand("styleWithCSS", false, true); doc.execCommand("foreColor", false, arg); doc.execCommand("styleWithCSS", false, false); }
    else if (cmd === "hr") return insertHtml('<hr style="border:0;border-top:1px solid #dddddd;margin:24px 0">');
    else if (cmd === "removeFormat") { doc.execCommand("removeFormat"); doc.execCommand("formatBlock", false, "<p>"); }
    else doc.execCommand(cmd);
    syncFromVisual();
  };
  // ---- dialogs (they use the app's modal: the editor itself is never inside one)
  const tagOptions = `<option value="">o un link speciale…</option><option value="{{UNSUBSCRIBE_URL}}">Link di disiscrizione</option>`;
  function linkDialog() {
    remember();
    const a = mode === "visual" && saved ? (saved.startContainer.parentElement || saved.startContainer).closest?.("a") : null;
    const text = selectedText();
    const box = modal(`<h2>Link</h2><label class="f">Indirizzo</label><input id="lurl" class="full" value="${esc(a ? a.getAttribute("href") : "https://")}" placeholder="https://…">
      <select id="ltag" class="full" style="margin-top:8px">${tagOptions}</select>
      ${text ? "" : `<label class="f">Testo del link</label><input id="ltext" class="full" placeholder="es. Scopri di più">`}
      <label class="checks"><input type="checkbox" id="lnew" checked> Apri in una nuova scheda</label>${footer("Inserisci")}`);
    $("#ltag", box).onchange = (e) => { if (e.target.value) $("#lurl", box).value = e.target.value; };
    $("#lurl", box).select();
    $("#ok", box).onclick = () => {
      const url = $("#lurl", box).value.trim();
      if (!url || url === "https://") return toast("Scrivi l'indirizzo del link", true);
      const target = $("#lnew", box).checked ? ' target="_blank"' : "";
      const typed = ($("#ltext", box)?.value || "").trim() || url;
      closeModal();
      if (mode === "visual") {
        restore();
        if (text || a) {
          if (a) { a.setAttribute("href", url); target ? a.setAttribute("target", "_blank") : a.removeAttribute("target"); }
          else { doc.execCommand("createLink", false, url); if (target) doc.getSelection().anchorNode?.parentElement?.closest("a")?.setAttribute("target", "_blank"); }
          syncFromVisual();
        } else insertHtml(`<a href="${esc(url)}"${target}>${esc(typed)}</a>`);
      } else {
        restore(); ensureHtml();
        const inner = text || esc(typed);
        replaceSel(`<a href="${esc(url)}"${target}>${inner}</a>`);
      }
    };
  }
  function buttonDialog() {
    remember();
    const text = selectedText().trim();
    const box = modal(`<h2>Pulsante</h2><label class="f">Testo</label><input id="btext" class="full" value="${esc(text || "Scopri di più")}">
      <label class="f">Link</label><input id="burl" class="full" value="https://" placeholder="https://…"><select id="btag" class="full" style="margin-top:8px">${tagOptions}</select>
      <div class="row" style="margin-top:4px"><div class="grow"><label class="f">Colore</label><input id="bcol" type="color" value="#6c3cf5" style="width:100%;height:44px;padding:4px"></div>
        <div class="grow"><label class="f">Posizione</label><select id="balign" class="full"><option value="center">Al centro</option><option value="left">A sinistra</option><option value="right">A destra</option></select></div></div>
      ${footer("Inserisci")}`);
    $("#btag", box).onchange = (e) => { if (e.target.value) $("#burl", box).value = e.target.value; };
    $("#ok", box).onclick = () => {
      const url = $("#burl", box).value.trim(), label = $("#btext", box).value.trim(), col = $("#bcol", box).value, al = $("#balign", box).value;
      if (!url || url === "https://" || !label) return toast("Scrivi il testo e il link del pulsante", true);
      closeModal();
      const margin = al === "center" ? "16px auto" : al === "right" ? "16px 0 16px auto" : "16px 0";
      // a table: the only kind of button that looks the same in Outlook, Gmail and Apple Mail
      insertHtml(`<table role="presentation" border="0" cellspacing="0" cellpadding="0" style="margin:${margin}"><tr><td style="border-radius:8px;background:${col}" bgcolor="${col}">`
        + `<a href="${esc(url)}" target="_blank" style="display:inline-block;padding:13px 26px;font-family:Arial,sans-serif;font-size:16px;font-weight:bold;color:#ffffff;text-decoration:none;border-radius:8px">${esc(label)}</a></td></tr></table>${mode === "visual" ? "<p><br></p>" : ""}`);
    };
  }
  function imageDialog() {
    remember();
    const box = modal(`<h2>Immagine</h2><label class="f">Carica un file</label><input id="ifile" type="file" class="full" accept="image/*">
      <label class="f">oppure indirizzo dell'immagine</label><input id="iurl" class="full" placeholder="https://…/foto.jpg">
      <label class="f">Descrizione (testo alternativo)</label><input id="ialt" class="full" placeholder="es. Il nuovo prodotto">
      <div class="row"><div class="grow"><label class="f">Larghezza (px, vuoto = intera)</label><input id="iw" class="full" type="number" min="10" max="1200" placeholder="600"></div>
        <div class="grow"><label class="f">Link (facoltativo)</label><input id="ilink" class="full" placeholder="https://…"></div></div>
      <p class="small muted">Le immagini caricate si vedono nelle email solo se l'app è raggiungibile da internet (indirizzo pubblico in Impostazioni → Generale).</p>${footer("Inserisci")}`);
    $("#ok", box).onclick = () => guard(async () => {
      let url = $("#iurl", box).value.trim();
      const file = $("#ifile", box).files[0];
      if (file) { $("#ok", box).disabled = true; url = (await api(`/api/images?filename=${encodeURIComponent(file.name)}`, { method: "POST", raw: true, body: file })).url; }
      if (!url) throw new Error("Scegli un file o scrivi l'indirizzo dell'immagine");
      const w = parseInt($("#iw", box).value, 10), link = $("#ilink", box).value.trim(), alt = $("#ialt", box).value;
      closeModal();
      let img = `<img src="${esc(url)}" alt="${esc(alt)}"${w ? ` width="${w}"` : ""} style="display:block;max-width:100%;height:auto;border:0${w ? `;width:${w}px` : ""}">`;
      if (link) img = `<a href="${esc(link)}" target="_blank">${img}</a>`;
      insertHtml(img);
    });
  }
  // ---- toolbar: mousedown must not take the focus (and the selection) away from the text
  $$(".rte-bar button[data-cmd]", host).forEach((b) => { b.onmousedown = (e) => e.preventDefault(); b.onclick = () => run(b.dataset.cmd); });
  $(".rte-block", host).onchange = (e) => { const v = e.target.value; e.target.value = ""; if (v) { restore(); run("block", v); } };
  $(".rte-block", host).onmousedown = () => remember();
  const color = $(".rte-color input", host);
  color.onmousedown = () => remember();
  color.onchange = () => { restore(); $(".rte-color span", host).style.color = color.value; run("color", color.value); };
  setMode(mode, true);
  return {
    get: () => cur,
    set: (v) => { cur = v || ""; ta.value = cur; if (mode === "visual") setMode("visual", true); },
    // inserts plain text (a merge tag) where the cursor is
    insert: (t) => {
      if (mode === "visual" && doc) { frame.contentWindow.focus(); doc.execCommand("insertText", false, t); syncFromVisual(); }
      else replaceSel(t);
    },
    get mode() { return mode; },
  };
}

// ---------------------------------------------------------------- templates
// the unique id of a campaign or template, with a button to copy it
const uidField = (id, value, help) => `<label class="f" for="${id}">ID univoco</label><div class="row"><input id="${id}" class="grow mono" value="${esc(value || "")}" placeholder="es. newsletter-maggio" autocapitalize="off" spellcheck="false">`
  + `<button type="button" class="small" onclick="navigator.clipboard?.writeText(document.getElementById('${id}').value).then(() => toast('ID copiato'))" title="Copia l'ID">Copia</button></div><p class="small muted" style="margin:4px 2px 0">${esc(help)}</p>`;
const dateIt = (iso) => (iso ? new Date(iso.replace(" ", "T")).toLocaleDateString("it-IT", { day: "numeric", month: "short", year: "numeric" }) : "");
views.templates = async () => {
  const list = await api("/api/templates");
  $("#main").innerHTML = `<div class="head"><button class="icon" id="tback" title="Campagne">‹</button><h1 class="grow">Template</h1><button class="primary icon" id="tnew" title="Importa un template">+</button></div>
    <p class="small muted" style="margin:0 2px 10px">Messaggi pronti da usare nelle campagne. Importali incollando l'HTML, da un file .html, da uno ZIP con le immagini o da un indirizzo web.</p>
    <div class="list">${list.map((t) => `<div class="item" data-id="${t.id}"><div class="main"><div class="t">${esc(t.name)}</div><div class="s">${esc(t.subject || "senza oggetto")} · ${dateIt(t.updated_at)} · <span class="mono">${esc(t.uid)}</span>${t.images ? ` · ${t.images} immagin${t.images === 1 ? "e" : "i"}` : ""}</div></div><div class="n">›</div></div>`).join("")
      || '<div class="empty">Nessun template. Premi + per importarne uno.</div>'}</div>`;
  $("#tback").onclick = () => go("campaigns");
  $("#tnew").onclick = () => importTemplateDialog();
  $$("#main .item").forEach((el) => (el.onclick = () => go("template", +el.dataset.id)));
};
let tplTab = "paste";
function importTemplateDialog(uid = "") {
  const tabs = [["paste", "Incolla"], ["file", "File"], ["url", "Indirizzo web"]];
  const box = modal(`<h2>Importa un template</h2>
    <div class="seg">${tabs.map(([k, l]) => `<button data-t="${k}" class="${k === tplTab ? "on" : ""}">${l}</button>`).join("")}</div>
    <div data-p="paste"><label class="f">Nome</label><input id="tpname" class="full" placeholder="es. Newsletter di maggio">
      <label class="f">Codice HTML</label><textarea id="tphtml" rows="9" class="full" placeholder="<html>…</html>"></textarea></div>
    <div data-p="file"><p class="small muted">File <b>.html</b> oppure <b>.zip</b> con l'HTML e le immagini (gli export di Mailchimp, Brevo, Stripo, BEE…). Puoi sceglierne più di uno.</p>
      <input id="tpfile" type="file" class="full" accept=".html,.htm,.zip,text/html,application/zip" multiple></div>
    <div data-p="url"><label class="f">Indirizzo della pagina</label><input id="tpurl" class="full" type="url" placeholder="https://…">
      <p class="small muted">Le immagini restano sul sito di origine.</p></div>
    <p class="small muted">I campi personalizzati di Mailchimp (*|FNAME|*), Brevo ({{ contact.NOME }}) e MailerLite ({$name}) vengono convertiti da soli.</p>
    <details${uid ? " open" : ""}><summary class="small">Aggiorna un template esistente</summary>
      <label class="f" for="tpuid">ID univoco (facoltativo)</label><input id="tpuid" class="full mono" value="${esc(uid)}" placeholder="es. newsletter-maggio" autocapitalize="off" spellcheck="false">
      <p class="small muted">Se un template ha già questo ID, il nuovo HTML lo sostituisce (nome e oggetto restano, se non ne indichi altri). Altrimenti si crea un template nuovo con questo ID.</p></details>
    ${footer("Importa")}`);
  const show = () => { $$("[data-t]", box).forEach((b) => b.classList.toggle("on", b.dataset.t === tplTab)); $$("[data-p]", box).forEach((d) => (d.hidden = d.dataset.p !== tplTab)); };
  $$("[data-t]", box).forEach((b) => (b.onclick = () => { tplTab = b.dataset.t; show(); }));
  show();
  $("#ok", box).onclick = () => guard(async () => {
    const ok = $("#ok", box); const results = [];
    const tuid = $("#tpuid", box).value.trim();
    if (tuid && tplTab === "file" && $("#tpfile", box).files.length > 1) throw new Error("Con un ID si aggiorna un solo template: scegli un solo file");
    ok.disabled = true; ok.textContent = "Importo…";
    try {
      if (tplTab === "paste") {
        if (!$("#tphtml", box).value.trim()) throw new Error("Incolla il codice HTML del template");
        results.push(await api("/api/templates", { method: "POST", body: { name: $("#tpname", box).value, html: $("#tphtml", box).value, uid: tuid } }));
      } else if (tplTab === "file") {
        const files = [...$("#tpfile", box).files];
        if (!files.length) throw new Error("Scegli almeno un file");
        for (const f of files) {
          try { results.push(await api(`/api/templates/import?filename=${encodeURIComponent(f.name)}&uid=${encodeURIComponent(tuid)}`, { method: "POST", raw: true, body: f })); }
          catch (e) { results.push({ error: `${f.name}: ${e.message}` }); }
        }
      } else {
        if (!$("#tpurl", box).value.trim()) throw new Error("Scrivi l'indirizzo della pagina");
        results.push(await api("/api/templates/import_url", { method: "POST", body: { url: $("#tpurl", box).value, uid: tuid } }));
      }
    } finally { ok.disabled = false; ok.textContent = "Importa"; }
    importResults(results);
  });
}
function importResults(results) {
  const done = results.filter((r) => r.template);
  if (done.length === 1 && results.length === 1 && !done[0].notes.length) { toast("Template importato"); return go("template", done[0].template.id); }
  const box = modal(`<h2>${done.length === 1 ? (done[0].template.replaced ? "Template aggiornato" : "Template importato") : `${done.length} template importati`}</h2>
    ${results.map((r) => r.template ? `<div class="card"><b>${esc(r.template.name)}</b>${r.notes.length ? `<ul class="small" style="margin:6px 0 0;padding-left:18px">${r.notes.map((n) => `<li>${esc(n)}</li>`).join("")}</ul>` : ""}
      <div class="row" style="margin-top:8px"><button class="small" data-open="${r.template.id}">Apri</button></div></div>`
      : `<p class="err small">${esc(r.error)}</p>`).join("")}
    <div class="actions"><span class="spacer"></span><button class="primary" id="ok">Fatto</button></div>`);
  $$("[data-open]", box).forEach((b) => (b.onclick = () => go("template", +b.dataset.open)));
  $("#ok", box).onclick = () => { closeModal(); if (current === "templates") views.templates(); else go("templates"); };
}
views.template = async (id) => {
  const t = await api(`/api/templates/${id}`);
  $("#main").innerHTML = `<div class="head"><button class="icon" id="tback" title="Template">‹</button><h1 class="grow">${esc(t.name)}</h1><button class="icon" id="tmenu" title="Altro">⋯</button></div>
  <div class="split">
   <div class="card">
    <label class="f">Nome</label><input id="tname" class="full" value="${esc(t.name)}">
    ${uidField("tuid", t.uid, "Importando un file, un indirizzo web o un HTML con questo ID il template si aggiorna invece di crearne uno nuovo (anche dall'API: PUT /api/templates/uid/ID).")}
    <label class="f">Oggetto proposto</label><input id="tsubj" class="full" value="${esc(t.subject)}" placeholder="Si può cambiare nella campagna">
    <label class="f">Messaggio</label><div id="teditor"></div>
    <p id="twarn" class="err small">${t.unknown_tags.length ? "Campi che non esistono tra i tuoi contatti: " + t.unknown_tags.map(esc).join(", ") : ""}</p>
    <div class="actions"><button id="tsave">Salva</button><button class="primary" id="tcamp">Crea una campagna</button></div>
   </div>
   <div class="card"><div class="row"><b class="grow">Anteprima</b></div><p class="small muted" id="twho" style="margin:4px 0"></p><p style="margin:6px 0"><b id="tvsubj"></b></p>
    <iframe class="preview-frame" id="tframe" sandbox=""></iframe></div>
  </div>`;
  let dirty = false, tm;
  const ed = richEditor($("#teditor"), t.html, { rows: 16, onChange: () => { dirty = true; clearTimeout(tm); tm = setTimeout(preview, 400); } });
  const body = () => ({ name: $("#tname").value, uid: $("#tuid").value.trim(), subject: $("#tsubj").value, html: ed.get() });
  const preview = latest(async (current) => {
    try {
      const d = await api("/api/preview", { method: "POST", body: { subject: $("#tsubj").value, html: ed.get() } });
      if (!current()) return;
      $("#tframe").srcdoc = d.html; $("#tvsubj").textContent = d.subject || "(senza oggetto)";
      $("#twho").textContent = d.contact.email ? `Con i dati di ${d.contact.email}` : "";
      $("#twarn").textContent = d.unknown_tags.length ? "Campi che non esistono tra i tuoi contatti: " + d.unknown_tags.join(", ") : "";
    } catch (e) { if (current()) $("#twarn").textContent = e.message; }
  });
  $("#tsubj").oninput = () => { dirty = true; clearTimeout(tm); tm = setTimeout(preview, 400); };
  $("#tname").oninput = $("#tuid").oninput = () => (dirty = true);
  preview();
  const save = async () => { const r = await api(`/api/templates/${id}`, { method: "PUT", body: body() }); dirty = false; $("#main h1").textContent = r.name; $("#tuid").value = r.uid; };
  $("#tback").onclick = () => guard(async () => { if (dirty) await save(); go("templates"); });
  $("#tsave").onclick = () => guard(async () => { await save(); toast("Salvato"); });
  $("#tcamp").onclick = () => guard(async () => {
    if (dirty) await save();
    const c = await api("/api/campaigns", { method: "POST", body: { name: $("#tname").value, subject: $("#tsubj").value, html: ed.get(), targets: [] } });
    toast("Campagna creata dal template"); current = "campaigns"; $$("#nav button").forEach((b) => b.classList.toggle("on", b.dataset.view === "campaigns")); openCampaign(c.id);
  });
  $("#tmenu").onclick = () => sheet("Template", [
    { label: "📥  Scarica l'HTML", run: () => { const a = document.createElement("a"); a.href = URL.createObjectURL(new Blob([ed.get()], { type: "text/html" })); a.download = `${$("#tname").value || "template"}.html`; a.click(); } },
    { label: "🔄  Aggiorna importando un nuovo HTML", run: () => guard(async () => { if (dirty) await save(); importTemplateDialog($("#tuid").value.trim()); }) },
    { label: "📄  Duplica", run: () => guard(async () => { const r = await api("/api/templates", { method: "POST", body: { raw: true, ...body(), uid: "", name: body().name + " (copia)" } }); go("template", r.template.id); }) },
    { label: "🗑  Elimina", danger: true, run: () => guard(async () => { if (!confirm(`Eliminare il template ${t.name}? Le campagne già create restano come sono.`)) return; await api(`/api/templates/${id}`, { method: "DELETE" }); toast("Template eliminato"); go("templates"); }) },
  ]);
};
// picks a template for the campaign editor; resolves to the template (or null)
async function pickTemplate() {
  const list = await api("/api/templates");
  if (!list.length) { toast("Non hai ancora template: importane uno da Campagne → Template", true); return null; }
  return new Promise((resolve) => {
    const box = modal(`<h2>Usa un template</h2><div class="list">${list.map((t) => `<div class="item" data-id="${t.id}"><div class="main"><div class="t">${esc(t.name)}</div><div class="s">${esc(t.subject || "senza oggetto")}</div></div><div class="n">›</div></div>`).join("")}</div>
      <div class="actions"><span class="spacer"></span><button id="tcancel">Annulla</button></div>`);
    $("#tcancel", box).onclick = () => { closeModal(); resolve(null); };
    $$(".item", box).forEach((el) => (el.onclick = () => guard(async () => { const t = await api(`/api/templates/${el.dataset.id}`); closeModal(); resolve(t); })));
  });
}
async function openCampaign(id) {
  clearInterval(refreshTimer);
  const [c, segs, provs, foots] = await Promise.all([api(`/api/campaigns/${id}`), api("/api/segments"), api("/api/providers"), api("/api/footers"), loadGroups()]);
  return c.status === "draft" ? editCampaign(c, segs, provs, foots) : campaignProgress(c, provs);
}
function editCampaign(c, segs, provs, foots) {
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
    ${uidField("cuid", c.uid, "Con questo ID la bozza si aggiorna invece di crearne una nuova: importando o salvando dall'API (PUT /api/campaigns/uid/ID) una campagna con lo stesso ID.")}
    <label class="f">A chi (liste e segmenti, anche di liste diverse: chi è in più di uno riceve una sola email)</label>
    <div class="chips" id="ctargets"></div><select id="caddt" class="full">${addOpts()}</select><p class="small" id="caud" style="margin:6px 2px 0"></p>
    <label class="f">Invia con</label><select id="cprov" class="full"><option value="">— scegli un fornitore —</option>${provs.map((p) => `<option value="${p.id}" ${p.id === c.provider_id ? "selected" : ""}>${esc(p.name)} · ${esc(p.from_email)}</option>`).join("")}</select>
    <label class="f">Oggetto</label><input id="csubj" class="mt full" value="${esc(c.subject)}">
    <div class="row" style="align-items:flex-end"><label class="f grow">Messaggio (HTML o testo)</label><button class="small" id="cusetpl" style="margin:12px 0 6px">📑 Usa un template</button></div>
    <div id="ceditor"></div>
    <div class="row" style="margin-top:8px"><select id="ctag" class="grow">${tagOpts()}</select></div>
    <label class="f">Footer (in fondo all'email)</label>
    <div class="row"><select id="cfoot" class="grow"><option value="">Nessun footer</option>${foots.map((f) => `<option value="${f.id}" ${f.id === c.footer_id ? "selected" : ""}>${esc(f.name)}${f.is_default ? " (predefinito)" : ""}</option>`).join("")}</select><button class="small" id="cfootm" title="Crea o modifica i footer">Gestisci</button></div>
    <details class="small" style="margin-top:10px"><summary>Come funzionano i campi personalizzati</summary>
      <p><code>{{FNAME}}</code> mette il valore del campo.<br><code>{{FNAME|Gentile cliente}}</code> usa “Gentile cliente” se il campo è vuoto.<br>
      <code>{{FNAME:title}}</code> Iniziali Maiuscole (anche <code>upper</code>, <code>lower</code>, <code>capitalize</code>).<br>
      <code>{{#if BENEFICIO}}…{{/if}}</code> mostra il blocco solo se il campo ha un valore (con <code>{{else}}</code> opzionale).<br>
      <code>{{#if LINGUA = it}}Ciao{{else}}Hello{{/if}}</code> confronta con un valore.</p></details>
    <div class="checks"><label><input type="checkbox" id="ctrack" ${c.tracking !== 0 ? "checked" : ""}> Traccia aperture e click per ogni contatto${META.settings.public_url ? "" : ' <span class="err small">(serve l\'indirizzo pubblico in Impostazioni → Generale)</span>'}</label>
      <label><input type="checkbox" id="cutm" ${c.utm.enabled ? "checked" : ""}> Aggiungi i parametri UTM ai link <span class="small muted">(per Google Analytics)</span></label></div>
    <div id="utmbox" class="utm" ${c.utm.enabled ? "" : "hidden"}>
      <div class="utm-grid">${[["source", "Sorgente (utm_source)", "newsletter"], ["medium", "Mezzo (utm_medium)", "email"], ["campaign", "Campagna (utm_campaign)", "dal nome della campagna"], ["content", "Contenuto (utm_content)", "facoltativo, es. {{CODICE}}"], ["term", "Termine (utm_term)", "facoltativo"]]
        .map(([k, l, ph]) => `<label class="f">${l}</label><input class="full mt" data-utm="${k}" value="${esc(c.utm[k])}" placeholder="${esc(ph)}">`).join("")}
      <label class="f">Solo per i link di questi domini</label><input class="full" data-utm="domains" value="${esc(c.utm.domains)}" placeholder="es. tuosito.it, shop.tuosito.it (vuoto = tutti i link)"></div>
      <p class="small muted">Puoi usare i campi dei contatti: clicca su una casella e scegli il campo da "Inserisci un campo personalizzato" (es. <code>{{CODICE}}</code>). Non mettere dati personali come email o nome: Google Analytics non li ammette. I link che hanno già un <code>utm_</code> restano come sono.${META.fields.some((f) => /^UTM_(SOURCE|MEDIUM|CAMPAIGN|CONTENT|TERM)$/.test(f.key)) ? `<br><b>I contatti hanno le colonne ${META.fields.filter((f) => /^UTM_(SOURCE|MEDIUM|CAMPAIGN|CONTENT|TERM)$/.test(f.key)).map((f) => esc(f.key)).join(", ")}</b>: dove sono compilate, vale il valore del contatto.` : ""}</p>
    </div>
    <p id="cwarn" class="err small"></p>
    <div class="actions"><button id="ctest">Invia prova</button><button class="primary" id="cstart">Invia…</button></div>
   </div>
   <div class="card">
    <div class="row"><b class="grow">Anteprima</b><button class="small icon" id="vprev">‹</button><button class="small icon" id="vnext">›</button></div>
    <p class="small muted" id="vwho" style="margin:4px 0"></p>
    <p style="margin:6px 0"><b id="vsubj"></b></p>
    <iframe class="preview-frame" id="vframe" sandbox=""></iframe>
    <details class="small" id="vlinks" hidden style="margin-top:8px"><summary>Link con UTM per questo contatto</summary><div></div></details>
   </div>
  </div>`;
  let offset = 0, dirty = false;
  const ed = richEditor($("#ceditor"), bodyValue, { onChange: () => { dirty = true; schedule(); }, onFocus: () => (lastField = ed) });
  let lastField = ed;
  $$(".mt").forEach((el) => el.addEventListener("focus", () => (lastField = el)));
  $("#ctag").onchange = (e) => {
    const t = e.target.value; e.target.value = ""; if (!t) return;
    if (lastField === ed) return ed.insert(t);
    const el = lastField, s = el.selectionStart ?? el.value.length, en = el.selectionEnd ?? s;
    el.value = el.value.slice(0, s) + t + el.value.slice(en); el.focus(); el.selectionStart = el.selectionEnd = s + t.length; schedule();
  };
  const body = () => ({ name: $("#cname").value, uid: $("#cuid").value.trim(), targets, provider_id: +$("#cprov").value || null, subject: $("#csubj").value, html: ed.get(), text: "", footer_id: +$("#cfoot").value || null, tracking: $("#ctrack").checked ? 1 : 0,
    utm: Object.fromEntries([["enabled", $("#cutm").checked], ...$$("[data-utm]").map((el) => [el.dataset.utm, el.value])]) });
  const preview = latest(async (current) => {
    try {
      const d = await api("/api/preview", { method: "POST", body: { ...body(), offset } });
      if (!current()) return;
      $("#vsubj").textContent = d.subject || "(senza oggetto)";
      $("#vframe").srcdoc = isHtml(ed.get()) ? d.html : `<pre style="font:15px/1.5 system-ui;white-space:pre-wrap">${esc(d.text)}</pre>`;
      $("#vwho").textContent = d.contact.email ? `Come la vede ${d.contact.email}` : "Nessun destinatario scelto";
      $("#cwarn").textContent = d.unknown_tags.length ? "Campi inesistenti: " + d.unknown_tags.join(", ") : "";
      $("#vlinks").hidden = !d.links.length;
      $("#vlinks div").innerHTML = d.links.map((u) => `<div class="muted" style="overflow-wrap:anywhere;margin:4px 0">${esc(u)}</div>`).join("");
    } catch (e) { if (current()) $("#cwarn").textContent = e.message; }
  });
  let t; const schedule = () => { clearTimeout(t); t = setTimeout(preview, 400); };
  $("#csubj").oninput = schedule;
  $("#cfoot").onchange = () => { dirty = true; schedule(); };
  $("#cfootm").onclick = () => guard(async () => { await save(); dirty = false; settingsTab = "footers"; go("settings"); });
  $$("[data-utm]").forEach((el) => el.addEventListener("input", schedule));
  $("#cutm").onchange = (e) => { $("#utmbox").hidden = !e.target.checked; dirty = true; schedule(); };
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
  $("#cusetpl").onclick = () => guard(async () => {
    const tp = await pickTemplate(); if (!tp) return;
    if (ed.get().trim() && !confirm(`Sostituire il messaggio con il template ${tp.name}?`)) return;
    ed.set(tp.html);
    if (tp.subject && (!$("#csubj").value.trim() || confirm(`Usare anche l'oggetto del template ("${tp.subject}")?`))) $("#csubj").value = tp.subject;
    dirty = true; schedule(); toast("Template inserito");
  });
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
    { label: "📑  Salva come template", run: () => guard(async () => {
      const b = body(); if (!b.html.trim()) throw new Error("Il messaggio è vuoto");
      const html = isHtml(b.html) ? b.html : textToHtml(b.html);
      const box = modal(`<h2>Salva come template</h2><label class="f">Nome</label><input id="sname" class="full" value="${esc(b.name)}">
        ${uidField("suid", b.uid, "Se un template ha già questo ID viene aggiornato (nome compreso); con un ID nuovo, o vuoto, si crea un nuovo template.")}${footer("Salva")}`);
      $("#ok", box).onclick = () => guard(async () => {
        const name = $("#sname", box).value.trim(); if (!name) throw new Error("Dai un nome al template");
        const r = await api("/api/templates", { method: "POST", body: { raw: true, name, uid: $("#suid", box).value.trim(), subject: b.subject, html } });
        closeModal(); toast(r.template.replaced ? `Template ${r.template.uid} aggiornato` : "Salvato tra i template");
      });
    }) },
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
        <button id="bstats">📊 Analisi</button>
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
    $("#bstats").onclick = () => go("campaignStats", c.id);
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

// ---------------------------------------------------------------- analytics
const pct = (v) => `${Number(v || 0).toLocaleString("it-IT", { maximumFractionDigits: 1 })}%`;
const when = (t) => (t ? esc(t.slice(0, 16).replace("T", " ")) : "—");
// where readers are, from the IP of opens and clicks (approximate; proxies like Gmail are not located)
// flags are images (static/flags, flag-icons MIT): Windows has no flag emoji and shows "IT" instead
const flag = (cc) => (/^[A-Z]{2}$/.test(cc || "") ? `<img class="flag" src="/static/flags/${cc.toLowerCase()}.svg" alt="" width="20" height="15" loading="lazy" onerror="this.remove()">` : "");
const COUNTRY_NAMES = (() => { try { return new Intl.DisplayNames(["it"], { type: "region" }); } catch (_) { return null; } })();
const countryName = (cc) => { if (!cc) return ""; try { return (COUNTRY_NAMES && COUNTRY_NAMES.of(cc)) || cc; } catch (_) { return cc; } };
const placeLabel = (e) => (e.city ? `${e.city}${e.country ? ", " + countryName(e.country) : ""}` : countryName(e.country));
const placeTag = (e) => (placeLabel(e) ? `<span class="place" title="Posizione approssimativa dall'indirizzo IP">${flag(e.country)} ${esc(placeLabel(e))}</span>` : "");
function placesCard(p, geo, title) {
  const note = geo.state === "ready" ? "" : `<p class="small muted">${geo.state === "downloading" ? "Sto scaricando il database delle posizioni: le posizioni compaiono tra qualche minuto, anche per le aperture già registrate."
    : geo.state === "error" ? `Database delle posizioni non disponibile (${esc(geo.detail)}). Riprovo da solo più tardi.` : esc(geo.detail || "Geolocalizzazione non attiva.")}</p>`;
  if (!p.located) return geo.state === "ready" ? "" : `<div class="card"><b>${esc(title)}</b>${note}</div>`;
  const max = Math.max(...p.countries.map((c) => c.n), 1);
  return `<div class="card"><b>${esc(title)}</b> <span class="small muted">· ${fmt(p.located)} email con posizione</span>${note}
    <div class="clients">${p.countries.map((c) => `<div class="cl geo"><span>${flag(c.country)}</span><span class="cl-n">${esc(countryName(c.country))}</span><span class="cl-bar"><span style="width:${(100 * c.n) / max}%"></span></span><b>${fmt(c.n)}</b></div>`).join("")}</div>
    ${p.cities.length ? `<details class="small"><summary>Città</summary>${p.cities.map((c) => `<div class="row" style="padding:3px 0"><span class="grow">${flag(c.country)} ${esc(c.city)}${c.region ? ` <span class="muted">(${esc(c.region)})</span>` : ""}</span><b>${fmt(c.n)}</b></div>`).join("")}</details>` : ""}
    <p class="small muted" style="margin:8px 0 0">Posizione approssimativa (paese, a volte città) dall'IP di click e aperture. Non conta Gmail, Yahoo e Apple Privacy (l'IP è del loro server) né i filtri. Con VPN o reti aziendali può risultare un'altra città. ${geo.attribution}</p></div>`;
}
// mail-app badges: simple drawn icons, one per client the server recognises
const svg = (body, title) => `<svg class="mc" viewBox="0 0 20 20" role="img" aria-label="${esc(title)}"><title>${esc(title)}</title>${body}</svg>`;
const APPLE = '<path d="M13.6 10.6c0-2 1.6-2.9 1.7-3-1-1.4-2.4-1.6-2.9-1.6-1.2-.1-2.4.7-3 .7s-1.6-.7-2.6-.7C5.4 6 4 6.9 3.3 8.3c-1.5 2.6-.4 6.4 1 8.5.7 1 1.5 2.2 2.6 2.1 1-.1 1.4-.7 2.7-.7 1.2 0 1.6.7 2.7.7 1.1 0 1.8-1 2.5-2.1.8-1.2 1.1-2.3 1.1-2.4 0 0-2.3-.9-2.3-3.8zM11.6 4.6c.6-.7 1-1.6.9-2.6-.8 0-1.8.6-2.4 1.3-.5.6-1 1.6-.9 2.5.9.1 1.8-.5 2.4-1.2z"/>';
const CLIENT_ICON = {
  apple: svg(`<g fill="#1b1c1e">${APPLE}</g>`, "Apple Mail"),
  apple_mpp: svg(`<g fill="#9a9893">${APPLE}</g><circle cx="15.5" cy="15.5" r="4" fill="#fff"/><path d="M15.5 12.4l2.6 1v1.7c0 1.6-1.1 2.8-2.6 3.3-1.5-.5-2.6-1.7-2.6-3.3v-1.7z" fill="#a15c00"/>`, "Apple (Privacy)"),
  gmail: svg('<rect x="1.5" y="4" width="17" height="12.5" rx="2" fill="#fff" stroke="#d6d3cc"/><path d="M2.5 5.5l7.5 5.6 7.5-5.6" fill="none" stroke="#d93025" stroke-width="2.4" stroke-linejoin="round"/>', "Gmail"),
  outlook: svg('<rect x="1.5" y="2.5" width="17" height="15" rx="3" fill="#0f6cbd"/><ellipse cx="10" cy="10" rx="4" ry="4.6" fill="none" stroke="#fff" stroke-width="2.2"/>', "Outlook"),
  yahoo: svg('<rect x="1.5" y="2.5" width="17" height="15" rx="3" fill="#6001d2"/><path d="M5.5 6l3.6 5.2V15M14.5 6l-3.6 5.2" fill="none" stroke="#fff" stroke-width="2" stroke-linecap="round"/>', "Yahoo Mail"),
  thunderbird: svg('<circle cx="10" cy="10" r="8.5" fill="#1b6ac9"/><path d="M5.5 7.5h9v6h-9z" fill="#fff"/><path d="M5.5 7.5l4.5 3.3 4.5-3.3" fill="none" stroke="#1b6ac9" stroke-width="1.2"/>', "Thunderbird"),
  browser: svg('<circle cx="10" cy="10" r="8" fill="none" stroke="#6b6a66" stroke-width="1.6"/><path d="M2 10h16M10 2c-2.6 2.4-2.6 13.6 0 16M10 2c2.6 2.4 2.6 13.6 0 16" fill="none" stroke="#6b6a66" stroke-width="1.4"/>', "Webmail / browser"),
  scanner: svg('<path d="M10 1.5l7 2.6v4.7c0 4.5-3 7.9-7 9.4-4-1.5-7-4.9-7-9.4V4.1z" fill="#b3261e"/><path d="M6.8 10l2.2 2.2 4.2-4.4" fill="none" stroke="#fff" stroke-width="1.8" stroke-linecap="round"/>', "Filtro / antivirus"),
  unknown: svg('<circle cx="10" cy="10" r="8.5" fill="#e6e3dd"/><text x="10" y="14.2" text-anchor="middle" font-size="12" font-weight="700" fill="#6b6a66" font-family="system-ui">?</text>', "Sconosciuto"),
};
const clientIcons = (list) => [...new Set(String(list || "").split(",").filter(Boolean))].map((c) => CLIENT_ICON[c] || CLIENT_ICON.unknown).join("");
const BIAS = { over: ["sovrastimate", "paused"], under: ["sottostimate", "failed"], ok: ["affidabili", "sent"] };
// opened emails by mail app, with how far each one can be trusted
function clientsCard(rows, title) {
  if (!rows.length) return "";
  const max = Math.max(...rows.map((r) => r.emails), 1), tot = rows.reduce((a, r) => a + r.emails, 0);
  return `<div class="card"><b>${esc(title)}</b>
    <div class="clients">${rows.map((r) => `<div class="cl" title="${esc(r.note)}">${CLIENT_ICON[r.client] || CLIENT_ICON.unknown}
      <span class="cl-n">${esc(r.label)}</span><span class="cl-bar"><span style="width:${(100 * r.emails) / max}%"></span></span>
      <b>${fmt(r.emails)}</b><span class="small muted cl-p">${pct((100 * r.emails) / tot)}</span><span class="pill ${BIAS[r.bias][1]}">${BIAS[r.bias][0]}</span></div>`).join("")}</div>
    <details class="small"><summary>Cosa significa</summary>${rows.map((r) => `<p style="margin:6px 0">${CLIENT_ICON[r.client] || ""} <b>${esc(r.label)}</b>: ${esc(r.note)}</p>`).join("")}
      <p class="muted">Un'email aperta su due programmi (es. telefono e computer) conta per entrambi.</p></details></div>`;
}
const kpis = (t) => `<div class="stats kpis">
  <div><b>${fmt(t.sent)}</b><span>inviate</span></div>
  <div><b>${t.delivered ? fmt(t.delivered) : "—"}</b><span>consegnate</span></div>
  <div title="Aperture certe: un click, o un'apertura da un programma che non scarica le immagini da solo"><b>${pct(t.open_rate)}</b><span>aperture · ${fmt(t.opened)}<br>certe ${pct(t.human_open_rate)} · ${fmt(t.opened_human)}</span></div>
  <div><b>${pct(t.click_rate)}</b><span>click · ${fmt(t.clicked)}</span></div>
  <div><b>${pct(t.click_to_open)}</b><span>click su aperte</span></div>
  <div><b>${fmt(t.bounced)}</b><span>bounce</span></div>
  <div><b>${fmt(t.complained)}</b><span>spam</span></div>
  <div><b>${fmt(t.unsubscribed)}</b><span>disiscritti</span></div></div>`;
// vertical bars, one per day/hour: opens (light) and clicks (dark)
function timeline(points, key, label) {
  if (!points.length) return '<p class="small muted">Ancora nessuna apertura o click.</p>';
  const max = Math.max(...points.map((p) => p.open), 1);
  return `<div class="tl">${points.map((p) => `<div class="tl-col" title="${esc(label(p[key]))}: ${fmt(p.open)} aperture, ${fmt(p.click)} click"><span class="o" style="height:${(100 * p.open) / max}%"></span><span class="c" style="height:${(100 * p.click) / max}%"></span></div>`).join("")}</div>
    <div class="row small muted"><span>${esc(label(points[0][key]))}</span><span class="spacer"></span><span><i class="lg o"></i>aperture <i class="lg c"></i>click</span><span class="spacer"></span><span>${esc(label(points[points.length - 1][key]))}</span></div>`;
}
views.analytics = async () => {
  const d = await api("/api/analytics");
  const setup = !d.public_url
    ? `<div class="card"><b>Tracciamento non attivo</b><p class="small">Per sapere chi apre e chi clicca, l'app deve essere raggiungibile da Internet: imposta l'<b>indirizzo pubblico</b> in Impostazioni → Generale. Da quel momento ogni nuova campagna conterrà un pixel di apertura e link tracciati, legati al singolo contatto.</p><button id="agen">Apri Impostazioni</button></div>`
    : `<details class="card small"><summary>Come funziona il tracciamento</summary>
      <p><b>Aperture</b>: ogni email ha un'immagine invisibile personale; quando il programma di posta la scarica, l'apertura viene registrata sul contatto, insieme al programma usato (Apple, Gmail, Outlook…). Apple Mail con la protezione privacy scarica le immagini da sola, Outlook spesso le blocca: per questo ci sono le <b>aperture certe</b>, che contano solo chi ha cliccato o ha aperto con un programma che non scarica le immagini da solo.<br>
      <b>Click</b>: ogni link passa per <code>${esc(d.public_url)}/t/c/…</code> e poi porta alla pagina giusta. Un click conta anche come apertura. I filtri antivirus aziendali a volte "cliccano" i link da soli.<br>
      <b>Consegne, bounce, spam</b>: arrivano dal fornitore tramite webhook. Incolla l'URL qui sotto nel suo pannello:</p>
      ${d.providers.filter((p) => p.type !== "smtp").map((p) => `<label class="f">${esc(p.name)}</label><input class="full" readonly value="${esc(p.webhook_url)}" onclick="this.select()">`).join("") || '<p class="muted">Nessun fornitore HTTP configurato.</p>'}
      <p class="muted">Con SMTP consegne e bounce non arrivano; aperture e click funzionano comunque.</p></details>`;
  $("#main").innerHTML = `<div class="head"><h1>Analisi</h1></div>${analyticsTabs("analytics")}${setup}
    <div class="card">${kpis(d.totals)}</div>
    <div class="card"><b>Ultimi 30 giorni</b>${timeline(d.days, "day", (x) => x.slice(8, 10) + "/" + x.slice(5, 7))}</div>
    ${clientsCard(d.clients, "Programmi di posta (ultimi 90 giorni)")}
    ${placesCard(d.places, d.geo, "Dove sono (ultimi 90 giorni)")}
    <h2>Campagne</h2>
    <div class="list">${d.campaigns.map((c) => `<div class="item" data-id="${c.id}"><div class="main"><div class="t">${esc(c.name)}</div>
      <div class="s">${fmt(c.sent)} inviate · ${when(c.started_at)}${c.tracking ? "" : " · senza tracciamento"}</div></div>
      <div class="n small"><div>👁 ${pct(c.open_rate)}</div><div>🖱 ${pct(c.click_rate)}</div></div></div>`).join("") || '<div class="empty">Nessuna campagna inviata.</div>'}</div>`;
  if ($("#agen")) $("#agen").onclick = () => { settingsTab = "general"; go("settings"); };
  $$("#main .item").forEach((el) => (el.onclick = () => go("campaignStats", +el.dataset.id)));
};
const RFILTERS = [["", "Tutti"], ["opened", "Hanno aperto"], ["opened_human", "Aperture certe"], ["machine_only", "Solo aperture automatiche"], ["clicked", "Hanno cliccato"], ["opened_not_clicked", "Aperto, senza click"],
  ["not_opened", "Non hanno aperto"], ["bounced", "Bounce"], ["complained", "Spam"], ["unsubscribed", "Disiscritti"]];
views.campaignStats = async (cid) => {
  const d = await api(`/api/analytics/campaigns/${cid}`);
  const c = d.campaign;
  const st = { filter: "", url: "", page: 1 };
  $("#main").innerHTML = `<div class="head"><button class="icon" id="aback">‹</button><h1 class="grow">${esc(c.name)}</h1>${pill(c.status)}</div>
    <p class="small muted" style="margin:-6px 2px 12px">${esc(c.subject)} · inviata ${when(c.started_at)}${c.tracking ? "" : " · <b>tracciamento disattivato</b>"}</p>
    <div class="card">${kpis(c)}<p class="small muted" style="margin:8px 0 0">${fmt(c.opens)} aperture e ${fmt(c.clicks)} click in totale (anche ripetuti). Le percentuali sono sulle consegnate, o sulle inviate se il fornitore non manda le consegne.</p></div>
    ${clientsCard(d.clients, "Con cosa l'hanno aperta")}
    ${placesCard(d.places, d.geo, "Dove sono")}
    <div class="card"><b>Andamento per ora</b>${timeline(d.hours, "hour", (x) => x.slice(8, 10) + "/" + x.slice(5, 7) + " " + x.slice(11, 13) + ":00")}</div>
    <h2>Link cliccati</h2>
    <div class="list">${d.links.map((l) => `<div class="item" data-url="${esc(l.url)}"><div class="main"><div class="t" title="${esc(l.url)}">${esc(l.url)}</div><div class="s">${fmt(l.clicks)} click</div></div><div class="n">${fmt(l.people)} <span class="small muted">persone</span></div></div>`).join("") || '<div class="empty">Nessun click.</div>'}</div>
    <div class="row" style="margin-top:16px"><h2 class="grow" style="margin:0">Destinatari</h2><select id="rf">${RFILTERS.map(([k, l]) => `<option value="${k}">${esc(l)}</option>`).join("")}</select></div>
    <div class="chips" id="rurl" style="margin-top:8px"></div>
    <div class="row" style="margin:8px 0"><span class="small muted grow" id="rtot"></span><button class="small" id="rlist">➕ In una lista</button><button class="small" id="rcsv">⬇ CSV</button></div>
    <div class="list" id="rlist-items"></div><div class="pager" id="rpager"></div>`;
  $("#aback").onclick = () => go("analytics");
  const qs = () => `filter=${st.filter}&url=${encodeURIComponent(st.url)}`;
  const load = async () => {
    const r = await api(`/api/analytics/campaigns/${cid}/recipients?${qs()}&page=${st.page}&per_page=50`);
    $("#rtot").textContent = `${fmt(r.total)} contatti`;
    $("#rurl").innerHTML = st.url ? `<span class="chip">Click su ${esc(st.url.length > 50 ? st.url.slice(0, 50) + "…" : st.url)}<button id="rurlx">✕</button></span>` : "";
    if ($("#rurlx")) $("#rurlx").onclick = () => { st.url = ""; st.page = 1; guard(load); };
    $("#rlist-items").innerHTML = r.recipients.map((x) => `<div class="item" data-cid="${x.contact_id}"><div class="main"><div class="t">${esc(x.email)} <span class="mcs">${clientIcons(x.clients)}</span>${x.opened_at && !x.human_opened_at ? ' <span class="pill paused" title="Solo il proxy di Apple o un filtro hanno scaricato l\'immagine: non è detto che una persona l\'abbia letta">automatica</span>' : ""}</div>
      <div class="s">${x.outcome ? pill(x.outcome) + " " : ""}${x.opened_at ? `👁 ${fmt(x.opens)} · prima ${when(x.opened_at)}` : x.status === "sent" ? "non aperta" : esc(STATUS_LABEL[x.status] || x.status)}${x.clicked_at ? ` · 🖱 ${fmt(x.clicks)} · ${when(x.clicked_at)}` : ""}</div></div></div>`).join("") || '<div class="empty">Nessuno.</div>';
    $$("#rlist-items .item").forEach((el) => (el.onclick = () => guard(() => editContact(+el.dataset.cid))));
    const pages = Math.max(1, Math.ceil(r.total / 50));
    $("#rpager").innerHTML = pages > 1 ? `<div class="row"><button id="rprev" ${st.page <= 1 ? "disabled" : ""}>‹</button><span class="small">pagina ${st.page} di ${pages}</span><button id="rnext" ${st.page >= pages ? "disabled" : ""}>›</button></div>` : "";
    if ($("#rprev")) $("#rprev").onclick = () => { st.page--; guard(load); };
    if ($("#rnext")) $("#rnext").onclick = () => { st.page++; guard(load); };
  };
  $("#rf").onchange = (e) => { st.filter = e.target.value; st.page = 1; guard(load); };
  $$("#main [data-url]").forEach((el) => (el.onclick = () => { st.url = el.dataset.url; st.filter = ""; $("#rf").value = ""; st.page = 1; guard(load); $("#rf").scrollIntoView({ behavior: "smooth" }); }));
  $("#rcsv").onclick = () => { location.href = `/api/analytics/campaigns/${cid}/recipients/export?${qs()}`; };
  $("#rlist").onclick = () => guard(async () => {
    await loadGroups();
    const gid = await pickList("Metti in una lista", "I contatti del filtro scelto vengono aggiunti alla lista, ad esempio per mandare un'email solo a chi ha cliccato.", "Aggiungi");
    if (!gid) return;
    const r = await api(`/api/analytics/campaigns/${cid}/to_list`, { method: "POST", body: { group_id: gid, filter: st.filter, url: st.url } });
    toast(`${fmt(r.added)} aggiunti a ${grp(gid).name}`);
  });
  await load();
};
// ---------------------------------------------------------------- recent activity: every open and click, newest first
const analyticsTabs = (on) => `<div class="seg">${[["analytics", "Panoramica"], ["activity", "Attività"], ["opens", "Aperture uniche"]].map(([k, l]) => `<button data-av="${k}" class="${k === on ? "on" : ""}">${l}</button>`).join("")}</div>`;
document.addEventListener("click", (e) => { const b = e.target.closest("[data-av]"); if (b && !b.classList.contains("on")) go(b.dataset.av); });
const utcDate = (t) => new Date(String(t).replace(" ", "T") + "Z");
function ago(t) {
  const s = Math.max(0, (Date.now() - utcDate(t)) / 1000);
  if (s < 60) return "adesso";
  if (s < 3600) return `${Math.floor(s / 60)} min fa`;
  if (s < 86400) return `${Math.floor(s / 3600)} h fa`;
  if (s < 7 * 86400) return `${Math.floor(s / 86400)} g fa`;
  return utcDate(t).toLocaleDateString("it-IT");
}
const localTime = (t) => utcDate(t).toLocaleString("it-IT", { dateStyle: "short", timeStyle: "short" });
const act = { type: "", campaign: 0, human: false, page: 1 };
views.activity = async () => {
  const camps = (await api("/api/campaigns")).filter((c) => c.status !== "draft");
  if (act.campaign && !camps.some((c) => c.id === act.campaign)) act.campaign = 0;
  $("#main").innerHTML = `<div class="head"><h1>Analisi</h1></div>${analyticsTabs("activity")}
    <div class="row" style="margin-bottom:10px">
      <select id="atype">${[["", "Aperture e click"], ["open", "Solo aperture"], ["click", "Solo click"]].map(([k, l]) => `<option value="${k}" ${k === act.type ? "selected" : ""}>${l}</option>`).join("")}</select>
      <select id="acamp" class="grow"><option value="0">Tutte le campagne</option>${camps.map((c) => `<option value="${c.id}" ${c.id === act.campaign ? "selected" : ""}>${esc(c.name)}</option>`).join("")}</select>
    </div>
    <div class="checks" style="margin:-4px 0 8px"><label><input type="checkbox" id="ahuman" ${act.human ? "checked" : ""}> Nascondi quelle automatiche <span class="small muted">(Apple Privacy, filtri antivirus)</span></label></div>
    <p class="small muted" id="atot" style="margin:6px 2px"></p>
    <div class="list" id="afeed"></div><div class="pager" id="apager"></div>`;
  const load = async () => {
    const q = new URLSearchParams({ type: act.type, campaign_id: act.campaign, human_only: act.human, page: act.page, per_page: 50 });
    const d = await api("/api/analytics/events?" + q);
    $("#atot").textContent = `${fmt(d.total)} eventi${act.page === 1 ? " · si aggiorna da sola" : ""}`;
    $("#afeed").innerHTML = d.events.map((e) => `<div class="item feed">
      <span class="ev ${e.type}" title="${e.type === "click" ? "Click" : "Apertura"}">${e.type === "click" ? "🖱" : "👁"}</span>
      <div class="main"><div class="t"><a href="#" data-c="${e.contact_id || ""}">${esc(e.email || "contatto eliminato")}</a> ${CLIENT_ICON[e.client] || ""}${e.machine ? ' <span class="pill paused" title="Probabilmente non è una persona">automatica</span>' : ""}</div>
        <div class="s">${e.type === "click" ? `ha cliccato <span title="${esc(e.url)}">${esc(e.url.replace(/^https?:\/\//, "").slice(0, 70))}</span> · ` : "ha aperto · "}<a href="#" data-k="${e.campaign_id || ""}">${esc(e.campaign || "")}</a>${placeLabel(e) ? " · " + placeTag(e) : ""}</div></div>
      <div class="n small" title="${esc(localTime(e.created_at))}">${esc(ago(e.created_at))}</div></div>`).join("") || '<div class="empty">Ancora nessuna apertura o click.</div>';
    $$("#afeed [data-c]").forEach((a) => (a.onclick = (ev) => { ev.preventDefault(); if (+a.dataset.c) guard(() => editContact(+a.dataset.c)); }));
    $$("#afeed [data-k]").forEach((a) => (a.onclick = (ev) => { ev.preventDefault(); if (+a.dataset.k) go("campaignStats", +a.dataset.k); }));
    const pages = Math.max(1, Math.ceil(d.total / 50));
    $("#apager").innerHTML = pages > 1 ? `<div class="row"><button id="aprev" ${act.page <= 1 ? "disabled" : ""}>‹ Più recenti</button><span class="small">pagina ${act.page} di ${pages}</span><button id="anext" ${act.page >= pages ? "disabled" : ""}>Meno recenti ›</button></div>` : "";
    if ($("#aprev")) $("#aprev").onclick = () => { act.page--; guard(load); window.scrollTo(0, 0); };
    if ($("#anext")) $("#anext").onclick = () => { act.page++; guard(load); window.scrollTo(0, 0); };
  };
  const reset = () => { act.page = 1; guard(load); };
  $("#atype").onchange = (e) => { act.type = e.target.value; reset(); };
  $("#acamp").onchange = (e) => { act.campaign = +e.target.value; reset(); };
  $("#ahuman").onchange = (e) => { act.human = e.target.checked; reset(); };
  await load();
  // new opens and clicks show up on their own while the first page is on screen
  refreshTimer = setInterval(() => { if (current === "activity" && act.page === 1 && $("#modal").hidden) guard(load); }, 15000);
};
// ---------------------------------------------------------------- unique opens: one row per contact and campaign
const uo = { campaign: 0, q: "", human: false, page: 1 };
views.opens = async () => {
  const camps = (await api("/api/campaigns")).filter((c) => c.status !== "draft");
  if (uo.campaign && !camps.some((c) => c.id === uo.campaign)) uo.campaign = 0;
  $("#main").innerHTML = `<div class="head"><h1>Analisi</h1></div>${analyticsTabs("opens")}
    <div class="row" style="margin-bottom:10px">
      <select id="ucamp" class="grow"><option value="0">Tutte le campagne</option>${camps.map((c) => `<option value="${c.id}" ${c.id === uo.campaign ? "selected" : ""}>${esc(c.name)}</option>`).join("")}</select>
      <button id="ucsv">⬇ CSV</button>
    </div>
    <input id="uq" type="search" placeholder="Cerca email o campagna" value="${esc(uo.q)}" style="margin-bottom:8px">
    <div class="checks" style="margin:-4px 0 8px"><label><input type="checkbox" id="uhuman" ${uo.human ? "checked" : ""}> Nascondi quelle automatiche <span class="small muted">(Apple Privacy, filtri antivirus)</span></label></div>
    <p class="small muted" id="utot" style="margin:6px 2px"></p>
    <div class="list" id="ulist"></div><div class="pager" id="upager"></div>`;
  const qs = () => new URLSearchParams({ campaign_id: uo.campaign, q: uo.q, human_only: uo.human });
  const load = async () => {
    const d = await api(`/api/analytics/opens?${qs()}&page=${uo.page}&per_page=50`);
    $("#utot").textContent = `${fmt(d.total)} aperture uniche · giorno e ora della prima apertura`;
    $("#ulist").innerHTML = d.opens.map((o) => {
      const t = utcDate(o.opened_at);
      return `<div class="item feed"><span class="ev open">👁</span>
        <div class="main"><div class="t"><a href="#" data-c="${o.contact_id || ""}">${esc(o.email)}</a></div>
          <div class="s"><a href="#" data-k="${o.campaign_id}">${esc(o.campaign)}</a> · ${fmt(o.opens)} ${o.opens === 1 ? "apertura" : "aperture"}</div></div>
        <div class="n small" style="text-align:right"><b>${esc(t.toLocaleDateString("it-IT", { weekday: "short", day: "2-digit", month: "2-digit", year: "numeric" }))}</b><br>ore ${esc(t.toLocaleTimeString("it-IT", { hour: "2-digit", minute: "2-digit" }))}</div></div>`;
    }).join("") || '<div class="empty">Ancora nessuna apertura.</div>';
    $$("#ulist [data-c]").forEach((a) => (a.onclick = (ev) => { ev.preventDefault(); if (+a.dataset.c) guard(() => editContact(+a.dataset.c)); }));
    $$("#ulist [data-k]").forEach((a) => (a.onclick = (ev) => { ev.preventDefault(); go("campaignStats", +a.dataset.k); }));
    const pages = Math.max(1, Math.ceil(d.total / 50));
    $("#upager").innerHTML = pages > 1 ? `<div class="row"><button id="uprev" ${uo.page <= 1 ? "disabled" : ""}>‹ Più recenti</button><span class="small">pagina ${uo.page} di ${pages}</span><button id="unext" ${uo.page >= pages ? "disabled" : ""}>Meno recenti ›</button></div>` : "";
    if ($("#uprev")) $("#uprev").onclick = () => { uo.page--; guard(load); window.scrollTo(0, 0); };
    if ($("#unext")) $("#unext").onclick = () => { uo.page++; guard(load); window.scrollTo(0, 0); };
  };
  const reset = () => { uo.page = 1; guard(load); };
  $("#ucamp").onchange = (e) => { uo.campaign = +e.target.value; reset(); };
  $("#uhuman").onchange = (e) => { uo.human = e.target.checked; reset(); };
  let tq; $("#uq").oninput = (e) => { clearTimeout(tq); tq = setTimeout(() => { uo.q = e.target.value; reset(); }, 300); };
  $("#ucsv").onclick = () => { location.href = `/api/analytics/opens/export?${qs()}&tz=${encodeURIComponent(Intl.DateTimeFormat().resolvedOptions().timeZone || "Europe/Rome")}`; };
  await load();
};
// a contact's history: which emails they got, opened and clicked
async function contactActivity(id, box) {
  try {
    const a = await api(`/api/contacts/${id}/activity`, { keep: true });
    const el = $("#cact", box); if (!el) return;
    if (!a.sends.length) { el.innerHTML = '<label class="f">Attività</label><p class="small muted">Nessuna email inviata a questo contatto.</p>'; return; }
    const sm = a.summary;
    el.innerHTML = `<label class="f">Attività email</label>
      <p class="small" style="margin:0 0 6px">${fmt(sm.sent)} ricevute · ${fmt(sm.opened)} aperte · ${fmt(sm.clicked)} con click${sm.last_open ? ` · ultima apertura ${when(sm.last_open)}` : ""}${(() => { const e = a.events.find((x) => placeLabel(x)); return e ? ` · ultima posizione ${placeTag(e)}` : ""; })()}</p>
      <div class="checks small">${a.sends.slice(0, 20).map((x) => `<label data-camp="${x.campaign_id}"><span class="grow">${esc(x.campaign)} <span class="mcs">${clientIcons(x.clients)}</span>${x.opened_at && !x.human_opened_at ? ' <span class="pill paused">automatica</span>' : ""}</span>${x.outcome ? pill(x.outcome) : x.clicked_at ? `<span class="pill sent">🖱 ${fmt(x.clicks)}</span>` : x.opened_at ? `<span class="pill sending">👁 ${fmt(x.opens)}</span>` : pill(x.status)}</label>`).join("")}</div>
      ${a.events.some((e) => e.type === "click") ? `<details class="small" style="margin-top:6px"><summary>Link cliccati</summary>${a.events.filter((e) => e.type === "click").slice(0, 30).map((e) => `<div class="muted" style="overflow-wrap:anywhere">${CLIENT_ICON[e.client] || ""} ${when(e.created_at)} · ${esc(e.campaign || "")} · ${esc(e.url)}${placeLabel(e) ? " · " + placeTag(e) : ""}${e.machine ? " · (filtro)" : ""}</div>`).join("")}</details>` : ""}`;
    $$("[data-camp]", el).forEach((r) => (r.onclick = () => go("campaignStats", +r.dataset.camp)));
  } catch (_) {}
}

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
    <div class="seg">${[["providers", "Fornitori"], ["footers", "Footer"], ["verify", "Verifica"], ["fields", "Campi"], ["general", "Generale"]].map(([k, l]) => `<button data-t="${k}" class="${k === settingsTab ? "on" : ""}">${l}</button>`).join("")}</div><div id="stab"></div>`;
  $$(".seg button").forEach((b) => (b.onclick = () => { settingsTab = b.dataset.t; views.settings(); }));
  await { providers: providersTab, footers: footersTab, verify: verifyTab, fields: fieldsTab, general: generalTab }[settingsTab]($("#stab"));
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
    const basic = spec.config.filter((f) => f.required || !f.default && !f.multiline && !f.advanced);
    $("#pcfg", box).innerHTML = basic.map(input).join("") + (spec.docs ? `<p class="small muted">Guida: <a href="${esc(spec.docs)}" target="_blank" rel="noopener">documentazione ${esc(spec.label)}</a></p>` : "");
    $("#padv", box).innerHTML = spec.config.filter((f) => !basic.includes(f)).map(input).join("")
      + (t === "smtp" ? "" : `<label class="f">URL webhook per gli eventi (consegnate, bounce, spam, aperture, click)</label>${p && p.webhook_url
        ? `<input class="full" readonly value="${esc(p.webhook_url)}" onclick="this.select()"><p class="small muted">Incollalo nel pannello di ${esc(spec.label)} (sezione Webhooks) e attiva gli eventi email.</p>`
        : '<p class="small muted">Disponibile dopo aver salvato il fornitore e impostato l\'indirizzo pubblico in Impostazioni → Generale.</p>'}`);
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
// ---- footers: blocks added at the bottom of the campaigns that choose them
async function footersTab(el) {
  const list = await api("/api/footers");
  el.innerHTML = `<p class="small muted" style="margin:0 2px 10px">Il footer va in fondo a ogni email della campagna che lo sceglie: dati dell'azienda, indirizzo, link di disiscrizione. Il footer <b>predefinito</b> viene scelto da solo per le nuove campagne. Modificando un footer cambia anche nelle bozze e nelle campagne in pausa che lo usano.</p>
    <div class="list">${list.map((f) => `<div class="item" data-id="${f.id}"><div class="main"><div class="t">${esc(f.name)}${f.is_default ? ' <span class="pill sent">predefinito</span>' : ""}</div><div class="s">${f.campaigns ? `usato da ${fmt(f.campaigns)} campagn${f.campaigns === 1 ? "a" : "e"}` : "non usato"}${f.unknown_tags.length ? ` · <span class="err">campi inesistenti: ${esc(f.unknown_tags.join(", "))}</span>` : ""}</div></div><div class="n">›</div></div>`).join("")
      || '<div class="empty">Nessun footer. Creane uno con il pulsante qui sotto.</div>'}</div>
    <div class="actions"><button class="primary" id="fnew">＋ Nuovo footer</button></div>`;
  $$(".item", el).forEach((it) => (it.onclick = () => go("footer", +it.dataset.id)));
  $("#fnew", el).onclick = () => go("footer", 0);
}
views.footer = async (id) => {
  const f = id ? await api(`/api/footers/${id}`) : { id: 0, name: "", html: FOOTER_EXAMPLE, is_default: false, campaigns: 0 };
  $("#main").innerHTML = `<div class="head"><button class="icon" id="fback" title="Footer">‹</button><h1 class="grow">${id ? esc(f.name) : "Nuovo footer"}</h1>${id ? '<button class="icon" id="fdel" title="Elimina">🗑</button>' : ""}</div>
  <div class="split">
   <div class="card">
    <label class="f" style="margin-top:0">Nome</label><input id="fname" class="full" value="${esc(f.name)}" placeholder="es. Footer aziendale">
    <div class="checks"><label><input type="checkbox" id="fdef" ${f.is_default ? "checked" : ""}> Predefinito per le nuove campagne</label></div>
    <label class="f">Contenuto</label><div id="feditor"></div>
    <div class="row" style="margin-top:8px"><select id="ftag" class="grow"><option value="">＋ Inserisci un campo personalizzato…</option>${META.fields.map((x) => `<option value="{{${esc(x.key)}}}">${esc(x.label)}</option>`).join("")}<option value="{{UNSUBSCRIBE_URL}}">Link disiscrizione</option><option value="{{TODAY}}">Data di oggi</option><option value="{{CAMPAIGN_NAME}}">Nome della campagna</option></select></div>
    <p class="small muted">Metti il link <code>{{UNSUBSCRIBE_URL}}</code> nel footer (pulsante 🔗 → "Link di disiscrizione"): così c'è in ogni email senza doverlo ricordare.</p>
    <p id="fwarn" class="err small"></p>
    <div class="actions"><button class="primary" id="fsave">Salva</button></div>
   </div>
   <div class="card"><b>Anteprima</b><p class="small muted" id="fwho" style="margin:4px 0"></p><iframe class="preview-frame" id="fframe" sandbox=""></iframe></div>
  </div>`;
  let dirty = false, tm;
  const preview = latest(async (current) => {
    try {
      const d = await api("/api/preview", { method: "POST", body: { html: '<p style="color:#999;font:14px system-ui">… il testo dell\'email …</p>', footer_html: ed.get() } });
      if (!current()) return;
      $("#fframe").srcdoc = d.html; $("#fwho").textContent = d.contact.email ? `Con i dati di ${d.contact.email}` : "";
      $("#fwarn").textContent = d.unknown_tags.length ? "Campi che non esistono tra i tuoi contatti: " + d.unknown_tags.join(", ") : "";
    } catch (e) { if (current()) $("#fwarn").textContent = e.message; }
  });
  const ed = richEditor($("#feditor"), f.html, { rows: 8, onChange: () => { dirty = true; clearTimeout(tm); tm = setTimeout(preview, 400); } });
  $("#ftag").onchange = (e) => { const t = e.target.value; e.target.value = ""; if (t) ed.insert(t); };
  $("#fname").oninput = $("#fdef").onchange = () => (dirty = true);
  preview();
  const back = () => { settingsTab = "footers"; go("settings"); };
  $("#fback").onclick = () => { if (dirty && !confirm("Uscire senza salvare il footer?")) return; back(); };
  $("#fsave").onclick = () => guard(async () => {
    const b = { name: $("#fname").value, html: ed.get(), is_default: $("#fdef").checked };
    await api(id ? `/api/footers/${id}` : "/api/footers", { method: id ? "PUT" : "POST", body: b });
    dirty = false; toast("Footer salvato"); back();
  });
  if (id) $("#fdel").onclick = () => guard(async () => {
    if (!confirm(`Eliminare il footer ${f.name}?${f.campaigns ? " Le bozze che lo usano resteranno senza footer." : ""}`)) return;
    await api(`/api/footers/${id}`, { method: "DELETE" }); toast("Footer eliminato"); back();
  });
};
const FOOTER_EXAMPLE = `<hr style="border:0;border-top:1px solid #e5e5e5;margin:32px 0 16px">
<p style="font-family:Arial,sans-serif;font-size:12px;line-height:1.6;color:#888888;text-align:center;margin:0">
<strong>La tua azienda</strong> · Via Roma 1, 00100 Roma · P.IVA 00000000000<br>
Ricevi questa email perché sei iscritto alla nostra newsletter.<br>
<a href="{{UNSUBSCRIBE_URL}}" style="color:#888888">Disiscriviti</a></p>`;
async function generalTab(el) {
  el.innerHTML = `<div class="card"><label class="f" style="margin-top:0">Indirizzo pubblico dell'app</label>
    <input id="purl" class="full" value="${esc(META.settings.public_url)}" placeholder="https://mailer.tuodominio.it">
    <p class="small muted">Serve al link di disiscrizione <code>{{UNSUBSCRIBE_URL}}</code>, che viene messo anche nell'intestazione List-Unsubscribe di ogni email. Deve essere un indirizzo raggiungibile da Internet.</p>
    <div class="actions"><button class="primary" id="gsave">Salva</button></div></div>
    <p class="small muted">${fmt(META.counts.contacts)} contatti in totale, ${fmt(META.counts.sendable)} contattabili.</p>
    <form method="post" action="/logout" class="actions"><button type="submit">Esci</button></form>`;
  $("#gsave").onclick = () => guard(async () => { await api("/api/settings", { method: "PUT", body: { public_url: $("#purl").value } }); toast("Salvato"); });
}

const metaReady = loadMeta();
metaReady.catch((e) => toast(e.message, true));
go("contacts");
