"use strict";

const form = document.getElementById("ask-form");
const input = document.getElementById("question");
const button = document.getElementById("ask-button");
const counter = document.getElementById("counter");
const conversation = document.getElementById("conversation");
const template = document.getElementById("turn-template");

let maxChars = 300;
let examplesByLang = {};

// --- Interface language ------------------------------------------------------------------
// Only the page's own text is translated. Answers are written by the model in the language
// the question is asked in, whichever language the page shows.

const STRINGS = {
  en: {
    title: "Er fært? Road and weather check for Iceland",
    tagline: "Ask whether you can drive between places in Iceland. Answers come from live road conditions, weather stations and forecasts.",
    questionLabel: "Your question",
    placeholder: "e.g. Can I drive from Reykjavík to Akureyri right now?",
    ask: "Ask",
    examplesLabel: "Example questions",
    notOfficial: '<strong>Not an official source.</strong> Conditions change fast. Before you drive, check <a href="https://umferdin.is" rel="noopener" target="_blank">umferdin.is</a> or call 1777, and <a href="https://vedur.is" rel="noopener" target="_blank">vedur.is</a> for weather.',
    aiNote: "Answers are written by an AI model (Claude) from the data above and can contain mistakes.",
    working: "Working on it…",
    reading: "Reading the results…",
    writing: "Writing the answer…",
    tool_get_route_conditions: "Checking road conditions (Vegagerðin)",
    tool_get_route_weather: "Reading weather stations along the route",
    tool_get_route_forecast: "Fetching the forecast for your trip",
    tool_list_known_places: "Looking up place names",
    running: "Running {name}",
    answeredIn: "Answered in {s} s",
    charsLeft: "{n} characters left",
    networkError: "Couldn't reach the server. Check your connection and try again.",
    serverNo: "The server said no ({status}).",
  },
  is: {
    title: "Er fært? Færð og veður á vegum á Íslandi",
    tagline: "Spurðu hvort fært sé á milli staða á Íslandi. Svörin byggja á færð á vegum, veðurathugunum og veðurspám.",
    questionLabel: "Spurningin þín",
    placeholder: "t.d. Er fært frá Reykjavík til Akureyrar núna?",
    ask: "Spyrja",
    examplesLabel: "Dæmi um spurningar",
    notOfficial: '<strong>Ekki opinber heimild.</strong> Færð breytist hratt. Áður en þú leggur af stað skaltu skoða <a href="https://umferdin.is" rel="noopener" target="_blank">umferdin.is</a> eða hringja í 1777, og <a href="https://vedur.is" rel="noopener" target="_blank">vedur.is</a> fyrir veðrið.',
    aiNote: "Svörin eru skrifuð af gervigreind (Claude) út frá gögnunum hér að ofan og geta innihaldið villur.",
    working: "Vinn í þessu…",
    reading: "Les úr niðurstöðum…",
    writing: "Skrifa svarið…",
    tool_get_route_conditions: "Athuga færð á vegum (Vegagerðin)",
    tool_get_route_weather: "Les veðurstöðvar á leiðinni",
    tool_get_route_forecast: "Sæki veðurspá fyrir ferðina",
    tool_list_known_places: "Fletti upp staðarnöfnum",
    running: "Keyri {name}",
    answeredIn: "Svarað á {s} sek.",
    charsLeft: "{n} stafir eftir",
    networkError: "Náði ekki sambandi við þjóninn. Athugaðu tenginguna og reyndu aftur.",
    serverNo: "Þjónninn hafnaði beiðninni ({status}).",
  },
};

let lang = localStorage.getItem("erfaert-lang") === "is" ? "is" : "en";  // English by default

function t(key, vars = {}) {
  const text = STRINGS[lang][key] ?? STRINGS.en[key] ?? key;
  return text.replace(/\{(\w+)\}/g, (_, name) => String(vars[name] ?? ""));
}

function applyLanguage(next) {
  lang = next;
  localStorage.setItem("erfaert-lang", lang);
  document.documentElement.lang = lang;
  document.querySelectorAll("[data-i18n]").forEach((el) => { el.textContent = t(el.dataset.i18n); });
  document.querySelectorAll("[data-i18n-placeholder]").forEach((el) => { el.placeholder = t(el.dataset.i18nPlaceholder); });
  document.querySelectorAll("[data-i18n-aria]").forEach((el) => { el.setAttribute("aria-label", t(el.dataset.i18nAria)); });
  // Our own fixed strings (links in the footer), never model output.
  document.querySelectorAll("[data-i18n-html]").forEach((el) => { el.innerHTML = t(el.dataset.i18nHtml); });
  document.querySelectorAll(".lang-toggle button").forEach((b) => b.setAttribute("aria-pressed", String(b.dataset.lang === lang)));
  renderExamples();
  updateCounter();
}

function renderExamples() {
  const examples = document.getElementById("examples");
  examples.replaceChildren();
  for (const q of examplesByLang[lang] || []) {
    const chip = document.createElement("button");
    chip.type = "button";
    chip.className = "chip";
    chip.textContent = q;
    chip.addEventListener("click", () => { input.value = q; form.requestSubmit(); });
    examples.append(chip);
  }
}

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
  addStep("start", t("working"));

  let response;
  try {
    response = await fetch("/api/ask", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ question, lang }),
    });
  } catch {
    showError(answer, progress, t("networkError"));
    return;
  }
  if (!response.ok) {
    let message = t("serverNo", { status: response.status });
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
        addStep(`write${event.iteration}`, t("reading"));
      } else if (event.type === "text") {
        // The answer as it's being written. A new model call starts a fresh text.
        if (event.iteration !== streamIteration) {
          streamIteration = event.iteration;
          streamed = "";
          progress.querySelectorAll("li:not(.failed)").forEach((li) => li.classList.add("done"));
          addStep(`writing${event.iteration}`, t("writing"));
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
        const label = STRINGS[lang][`tool_${event.name}`] ? t(`tool_${event.name}`) : t("running", { name: event.name });
        addStep(`${event.name}${toolRound}`, label);
        steps[event.name] = steps[`${event.name}${toolRound}`];
      } else if (event.type === "tool_end") {
        steps[event.name]?.classList.add(event.is_error ? "failed" : "done");
      } else if (event.type === "answer") {
        progress.querySelectorAll("li:not(.failed)").forEach((li) => li.classList.add("done"));
        answer.classList.remove("streaming");
        answer.innerHTML = renderMarkdown(event.answer);  // the final text is authoritative
        meta.textContent = t("answeredIn", { s: event.duration_s.toLocaleString(lang === "is" ? "is-IS" : "en-GB") });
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
  counter.textContent = left < 60 ? t("charsLeft", { n: left }) : "";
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

document.querySelectorAll(".lang-toggle button").forEach((b) => {
  b.addEventListener("click", () => applyLanguage(b.dataset.lang));
});
applyLanguage(lang);

fetch("/api/info").then((r) => r.json()).then((info) => {
  maxChars = info.max_question_chars;
  input.maxLength = maxChars;
  examplesByLang = info.examples;
  renderExamples();
  const attribution = document.getElementById("attribution");
  for (const line of info.attribution) {
    const li = document.createElement("li");
    li.textContent = line;
    attribution.append(li);
  }
}).catch(() => { /* the page still works without examples */ });
