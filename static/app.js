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

document.addEventListener("DOMContentLoaded", () => {
  setupLeadForm();
});
