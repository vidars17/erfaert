"use strict";

const form = document.getElementById("ask-form");
const input = document.getElementById("question");
const button = document.getElementById("ask-button");
const counter = document.getElementById("counter");
const conversation = document.getElementById("conversation");
const template = document.getElementById("turn-template");

let maxChars = 300;

const TOOL_LABELS = {
  get_route_conditions: "Checking road conditions (Vegagerðin)",
  get_route_weather: "Reading weather stations along the route",
  get_route_forecast: "Fetching the forecast for your trip",
  list_known_places: "Looking up place names",
};

// --- Rendering ---------------------------------------------------------------------------
// The answer is model output that can quote text from external feeds, so it is treated as
// untrusted: everything is escaped first, and only a few markdown patterns are turned into
// HTML afterwards. No raw HTML from the answer ever reaches the page.

function escapeHtml(text) {
  return text.replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
}

function inline(text) {
  return escapeHtml(text)
    .replace(/\*\*(.+?)\*\*/g, "<strong>$1</strong>")
    .replace(/`([^`]+)`/g, "<code>$1</code>");
}

function renderMarkdown(text) {
  const html = [];
  let list = [];   // stack of open list indents
  let para = [];
  const flushPara = () => { if (para.length) { html.push(`<p>${para.map(inline).join("<br>")}</p>`); para = []; } };
  const closeLists = (depth = 0) => { while (list.length > depth) { html.push("</ul>"); list.pop(); } };

  for (const raw of text.split("\n")) {
    const item = raw.match(/^(\s*)[-*]\s+(.*)$/);
    if (item) {
      flushPara();
      const depth = Math.floor(item[1].length / 2) + 1;
      if (depth > list.length) { while (list.length < depth) { html.push("<ul>"); list.push(depth); } }
      else closeLists(depth);
      html.push(`<li>${inline(item[2])}</li>`);
    } else if (raw.trim() === "") {
      flushPara(); closeLists();
    } else {
      closeLists();
      para.push(raw.trim());
    }
  }
  flushPara(); closeLists();
  return html.join("");
}

// --- Talking to the API ------------------------------------------------------------------

async function ask(question) {
  const turn = template.content.firstElementChild.cloneNode(true);
  turn.querySelector(".question").textContent = question;
  const progress = turn.querySelector(".progress");
  const answer = turn.querySelector(".answer");
  const meta = turn.querySelector(".meta");
  conversation.prepend(turn);

  const steps = {};
  const addStep = (key, label) => {
    const li = document.createElement("li");
    li.textContent = label;
    progress.append(li);
    steps[key] = li;
  };
  addStep("start", "Working on it…");

  let response;
  try {
    response = await fetch("/api/ask", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ question }),
    });
  } catch {
    showError(answer, progress, "Couldn't reach the server. Check your connection and try again.");
    return;
  }
  if (!response.ok) {
    let message = `The server said no (${response.status}).`;
    try { const body = await response.json(); if (typeof body.detail === "string") message = body.detail; } catch { /* keep default */ }
    showError(answer, progress, message);
    return;
  }

  // The response is a server-sent event stream: "data: {...}\n\n" per event.
  const reader = response.body.getReader();
  const decoder = new TextDecoder();
  let buffer = "";
  let toolRound = 0;
  let streamed = "";        // answer text received so far, for the current model call
  let streamIteration = 0;
  for (;;) {
    const { value, done } = await reader.read();
    if (done) break;
    buffer += decoder.decode(value, { stream: true });
    let cut;
    while ((cut = buffer.indexOf("\n\n")) >= 0) {
      const chunk = buffer.slice(0, cut);
      buffer = buffer.slice(cut + 2);
      if (!chunk.startsWith("data: ")) continue;
      const event = JSON.parse(chunk.slice(6));
      if (event.type === "thinking" && event.iteration > 1) {
        steps.start?.classList.add("done");
        addStep(`write${event.iteration}`, "Reading the results…");
      } else if (event.type === "text") {
        // The answer as it's being written. A new model call starts a fresh text.
        if (event.iteration !== streamIteration) {
          streamIteration = event.iteration;
          streamed = "";
          progress.querySelectorAll("li:not(.failed)").forEach((li) => li.classList.add("done"));
          addStep(`writing${event.iteration}`, "Writing the answer…");
        }
        streamed += event.text;
        answer.innerHTML = renderMarkdown(streamed);
        answer.classList.add("streaming");
      } else if (event.type === "tool_start") {
        if (streamed) {
          // Text written before deciding to call more tools isn't the answer: clear it.
          streamed = "";
          answer.innerHTML = "";
          answer.classList.remove("streaming");
          steps[`writing${streamIteration}`]?.remove();
        }
        steps.start?.classList.add("done");
        toolRound += 1;
        addStep(`${event.name}${toolRound}`, TOOL_LABELS[event.name] || `Running ${event.name}`);
        steps[event.name] = steps[`${event.name}${toolRound}`];
      } else if (event.type === "tool_end") {
        steps[event.name]?.classList.add(event.is_error ? "failed" : "done");
      } else if (event.type === "answer") {
        progress.querySelectorAll("li:not(.failed)").forEach((li) => li.classList.add("done"));
        answer.classList.remove("streaming");
        answer.innerHTML = renderMarkdown(event.answer);  // the final text is authoritative
        meta.textContent = `Answered in ${event.duration_s} s`;
        meta.classList.add("fade-in");
      } else if (event.type === "error") {
        showError(answer, progress, event.message);
      }
    }
  }
}

function showError(answer, progress, message) {
  progress.querySelectorAll("li:not(.done)").forEach((li) => li.classList.add("failed"));
  answer.innerHTML = "";
  const p = document.createElement("p");
  p.className = "error";
  p.textContent = message;
  answer.append(p);
}

// --- Page wiring -------------------------------------------------------------------------

function updateCounter() {
  const left = maxChars - input.value.length;
  counter.textContent = left < 60 ? `${left} characters left` : "";
}

form.addEventListener("submit", async (e) => {
  e.preventDefault();
  const question = input.value.trim();
  if (!question || button.disabled) return;
  button.disabled = true;
  input.value = "";
  updateCounter();
  try { await ask(question); } finally { button.disabled = false; input.focus(); }
});

input.addEventListener("keydown", (e) => {
  if (e.key === "Enter" && !e.shiftKey) { e.preventDefault(); form.requestSubmit(); }
});
input.addEventListener("input", updateCounter);

fetch("/api/info").then((r) => r.json()).then((info) => {
  maxChars = info.max_question_chars;
  input.maxLength = maxChars;
  const examples = document.getElementById("examples");
  for (const q of info.examples) {
    const chip = document.createElement("button");
    chip.type = "button";
    chip.className = "chip";
    chip.textContent = q;
    chip.addEventListener("click", () => { input.value = q; form.requestSubmit(); });
    examples.append(chip);
  }
  const attribution = document.getElementById("attribution");
  for (const line of info.attribution) {
    const li = document.createElement("li");
    li.textContent = line;
    attribution.append(li);
  }
}).catch(() => { /* the page still works without examples */ });
