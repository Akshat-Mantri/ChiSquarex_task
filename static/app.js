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

function formatTime(iso) {
  const date = new Date(iso);
  return Number.isNaN(date.getTime()) ? "" : date.toLocaleString();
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

document.addEventListener("DOMContentLoaded", () => {
  setupLeadForm();
  setupTabs();
  setupCsvUpload();
});
