const $ = (id) => document.getElementById(id);
function show(id) {
  $(id).classList.remove("fr-hidden");
}
function hide(id) {
  $(id).classList.add("fr-hidden");
}

// Échappe tout contenu dynamique avant insertion en HTML (labels, en-têtes et cellules
// proviennent de fichiers déposés par les usagers)
function esc(v) {
  return String(v ?? "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")
    .replace(/'/g, "&#39;");
}

function toast(msg, type = "info") {
  const t = $("toast");
  t.className = `fr-alert fr-alert--${type} sqrrl-toast`;
  $("toast-msg").textContent = msg;
  show("toast");
  setTimeout(() => hide("toast"), 5000);
}

// Passe au bloc suivant : l'affiche, y fait défiler la page et place le focus sur son titre
// (lecteurs d'écran et navigation clavier repartent de là)
function goTo(sectionId) {
  const section = $(sectionId);
  section.classList.remove("fr-hidden");
  // Dernier bloc affiché : espace ajouté en bas de page pour qu'il puisse remonter en haut de l'écran
  const spacer = $("scroll-spacer");
  spacer.style.height = "0px";
  spacer.style.height = `${Math.max(0, window.innerHeight - section.offsetHeight - 32)}px`;
  const reduce = window.matchMedia("(prefers-reduced-motion: reduce)").matches;
  requestAnimationFrame(() => {
    section.scrollIntoView({ behavior: reduce ? "auto" : "smooth", block: "start" });
    section.querySelector("h2")?.focus({ preventScroll: true });
  });
}

function setLoading(btn, loading, label) {
  btn.disabled = loading;
  btn.textContent = loading ? "Chargement…" : label;
}

const TYPE_ICONS = {
  Int: "123",
  Numeric: "1.5",
  Text: "Aa",
  Date: "📅",
  Bool: "☑",
};
const typeIcon = (t) => (t?.startsWith("DateTime") ? "🕒" : TYPE_ICONS[t] || "Aa");

let state = {
  fields: [],
  selected: new Set(),
  selectedStates: null,
  selectedGroupes: [],
  profiles: [], // profils d'import trouvés dans le document Grist
};

// ── Étape 1 : vérification des connexions ────────────────────────────────────
function setStatus(id, cls, text) {
  const el = $(id);
  el.className = `fr-text--sm fr-mb-0 ${cls}`;
  el.textContent = text;
}

function debounce(fn, ms = 700) {
  let t;
  return (...args) => {
    clearTimeout(t);
    t = setTimeout(() => fn(...args), ms);
  };
}

let dsCheckId = 0;
let dsMeta = null; // métadonnées de la dernière démarche vérifiée

async function runCheckDs() {
  const ds_token = $("ds_token").value.trim();
  const demarche_number = $("demarche_number").value.trim();
  if (!ds_token || !demarche_number) {
    setStatus("ds-status", "", "");
    dsMeta = null;
    resetAfterDs();
    return false;
  }
  // Déjà validé avec ces valeurs : inutile de revérifier (ex. sortie du champ sans modification)
  if (dsMeta?.key === `${demarche_number}|${ds_token}`) return true;
  const id = ++dsCheckId;
  setStatus("ds-status", "sqrrl-wait", "Vérification de la démarche…");
  try {
    const res = await fetch("/api/meta", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ ds_token, demarche_number: parseInt(demarche_number) }),
    });
    const data = await res.json();
    if (id !== dsCheckId) return dsPromise; // une vérification plus récente a pris le relais
    if (data.error) throw new Error(data.error);

    const key = `${demarche_number}|${ds_token}`;
    const changed = dsMeta?.key !== key;
    dsMeta = { ...data, key };
    const n = data.groupes.length;
    setStatus(
      "ds-status",
      "sqrrl-ok",
      `✓ Démarche n° ${demarche_number} : ${data.title || "(sans titre)"} · ${n} groupe${n > 1 ? "s" : ""} instructeur${n > 1 ? "s" : ""}`,
    );
    if (changed) resetAfterDs(); // autre démarche : les filtres affichés ne sont plus valables
    updateAnalyzeBtn();
    return true;
  } catch (e) {
    if (id !== dsCheckId) return dsPromise;
    dsMeta = null;
    resetAfterDs();
    setStatus("ds-status", "sqrrl-ko", `✗ ${dsErrorMessage(e.message)}`);
    return false;
  }
}

function dsErrorMessage(msg) {
  if (/\(403\)/.test(msg)) return msg; // restriction d'adresse IP : le message indique l'IP à autoriser
  if (/401|unauthorized|token/i.test(msg)) return "Token DN refusé";
  if (/not found|introuvable|null|permission|autoris/i.test(msg))
    return "Démarche introuvable ou non accessible avec ce token";
  return msg;
}

// Une vérification remplacée par une plus récente renvoie le résultat de cette dernière
let dsPromise = Promise.resolve(false);
let gristPromise = Promise.resolve(false);
function checkDs() {
  dsPromise = runCheckDs();
  return dsPromise;
}
function checkGrist() {
  gristPromise = runCheckGrist();
  return gristPromise;
}

let gristCheckId = 0;
let gristOk = false;
let gristKey = null; // valeurs (document|token) du dernier contrôle réussi

async function runCheckGrist() {
  const grist_token = $("grist_token").value.trim();
  const doc_id = $("doc_id").value.trim();
  const key = `${doc_id}|${grist_token}`;
  if (gristOk && gristKey === key) return true; // déjà validé avec ces valeurs
  gristOk = false;
  if (!grist_token || !doc_id) {
    setStatus("grist-status", "", "");
    updateAnalyzeBtn();
    return false;
  }
  const id = ++gristCheckId;
  updateAnalyzeBtn();
  setStatus("grist-status", "sqrrl-wait", "Vérification du document Grist…");
  try {
    const res = await fetch("/api/grist-check", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ grist_token, doc_id }),
    });
    const data = await res.json();
    if (id !== gristCheckId) return gristPromise;
    if (data.error) throw new Error(data.error);
    gristOk = true;
    gristKey = key;
    updateAnalyzeBtn();
    const n = data.tables.length;
    setStatus(
      "grist-status",
      "sqrrl-ok",
      `✓ Document Grist : ${data.name || doc_id} · ${n} table${n > 1 ? "s" : ""}`,
    );
    return true;
  } catch (e) {
    if (id !== gristCheckId) return gristPromise;
    setStatus("grist-status", "sqrrl-ko", `✗ ${e.message}`);
    updateAnalyzeBtn();
    return false;
  }
}

const checkDsLater = debounce(() => checkDs());
const checkGristLater = debounce(() => checkGrist());
["ds_token", "demarche_number"].forEach((id) => {
  $(id).addEventListener("input", checkDsLater);
  $(id).addEventListener("change", () => checkDs());
});
["grist_token", "doc_id"].forEach((id) => {
  $(id).addEventListener("input", checkGristLater);
  $(id).addEventListener("change", () => checkGrist());
});

// Le bouton « Analyser » n'est actif que si la démarche et le document Grist sont validés
function updateAnalyzeBtn() {
  const ok = Boolean(dsMeta) && gristOk;
  const btn = $("btn-analyze");
  btn.disabled = !ok;
  btn.title = ok ? "" : "Renseignez et validez d'abord la démarche DN et le document Grist";
}

function resetAfterDs() {
  hide("step-filters");
  hide("step-2");
  hide("step-progress");
  updateAnalyzeBtn();
}

$("btn-analyze").addEventListener("click", async () => {
  const btn = $("btn-analyze");
  const label = btn.textContent;
  setLoading(btn, true, label);
  try {
    const [dsOk, gOk] = await Promise.all([checkDs(), checkGrist()]);
    if (!dsOk || !gOk) return;
    const demarche_number = $("demarche_number").value.trim();
    $("filters-title").textContent = dsMeta.title || `Démarche #${demarche_number}`;
    renderStateOptions(dsMeta.states);
    renderGroupesOptions(dsMeta.groupes);
    hide("analyze-steps");
    hide("step-2");
    hide("step-progress");
    goTo("step-filters");
  } finally {
    setLoading(btn, false, label);
    updateAnalyzeBtn();
  }
});

function makeMultiSelect({ inputId, tagsId, dropdownId, items, labelKey, valueKey }) {
  // Remplace l'input par un clone pour ne pas cumuler les écouteurs à chaque analyse
  const oldInput = $(inputId);
  const input = oldInput.cloneNode(true);
  input.value = "";
  oldInput.replaceWith(input);

  const tagsEl = $(tagsId);
  const dropdown = $(dropdownId);
  const selected = new Map(); // value → label
  tagsEl.innerHTML = "";
  dropdown.classList.add("fr-hidden");

  function renderTags() {
    tagsEl.innerHTML = [...selected.entries()]
      .map(
        ([v, l]) => `
      <span class="sqrrl-ms-tag">
        ${esc(l)}
        <button type="button" data-val="${esc(v)}" aria-label="Retirer ${esc(l)}">×</button>
      </span>`,
      )
      .join("");
    tagsEl.querySelectorAll("button").forEach((btn) => {
      btn.addEventListener("click", () => {
        selected.delete(btn.dataset.val);
        renderTags();
        renderDropdown(input.value);
      });
    });
  }

  function renderDropdown(filter = "") {
    const f = filter.toLowerCase();
    const filtered = items.filter((it) => it[labelKey].toLowerCase().includes(f));
    dropdown.innerHTML =
      filtered
        .map(
          (it) => `
      <li data-val="${esc(it[valueKey])}" class="${selected.has(String(it[valueKey])) ? "selected" : ""}">
        ${esc(it[labelKey])}
      </li>`,
        )
        .join("") ||
      '<li style="color:var(--text-mention-grey);cursor:default">Aucun résultat</li>';
    dropdown.querySelectorAll("li[data-val]").forEach((li) => {
      li.addEventListener("click", () => {
        const v = li.dataset.val;
        const l = items.find((it) => String(it[valueKey]) === v)?.[labelKey] || v;
        if (selected.has(v)) selected.delete(v);
        else selected.set(v, l);
        renderTags();
        renderDropdown(input.value);
        input.value = "";
      });
    });
  }

  input.addEventListener("click", () => {
    dropdown.classList.toggle("fr-hidden");
    if (!dropdown.classList.contains("fr-hidden")) renderDropdown("");
  });

  input.addEventListener("input", () => {
    dropdown.classList.remove("fr-hidden");
    renderDropdown(input.value);
  });

  if (dropdown._outsideHandler) document.removeEventListener("click", dropdown._outsideHandler);
  dropdown._outsideHandler = (e) => {
    if (!dropdown.parentElement.contains(e.target)) dropdown.classList.add("fr-hidden");
  };
  document.addEventListener("click", dropdown._outsideHandler);

  return {
    getSelected: () => (selected.size > 0 ? [...selected.keys()] : null),
    getSelectedLabels: () => [...selected.values()],
  };
}

let msState = null;
let msGroupes = null;

function renderStateOptions(states) {
  msState = makeMultiSelect({
    inputId: "ms-state-input",
    tagsId: "ms-state-tags",
    dropdownId: "ms-state-dropdown",
    items: states,
    labelKey: "label",
    valueKey: "value",
  });
}

function renderGroupesOptions(groupes) {
  const input = $("ms-groupes-input");
  if (!groupes.length) {
    $("ms-groupes-tags").innerHTML = "";
    input.disabled = true;
    input.placeholder = "Aucun groupe défini";
    msGroupes = { getSelected: () => null };
    return;
  }
  input.disabled = false;
  input.placeholder = "Sélectionnez ou commencez à saisir";
  msGroupes = makeMultiSelect({
    inputId: "ms-groupes-input",
    tagsId: "ms-groupes-tags",
    dropdownId: "ms-groupes-dropdown",
    items: groupes,
    labelKey: "label",
    valueKey: "number",
  });
}

// ── Étape 1b ──────────────────────────────────────────────────────────────────
$("btn-confirm-filters").addEventListener("click", async () => {
  const ds_token = $("ds_token").value.trim();
  const demarche_number = $("demarche_number").value.trim();

  state.selectedStates = msState?.getSelected() || null;
  const selectedGroupes = msGroupes?.getSelected() || null;
  state.selectedGroupes = selectedGroupes ? selectedGroupes.map((v) => parseInt(v)) : [];

  const btn = $("btn-confirm-filters");
  setLoading(btn, true, "Confirmer les filtres");
  hide("step-2");
  const steps = startSteps("analyze-steps");

  try {
    const res = await fetch("/api/fields", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        ds_token,
        demarche_number: parseInt(demarche_number),
        states: state.selectedStates,
        groupe_numbers: state.selectedGroupes.length ? state.selectedGroupes : null,
        // Document Grist : Sqrrl y cherche les profils d'import (tables Sqrrl_Profils…)
        grist_token: $("grist_token").value.trim(),
        doc_id: $("doc_id").value.trim(),
        ...readOptions(),
      }),
    });
    if (!res.ok && !res.body) throw new Error(`Erreur serveur (${res.status})`);
    let data = null;
    await readNdjson(res, (msg) => {
      if (msg.type === "progress") steps.add(msg.msg);
      if (msg.type === "error") throw new Error(msg.error);
      if (msg.type === "result") data = msg;
      if (msg.error) throw new Error(msg.error);
    });
    if (!data) throw new Error("Analyse interrompue");
    steps.done("Analyse terminée");
    if (!data.fields.length) {
      toast("Aucun champ PJ trouvé avec ces filtres", "warning");
      return;
    }

    state.fields = data.fields;
    state.scanned = data.scanned;
    state.profiles = data.profiles || [];
    (data.profile_warnings || []).forEach((w) => toast(w, "warning"));
    state.selected = new Set(data.fields.filter((f) => f.found).map((f) => f.label));

    let subtitle = "";
    const stateLabels = msState?.getSelectedLabels?.() || [];
    if (stateLabels.length) subtitle += ` · ${stateLabels.join(", ")}`;
    if (state.selectedGroupes.length) subtitle += ` · ${state.selectedGroupes.length} groupe(s)`;
    $("demarche-title").textContent = (data.title || `Démarche #${demarche_number}`) + subtitle;

    renderFields(data.fields);
    goTo("step-2");
  } catch (e) {
    steps.fail(e.message);
    toast("Erreur : " + e.message, "error");
  } finally {
    setLoading(btn, false, "Confirmer les filtres");
  }
});

// Lit une réponse NDJSON (un objet JSON par ligne) au fil de l'eau
async function readNdjson(res, onMessage) {
  const reader = res.body.getReader();
  const decoder = new TextDecoder();
  let buffer = "";
  for (;;) {
    const { value, done } = await reader.read();
    if (value) buffer += decoder.decode(value, { stream: true });
    const lines = buffer.split("\n");
    buffer = done ? "" : lines.pop();
    for (const line of lines) if (line.trim()) onMessage(JSON.parse(line));
    if (done) break;
  }
}

// Étape en cours affichée sur une seule ligne : chaque nouvelle étape remplace la précédente
function startSteps(id) {
  const el = $(id);
  el.classList.remove("fr-hidden");
  let hideTimer = null;
  const set = (text, cls, mark) => {
    clearTimeout(hideTimer);
    el.classList.add("sqrrl-step--fading");
    setTimeout(() => {
      el.className = `sqrrl-step fr-mt-2w fr-mb-0 ${cls}`;
      el.innerHTML = `<span class="sqrrl-step-mark" aria-hidden="true">${mark}</span> `;
      el.append(document.createTextNode(text));
    }, 150);
  };
  return {
    add: (text) => set(text, "sqrrl-step--current", "⟳"),
    done: (text) => {
      set(text, "sqrrl-step--done", "✓");
      hideTimer = setTimeout(() => el.classList.add("fr-hidden"), 3000);
    },
    fail: (text) => set(text, "sqrrl-step--error", "✗"),
  };
}

function readOptions() {
  return {
    require_first_col: $("opt-first-col").checked,
    compact_text: $("opt-compact").checked,
  };
}

// ── Étape 2 ───────────────────────────────────────────────────────────────────
function renderFields(fields) {
  const list = $("fields-list");
  list.innerHTML = "";
  const found = fields.filter((f) => f.found);
  const others = fields.filter((f) => !f.found);

  found.forEach((f) => list.appendChild(fieldCard(f, true)));

  if (others.length) {
    const h = document.createElement("p");
    h.className = "fr-text--sm sqrrl-subtitle";
    h.textContent = `Autres champs pièce justificative (${others.length})`;
    const hint = document.createElement("p");
    hint.className = "fr-text--sm fr-text-mention--grey fr-mb-1w";
    hint.textContent = `Aucun tableur (.xlsx, .xls, .ods, .csv, .txt) trouvé dans les ${state.scanned} dossiers les plus récents. Vous pouvez les cocher : les dossiers qui en contiennent seront importés.`;
    list.append(h, hint);
    others.forEach((f) => list.appendChild(fieldCard(f, false)));
  }
  updateImportBtn();
}

let fieldSeq = 0;

function fieldCard(f, checked) {
  const id = `field-${++fieldSeq}`;
  const div = document.createElement("div");
  div.className = `sqrrl-field-card fr-p-2w fr-mb-2w${f.found ? "" : " sqrrl-field-card--muted"}`;
  const plural = state.scanned > 1 ? "s" : "";
  const profilBadge = f.profil
    ? `<li><p class="fr-badge fr-badge--sm fr-badge--purple-glycine fr-badge--no-icon">Profil ${esc(f.profil)}</p></li>`
    : "";
  const badges = profilBadge + (f.found
    ? `<li><p class="fr-badge fr-badge--sm fr-badge--success" title="Dossiers contenant un tableur pour ce champ, parmi les ${state.scanned} plus récents analysés">${f.seen} / ${state.scanned} dossier${plural}</p></li>`
      + Object.entries(f.exts || {})
        .sort((a, b) => b[1] - a[1])
        .map(([e, n]) => `<li><p class="fr-badge fr-badge--sm fr-badge--blue-ecume">.${esc(e)} × ${n}</p></li>`)
        .join("")
    : `<li><p class="fr-badge fr-badge--sm fr-badge--warning">Aucun tableur trouvé</p></li>`);
  const exts = Object.entries(f.exts || {})
    .sort((a, b) => b[1] - a[1])
    .map(([e, n]) => `${esc(e)} ×${n}`)
    .join(", ");
  const diag = f.found
    ? ""
    : `<p class="fr-text--xs fr-text-mention--grey fr-mt-1w fr-mb-0">${
        f.pj_seen
          ? `Fichiers déposés dans ${f.pj_seen} dossier${f.pj_seen > 1 ? "s" : ""} : ${exts}`
          : "Aucun fichier déposé dans les dossiers analysés"
      }</p>`;
  div.innerHTML = `
    <div class="sqrrl-field-card-header">
      <div class="fr-checkbox-group sqrrl-field-check">
        <input type="checkbox" id="${id}" class="field-check" ${checked ? "checked" : ""} />
        <label class="fr-label" for="${id}">
          ${esc(f.label)}
          <span class="fr-hint-text">Table Grist : ${esc(f.table_name)}</span>
        </label>
      </div>
      <ul class="fr-badges-group sqrrl-field-badges">${badges}</ul>
    </div>
    ${profileSelectHtml(f, id)}
    <div class="sqrrl-preview">${f.found ? previewHtml(f) : diag}</div>
  `;
  const cb = div.querySelector(".field-check");
  cb.dataset.label = f.label; // via dataset : pas d'échappement nécessaire
  cb.addEventListener("change", onFieldCheck);
  div.querySelector(".sqrrl-profile")?.addEventListener("change", (e) => changeProfile(f, div, e.target));
  return div;
}

// Liste des profils d'import (seulement si le document Grist en contient)
function profileSelectHtml(f, id) {
  if (!state.profiles?.length) return "";
  const opts = state.profiles
    .map((p) => `<option value="${esc(p.nom)}" ${p.nom === f.profil ? "selected" : ""}>${esc(p.nom)} → table ${esc(p.table)}</option>`)
    .join("");
  return `
    <div class="fr-select-group fr-mt-2w fr-mb-1w sqrrl-profile-group">
      <label class="fr-label" for="${id}-profil">Profil d'import
        <span class="fr-hint-text">Correspondance des colonnes définie dans le document Grist (table Sqrrl_Profils)</span>
      </label>
      <select class="fr-select sqrrl-profile" id="${id}-profil" ${f.found ? "" : "disabled"}>
        <option value="" ${f.profil ? "" : "selected"}>Aucun : colonnes telles que dans le fichier</option>
        ${opts}
      </select>
    </div>`;
}

// Changement de profil : l'aperçu est recalculé côté serveur
async function changeProfile(f, card, select) {
  const profil = select.value || null;
  select.disabled = true;
  try {
    const res = await fetch("/api/preview", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        ds_token: $("ds_token").value.trim(),
        grist_token: $("grist_token").value.trim(),
        doc_id: $("doc_id").value.trim(),
        example: f.example,
        profil,
        ...readOptions(),
      }),
    });
    const data = await res.json();
    if (data.error) throw new Error(data.error);
    Object.assign(f, data);
    f.table_name = profil ? state.profiles.find((p) => p.nom === profil)?.table || f.default_table : f.default_table;
    card.replaceWith(fieldCard(f, state.selected.has(f.label)));
  } catch (e) {
    toast("Aperçu impossible : " + e.message, "error");
    select.value = f.profil || "";
    select.disabled = false;
  }
}

function previewHtml(f) {
  if (!f.headers.length) {
    const why = (f.warnings || []).map((w) => ` : ${esc(w)}`).join("");
    return `<p class="fr-text--sm fr-text-mention--grey fr-mt-1w">Aperçu indisponible${why}</p>`;
  }
  const n = f.sample_rows;
  const info = `Exemple « ${esc((f.example?.filename || "").trim())} » : ${n} ligne${n > 1 ? "s" : ""} retenue${n > 1 ? "s" : ""} · ${f.headers.length} colonne${f.headers.length > 1 ? "s" : ""}`;
  const warns = (f.warnings || [])
    .map((w) => `<p class="fr-text--xs fr-mt-1w fr-mb-0 sqrrl-warning">⚠ ${esc(w)}</p>`)
    .join("");
  return renderMiniGrid(f) + `<p class="fr-text--xs fr-text-mention--grey fr-mt-1w fr-mb-0">${info}</p>` + warns;
}

function renderMiniGrid(f) {
  let html =
    '<div class="sqrrl-mini-grid-wrap"><table class="sqrrl-mini-grid"><thead><tr><th class="row-num"></th>';
  f.headers.forEach((h, i) => {
    html += `<th title="${esc(h)}">${esc(h)} <small>${typeIcon(f.schema[i]?.type)}</small></th>`;
  });
  html += "</tr></thead><tbody>";
  f.rows.forEach((row, ri) => {
    html += `<tr><td class="row-num">${ri + 1}</td>`;
    row.forEach((val) => {
      const empty = val === null || val === undefined || val === "";
      html += empty ? `<td class="null-cell">—</td>` : `<td title="${esc(val)}">${esc(val)}</td>`;
    });
    html += "</tr>";
  });
  html += "</tbody></table></div>";
  return html;
}

function onFieldCheck(e) {
  const label = e.target.dataset.label;
  if (e.target.checked) state.selected.add(label);
  else state.selected.delete(label);
  updateImportBtn();
}

function updateImportBtn() {
  const btn = $("btn-import");
  const n = state.selected.size;
  btn.disabled = n === 0;
  btn.textContent = n > 1 ? `Importer ${n} tables` : n === 1 ? "Importer 1 table" : "Sélectionnez un champ";
}

$("btn-select-all-fields").addEventListener("click", () => {
  const checkboxes = document.querySelectorAll(".field-check");
  const allChecked = [...checkboxes].every((c) => c.checked);
  checkboxes.forEach((c) => {
    c.checked = !allChecked;
    if (!allChecked) state.selected.add(c.dataset.label);
    else state.selected.delete(c.dataset.label);
  });
  $("btn-select-all-fields").textContent = allChecked ? "Tout sélectionner" : "Tout désélectionner";
  updateImportBtn();
});

// ── Étape 3 : Import SSE ──────────────────────────────────────────────────────
$("btn-import").addEventListener("click", async () => {
  const ds_token = $("ds_token").value.trim();
  const grist_token = $("grist_token").value.trim();
  const doc_id = $("doc_id").value.trim();
  const demarche_number = $("demarche_number").value.trim();
  const on_duplicate = $("on_duplicate").value;

  if (!ds_token || !grist_token || !doc_id || !demarche_number) {
    toast("Tous les champs sont requis", "error");
    return;
  }
  if (!state.selected.size) {
    toast("Sélectionnez au moins un champ", "warning");
    return;
  }
  if (!gristOk && !(await checkGrist())) {
    toast("Connexion Grist invalide : vérifiez le token et l'ID du document", "error");
    return;
  }

  // 1. Création du job côté serveur (les tokens partent en POST, pas dans l'URL)
  let job_id;
  try {
    const res = await fetch("/api/import", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        ds_token,
        grist_token,
        doc_id,
        demarche_number: parseInt(demarche_number),
        on_duplicate,
        selected_labels: [...state.selected],
        profiles: Object.fromEntries(
          state.fields.filter((f) => state.selected.has(f.label) && f.profil).map((f) => [f.label, f.profil]),
        ),
        templates: Object.fromEntries(
          state.fields
            .filter((f) => state.selected.has(f.label))
            .map((f) => [
              f.label,
              f.schema.filter((c) => !["dossier_number", "source_filename"].includes(c.id)).map((c) => c.original),
            ]),
        ),
        states: state.selectedStates,
        groupe_numbers: state.selectedGroupes,
        ...readOptions(),
      }),
    });
    const data = await res.json();
    if (data.error) throw new Error(data.error);
    job_id = data.job_id;
  } catch (e) {
    toast("Erreur : " + e.message, "error");
    return;
  }

  const bar = $("progress-bar");
  bar.style.width = ""; // laisse la classe « indeterminate » fixer la largeur pendant le comptage
  bar.style.background = "";
  bar.classList.add("indeterminate");
  // Fin du comptage : la barre repasse à 0 % d'un coup (sans rétrécir en animation) avant de progresser
  const stopIndeterminate = () => {
    if (!bar.classList.contains("indeterminate")) return;
    bar.style.transition = "none";
    bar.classList.remove("indeterminate");
    bar.style.width = "0%";
    void bar.offsetWidth; // applique la largeur avant de rétablir la transition
    bar.style.transition = "";
  };
  let total = null;
  const fmt = (n) => n.toLocaleString("fr-FR");
  const setProgress = (step) => {
    if (!total) {
      $("prog-text").textContent = `${fmt(step)} dossier${step > 1 ? "s" : ""} traité${step > 1 ? "s" : ""}`;
      return;
    }
    const pct = Math.min(100, Math.round((step / total) * 100));
    bar.style.width = `${pct}%`;
    $("prog-text").textContent = `${fmt(step)} / ${fmt(total)} dossiers traités · ${pct} %`;
  };
  $("prog-text").textContent = "Comptage des dossiers à importer…";
  $("progress-log").innerHTML = "";
  $("table-stats").innerHTML = "";
  $("progress-title").textContent = "Import en cours…";
  goTo("step-progress");
  $("btn-import").disabled = true;

  // Stats indexées par label de champ (le nom de table réel peut être ajusté par Grist)
  const tableStats = {};
  state.selected.forEach((label) => {
    const tname = state.fields.find((x) => x.label === label)?.table_name || label;
    tableStats[label] = { table: tname, imported: 0, skipped: 0, errors: 0 };
  });
  renderTableStats(tableStats);

  const bump = (msg, key) => {
    const s = tableStats[msg.label];
    if (!s) return;
    s[key]++;
    if (msg.table) s.table = msg.table;
    renderTableStats(tableStats);
  };

  let finished = false;
  const finish = () => {
    finished = true;
    es.close();
    stopIndeterminate();
    updateImportBtn();
  };

  const es = new EventSource(`/api/import-stream?job=${encodeURIComponent(job_id)}`);

  es.onmessage = (e) => {
    const msg = JSON.parse(e.data);

    if (msg.type === "meta") {
      $("progress-title").textContent = `Import : ${msg.title || "#" + demarche_number}`;
      (msg.tables || []).forEach((t) => tableStats[t.label] && (tableStats[t.label].table = t.table));
      renderTableStats(tableStats);
    }
    if (msg.type === "count") {
      total = msg.total;
      stopIndeterminate();
      setProgress(0);
    }
    if (msg.type === "progress") {
      setProgress(msg.step);
      addLog(`Dossier #${msg.dossier}…`, "sqrrl-log-skip");
    }
    if (msg.type === "imported") {
      bump(msg, "imported");
      addLog(
        `✓ Dossier #${msg.dossier} → ${msg.table} (${msg.rows} lignes${msg.replaced ? ", remplacées" : ""})`,
        "sqrrl-log-ok",
      );
      (msg.warnings || []).forEach((w) => addLog(`   ⚠ ${w}`, "sqrrl-log-warn"));
    }
    if (msg.type === "skip") {
      bump(msg, "skipped");
      const reason = { duplicate: "déjà importé", no_rows: "aucune ligne reconnue dans le fichier" }[msg.reason] || "sans PJ";
      addLog(`– Dossier #${msg.dossier} · ${msg.table} ignoré (${reason})`, "sqrrl-log-skip");
      (msg.warnings || []).forEach((w) => addLog(`   ⚠ ${w}`, "sqrrl-log-warn"));
    }
    if (msg.type === "error") {
      bump(msg, "errors");
      addLog(`✗ Dossier #${msg.dossier} · ${msg.table} : ${msg.msg}`, "sqrrl-log-err");
    }
    if (msg.type === "info") {
      addLog(`ℹ ${msg.msg}`, "sqrrl-log-skip");
    }
    if (msg.type === "fatal") {
      finish();
      toast("Erreur fatale : " + msg.msg, "error");
      bar.style.background = "var(--background-flat-error)";
      $("progress-title").textContent = "✗ Import interrompu";
    }
    if (msg.type === "done") {
      finish();
      total = msg.total;
      bar.style.width = "100%";
      $("prog-text").textContent = `${fmt(msg.total)} / ${fmt(msg.total)} dossiers traités · 100 %`;
      $("progress-title").textContent = `✓ Import terminé — ${fmt(msg.total)} dossier${msg.total > 1 ? "s" : ""} traité${msg.total > 1 ? "s" : ""}`;
      addLog("✓ Import terminé", "sqrrl-log-ok");
    }
  };

  es.onerror = () => {
    if (finished) return;
    finish();
    bar.style.background = "var(--background-flat-error)";
    $("progress-title").textContent = "✗ Connexion interrompue";
    toast("La connexion avec le serveur a été interrompue. Relancez l'import (les doublons seront gérés).", "error");
  };
});

const plural = (n, word) => `${n} ${word}${n > 1 ? "s" : ""}`;

function renderTableStats(tableStats) {
  $("table-stats").innerHTML = Object.values(tableStats)
    .map(
      (s) => `
    <div class="sqrrl-table-stat">
      <span class="sqrrl-table-stat-name">${esc(s.table)}</span>
      <ul class="fr-badges-group">
        <li><p class="fr-badge fr-badge--sm fr-badge--success">${plural(s.imported, "importé")}</p></li>
        <li><p class="fr-badge fr-badge--sm fr-badge--info">${plural(s.skipped, "ignoré")}</p></li>
        <li><p class="fr-badge fr-badge--sm ${s.errors ? "fr-badge--error" : "fr-badge--no-icon"}">${plural(s.errors, "erreur")}</p></li>
      </ul>
    </div>`,
    )
    .join("");
}

function addLog(text, cls) {
  const log = $("progress-log");
  // Une ligne « Dossier #… » en attente est remplacée par son résultat
  const last = log.lastElementChild;
  const el = last && last.dataset.pending === "1" ? last : document.createElement("div");
  el.dataset.pending = text.endsWith("…") ? "1" : "0";
  el.className = `sqrrl-log-entry ${cls}`;
  el.textContent = text;
  if (el !== last) log.appendChild(el);
  log.scrollTop = log.scrollHeight;
}
