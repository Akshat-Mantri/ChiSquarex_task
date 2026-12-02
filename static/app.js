"use strict";

// ---------------------------------------------------------------------------
// Helpers. All lead/LLM content is inserted as text nodes via h(): never innerHTML.
// ---------------------------------------------------------------------------

const $ = (selector) => document.querySelector(selector);

function h(tag, attrs, ...children) {
  const node = document.createElement(tag);
  for (const [key, value] of Object.entries(attrs || {})) {
    if (value === null || value === undefined || value === false) continue;
    if (key === "class") node.className = value;
    else if (key.startsWith("on")) node.addEventListener(key.slice(2), value);
    else node.setAttribute(key, value === true ? "" : value);
  }
  for (const child of children.flat()) {
    if (child === null || child === undefined || child === false) continue;
    node.append(child instanceof Node ? child : document.createTextNode(String(child)));
  }
  return node;
}

async function api(path, options = {}) {
  let resp;
  try {
    resp = await fetch(path, options);
  } catch {
    throw new Error("Network error: the server may be waking up (free tier). Try again in a few seconds.");
  }
  const isJson = (resp.headers.get("content-type") || "").includes("application/json");
  const body = isJson ? await resp.json().catch(() => null) : null;
  if (!resp.ok) throw new Error(body?.message || `Request failed (HTTP ${resp.status}).`);
  return { status: resp.status, body };
}

function jsonRequest(method, data) {
  return { method, headers: { "Content-Type": "application/json" }, body: JSON.stringify(data) };
}

let toastTimer;
function toast(message, isError = false) {
  const box = $("#toast");
  box.textContent = message;
  box.className = isError ? "error" : "";
  box.hidden = false;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => { box.hidden = true; }, isError ? 7000 : 3500);
}

const STATUS_LABELS = {
  AUTO_QUALIFIED: "Auto-qualified", NEEDS_REVIEW: "Needs review", REJECTED: "Rejected", APPROVED: "Approved",
};

function badge(status, label) {
  const text = label || STATUS_LABELS[status] || status || "-";
  return h("span", { class: `badge s-${String(status || "").toLowerCase()}` }, text);
}

function formatTime(iso, compact = false) {
  const date = new Date(iso);
  if (Number.isNaN(date.getTime())) return "";
  return compact
    ? date.toLocaleString(undefined, { day: "numeric", month: "short", hour: "2-digit", minute: "2-digit" })
    : date.toLocaleString();
}

// ---------------------------------------------------------------------------
// Single lead form
// ---------------------------------------------------------------------------

const PRESETS = [
  {
    label: "FreightPulse (messy, legit)", source: "email",
    text: "fwd: hi!! got your contact from a friend. we run a 40-person logistics startup called FreightPulse (freightpulse.com) and our ops team is drowning in manual whatsapp orders. can we hop on a call this week? need to fix this before Q1. - Neha, neha@freightpulse.com",
  },
  {
    label: "Clinic (gmail, incomplete)", source: "dm",
    text: "hey do u guys build custom ai agents? we might need one for our clinic soon, let me know pricing. reach me at doc.rahul99@gmail.com",
  },
  {
    label: "Northstar Robotics", source: "email",
    text: "Hi, I'm Aarav from Northstar Robotics (northstar.ai). Need a custom workflow integration by next month, budget $12k. Reach me at aarav@northstar.ai",
  },
  { label: "Spam", source: "form", text: "BUY CHEAP FOLLOWERS NOW CLICK HERE!!!" },
];

function setupLeadForm() {
  const textarea = $("#raw-text");
  const counter = $("#char-count");
  const updateCount = () => { counter.textContent = `${textarea.value.length} / 10000`; };
  textarea.addEventListener("input", updateCount);

  for (const preset of PRESETS) {
    $("#presets").append(h("button", {
      type: "button", class: "chip",
      onclick: () => { textarea.value = preset.text; $("#source").value = preset.source; updateCount(); textarea.focus(); },
    }, preset.label));
  }

  $("#lead-form").addEventListener("submit", async (event) => {
    event.preventDefault();
    const rawText = textarea.value;
    if (!rawText.trim()) {
      toast("Paste some lead text first.", true);
      return;
    }
    const button = $("#submit-lead");
    const result = $("#lead-result");
    button.disabled = true;
    button.textContent = "Processing...";
    result.hidden = false;
    result.replaceChildren(h("p", { class: "muted" },
      "Extracting with the LLM and running live DNS + website checks (usually 3-8 s)..."));
    try {
      const { status, body } = await api("/api/ingest", jsonRequest("POST", { source: $("#source").value, raw_text: rawText }));
      renderLeadResult(body, status === 200 && body.duplicate);
      loadLeads();
    } catch (err) {
      result.replaceChildren(h("p", { class: "s-error badge" }, "Error"), h("p", null, err.message));
    } finally {
      button.disabled = false;
      button.textContent = "Process lead";
    }
  });
}

function renderLeadResult(lead, duplicate) {
  const e = lead.extracted;
  $("#lead-result").replaceChildren(
    h("div", null, badge(lead.status), " ",
      duplicate ? h("span", { class: "badge s-duplicate" }, "Duplicate: existing lead returned, no new LLM call") : null),
    h("p", null, lead.routing_reason),
    h("p", { class: "muted small" },
      `${e.intent} · urgency ${e.urgency} · confidence ${e.confidence_score.toFixed(2)}`,
      e.missing_fields.length ? ` · missing: ${e.missing_fields.join(", ")}` : ""),
  );
}

// ---------------------------------------------------------------------------
// Tabs + CSV upload with live batch progress
// ---------------------------------------------------------------------------

function setupTabs() {
  for (const tab of document.querySelectorAll(".tab")) {
    tab.addEventListener("click", () => {
      for (const other of document.querySelectorAll(".tab")) other.classList.toggle("active", other === tab);
      $("#tab-paste").hidden = tab.dataset.tab !== "paste";
      $("#tab-csv").hidden = tab.dataset.tab !== "csv";
    });
  }
}

function csvField(value) {
  return `"${value.replaceAll('"', '""')}"`;
}

function setupCsvUpload() {
  $("#sample-csv").addEventListener("click", (event) => {
    event.preventDefault();
    const lines = ["source,raw_text,external_id",
      ...PRESETS.map((p, i) => `${p.source},${csvField(p.text)},sample-${i + 1}`),
      'dm,"looking for help with a billing bug on our account, no email attached",sample-5',
      "email,,sample-6-empty-row"];
    const link = h("a", { href: URL.createObjectURL(new Blob([lines.join("\n")], { type: "text/csv" })),
                          download: "sample_leads.csv" });
    link.click();
    URL.revokeObjectURL(link.href);
  });

  $("#csv-form").addEventListener("submit", async (event) => {
    event.preventDefault();
    const file = $("#csv-file").files[0];
    if (!file) {
      toast("Choose a CSV file first.", true);
      return;
    }
    const form = new FormData();
    form.append("file", file);
    const button = $("#upload-csv");
    button.disabled = true;
    try {
      const { body } = await api("/api/batches", { method: "POST", body: form });
      $("#batch").hidden = false;
      $("#batch-notes").textContent = body.notes.length ? `Note: ${body.notes.join("; ")}` : "";
      pollBatch(body.batch_id);
    } catch (err) {
      toast(err.message, true);
    } finally {
      button.disabled = false;
    }
  });
}

let pollToken = 0;  // a newer upload cancels polling of the previous one

async function pollBatch(batchId) {
  const token = ++pollToken;
  let failures = 0;
  while (token === pollToken) {
    try {
      const { body } = await api(`/api/batches/${encodeURIComponent(batchId)}`);
      failures = 0;
      renderBatch(body);
      loadLeads();
      if (body.finished) {
        toast(`Batch finished: ${body.counts.DONE} processed, ${body.counts.DUPLICATE} duplicates, ${body.counts.FAILED} failed.`);
        return;
      }
    } catch (err) {
      failures += 1;
      $("#batch-summary").textContent = `Could not refresh progress (${err.message}). Retrying...`;
    }
    await new Promise((resolve) => setTimeout(resolve, failures ? 4000 : 2000));
  }
}

function renderBatch(batch) {
  const c = batch.counts;
  const finished = c.DONE + c.DUPLICATE + c.FAILED;
  $("#batch-bar").style.width = `${Math.round((finished / Math.max(batch.total_rows, 1)) * 100)}%`;
  $("#batch-summary").textContent = `${batch.filename}: ${finished} of ${batch.total_rows} rows finished ` +
    `(${c.DONE} processed, ${c.DUPLICATE} duplicates, ${c.FAILED} failed, ${c.PROCESSING} in progress, ${c.PENDING} queued)`;
  $("#batch-rows").replaceChildren(...batch.rows.map((row) => h("tr", null,
    h("td", null, row.row_number),
    h("td", null, badge(row.status, row.status.toLowerCase())),
    h("td", null, row.lead_status ? badge(row.lead_status) : "-"),
    h("td", { class: "small" },
      row.error ? h("span", { class: "error-text" }, row.error) : null,
      row.duplicate_of_row ? `same as row ${row.duplicate_of_row}` : null,
      row.status === "DUPLICATE" && !row.duplicate_of_row ? "already ingested earlier" : null,
      row.warnings.length ? h("div", { class: "muted" }, row.warnings.join("; ")) : null),
    h("td", { class: "clip", title: row.preview }, row.preview || "(empty)"),
  )));
}

// ---------------------------------------------------------------------------
// Dashboard: filter tabs, search, paging, export of the current view
// ---------------------------------------------------------------------------

const FILTERS = [
  ["ALL", "All"], ["AUTO_QUALIFIED", "Auto-qualified"], ["NEEDS_REVIEW", "Needs review"],
  ["APPROVED", "Approved"], ["REJECTED", "Rejected"],
];
const view = { status: "ALL", q: "", offset: 0, limit: 25 };
let loadSeq = 0;  // ignore responses that arrive after a newer request

function viewParams(extra = {}) {
  const params = new URLSearchParams({ status: view.status, ...extra });
  if (view.q) params.set("q", view.q);
  return params;
}

async function loadLeads() {
  const seq = ++loadSeq;
  const params = viewParams({ limit: view.limit, offset: view.offset });
  $("#export").href = `/api/leads/export.csv?${viewParams()}`;
  try {
    const { body } = await api(`/api/leads?${params}`);
    if (seq !== loadSeq) return;
    renderFilters(body.counts);
    renderLeads(body);
  } catch (err) {
    if (seq !== loadSeq) return;
    $("#leads").replaceChildren(h("tr", null, h("td", { colspan: 10, class: "empty" }, `Could not load leads: ${err.message}`)));
  }
}

function renderFilters(counts) {
  $("#filters").replaceChildren(...FILTERS.map(([status, label]) => h("button", {
    type: "button", role: "tab", class: `chip filter${view.status === status ? " active" : ""}`,
    onclick: () => { view.status = status; view.offset = 0; loadLeads(); },
  }, label, h("span", { class: "count" }, counts[status] ?? 0))));
}

function renderLeads({ items, total }) {
  if (!items.length) {
    const message = view.q || view.status !== "ALL" ? "No leads match this view." : "No leads yet: try a sample above.";
    $("#leads").replaceChildren(h("tr", null, h("td", { colspan: 10, class: "empty" }, message)));
  } else {
    $("#leads").replaceChildren(...items.map((lead) => h("tr", { onclick: () => openLead(lead.lead_id), tabindex: 0,
      onkeydown: (e) => { if (e.key === "Enter") openLead(lead.lead_id); } },
      h("td", { class: "small nowrap", title: formatTime(lead.created_at) }, formatTime(lead.created_at, true)),
      h("td", null, badge(lead.status)),
      h("td", null, lead.contact_name || lead.email || h("span", { class: "muted" }, "-"),
        lead.contact_name && lead.email ? h("div", { class: "muted small" }, lead.email) : null),
      h("td", null, lead.company_name || h("span", { class: "muted" }, "-")),
      h("td", null, lead.intent),
      h("td", null, lead.urgency),
      h("td", null, typeof lead.confidence_score === "number" ? lead.confidence_score.toFixed(2) : "-"),
      h("td", { class: "small" }, lead.channel),
      h("td", null, lead.webhook_status === "NONE" ? h("span", { class: "muted" }, "-")
        : badge(lead.webhook_status, lead.webhook_status.toLowerCase().replace("_", " "))),
      h("td", { class: "clip", title: lead.summary || "" }, lead.summary || ""),
    )));
  }
  const first = total ? view.offset + 1 : 0;
  $("#page-info").textContent = `${first}-${Math.min(view.offset + view.limit, total)} of ${total}`;
  $("#prev").disabled = view.offset === 0;
  $("#next").disabled = view.offset + view.limit >= total;
}

function setupDashboard() {
  let debounce;
  $("#search").addEventListener("input", (event) => {
    clearTimeout(debounce);
    debounce = setTimeout(() => { view.q = event.target.value.trim(); view.offset = 0; loadLeads(); }, 300);
  });
  $("#refresh").addEventListener("click", loadLeads);
  $("#prev").addEventListener("click", () => { view.offset = Math.max(0, view.offset - view.limit); loadLeads(); });
  $("#next").addEventListener("click", () => { view.offset += view.limit; loadLeads(); });
  loadLeads();
}

// ---------------------------------------------------------------------------
// Lead detail drawer: everything about one lead, including the audit trace
// ---------------------------------------------------------------------------

const FIELD_LABELS = {
  contact_name: "Contact name", email: "Email", company_name: "Company", company_domain: "Company domain",
  intent: "Intent", urgency: "Urgency", budget: "Budget", summary: "Summary",
};
let currentLead = null;

async function openLead(leadId) {
  $("#drawer").hidden = false;
  $("#backdrop").hidden = false;
  $("#drawer-body").replaceChildren(h("p", { class: "muted" }, "Loading..."));
  try {
    const { body } = await api(`/api/leads/${encodeURIComponent(leadId)}`);
    currentLead = body;
    renderDrawer(body);
  } catch (err) {
    $("#drawer-body").replaceChildren(h("p", { class: "error-text" }, err.message));
  }
}

function closeDrawer() {
  $("#drawer").hidden = true;
  $("#backdrop").hidden = true;
  currentLead = null;
}

function kv(rows) {
  return h("dl", { class: "kv" }, rows.flatMap(([label, value]) => [h("dt", null, label), h("dd", null, value)]));
}

function shown(value) {
  return value === null || value === undefined || value === "" ? h("span", { class: "missing" }, "not found") : value;
}

function yesNo(value) {
  return value ? "yes" : "no";
}

function renderDrawer(lead) {
  const e = lead.extracted;
  $("#drawer-body").replaceChildren(
    h("div", { class: "lead-title" }, badge(lead.status),
      h("h2", null, e.contact_name || e.email || e.company_name || "Unnamed lead")),
    h("p", { class: "muted small" },
      `${lead.lead_id} · received ${formatTime(lead.created_at)} via ${lead.channel} (source: ${lead.source})`,
      lead.external_id ? ` · external id ${lead.external_id}` : "",
      lead.duplicate ? " · duplicate" : ""),
    h("div", { class: "callout" }, h("strong", null, "Routing: "), lead.routing_reason),
    h("div", { id: "review-actions" }),

    h("h3", null, "Extracted fields"),
    h("div", { id: "extracted-fields" }, renderExtracted(lead)),

    h("h3", null, "Live enrichment"),
    renderEnrichment(lead.enrichment),

    h("h3", null, "Outbound webhook"),
    renderWebhook(lead),

    h("h3", null, "Raw input"),
    h("pre", { class: "raw" }, lead.raw_text),

    h("h3", null, "Execution trace"),
    h("ol", { class: "timeline" }, lead.trace.map((event) => h("li", { class: `t-${event.status}` },
      h("div", null, h("strong", null, event.step), " ", badge(event.status, event.status)),
      h("div", { class: "detail" }, event.detail),
      h("div", { class: "meta" }, formatTime(event.ts),
        event.duration_ms !== null && event.duration_ms !== undefined ? ` · ${event.duration_ms} ms` : "")))),

    h("details", null, h("summary", null, "Extracted JSON"),
      h("pre", { class: "raw" }, JSON.stringify(lead.extracted, null, 2))),
  );
  renderLeadActions(lead);
}

const ENUMS = { intent: ["SALES", "PARTNERSHIP", "SUPPORT", "SPAM", "UNKNOWN"], urgency: ["HIGH", "MEDIUM", "LOW"] };

function renderExtracted(lead) {
  if (lead.status === "NEEDS_REVIEW") return renderEditForm(lead);
  const e = lead.extracted;
  return h("div", null,
    kv([
      ...Object.keys(FIELD_LABELS).map((field) => [FIELD_LABELS[field], shown(e[field])]),
      ["Confidence", e.confidence_score.toFixed(2)],
      ["Missing fields", e.missing_fields.length ? e.missing_fields.join(", ") : "none"],
      ["LLM extraction", lead.llm_ok ? "ok" : "failed or skipped (see trace)"],
    ]));
}

function renderEditForm(lead) {
  const e = lead.extracted;
  const inputs = {};
  const rows = Object.entries(FIELD_LABELS).map(([field, label]) => {
    let input;
    if (ENUMS[field]) {
      input = h("select", { id: `edit-${field}` }, ENUMS[field].map((v) => h("option", { value: v, selected: e[field] === v }, v)));
    } else if (field === "summary") {
      input = h("textarea", { id: `edit-${field}`, rows: 2, maxlength: 500 });
      input.value = e[field] || "";
    } else {
      input = h("input", { type: "text", id: `edit-${field}`, placeholder: "not found" });
      input.value = e[field] || "";
    }
    inputs[field] = input;
    return [h("label", { for: `edit-${field}` }, label), input];
  });
  const message = h("p", { class: "small" });
  const save = h("button", { type: "submit", class: "btn secondary" }, "Save changes");
  return h("form", { class: "edit-form", onsubmit: async (event) => {
    event.preventDefault();
    const changes = {};
    for (const [field, input] of Object.entries(inputs)) {
      const value = input.value.trim() || null;
      if (value !== (e[field] ?? null)) changes[field] = value;
    }
    if (!Object.keys(changes).length) {
      message.textContent = "Nothing changed.";
      return;
    }
    save.disabled = true;
    message.textContent = "Saving (email/domain changes re-run live enrichment)...";
    try {
      const { body } = await api(`/api/leads/${encodeURIComponent(lead.lead_id)}`, jsonRequest("PATCH", changes));
      currentLead = body;
      renderDrawer(body);
      loadLeads();
      toast("Changes saved. Status is unchanged until you approve or reject.");
    } catch (err) {
      message.textContent = err.message;
      message.className = "small error-text";
      save.disabled = false;
    }
  } },
    h("div", { class: "edit-grid" }, rows.flat()),
    h("p", { class: "muted small" }, `Confidence ${e.confidence_score.toFixed(2)} · missing: `,
      e.missing_fields.length ? e.missing_fields.join(", ") : "none"),
    h("div", { class: "form-actions" }, message, save));
}

async function leadAction(path, method, successMessage) {
  const lead = currentLead;
  try {
    const { body } = await api(`/api/leads/${encodeURIComponent(lead.lead_id)}${path}`, { method });
    toast(successMessage);
    await openLead(lead.lead_id);
    loadLeads();
    return body;
  } catch (err) {
    toast(err.message, true);
    return null;
  }
}

function refreshLeadSoon(leadId) {
  // The webhook is delivered in the background after approval: show its result when it lands.
  for (const delay of [1500, 5000]) {
    setTimeout(() => { if (currentLead?.lead_id === leadId) openLead(leadId); }, delay);
  }
}

function renderLeadActions(lead) {
  if (lead.status === "NEEDS_REVIEW") {
    $("#review-actions").replaceChildren(h("div", { class: "actions" },
      h("button", { type: "button", class: "btn", onclick: async (ev) => {
        ev.target.disabled = true;
        if (await leadAction("/approve", "POST", "Approved. Sending the webhook...")) refreshLeadSoon(lead.lead_id);
      } }, "Approve"),
      h("button", { type: "button", class: "btn danger", onclick: (ev) => {
        ev.target.disabled = true;
        leadAction("/reject", "POST", "Rejected.");
      } }, "Reject"),
      h("span", { class: "muted small" }, "Edit fields below first if needed.")));
  }
  if (lead.status === "AUTO_QUALIFIED" || lead.status === "APPROVED") {
    const label = lead.webhook_status === "DELIVERED" ? "Resend webhook" : "Retry webhook";
    $("#webhook-actions").replaceChildren(" ", h("button", { type: "button", class: "btn secondary small",
      onclick: async (ev) => {
        ev.target.disabled = true;
        const body = await leadAction("/webhook/retry", "POST", "Webhook attempt finished.");
        if (body && !body.attempt?.ok) toast(`Delivery failed: ${body.attempt?.error || "see attempts"}`, true);
      } }, label));
  }
}

function renderEnrichment(en) {
  return h("div", null,
    kv([
      ["Email domain valid (DNS)", yesNo(en.domain_valid)],
      ["Free email provider", yesNo(en.is_free_email)],
      ["Website live", yesNo(en.website_live)],
      ["Website status code", en.website_status_code ?? "-"],
      ["Website title", shown(en.website_title)],
      ["Errors", en.enrichment_errors.length
        ? h("ul", { class: "small" }, en.enrichment_errors.map((err) => h("li", null, err))) : "none"],
    ]));
}

function renderWebhook(lead) {
  const attempts = lead.webhook_attempts;
  return h("div", null,
    h("p", null, "Status: ", lead.webhook_status === "NONE" ? "nothing to send for this status"
      : badge(lead.webhook_status, lead.webhook_status.toLowerCase().replace("_", " ")),
      h("span", { id: "webhook-actions" })),
    attempts.length ? h("div", { class: "table-wrap" }, h("table", { class: "table" },
      h("thead", null, h("tr", null, ["Time", "Event", "Trigger", "Result", "Duration"].map((c) => h("th", null, c)))),
      h("tbody", null, attempts.map((a) => h("tr", null,
        h("td", { class: "small nowrap" }, formatTime(a.ts, true)),
        h("td", { class: "small" }, a.event, h("div", { class: "muted" }, a.url)),
        h("td", { class: "small" }, a.trigger),
        h("td", { class: "small" }, a.ok ? badge("ok", `HTTP ${a.status_code}`) : h("span", { class: "error-text" }, a.error)),
        h("td", { class: "small" }, `${a.duration_ms} ms`)))))) : null);
}

function setupDrawer() {
  $("#close-drawer").addEventListener("click", closeDrawer);
  $("#backdrop").addEventListener("click", closeDrawer);
  document.addEventListener("keydown", (event) => { if (event.key === "Escape" && !$("#drawer").hidden) closeDrawer(); });
}

// ---------------------------------------------------------------------------
// Webhook settings dialog
// ---------------------------------------------------------------------------

function settingsMessage(text, isError = false) {
  const box = $("#settings-message");
  box.textContent = text;
  box.className = isError ? "small error-text" : "small";
}

function renderSettings(settings) {
  $("#webhook-current").textContent = settings.webhook_configured ? settings.webhook_url_masked : "not configured";
}

async function saveWebhook(url) {
  try {
    const { body } = await api("/api/settings", jsonRequest("PUT", { webhook_url: url }));
    renderSettings(body);
    $("#webhook-url").value = "";
    settingsMessage(url ? "Saved. New qualified/approved leads will be sent here." : "Webhook removed.");
  } catch (err) {
    settingsMessage(err.message, true);
  }
}

function setupSettings() {
  $("#open-settings").addEventListener("click", async () => {
    settingsMessage("");
    $("#settings").showModal();
    try {
      renderSettings((await api("/api/settings")).body);
    } catch (err) {
      settingsMessage(err.message, true);
    }
  });
  $("#settings-form").addEventListener("submit", (event) => {
    event.preventDefault();
    const url = $("#webhook-url").value.trim();
    if (!url) {
      settingsMessage("Enter a URL, or use Remove to clear it.", true);
      return;
    }
    saveWebhook(url);
  });
  $("#webhook-clear").addEventListener("click", () => saveWebhook(null));
  $("#webhook-test").addEventListener("click", async (event) => {
    event.target.disabled = true;
    settingsMessage("Sending test...");
    try {
      const { body } = await api("/api/settings/webhook/test", { method: "POST" });
      settingsMessage(body.ok ? `Delivered: HTTP ${body.status_code} in ${body.duration_ms} ms.`
        : `Delivery failed: ${body.error}`, !body.ok);
    } catch (err) {
      settingsMessage(err.message, true);
    } finally {
      event.target.disabled = false;
    }
  });
}

document.addEventListener("DOMContentLoaded", () => {
  setupLeadForm();
  setupTabs();
  setupCsvUpload();
  setupDashboard();
  setupDrawer();
  setupSettings();
});
