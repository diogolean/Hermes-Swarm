const tools = ["web", "memory", "todo", "clarify", "file", "terminal", "vision"];
const state = {
  agents: [],
  current: "general",
  model: "deepseek-flash",
  creating: false,
  transcript: [],
  transcriptPaging: { hasMore: false, loadingOlder: false },
  transcriptCache: {},
  transcriptScrollPending: false,
  conversation: "",
  convSource: "",
  expandedUser: new Set(),
  catalog: { models: [], favorites: [], chat_models: [], curated: [], tiers: [] },
  agentModels: { principal: "deepseek-flash", qa: "deepseek-flash", qa_enabled: false, qa_rounds: 1, available: [] },
  showAllModels: false,
  tierModalKind: "reasoning",
};
let lastRetry = null;
let lastFix = null;
const activeChats = {};
let runLogPollTimer = 0;
let captainTimer = 0;
let terminalPoll = 0;
let captainSwarmPoll = 0;
let cockpitPty = {
  term: null,
  fit: null,
  ws: null,
  session: "",
  connected: false,
  fallback: false,
  latency: 0,
  pingTimer: 0,
  resizeObs: null,
  opening: false,
  retries: 0,
  closing: false,
  fitTimer: 0,
};
const KNOWN_MODELS = {
  "deepseek-flash": "DeepSeek V4 Flash",
  "deepseek-v4-pro": "DeepSeek V4 Pro",
  "gemini-2.5-flash": "Gemini 2.5 Flash",
  "gemini-2.5-flash-lite": "Gemini 2.5 Flash-Lite",
  "gemini-3.5-flash-lite": "Gemini 3.5 Flash-Lite",
  "gemini-3.8-flash": "Gemini 3.8 Flash",
  "gemini-4-hydrogen": "Gemini 4 Hydrogen · Google",
};

const $ = (id) => document.getElementById(id);

function applyTheme(mode) {
  const theme = mode === "light" ? "light" : "dark";
  document.documentElement.dataset.theme = theme;
  localStorage.setItem("swarm-theme", theme);
  const meta = document.querySelector('meta[name="theme-color"]');
  if (meta) meta.content = theme === "light" ? "#e8edf1" : "#000000";
  const toggle = $("theme-toggle");
  if (toggle) {
    const light = theme === "light";
    toggle.title = light ? "Dark mode" : "Light mode";
    toggle.setAttribute("aria-label", light ? "Switch to dark mode" : "Switch to light mode");
  }
}

function setComposerBusy(busy) {
  $("composer")?.classList.toggle("is-busy", busy);
  $("chat-stop")?.classList.toggle("is-live", busy);
}

function currentChat() {
  return activeChats[state.current] || null;
}

// Bots whose current turn the operator stopped: late media progress must not revive the loader.
const stoppedSynthAgents = {};

function markSynthStopped(agentId) {
  const id = String(agentId || "");
  if (!id) return;
  stoppedSynthAgents[id] = Date.now() / 1000;
  const slot = agentSlot(id);
  slot.synth = null;
  slot.batchTotal = 0;
  if (slot.liveStep && slot.liveStep.phase === "notice") slot.liveStep = null;
  if (id === state.current) {
    stopSynthCanvas();
    drawTranscript({ preserveScroll: true });
  }
  if (!activeChats[id] || (activeChats[id] && activeChats[id].stopping)) {
    if (id === state.current) setComposerBusy(false);
  }
}

function clearSynthStopped(agentId) {
  delete stoppedSynthAgents[String(agentId || "")];
}

function synthStoppedFor(agentId) {
  return Object.prototype.hasOwnProperty.call(stoppedSynthAgents, String(agentId || ""));
}

async function stopActiveChat() {
  const chat = currentChat();
  if (chat && !chatViewIsVisible(chat)) {
    setComposerBusy(false);
    return;
  }
  if (!chat) {
    // Nothing tracked as running, but a stale loader / Stop state may still be on screen: reset it.
    if (state.current) markSynthStopped(state.current);
    setComposerBusy(false);
    return;
  }
  if (chat.stopping) return;
  chat.stopping = true;
  chat.endWatch?.();
  chat.abort.abort();
  markSynthStopped(chat.agent);
  setStatus("Stopping…");
  try {
    await api("/api/chat/cancel", {
      method: "POST",
      body: JSON.stringify({ id: chat.progress, agent: chat.agent }),
    });
  } catch (error) {
    /* server may already be done */
  }
  holdStatus("Stopped");
  delete activeChats[chat.agent];
  markSynthStopped(chat.agent);
  syncConvBusy();
}

applyTheme(localStorage.getItem("swarm-theme") || "dark");
$("theme-toggle")?.addEventListener("click", () => {
  applyTheme(document.documentElement.dataset.theme === "light" ? "dark" : "light");
});
$("chat-stop")?.addEventListener("click", () => stopActiveChat());

$("conv-new")?.addEventListener("click", () => startNewChat());
$("conv-toggle")?.addEventListener("click", async () => {
  const panel = $("conv-panel");
  if (!panel) return;
  const open = panel.hidden;
  panel.hidden = !open;
  $("conv-toggle").setAttribute("aria-expanded", open ? "true" : "false");
  if (open) {
    try {
      await loadConversations();
    } catch (error) {
      setStatus(error.message || "Could not list conversations.", true);
    }
  }
});
document.querySelectorAll(".conv-filter").forEach((button) => {
  button.addEventListener("click", async () => {
    state.convSource = button.dataset.convSource || "";
    document.querySelectorAll(".conv-filter").forEach((item) => item.classList.toggle("is-active", item === button));
    try {
      await loadConversations();
    } catch (error) {
      setStatus(error.message || "Could not list conversations.", true);
    }
  });
});

let micRecorder = null;
let micChunks = [];
let micStream = null;
let micTimer = 0;
let micTranscribing = false;
let micSendAfterStop = false;
const MIC_LIMIT_MS = 120000;

function resetMic() {
  window.clearTimeout(micTimer);
  micTimer = 0;
  micRecorder = null;
  micChunks = [];
  if (micStream) {
    micStream.getTracks().forEach((track) => track.stop());
    micStream = null;
  }
  const button = $("mic");
  if (!button) return;
  button.classList.remove("is-recording");
  button.setAttribute("aria-pressed", "false");
  button.disabled = false;
}

function micError(text) {
  resetMic();
  setStatus(text, true);
}

function appendTranscript(text) {
  const box = $("message");
  if (!box) return text;
  const current = box.value.trim();
  box.value = current ? `${box.value.replace(/\s*$/, "")}\n${text}` : text;
  growMessage();
  box.focus();
  return box.value;
}

async function uploadMic(blob) {
  resetMic();
  if (!blob || !blob.size) throw new Error("The recording was empty.");
  if (blob.size > 24 * 1024 * 1024) throw new Error("Audio is too large.");
  const body = new FormData();
  const ext = (blob.type || "").includes("mp4") ? "m4a" : "webm";
  body.append("audio", blob, `speech.${ext}`);
  setStatus("Transcribing…");
  const response = await fetch("/api/transcribe", { method: "POST", credentials: "same-origin", body });
  const raw = await response.text();
  let data = {};
  try {
    data = raw ? JSON.parse(raw) : {};
  } catch (error) {
    data = {};
  }
  if (!response.ok) throw new Error((data && data.error) || "Transcription failed.");
  const text = String(data.text || "").trim();
  if (!text) throw new Error("Could not transcribe the audio.");
  return text;
}

function stopMic() {
  window.clearTimeout(micTimer);
  micTimer = 0;
  if (micRecorder && micRecorder.state === "recording") micRecorder.stop();
  else resetMic();
}

$("mic")?.addEventListener("click", async () => {
  if (micTranscribing) return;
  if (micRecorder && micRecorder.state === "recording") {
    micSendAfterStop = false;
    stopMic();
    return;
  }
  if (!navigator.mediaDevices?.getUserMedia || typeof MediaRecorder === "undefined") {
    setStatus("This browser cannot record audio here.", true);
    return;
  }
  try {
    micStream = await navigator.mediaDevices.getUserMedia({ audio: true });
  } catch (error) {
    micError("Could not use the microphone.");
    return;
  }
  const mime = MediaRecorder.isTypeSupported("audio/webm;codecs=opus")
    ? "audio/webm;codecs=opus"
    : MediaRecorder.isTypeSupported("audio/mp4")
      ? "audio/mp4"
      : "";
  try {
    micRecorder = mime ? new MediaRecorder(micStream, { mimeType: mime }) : new MediaRecorder(micStream);
  } catch (error) {
    micError("This browser cannot record audio here.");
    return;
  }
  micChunks = [];
  micRecorder.addEventListener("dataavailable", (event) => {
    if (event.data && event.data.size) micChunks.push(event.data);
  });
  micRecorder.addEventListener("stop", () => {
    const blob = new Blob(micChunks, { type: micRecorder?.mimeType || "audio/webm" });
    const sendNow = micSendAfterStop;
    micTranscribing = true;
    uploadMic(blob).then((text) => {
      const combined = appendTranscript(text);
      if (!sendNow) {
        setStatus("");
        return;
      }
      return sendComposerMessage(combined, pendingFiles.slice());
    }).catch((error) => {
      setStatus(error.message || "Transcription failed.", true);
    }).finally(() => {
      micTranscribing = false;
      micSendAfterStop = false;
    });
  });
  micRecorder.start();
  $("mic").classList.add("is-recording");
  $("mic").setAttribute("aria-pressed", "true");
  setStatus("Recording… tap again to stop");
  micTimer = window.setTimeout(() => stopMic(), MIC_LIMIT_MS);
});

function escapeHtml(text) {
  return text.replace(/[&<>"']/g, (ch) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[ch]));
}

function imageCard(name) {
  const file = String(name || "").split("/").pop() || "image.jpg";
  const view = `/api/media/file?name=${encodeURIComponent(name)}`;
  const save = `${view}&download=1`;
  return `<figure class="gen-image"><button type="button" class="gen-open" data-full="${escapeHtml(view)}" data-alt="${escapeHtml(file)}"><img class="chat-image" src="${escapeHtml(view)}" alt="${escapeHtml(file)}" loading="lazy"></button><a class="gen-download" href="${escapeHtml(save)}" download="${escapeHtml(file)}">Download</a></figure>`;
}

function imageGroup(names) {
  const cards = names.map((name) => imageCard(name)).join("");
  if (names.length < 2) return `<div class="gen-single">${cards}</div>`;
  const files = encodeURIComponent(names.join(","));
  return `<div class="gen-grid">${cards}</div><p class="gen-zip"><a class="gen-download gen-download-all" href="/api/media/zip?files=${files}">Download all (.zip)</a></p>`;
}

function renderImageRuns(text) {
  const pattern = /\[\[civitai-image:(\d{4}-\d{2}-\d{2}\/[A-Za-z0-9._-]+)\]\]|\[\[herdz-image:([A-Za-z0-9_./-]+)\]\]/g;
  let html = "";
  let cursor = 0;
  let run = [];
  let runFrom = 0;
  let previousEnd = 0;
  const flush = (end) => {
    if (!run.length) return;
    html += text.slice(cursor, runFrom);
    html += imageGroup(run);
    cursor = end;
    run = [];
  };
  let match = pattern.exec(text);
  while (match) {
    const between = text.slice(previousEnd, match.index);
    if (run.length && between.trim()) flush(previousEnd);
    if (!run.length) runFrom = match.index;
    run.push(match[1] ? `civitai/${match[1]}` : match[2]);
    previousEnd = pattern.lastIndex;
    match = pattern.exec(text);
  }
  flush(previousEnd);
  return html + text.slice(cursor);
}

function openLightbox(src, alt) {
  let box = document.getElementById("lightbox");
  if (!box) {
    box = document.createElement("div");
    box.id = "lightbox";
    box.className = "lightbox";
    box.hidden = true;
    box.innerHTML = '<button type="button" class="lightbox-close" aria-label="Close">Close</button><img alt=""><video class="lightbox-video" controls playsinline hidden></video>';
    box.addEventListener("click", (event) => {
      if (event.target === box || event.target.closest(".lightbox-close")) {
        box.hidden = true;
        const v = box.querySelector("video");
        if (v) v.pause();
      }
    });
    document.body.appendChild(box);
    document.addEventListener("keydown", (event) => {
      if (event.key === "Escape" && box && !box.hidden) box.hidden = true;
    });
  }
  const image = box.querySelector("img");
  const video = box.querySelector("video");
  const isVideo = /\.(mp4|webm|mov)(\?|$)/i.test(String(src || ""));
  if (video) {
    if (isVideo) {
      video.src = src;
      video.hidden = false;
      image.hidden = true;
      image.removeAttribute("src");
    } else {
      video.pause();
      video.removeAttribute("src");
      video.hidden = true;
      image.hidden = false;
    }
  }
  if (!isVideo) {
    image.src = src;
    image.alt = alt || "Image";
  }
  box.hidden = false;
}

function hideInternal(text) {
  return String(text || "")
    .replace(/!?\[[^\]]*\]\(herdz-(?:video|image):[^)]+\)/g, "")
    .replace(/\/opt\/data\/media\/\S+/g, "")
    .replace(/\/srv\/hermes\/media\/\S+/g, "")
    .replace(/[ \t]+\n/g, "\n")
    .replace(/\n{3,}/g, "\n\n");
}

function renderMarkdown(text) {
  const escaped = escapeHtml(hideInternal(text));
  const blocks = escaped.split(/```/);
  const rendered = blocks.map((block, index) => {
    if (index % 2 === 1) return `<pre><code>${block.replace(/^\w+\n/, "")}</code></pre>`;
    return renderImageRuns(block)
      .replace(/`([^`]+)`/g, "<code>$1</code>")
      .replace(/\*\*([^*]+)\*\*/g, "<strong>$1</strong>")
      .replace(/\[\[herdz-video:([A-Za-z0-9_./-]+)\]\]/g, (_, name) => {
        const file = name.split("/").pop() || "video.mp4";
        const view = `/api/media/file?name=${encodeURIComponent(name)}`;
        return `<figure class="gen-image"><video class="chat-video" src="${escapeHtml(view)}" controls playsinline></video><a class="gen-download" href="${escapeHtml(view)}&download=1" download="${escapeHtml(file)}">Download</a></figure>`;
      })
      .replace(/\[\[herdz-zip:([A-Za-z0-9=&_.-]*)\]\]/g, (_, query) => `<p class="gen-zip"><a class="gen-download gen-download-all" href="/api/media/zip?${query}">Download all (.zip)</a></p>`)
      .replace(/\[\[herdz-batch:([a-f0-9]{8,32})\]\]/g, (_, id) => `<aside class="gen-batch" data-batch="${id}"><p>Batch <span class="gen-batch-status">starting</span></p><a class="gen-download gen-download-all" href="/api/media/zip?batch=${id}">Download all (.zip)</a></aside>`);
  }).join("");
  return typeof HerdzIntake !== "undefined" && HerdzIntake.decorateArtifacts
    ? HerdzIntake.decorateArtifacts(rendered)
    : rendered;
}

function errorFromResponse(status, text, data) {
  if (data && typeof data.error === "string" && data.error.trim()) return data.error.trim();
  if (text && text.length < 600 && !text.trim().startsWith("<")) return text.trim();
  if (status === 413) return "Upload is too large (max 100 MB).";
  if (status === 502 || status === 503) return `Server error (HTTP ${status}). Try again in a moment.`;
  if (status === 401) return "Sign in required.";
  if (status) return `Server error (HTTP ${status}).`;
  return "Connection lost (the panel may have restarted). Try again.";
}

async function postChat(body, { signal, onDelta, onStatus, onApproval, onSteer } = {}) {
  const response = await fetch("/api/chat", {
    method: "POST",
    credentials: "same-origin",
    headers: { "Content-Type": "application/json", Accept: "text/event-stream" },
    body: JSON.stringify(body),
    signal,
  });
  const type = response.headers.get("content-type") || "";
  if (!type.includes("text/event-stream")) {
    const text = await response.text();
    let data = {};
    try {
      data = text ? JSON.parse(text) : {};
    } catch (error) {
      data = {};
    }
    if (!response.ok) {
      const err = new Error(errorFromResponse(response.status, text, data));
      err.status = response.status;
      err.data = data;
      throw err;
    }
    return data;
  }
  const reader = response.body && response.body.getReader ? response.body.getReader() : null;
  if (!reader) {
    const text = await response.text();
    return text ? JSON.parse(text) : {};
  }
  const decoder = new TextDecoder();
  let buffer = "";
  let donePayload = null;
  while (true) {
    const chunk = await reader.read();
    if (chunk.done) break;
    buffer += decoder.decode(chunk.value, { stream: true });
    let split = buffer.indexOf("\n\n");
    while (split >= 0) {
      const raw = buffer.slice(0, split);
      buffer = buffer.slice(split + 2);
      split = buffer.indexOf("\n\n");
      if (!raw.trim() || raw.trim().startsWith(":")) continue;
      let event = "message";
      const dataLines = [];
      for (const line of raw.split("\n")) {
        if (line.startsWith("event:")) event = line.slice(6).trim();
        else if (line.startsWith("data:")) dataLines.push(line.slice(5).trim());
      }
      const dataText = dataLines.join("\n");
      if (!dataText) continue;
      let payload = {};
      try {
        payload = JSON.parse(dataText);
      } catch (error) {
        continue;
      }
      if (event === "delta" && payload.text && onDelta) onDelta(String(payload.text));
      else if (event === "status" && onStatus) onStatus(payload);
      else if (event === "approval") onApproval && onApproval(payload);
      else if (event === "steer" && onSteer) onSteer(payload);
      else if (event === "error") throw new Error(payload.error || "chat failed");
      else if (event === "done") donePayload = payload;
    }
  }
  if (!donePayload) {
    const where = state.liveStep && (state.liveStep.tool || state.liveStep.detail);
    const err = new Error(where ? `The reply stopped during ${where}.` : "The reply stopped before it finished.");
    err.lastStep = where || "";
    throw err;
  }
  if (donePayload.error && !donePayload.reply) throw new Error(donePayload.error);
  return donePayload;
}

async function api(path, options = {}) {
  const { signal, headers, ...rest } = options;
  let response;
  try {
    response = await fetch(path, {
      credentials: "same-origin",
      headers: { "Content-Type": "application/json", ...(headers || {}) },
      ...rest,
      signal,
    });
  } catch (error) {
    const hint = error && error.message ? `: ${error.message}` : "";
    throw new Error(`Request failed: connection lost${hint}`);
  }
  const text = await response.text();
  let data = {};
  try {
    data = text ? JSON.parse(text) : {};
  } catch (error) {
    data = {};
  }
  if (!response.ok) {
    const err = new Error(errorFromResponse(response.status, text, data));
    err.status = response.status;
    err.data = data;
    throw err;
  }
  return data;
}


function currentAgent() {
  return state.agents.find((agent) => agent.id === state.current) || state.agents[0];
}

function sessionKey() {
  return `panel:${state.current}`;
}

function chatHistory() {
  return state.transcript;
}

function assistantStampKey(text) {
  return String(text || "")
    .replace(/\n\nModel for this turn:[\s\S]*$/i, "")
    .replace(/\n\nQA \([\s\S]*$/i, "")
    .trim();
}

function transcriptHasReply(messages, replyText) {
  const text = assistantStampKey(replyText);
  if (!text) return true;
  return messages.some((item) => item.role === "assistant" && assistantStampKey(item.text) === text);
}

function stripTurnMetaFromBody(body) {
  let text = String(body || "");
  const patterns = [
    /\n-{3,}\s*\n+\s*Model for this turn:[\s\S]*$/i,
    /\n+\s*Model for this turn:\s*[^\n]*(?:\n+\s*Est\.\s*cost:\s*[^\n]*)?\s*$/i,
    /\n+\s*Est\.\s*cost:\s*[^\n]*\s*$/i,
    /\n+\s*lido por Gemini[^\n]*\s*$/i,
    /^\s*Model for this turn:\s*[^\n]*(?:\n+\s*Est\.\s*cost:\s*[^\n]*)?\s*$/im,
  ];
  for (let pass = 0; pass < 4; pass += 1) {
    let next = text;
    for (const pattern of patterns) {
      next = next.replace(pattern, "");
    }
    next = next.replace(/\n{3,}/g, "\n\n").trim();
    if (next === text) break;
    text = next;
  }
  return text;
}

function parseTurnMetaFields(fullText) {
  const meta = { modelLine: "", vision: "", costUsd: "" };
  const text = String(fullText || "");
  const model = text.match(/Model for this turn:\s*([^\n]+)/i);
  if (model) {
    let line = model[1].trim();
    const inlineCost = line.match(/\s+Est\.\s*cost:\s*\$?\s*([\d.]+)/i);
    if (inlineCost) {
      meta.costUsd = inlineCost[1];
      line = line.replace(/\s*\.?\s*Est\.\s*cost:\s*\$?[\d.]+\.?/i, "").trim();
    }
    meta.modelLine = line.replace(/\.$/, "").trim();
  }
  if (!meta.costUsd) {
    const cost = text.match(/Est\.\s*cost:\s*\$?\s*([\d.]+)/i);
    if (cost) meta.costUsd = cost[1];
  }
  const vision = text.match(/(?:\n|^)\s*(lido por Gemini[^\n]+)\s*$/im);
  if (vision) meta.vision = vision[1].trim();
  return meta;
}

function normalizeFooterModel(raw) {
  let model = String(raw || "").trim().replace(/^model for this turn:\s*/i, "").replace(/\.$/, "").trim();
  const parts = model.split(/\s+/).filter(Boolean);
  if (parts.length >= 2 && parts[0].toLowerCase() === parts[1].split("-")[0]?.toLowerCase()) {
    return `${parts[0]} · ${parts.slice(1).join(" ")}`;
  }
  return model;
}

function splitAssistantMessage(text) {
  let body = String(text || "");
  const qaSplit = body.split(/\nQA \(/);
  body = qaSplit[0] || "";
  const meta = parseTurnMetaFields(body);
  const using = body.match(/^Using model \*\*([^*]+)\*\* for this turn \(([^)]+)\)\.\n\n/);
  if (using) {
    if (!meta.modelLine) meta.modelLine = `${using[1].trim()} · ${using[2].trim()}`;
    body = body.slice(using[0].length);
  }
  body = stripTurnMetaFromBody(body);
  return { body, meta, qaTail: qaSplit[1] ? `QA (${qaSplit.slice(1).join("QA (")}` : "" };
}

function turnMetaFields(item, metaFromText) {
  const meta = { ...metaFromText };
  if (!meta.modelLine && item?.served_model) {
    const prov = item.served_provider ? `${item.served_provider} ` : "";
    meta.modelLine = `${prov}${item.served_model}`.trim();
  }
  if (!meta.modelLine && item?.api_model) {
    meta.modelLine = String(item.api_model);
  }
  if (!meta.costUsd && item?.cost) {
    const raw = String(item.cost).replace(/^\$/, "").trim();
    if (raw) meta.costUsd = raw;
  }
  return meta;
}

function inferRunpodFooterModel(text) {
  const raw = String(text || "");
  const promptCard = raw.match(/^Input prompt \(([^)]+\)[^)]*|[^)]+)\):/i);
  if (promptCard && promptCard[1]) {
    const label = promptCard[1].split("·")[0].trim();
    if (label) return "Model for this turn: " + label;
  }
  const explicit = raw.match(/(?:^|\n)Model:\s*([^\n]+)/i);
  if (explicit && explicit[1]) {
    const val = explicit[1].trim();
    if (/runpod/i.test(val)) return `Generated using RunPod · ${val.replace(/\s*\(RunPod\)/i, "").trim()}`;
    return val;
  }
  if (/\[\[herdz-(?:image|video):runpod\//i.test(raw) || /RunPod(?: PuLID)? batch (?:done|stopped)/i.test(raw)) {
    return "Generated using RunPod";
  }
  if (/\[\[civitai-image:/i.test(raw)) {
    return "Generated using Civitai";
  }
  return "";
}

function modelFooterLabel(meta, item) {
  const merged = turnMetaFields(item || {}, meta);
  let model = normalizeFooterModel(merged.modelLine);
  if (!model && merged.vision) {
    model = merged.vision.replace(/^lido por Gemini\s*/i, "").trim();
  }
  const runpodModel = inferRunpodFooterModel(item && item.text);
  if (!model && runpodModel) return runpodModel;
  const cost = merged.costUsd ? `Est. cost: $${merged.costUsd}` : "";
  if (!model && !cost) return "Model for this turn: (metadata pending)";
  if (model && cost) return `Model for this turn: ${model} · ${cost}`;
  if (model) return `Model for this turn: ${model}`;
  return cost;
}

function syncTranscriptCache() {
  const chat = currentChat();
  if (!chat?.agent) return;
  // Only mirror the visible rows when the running bot's own main conversation is on screen.
  if (chat.agent !== state.current || state.conversation) return;
  if (chatConv(chat)) return;
  state.transcriptCache[chat.agent] = chatHistory().slice();
  scopeTranscripts[viewScopeKey(chat.agent, "")] = chatHistory().slice();
}

function applyTranscriptCache(agentId) {
  const cached = state.transcriptCache?.[agentId];
  if (!cached?.length) return;
  const current = Array.isArray(state.transcript) ? state.transcript.slice() : [];
  const merged = filterDeletedRows(mergeTranscriptRows(state.transcript, cached));
  // mergeTranscriptRows only keeps id-less rows from its second argument: keep live (id-less) media rows already on screen.
  state.transcript = mergeScopedLiveRows(agentId, merged, current);
}

function wantedExportKind(userText) {
  const low = String(userText || "").toLowerCase();
  if (
    /\b(build\.md|\.md\b|markdown|arquivo\s+md|md\s+file|download\s+.*\.md|engenharia\s+reversa|skill\s+res|use\s+skill\s+res)\b/.test(
      low,
    ) ||
    /\b(write|produce|output|create|save|export|gera(r|)).{0,32}\.md\b/.test(low)
  ) {
    return "md";
  }
  if (/\b(\.json\b|arquivo\s+json|json\s+file|export.*json)\b/.test(low)) return "json";
  if (/\b(\.csv\b|arquivo\s+csv)\b/.test(low)) return "csv";
  if (/\b\.pdf\b/.test(low)) return "pdf";
  return null;
}

function userMessageWantsFileExport(text) {
  return Boolean(wantedExportKind(text));
}

function planSlugFromUserText(text) {
  const raw = String(text || "");
  const patterns = [
    /especifica[cç][aã]o\s+funcional[^.:\n]*[:\s]+([^\n.]{8,120})/i,
    /BUILD\.md[^.:\n]*[:\s]+([^\n.]{8,120})/i,
    /painel\s+(?:da\s+|de\s+)?([A-Za-z0-9][^\n,.]{6,100})/i,
  ];
  let sample = raw;
  for (const re of patterns) {
    const match = raw.match(re);
    if (match) {
      sample = match[1];
      break;
    }
  }
  const words = sample.toLowerCase().match(/[a-z0-9]{3,}/g) || [];
  const slug = words.slice(0, 8).join("-").slice(0, 72);
  return slug || "panel";
}

function buildExportName(body, userText) {
  if (/^#\s*BUILD\.md\b/im.test(body) || /\bBUILD\b/i.test(body.slice(0, 500))) {
    return `${planSlugFromUserText(userText)}-BUILD.md`;
  }
  return "export.md";
}

function pickMarkdownExportBody(raw) {
  let body = String(raw || "").trim();
  if (!body) return "";
  const fences = [...body.matchAll(/```(?:markdown|md)?\s*\n([\s\S]*?)```/gi)].map((match) => match[1].trim());
  if (fences.length) {
    body = fences.reduce((best, block) => (block.length > best.length ? block : best), "");
  } else {
    const heading = body.search(/^#{1,6}\s+\S/m);
    if (heading > 0) body = body.slice(heading);
  }
  return body.trim();
}

function extractClientExportBody(item, userItem) {
  const kind = wantedExportKind(userItem?.text);
  const split = splitAssistantMessage(item.text || "");
  let body = (split.body || "").trim();
  if (body.length < 40) return null;
  if (kind === "md") {
    body = pickMarkdownExportBody(body);
    if (body.length < 40) return null;
    const name = buildExportName(body, userItem?.text || "");
    return { kind: "md", name, clientBody: body };
  }
  if (kind === "json") {
    const trimmed = body.replace(/^```[\w-]*\n?([\s\S]*?)```$/m, "$1").trim();
    if (trimmed.startsWith("{") || trimmed.startsWith("[")) {
      return { kind: "json", name: "export.json", clientBody: trimmed };
    }
  }
  if (/^#\s*BUILD\.md\b/im.test(body) || (/\bBUILD\b/i.test(body.slice(0, 400)) && body.length > 200)) {
    return { kind: "md", name: buildExportName(body, userItem?.text || ""), clientBody: body };
  }
  if (body.startsWith("#") && body.length > 400) {
    return { kind: "md", name: "export.md", clientBody: body };
  }
  return null;
}


function isGenerationNoteRow(row) {
  if (!row || row.role !== "assistant") return false;
  const text = String(row.text || "").trim();
  return /^Input prompt \(/i.test(text) || /\[\[herdz-(?:image|video|zip):/i.test(text) || /^RunPod(?: PuLID)? batch (?:done|stopped)/i.test(text);
}

function isInputPromptNote(row) {
  return Boolean(row) && row.role === "assistant" && /^Input prompt \(/i.test(String(row.text || "").trim());
}

// --- Live "synthesizing" media card (Grok / Google Flow style) ---
function synthGridHtml(extraClass) {
  return `<span class="grid-loader grid-loader--inline ${extraClass || ""}" aria-label="Working"><i></i><i></i><i></i><i></i><i></i><i></i><i></i><i></i><i></i></span>`;
}

function formatSynthElapsed(seconds) {
  const s = Math.max(0, Math.floor(seconds));
  if (s < 60) return s + "s";
  const m = Math.floor(s / 60);
  return m + "m " + String(s % 60).padStart(2, "0") + "s";
}

function synthStageLabel(synth) {
  const stage = String(synth.stage || "").toLowerCase();
  const label = String(synth.label || "");
  const model = String(synth.model || "").replace(/\s*\(RunPod\)\s*/i, "").trim();
  if (stage === "video" || /wan 2\.2|video/i.test(label)) return "Synthesizing video · Wan 2.2";
  if (/pulid/i.test(label) || /pulid/i.test(model)) return "Synthesizing image · FLUX PuLID";
  if (/sdxl|cyberrealistic|sophie/i.test(model)) return "Synthesizing image · SDXL";
  if (/civitai/i.test(label) || /saving image/i.test(label) || /civitai/i.test(String(synth.agent || ""))) {
    if (synth.total > 1) return "Synthesizing images · Civitai (" + Math.min((synth.done || 0) + 1, synth.total) + "/" + synth.total + ")";
    return "Synthesizing image · Civitai";
  }
  if (synth.total > 1) return `Synthesizing images · ${model || "Z-Image Turbo"} (${Math.min((synth.done || 0) + 1, synth.total)}/${synth.total})`;
  return `Synthesizing image · ${model || "Z-Image Turbo"}`;
}


function looksLikeMediaRequest(text) {
  const low = String(text || "").toLowerCase();
  return /\b(imagem|imagens|image|images|foto|fotos|photo|photos|picture|v[i\u00ed]deo|v[i\u00ed]deos|video|videos|clip|clipe|render|gere|gerar|generate|crie|criar|desenhe|draw)\b/.test(low);
}

function requestedImageCountFromText(text) {
  const m = String(text || "").toLowerCase().match(/\b(\d{1,2})\s*(?:imagens|images|fotos|photos|pictures)\b/);
  return m ? Math.max(1, Math.min(30, Number(m[1]) || 1)) : 0;
}

function agentLikelyGeneratesMedia(agentId) {
  const id = String(agentId || "").toLowerCase();
  if (/runpod|media|civitai/.test(id)) return true;
  const agent = (state.agents || []).find((a) => a && a.id === agentId);
  return Boolean(agent && /runpod|media|civitai/i.test(String(agent.name || "")));
}

// Live progress labels that mean "this bot is generating media right now".
const MEDIA_PROGRESS_LABEL_RE = /runpod|generating|synthesi|preparing|civitai|saving image|rendering|upscal/i;
function liveEventAgeSeconds(event) {
  const seq = Number(event && event.seq) || 0;
  if (seq > 1e15) return Date.now() / 1000 - seq / 1e9;
  const started = Number(event && event.started_at) || 0;
  if (started > 1e9) return Date.now() / 1000 - started;
  return 0;
}

function currentTurnMedia() {
  const rows = chatHistory() || [];
  let start = -1;
  for (let i = rows.length - 1; i >= 0; i--) {
    if (rows[i] && rows[i].role === "user") { start = i; break; }
  }
  const out = { images: 0, videos: 0 };
  for (let i = start + 1; i < rows.length; i++) {
    const text = String((rows[i] && rows[i].text) || "");
    out.images += (text.match(/\[\[(?:herdz-image|civitai-image):/g) || []).length;
    out.videos += (text.match(/\[\[herdz-video:/g) || []).length;
  }
  return out;
}

function synthSatisfiedByMedia(synth) {
  if (!synth) return false;
  const media = currentTurnMedia();
  const stage = String(synth.stage || "").toLowerCase();
  const wantsVideo = stage === "video" || synth.kind === "video";
  if (wantsVideo) return media.videos > 0;
  const total = Number(synth.total) || 0;
  if (total > 1) return media.images >= total || (Number(synth.done) || 0) >= total;
  return media.images > 0 || media.videos > 0;
}

function startSynthForRequest(agentId, text, attachments) {
  if (!agentLikelyGeneratesMedia(agentId)) return;
  if (!looksLikeMediaRequest(text) && !(attachments && attachments.length && /runpod/i.test(String(agentId)))) return;
  const low = String(text || "").toLowerCase();
  const kind = /\b(v[i\u00ed]deo|v[i\u00ed]deos|video|videos|clip|clipe|anima[c\u00e7][a\u00e3]o|animate|animar)\b/.test(low) ? "video" : "image";
  const now = Date.now() / 1000;
  const requested = requestedImageCountFromText(text);
  agentSlot(agentId).batchTotal = requested > 1 ? requested : 0;
  agentSlot(agentId).synth = {
    active: true, agent: agentId, scope: synthScopeKey(), label: "Preparing", status: "running", stage: kind, kind,
    model: "", done: 0, total: requestedImageCountFromText(text), startedAt: now, lastEventAt: now, optimistic: true,
  };
}

// --- Canvas "synthesizing" animation: approved 14x18 robotic neon-turquoise matrix ---
const synthAnim = { raf: 0, canvas: null, last: 0, t0: 0 };
function stopSynthCanvas() {
  if (synthAnim.raf) cancelAnimationFrame(synthAnim.raf);
  synthAnim.raf = 0;
  synthAnim.canvas = null;
}
const MATRIX_STOPS = [
  [0.00, [3, 11, 14]],
  [0.45, [16, 80, 88]],
  [0.75, [45, 143, 152]],
  [1.00, [159, 246, 251]],
];
function matrixPalette(v) {
  v = Math.max(0, Math.min(1, v));
  for (let i = 1; i < MATRIX_STOPS.length; i++) {
    if (v <= MATRIX_STOPS[i][0]) {
      const a = MATRIX_STOPS[i - 1], b = MATRIX_STOPS[i];
      const k = (v - a[0]) / (b[0] - a[0]);
      return a[1].map((c, j) => Math.round(c + (b[1][j] - c) * k));
    }
  }
  return MATRIX_STOPS[MATRIX_STOPS.length - 1][1];
}
function matrixRoundRect(ctx, x, y, w, h, r) {
  ctx.beginPath();
  ctx.moveTo(x + r, y); ctx.lineTo(x + w - r, y); ctx.quadraticCurveTo(x + w, y, x + w, y + r);
  ctx.lineTo(x + w, y + h - r); ctx.quadraticCurveTo(x + w, y + h, x + w - r, y + h);
  ctx.lineTo(x + r, y + h); ctx.quadraticCurveTo(x, y + h, x, y + h - r);
  ctx.lineTo(x, y + r); ctx.quadraticCurveTo(x, y, x + r, y); ctx.closePath();
}
function matrixCanvases() {
  return [...document.querySelectorAll(".synth-slots .synth-canvas, canvas.img-matrix-canvas")];
}
function startSynthCanvas() {
  const canvases = matrixCanvases();
  if (!canvases.length) { stopSynthCanvas(); return; }
  const canvas = canvases[0];
  if (synthAnim.canvas === canvas && synthAnim.raf && synthAnim.count === canvases.length) return;
  stopSynthCanvas();
  synthAnim.canvas = canvas;
  synthAnim.count = canvases.length;
  if (!synthAnim.t0 || !state.synth || state.synth.animKey !== synthAnim.key) {
    synthAnim.t0 = performance.now();
    synthAnim.key = state.synth ? state.synth.startedAt : 0;
    if (state.synth) state.synth.animKey = synthAnim.key;
  }
  const reduce = window.matchMedia && window.matchMedia("(prefers-reduced-motion: reduce)").matches;
  const dpr = Math.min(1.5, window.devicePixelRatio || 1);
  const surfaces = canvases.map((cv) => {
    const rect = cv.getBoundingClientRect();
    cv.width = Math.round((rect.width || 240) * dpr);
    cv.height = Math.round((rect.height || 320) * dpr);
    return { cv, ctx: cv.getContext("2d") };
  });
  const COLS = 14, ROWS = 18;
  function frame(now) {
    const synthLive = Boolean(state.synth && state.synth.active && synthInCurrentScope(state.synth));
    const placeholders = document.querySelectorAll("canvas.img-matrix-canvas").length > 0;
    if (!canvas.isConnected || (!synthLive && !placeholders)) { stopSynthCanvas(); return; }
    if (matrixCanvases().length !== surfaces.length) { synthAnim.raf = 0; synthAnim.canvas = null; startSynthCanvas(); return; }
    if (!reduce && now - synthAnim.last < 33) { synthAnim.raf = requestAnimationFrame(frame); return; }
    synthAnim.last = now;
    const t = (now - synthAnim.t0) / 1000;
    for (const surface of surfaces) {
    const ctx = surface.ctx;
    const W = surface.cv.width, H = surface.cv.height;
    ctx.setTransform(1, 0, 0, 1, 0, 0);
    ctx.fillStyle = "#060c0f";
    ctx.fillRect(0, 0, W, H);
    const padX = 16 * dpr, padTop = 16 * dpr, padBottom = 44 * dpr;
    const gap = 3 * dpr;
    const cell = Math.min((W - padX * 2 - gap * (COLS - 1)) / COLS, (H - padTop - padBottom - gap * (ROWS - 1)) / ROWS);
    const gw = cell * COLS + gap * (COLS - 1), gh = cell * ROWS + gap * (ROWS - 1);
    const ox = Math.round((W - gw) / 2), oy = Math.round(padTop + (H - padTop - padBottom - gh) / 2);
    const speed = 0.55;
    for (let y = 0; y < ROWS; y++) {
      for (let x = 0; x < COLS; x++) {
        const d = (x / (COLS - 1)) * 0.6 + (y / (ROWS - 1)) * 0.4;
        const w1 = 0.5 + 0.5 * Math.sin(2 * Math.PI * (d * 1.6 - t * speed));
        const w2 = 0.5 + 0.5 * Math.sin(2 * Math.PI * ((x - y) / (COLS + ROWS) * 2.2 + t * speed * 0.6));
        const v = Math.pow(w1, 2.2) * 0.85 + Math.pow(w2, 3) * 0.15;
        const c = matrixPalette(v);
        if (v > 0.72) {
          ctx.shadowColor = "rgba(159,246,251," + ((v - 0.72) / 0.28 * 0.9).toFixed(3) + ")";
          ctx.shadowBlur = 8 * dpr * (v - 0.72) / 0.28;
        } else {
          ctx.shadowBlur = 0;
        }
        ctx.fillStyle = "rgb(" + c[0] + "," + c[1] + "," + c[2] + ")";
        matrixRoundRect(ctx, ox + x * (cell + gap), oy + y * (cell + gap), cell, cell, 1 * dpr);
        ctx.fill();
      }
    }
    ctx.shadowBlur = 0;
    }
    if (!reduce) synthAnim.raf = requestAnimationFrame(frame);
  }
  frame(performance.now());
}

function currentTurnMediaItems() {
  const rows = chatHistory() || [];
  let start = -1;
  for (let i = rows.length - 1; i >= 0; i--) {
    if (rows[i] && rows[i].role === "user") { start = i; break; }
  }
  const images = [], videos = [];
  for (let i = start + 1; i < rows.length; i++) {
    const text = String((rows[i] && rows[i].text) || "");
    for (const m of text.matchAll(/\[\[(?:herdz-image|civitai-image):([A-Za-z0-9_./-]+)\]\]/g)) if (!images.includes(m[1])) images.push(m[1]);
    for (const m of text.matchAll(/\[\[herdz-video:([A-Za-z0-9_./-]+)\]\]/g)) if (!videos.includes(m[1])) videos.push(m[1]);
  }
  return { images, videos };
}

// Single image/video turns: the finished media fades in on top of the same matrix card.
function synthScopeKey() {
  return String(state.current || "") + "::" + String(state.conversation || "");
}
function synthInCurrentScope(synth) {
  if (!synth) return false;
  if (synth.agent && String(synth.agent) !== String(state.current || "")) return false;
  if (synth.scope && synth.scope !== synthScopeKey()) return false;
  return true;
}
function rowMediaPaths(text) {
  const out = [];
  const re = /\[\[(?:herdz-image|herdz-video|civitai-image):([A-Za-z0-9_./-]+)\]\]|!?\[[^\]\n]*\]\(herdz-(?:image|video):([^)\s]+)\)/g;
  for (const m of String(text || "").matchAll(re)) out.push(m[1] || m[2]);
  return out;
}
// Only [[...]] markers are visible media: hideInternal() strips the markdown ![](herdz-...) form before rendering.
function visibleMediaPaths(text) {
  return [...String(text || "").matchAll(/\[\[(?:herdz-image|herdz-video|civitai-image):([A-Za-z0-9_./-]+)\]\]/g)].map((m) => m[1]);
}
function rowHasMedia(text) {
  return visibleMediaPaths(text).length > 0;
}

// Delivery captions such as "Aqui está a imagem ..." that follow generated media in the same turn are redundant.
function isDeliveryChatterText(text) {
  let body = String(text || "");
  if (rowHasMedia(body)) return false;
  body = body.replace(/\[\[herdz-[^\]]+\]\]/g, " ");
  body = body.replace(/(?:^|\n)\s*Model(?: for this turn)?:[^\n]*/gi, " ");
  body = body.replace(/\s+/g, " ").trim();
  if (!body || body.length > 280) return false;
  const intro = /^(?:(?:pronto|done|ok|certo)[!,.:]?\s*)?(?:aqui est(?:[\u00e1a]|[\u00e3a]o)|here is|here's|here are|here you go|segue|voil[\u00e0a]|gerei|criei|generated)(?=\s|$|[,!.:])/i.test(body);
  const mentionsMedia = /\b(imagem|imagens|image|images|foto|fotos|photo|v[\u00edi]deo|v[\u00edi]deos|video|videos|resultado|result)\b/i.test(body);
  return intro && mentionsMedia;
}

// Applies to every turn in the conversation.
function suppressDeliveryChatter(items) {
  const rows = items || [];
  const everShown = new Set();
  const ownMedia = rows.map((row) => {
    const paths = row && row.role === "assistant" ? visibleMediaPaths(row.text) : [];
    const own = paths.filter((pth) => !everShown.has(pth));
    for (const pth of paths) everShown.add(pth);
    return own.length > 0;
  });
  const turnHasMedia = new Array(rows.length).fill(false);
  let start = 0;
  const closeTurn = (end) => {
    let has = false;
    for (let i = start; i < end; i++) if (ownMedia[i]) has = true;
    for (let i = start; i < end; i++) turnHasMedia[i] = has;
  };
  for (let i = 0; i < rows.length; i++) {
    if (rows[i] && rows[i].role === "user" && i > start) { closeTurn(i); start = i + 1; }
  }
  closeTurn(rows.length);
  const out = [];
  for (let i = 0; i < rows.length; i++) {
    const row = rows[i];
    if (!row || row.role !== "assistant") { out.push(row); continue; }
    const refs = rowMediaPaths(row.text);
    const refsShownBefore = refs.length > 0 && refs.every((pth) => { for (let k = 0; k < i; k++) if (rows[k] && rows[k].role === "assistant" && rowMediaPaths(rows[k].text).includes(pth)) return true; return false; });
    if (!turnHasMedia[i] && !refsShownBefore) { out.push(row); continue; }
    const paths = rowMediaPaths(row.text);
    if (paths.length && paths.every((pth) => { let n = 0; for (let k = 0; k < i; k++) if (rows[k] && rows[k].role === "assistant" && visibleMediaPaths(rows[k].text).includes(pth)) n++; return n > 0; })) {
      // Caption row whose only visible media repeats an image already shown earlier in the chat.
      if (isDeliveryChatterText(String(row.text).replace(/\[\[(?:herdz-image|herdz-video|civitai-image):[A-Za-z0-9_./-]+\]\]/g, " ").replace(/!?\[[^\]\n]*\]\(herdz-(?:image|video):[^)\s]+\)/g, " "))) continue;
    }
    if (!paths.length && isDeliveryChatterText(row.text)) continue;
    if (!paths.length && /^Model(?: for this turn)?:\s*[^\n]{0,80}$/i.test(String(row.text || "").trim())) continue;
    out.push(row);
  }
  return out;
}

// Pending matrix slots for the current generation (loading phase only).
// Civitai publishes no final "done" progress event: once the turn's stored final reply is on screen
// (an assistant row with an id that has text beyond media markers), the generation is over.
function currentTurnHasStoredFinalReply() {
  const rows = chatHistory() || [];
  let start = -1;
  for (let i = rows.length - 1; i >= 0; i--) {
    if (rows[i] && rows[i].role === "user") { start = i; break; }
  }
  for (let i = rows.length - 1; i > start; i--) {
    const row = rows[i];
    if (!row || row.role !== "assistant" || row.pending || !row.id) continue;
    const body = String(row.text || "")
      .replace(/\[\[(?:herdz-image|herdz-video|civitai-image|herdz-zip|herdz-batch):[^\]]*\]\]/g, " ")
      .replace(/(?:^|\n)\s*Model:[^\n]*/gi, " ")
      .trim();
    if (body) return true;
  }
  return false;
}

function synthIsSequentialUnknownTotal(synth) {
  if (!synth || !synth.fromLiveProgress) return false;
  if (/runpod/i.test(String(synth.agent || ""))) return false;
  const label = String(synth.label || "");
  if (/runpod/i.test(label)) return false;
  return /civitai|saving image/i.test(label) || /civitai/i.test(String(synth.agent || ""));
}

function pendingSynthSlots() {
  const synth = state.synth;
  if (!synth || !synth.active || !synthInCurrentScope(synth)) return 0;
  if (synth.fromLiveProgress && currentTurnHasStoredFinalReply()) return 0;
  const media = currentTurnMediaItems();
  const stage = String(synth.stage || "").toLowerCase();
  const wantsVideo = stage === "video" || synth.kind === "video";
  if (wantsVideo) return media.videos > 0 ? 0 : 1;
  const total = Math.max(1, Number(synth.total) || 0, Number(synth.done) || 0);
  if (total > 1) return Math.max(0, Math.min(30, total - media.images.length));
  // Sequential generators with unknown batch size (Civitai sends one image at a time and no total):
  // keep one matrix slot for the NEXT image while progress events are still arriving.
  if (synthIsSequentialUnknownTotal(synth)) return media.videos.length > 0 && (synth.kind === "video" || String(synth.stage || "").toLowerCase() === "video") ? 0 : 1;
  return media.images.length > 0 || media.videos.length > 0 ? 0 : 1;
}

// Reconcile the pending matrix slots without recreating canvases that are still pending.
function reconcileSynthSlots(box, kept, wanted, scopeChanged) {
  const n = wanted ? pendingSynthSlots() : 0;
  if (!n) {
    if (kept) kept.remove();
    return;
  }
  const synth = state.synth;
  const video = String(synth.stage || "").toLowerCase() === "video" || synth.kind === "video";
  const elapsed = synth.startedAt ? (Date.now() / 1000 - synth.startedAt) : 0;
  const stageText = synthStageLabel(synth);
  let slots = kept && !scopeChanged ? kept : null;
  if (!slots) {
    const holder = document.createElement("div");
    holder.innerHTML = synthSlotsHtml();
    slots = holder.firstElementChild;
  }
  const grid = slots.querySelector(".synth-slot-grid");
  if (grid) {
    let wraps = [...grid.querySelectorAll(":scope > .synth-wrap")];
    while (wraps.length > n) {
      wraps.pop().remove();
    }
    while (wraps.length < n) {
      const holder = document.createElement("div");
      holder.innerHTML = '<div class="synth-wrap" data-stage="' + (video ? "video" : "image") + '">'
        + '<div class="synth-card" role="status" aria-live="polite">'
        + '<canvas class="synth-canvas" aria-hidden="true"></canvas>'
        + '<div class="synth-caption"><span class="synth-stage"></span><span class="synth-elapsed"></span></div>'
        + '</div></div>';
      grid.appendChild(holder.firstElementChild);
      wraps = [...grid.querySelectorAll(":scope > .synth-wrap")];
    }
    grid.classList.toggle("is-multi", n > 1);
    wraps = [...grid.querySelectorAll(":scope > .synth-wrap")];
    wraps.forEach((wrap, i) => {
      const stage = wrap.querySelector(".synth-stage");
      if (stage && stage.textContent !== stageText) stage.textContent = stageText;
      const el = wrap.querySelector(".synth-elapsed");
      if (el) {
        if (i === 0) el.id = "synth-elapsed"; else if (el.id === "synth-elapsed") el.removeAttribute("id");
        if (i === 0 && synth.startedAt) el.textContent = formatSynthElapsed(elapsed);
      }
    });
  }
  slots.dataset.synthSlots = String(n);
  box.appendChild(slots);
}

// Native media cards that arrive while this page is open fade in.
const mediaSeen = { scope: "", paths: new Set(), fresh: new Set(), primed: false };
// Matrix loading placeholder behind every chat image until it has really loaded.
const imgPlaceholderSeen = new WeakSet();
function imagePlaceholderHost(img) {
  return img.closest(".gen-open") || img.parentElement;
}
function finishImagePlaceholder(img, failed) {
  const host = imagePlaceholderHost(img);
  const ph = host && host.querySelector(":scope > .img-matrix-ph");
  img.classList.remove("is-img-loading");
  if (failed) img.classList.add("is-img-failed");
  if (ph) {
    ph.classList.add("is-done");
    window.setTimeout(() => ph.remove(), 450);
  }
  if (!failed && !img.classList.contains("media-fade-in")) img.classList.add("media-fade-in");
  if (!document.querySelector("canvas.img-matrix-canvas") && !(state.synth && state.synth.active)) stopSynthCanvas();
}
function prepareImagePlaceholders() {
  const box = $("transcript");
  if (!box) return;
  let added = false;
  for (const img of box.querySelectorAll("img.chat-image")) {
    if (imgPlaceholderSeen.has(img)) continue;
    imgPlaceholderSeen.add(img);
    if (img.complete && img.naturalWidth > 0) continue;
    if (img.complete && img.naturalWidth === 0 && img.getAttribute("src")) {
      img.classList.add("is-img-failed");
      continue;
    }
    const host = imagePlaceholderHost(img);
    if (!host) continue;
    host.classList.add("img-matrix-host");
    img.classList.add("is-img-loading");
    if (!host.querySelector(":scope > .img-matrix-ph")) {
      const ph = document.createElement("span");
      ph.className = "img-matrix-ph";
      ph.setAttribute("aria-hidden", "true");
      ph.innerHTML = '<canvas class="synth-canvas img-matrix-canvas"></canvas>';
      host.appendChild(ph);
      added = true;
    }
    img.addEventListener("load", () => finishImagePlaceholder(img, false), { once: true });
    img.addEventListener("error", () => finishImagePlaceholder(img, true), { once: true });
  }
  if (added) startSynthCanvas();
}

function markNewMediaFade() {
  const box = $("transcript");
  if (!box) return;
  const scope = synthScopeKey();
  if (mediaSeen.scope !== scope) { mediaSeen.scope = scope; mediaSeen.paths = new Set(); mediaSeen.fresh = new Set(); mediaSeen.primed = false; }
  for (const el of box.querySelectorAll("img.chat-image, video.chat-video")) {
    const src = el.getAttribute("src") || el.getAttribute("data-src") || "";
    const q = src.match(/name=([^&]+)/);
    const key = q ? decodeURIComponent(q[1]) : src;
    if (!key) continue;
    if (!mediaSeen.paths.has(key)) {
      mediaSeen.paths.add(key);
      if (mediaSeen.primed) mediaSeen.fresh.add(key);
    }
    if (mediaSeen.fresh.has(key)) el.classList.add("media-fade-in");
  }
  mediaSeen.primed = true;
}

function synthSlotsHtml() {
  const n = pendingSynthSlots();
  if (!n) return "";
  const synth = state.synth;
  const elapsed = synth.startedAt ? (Date.now() / 1000 - synth.startedAt) : 0;
  const video = String(synth.stage || "").toLowerCase() === "video" || synth.kind === "video";
  let cards = "";
  for (let i = 0; i < n; i++) {
    cards += '<div class="synth-wrap" data-stage="' + (video ? "video" : "image") + '">'
      + '<div class="synth-card" role="status" aria-live="polite">'
      + '<canvas class="synth-canvas" aria-hidden="true"></canvas>'
      + '<div class="synth-caption"><span class="synth-stage">' + escapeHtml(synthStageLabel(synth)) + '</span><span class="synth-elapsed' + (i === 0 ? '" id="synth-elapsed"' : '"') + '>' + formatSynthElapsed(elapsed) + '</span></div>'
      + '</div></div>';
  }
  return '<article class="bubble assistant synth-slots" data-synth-slots="' + n + '"><div class="bubble-body-wrap"><div class="bubble-body"><div class="synth-slot-grid' + (n > 1 ? " is-multi" : "") + '">' + cards + '</div></div></div></article>';
}

function updateSynthFromEvent(event) {
  if (!event) return;
  const status = String(event.status || "").toLowerCase();
  const label = String(event.label || "");
  if (!label) return;
  const isFinal = ["done", "stopped", "error", "failed", "cancelled", "canceled"].includes(status) || /\b(done|stopped|failed)\b/i.test(label);
  const agent = event.agent || state.current;
  const slot = agentSlot(agent);
  const visible = agent === state.current;
  const ownSynth = slot.synth;
  if (synthStoppedFor(agent) && !isFinal) {
    // Operator pressed Stop: ignore late "generating / saving image" progress from the cancelled run.
    if (slot.synth) {
      slot.synth = null;
      if (visible) drawTranscript({ preserveScroll: true });
    }
    return;
  }
  if (isFinal) {
    slot.batchTotal = 0;
    if (ownSynth) {
      slot.synth = null;
      if (visible) drawTranscript({ preserveScroll: true });
    }
    return;
  }
  if (!MEDIA_PROGRESS_LABEL_RE.test(label)) return;
  // Replayed backlog from an earlier visit: an old progress event must not revive the loader.
  if (liveEventAgeSeconds(event) > 150) return;
  const evTotal = Number(event.total) || 0;
  const evDone = Number(event.done) || 0;
  if (evTotal > 0) slot.batchTotal = evTotal;
  if (evTotal > 0 && evDone >= evTotal) {
    slot.batchTotal = 0;
    if (ownSynth && visible) drawTranscript({ preserveScroll: true });
    return;
  }
  const started = Number(event.started_at) || 0;
  const prev = ownSynth && ownSynth.active ? ownSynth : null;
  // Heartbeats with stage "image" may omit total: keep the batch size remembered for this bot.
  const keptTotal = evTotal || Number(prev && prev.total) || Number(slot.batchTotal) || 0;
  let startedAt = started || (prev && prev.startedAt) || Date.now() / 1000;
  if (prev && prev.startedAt) startedAt = started ? Math.min(prev.startedAt, started) : prev.startedAt;
  const nextSynth = {
    active: true,
    agent,
    scope: (prev && prev.agent === agent && prev.scope) || (String(agent) + "::"),
    label,
    status,
    stage: String(event.stage || (prev && prev.stage) || ""),
    kind: String((prev && prev.kind) || ""),
    model: String(event.model || (prev && prev.model) || ""),
    done: Number(event.done) || 0,
    total: keptTotal,
    startedAt,
    lastEventAt: Date.now() / 1000,
    animKey: prev ? prev.animKey : undefined,
    fromLiveProgress: true,
  };
  if (keptTotal > 1) slot.batchTotal = keptTotal;
  slot.synth = nextSynth;
  if (visible) drawTranscript({ preserveScroll: true });
}

function tickSynthCard() {
  const now = Date.now() / 1000;
  for (const [id, slot] of Object.entries(agentLiveState)) {
    if (slot && slot.synth && slot.synth.active && slot.synth.lastEventAt && now - slot.synth.lastEventAt > 180) {
      slot.synth = null;
      if (id === state.current) drawTranscript({ preserveScroll: true });
    }
  }
  const synth = state.synth;
  if (!synth || !synth.active) return;
  const el = document.getElementById("synth-elapsed");
  if (el && synth.startedAt) el.textContent = formatSynthElapsed(Date.now() / 1000 - synth.startedAt);
}
window.setInterval(tickSynthCard, 500);


// --- Deleted messages/media: never resurrect them from polls, caches or live events ---
const deletedMemory = { ids: new Set(), media: new Set(), loadedFor: "" };
function deletedStoreKey() {
  return "herdz-deleted:" + String(state.current || "");
}
function loadDeletedSet() {
  const key = deletedStoreKey();
  if (deletedMemory.loadedFor === key) return;
  deletedMemory.loadedFor = key;
  deletedMemory.ids = new Set();
  deletedMemory.media = new Set();
  try {
    const raw = JSON.parse(sessionStorage.getItem(key) || "{}");
    for (const id of raw.ids || []) deletedMemory.ids.add(String(id));
    for (const m of raw.media || []) deletedMemory.media.add(String(m));
  } catch (error) { /* ignore */ }
}
function saveDeletedSet() {
  try {
    sessionStorage.setItem(deletedStoreKey(), JSON.stringify({ ids: [...deletedMemory.ids], media: [...deletedMemory.media] }));
  } catch (error) { /* ignore */ }
}
const DELETED_MEDIA_RE = /\[\[(?:herdz-image|herdz-video|civitai-image):([A-Za-z0-9_./-]+)\]\]|!?\[[^\]\n]*\]\((herdz-image|herdz-video):([^)\s]+)\)/g;
function mediaKeysInText(text) {
  const keys = [];
  for (const m of String(text || "").matchAll(DELETED_MEDIA_RE)) keys.push(String(m[1] || m[3] || ""));
  return keys.filter(Boolean);
}
function rememberDeleted(item) {
  loadDeletedSet();
  if (item && item.id) deletedMemory.ids.add(String(item.id));
  for (const key of mediaKeysInText(item && item.text)) deletedMemory.media.add(key);
  saveDeletedSet();
}
function stripDeletedMedia(text) {
  if (!deletedMemory.media.size) return text;
  let out = String(text || "").replace(DELETED_MEDIA_RE, (all, a, _k, b) => (deletedMemory.media.has(String(a || b || "")) ? "" : all));
  if (out !== text) {
    out = out.replace(/\[\[herdz-(?:zip|batch):[^\]]*\]\]/g, (all) => all);
    out = out.replace(/[ \t]+\n/g, "\n").replace(/\n{3,}/g, "\n\n").trim();
  }
  return out;
}
function filterDeletedRows(rows) {
  loadDeletedSet();
  if (!deletedMemory.ids.size && !deletedMemory.media.size) return rows || [];
  const out = [];
  for (const row of rows || []) {
    if (!row) continue;
    if (row.id && deletedMemory.ids.has(String(row.id))) continue;
    if (row.role === "assistant" && deletedMemory.media.size) {
      const text = String(row.text || "");
      const next = stripDeletedMedia(text);
      if (next !== text) {
        const body = next.replace(/(?:^|\n)(?:Model:[^\n]*|RunPod (?:PuLID )?batch (?:done|stopped)[^\n]*)/gi, "").replace(/\[\[herdz-(?:zip|batch):[^\]]*\]\]/g, "").trim();
        if (!body) continue;
        out.push({ ...row, text: next });
        continue;
      }
    }
    out.push(row);
  }
  return out;
}
function liveEventDeleted(event) {
  loadDeletedSet();
  const id = String((event && event.message_id) || "");
  if (id && deletedMemory.ids.has(id)) return true;
  const keys = mediaKeysInText(event && event.text);
  return keys.length > 0 && keys.every((k) => deletedMemory.media.has(k));
}

// --- Unpersisted live media (Civitai publishes images with persisted:false and no message_id) ---
// Remember them per bot for this page session so switching chats / refreshes never lose them
// before the final reply (which carries the same markers) is stored.
const liveMediaMemory = Object.create(null);
function rememberLiveMedia(agent, event) {
  if (!event || event.persisted || event.message_id) return;
  const text = String(event.text || "").trim();
  if (!text || !rowHasMedia(text)) return;
  const id = String(agent || event.agent || "");
  if (!id) return;
  const list = liveMediaMemory[id] || (liveMediaMemory[id] = []);
  if (list.some((item) => item.text === text)) return;
  list.push({ text, seq: Number(event.seq) || 0 });
  if (list.length > 400) list.splice(0, list.length - 400);
}
function mediaPathsShownIn(rows) {
  const have = new Set();
  for (const row of rows || []) {
    if (!row || row.role === "user") continue;
    for (const p of rowMediaPaths(row.text)) { have.add(p); have.add(p.replace(/^civitai\//, "")); }
  }
  return have;
}
function pathAlreadyShown(have, p) {
  return have.has(p) || have.has(p.replace(/^civitai\//, "")) || have.has("civitai/" + p);
}
function rememberedLiveMediaRows(agent, rows) {
  const list = liveMediaMemory[String(agent || "")] || [];
  if (!list.length) return [];
  const have = mediaPathsShownIn(rows);
  const extra = [];
  for (const item of list) {
    const paths = visibleMediaPaths(item.text);
    if (!paths.length) continue;
    if (paths.every((p) => pathAlreadyShown(have, p))) continue;
    if (!filterDeletedRowsFor(agent, [{ id: "", role: "assistant", text: item.text }]).length) continue;
    extra.push({ role: "assistant", text: item.text, id: "", liveOnly: true });
    for (const p of paths) have.add(p);
  }
  return extra;
}
function restoreRememberedLiveMedia(agent, rows) {
  const extra = rememberedLiveMediaRows(agent, rows);
  if (!extra.length) return rows || [];
  return (rows || []).concat(extra);
}
// Keep local rows that only exist in the browser (no id) and carry media, when a reload would drop them.
function mergeScopedLiveRows(agent, serverRows, localRows) {
  const keep = (localRows || []).filter((row) => row && !row.id && row.role === "assistant" && rowHasMedia(row.text));
  if (!keep.length) return serverRows;
  const have = mediaPathsShownIn(serverRows);
  const extra = keep.filter((row) => {
    const paths = visibleMediaPaths(row.text);
    return paths.length && !paths.every((p) => pathAlreadyShown(have, p));
  });
  if (!extra.length) return serverRows;
  return filterDeletedRowsFor(agent, (serverRows || []).concat(extra.map((row) => ({ ...row, pending: false }))));
}

function mergeTranscriptRows(fetched, local) {
  const byId = new Map();
  for (const row of fetched || []) {
    if (row && row.id) byId.set(String(row.id), row);
  }
  for (const row of local || []) {
    if (!row) continue;
    if (row.id) {
      const key = String(row.id);
      const merged = { ...(byId.get(key) || {}), ...row };
      merged.run_id = row.run_id || byId.get(key)?.run_id || "";
      merged.export = row.export || byId.get(key)?.export || null;
      byId.set(key, merged);
    }
  }
  const ordered = [...byId.entries()]
    .sort((a, b) => Number(a[0]) - Number(b[0]))
    .map(([, row]) => row);
  for (const row of local || []) {
    if (!row || row.id) continue;
    if (row.role === "user") {
      const head = String(row.text || "").split("\n")[0].trim();
      const exists = HerdzIntake.userAlreadyShown(ordered, row) || ordered.some((item) => {
        if (item.role !== "user") return false;
        const saved = String(item.text || "").trim();
        return saved === head || String(row.text || "").startsWith(saved);
      });
      if (!exists) {
        let at = ordered.length;
        while (at > 0 && isGenerationNoteRow(ordered[at - 1])) at -= 1;
        ordered.splice(at, 0, row);
      } else if (Array.isArray(row.input_images) && row.input_images.length) {
        // Keep the user's input image thumbnails when the saved transcript row replaces the local one.
        const head = String(row.text || "").split("\n")[0].trim();
        for (let k = ordered.length - 1; k >= 0; k--) {
          const item = ordered[k];
          if (!item || item.role !== "user") continue;
          const saved = String(item.text || "").trim();
          if (saved === head || String(row.text || "").startsWith(saved)) {
            if (!Array.isArray(item.input_images) || !item.input_images.length) ordered[k] = { ...item, input_images: row.input_images };
            break;
          }
        }
      }
      continue;
    }
    if (row.role === "assistant") {
      const stamp = assistantStampKey(row.text);
      const savedReply = ordered.some((item) => item.role === "assistant" && (item.text || "").trim() && !item.pending);
      if (row.pending && !(row.text || "").trim() && savedReply) continue;
      const exists = ordered.some((item) => {
        if (item.role !== "assistant") return false;
        if (row.run_id && item.run_id === row.run_id && (item.text || "").trim()) return true;
        if (row.pending && item.pending && row.run_id === item.run_id) return true;
        if (stamp && assistantStampKey(item.text) === stamp) return true;
        return false;
      });
      if (!exists) ordered.push(row);
    }
  }
  return filterDeletedRows(ordered);
}

function reconcileUserDisplay(messages, shown) {
  const next = messages.slice();
  if (!shown) return next;
  for (let i = next.length - 1; i >= 0; i--) {
    if (next[i].role !== "user") continue;
    const saved = String(next[i].text || "").trim();
    const display = shown.trim();
    if (saved === display) return next;
    const head = display.split("\n")[0].trim();
    if (!saved || saved === head || display.startsWith(saved)) {
      next[i] = { ...next[i], text: shown };
    }
    return next;
  }
  return next;
}

function ensureTranscriptTurn(
  messages,
  { shown, reply, runId, export: exportMeta, model, served_model, served_provider, cost },
) {
  const replyText = (reply || "").trim();
  let next = reconcileUserDisplay(messages, shown);
  const metaPatch = {
    ...(model ? { api_model: model } : {}),
    ...(served_model ? { served_model } : {}),
    ...(served_provider ? { served_provider } : {}),
    ...(cost ? { cost } : {}),
  };
  const dropPending = () => {
    for (let i = next.length - 1; i >= 0; i -= 1) {
      if (next[i].role === "assistant" && next[i].pending) {
        next = next.slice(0, i).concat(next.slice(i + 1));
        break;
      }
    }
  };
  if (!replyText) return next;
  if (runId) {
    dropPending();
    for (let i = next.length - 1; i >= 0; i--) {
      if (next[i].role !== "assistant") continue;
      if (next[i].run_id === runId) {
        next[i] = {
          ...next[i],
          text: replyText,
          ...metaPatch,
          pending: false,
          run_id: runId,
          export: exportMeta || next[i].export || null,
        };
        return next;
      }
    }
  }
  if (transcriptHasReply(next, replyText)) {
    dropPending();
    for (let i = next.length - 1; i >= 0; i--) {
      if (next[i].role !== "assistant") continue;
      if (assistantStampKey(next[i].text) === assistantStampKey(replyText)) {
        next[i] = {
          ...next[i],
          ...metaPatch,
          pending: false,
          run_id: next[i].run_id || runId,
          export: next[i].export || exportMeta || null,
        };
        break;
      }
    }
    return next;
  }
  dropPending();
  const hasUser = next.some((item) => item.role === "user" && item.text === shown);
  if (!hasUser) next = next.concat([{ role: "user", text: shown }]);
  const turn = { role: "assistant", text: reply, ...metaPatch, pending: false };
  if (runId) turn.run_id = runId;
  if (exportMeta) turn.export = exportMeta;
  return next.concat([turn]);
}

function pollTranscriptForStudyExport(messageId, turnPatch, attempt) {
  if (attempt > 72) return;
  const delay = attempt < 4 ? 4000 : 10000;
  const pollAgent = state.current;
  const pollConv = state.conversation || "";
  const pollEpoch = viewEpoch;
  window.setTimeout(async () => {
    if (!viewStillCurrent(pollAgent, pollConv, pollEpoch)) return;
    await loadTranscript({ preserveLocal: true });
    if (!viewStillCurrent(pollAgent, pollConv, pollEpoch)) return;
    const row = chatHistory().find(
      (item) =>
        item.role === "assistant" &&
        (messageId
          ? String(item.id) === String(messageId)
          : assistantStampKey(item.text) === assistantStampKey(turnPatch.reply)),
    );
    if (row?.export?.url) {
      const rid = messageId || row.id;
      state.transcript = chatHistory().map((item) =>
        item.role === "assistant" && (rid ? String(item.id) === String(rid) : item.run_id === turnPatch.runId)
          ? { ...item, export: row.export }
          : item,
      );
      drawTranscript();
      setStatus("BUILD file is ready — use Download on the reply.");
      window.setTimeout(() => setStatus(""), 8000);
      return;
    }
    pollTranscriptForStudyExport(messageId, turnPatch, attempt + 1);
  }, delay);
}

function transcriptUrl({ limit = 120, before = "" } = {}) {
  const session = state.conversation ? `&session=${encodeURIComponent(state.conversation)}` : "";
  const older = before ? `&before=${encodeURIComponent(before)}` : "";
  return `/api/transcript?agent=${encodeURIComponent(state.current)}&limit=${limit}${session}${older}`;
}

// Titles of each bot's main conversation (auto-named from its first prompt, or renamed by the user).
const mainConversationTitles = Object.create(null);
let convLabelEditing = false;

function isGenericConvTitle(title) {
  const text = String(title || "").trim().toLowerCase();
  return !text || text === "new chat" || text === "main conversation" || text === "main";
}

function activeConvRenameTarget() {
  if (!state.current) return null;
  if (!state.conversation) return { agent: state.current, id: "", main: true };
  if (isManagedConversation()) return { agent: state.current, id: state.conversation, main: false };
  return null;
}

function activeConvTitle() {
  if (!state.conversation) {
    const stored = mainConversationTitles[state.current];
    return isGenericConvTitle(stored) ? "New chat" : stored;
  }
  const managed = managedConversations[state.conversation];
  if (managed) return isGenericConvTitle(managed.title) ? "New chat" : managed.title;
  return "";
}

function updateConvLabel(canonical = !state.conversation) {
  const label = $("conv-label");
  if (!label || convLabelEditing) return;
  renderConvTabs();
  const target = activeConvRenameTarget();
  let text;
  if (!state.conversation) {
    text = activeConvTitle();
  } else if (managedConversations[state.conversation]) {
    text = activeConvTitle();
  } else {
    text = "History";
  }
  label.textContent = "";
  const span = document.createElement("span");
  span.className = "conv-label-text";
  span.textContent = text;
  label.appendChild(span);
  const editable = Boolean(target);
  label.classList.toggle("is-editable", editable);
  if (editable) {
    const pencil = document.createElement("span");
    pencil.className = "conv-label-pencil";
    pencil.setAttribute("aria-hidden", "true");
    pencil.innerHTML = '<svg viewBox="0 0 24 24"><path d="M4 20h4l10.5-10.5a2.1 2.1 0 0 0-3-3L5 17v3z" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linejoin="round"/></svg>';
    label.appendChild(pencil);
    label.setAttribute("role", "button");
    label.setAttribute("tabindex", "0");
    label.title = "Rename conversation";
    label.setAttribute("aria-label", "Rename conversation: " + text);
  } else {
    label.removeAttribute("role");
    label.removeAttribute("tabindex");
    label.removeAttribute("title");
    label.removeAttribute("aria-label");
  }
}

function beginConvLabelRename() {
  const label = $("conv-label");
  const target = activeConvRenameTarget();
  if (!label || !target || convLabelEditing) return;
  convLabelEditing = true;
  const original = activeConvTitle();
  const input = document.createElement("input");
  input.type = "text";
  input.className = "conv-label-input";
  input.maxLength = 80;
  input.value = original === "New chat" ? "" : original;
  input.placeholder = "Conversation name";
  input.setAttribute("aria-label", "Conversation title");
  label.textContent = "";
  label.classList.add("is-editing");
  label.appendChild(input);
  let finished = false;
  const finish = async (save) => {
    if (finished) return;
    finished = true;
    const title = input.value.trim();
    convLabelEditing = false;
    label.classList.remove("is-editing");
    if (save && title && title !== original) {
      try {
        const data = await api("/api/conversations/rename", {
          method: "POST",
          body: JSON.stringify({ agent: target.agent, id: target.id, title }),
        });
        const saved = (data && data.title) || title;
        if (target.main) mainConversationTitles[target.agent] = saved;
        else if (managedConversations[target.id]) managedConversations[target.id].title = saved;
      } catch (error) {
        setStatus(error.message || "Could not rename the conversation.", true);
      }
    }
    updateConvLabel();
    loadConversations().catch(() => {});
  };
  input.addEventListener("keydown", (event) => {
    if (event.key === "Enter") {
      event.preventDefault();
      finish(true);
    } else if (event.key === "Escape") {
      event.preventDefault();
      finish(false);
    }
    event.stopPropagation();
  });
  input.addEventListener("blur", () => finish(true));
  input.addEventListener("click", (event) => event.stopPropagation());
  input.focus();
  input.select();
}

function scheduleConvTitleRefresh(delays = [1200, 4000, 9000]) {
  const agent = state.current;
  const conv = state.conversation || "";
  for (const delay of delays) {
    window.setTimeout(() => {
      if (state.current !== agent || (state.conversation || "") !== conv) return;
      refreshManagedConversations();
    }, delay);
  }
}

$("conv-label")?.addEventListener("click", () => beginConvLabelRename());
$("conv-label")?.addEventListener("keydown", (event) => {
  if ((event.key === "Enter" || event.key === " ") && !convLabelEditing) {
    event.preventDefault();
    beginConvLabelRename();
  }
});

// --- Conversation manager ("+ New chat") ---
const managedConversations = Object.create(null);

function isManagedConversation(id = state.conversation) {
  return Boolean(id) && Boolean(managedConversations[id]);
}

function rememberManaged(rows) {
  for (const item of rows || []) {
    if (item && item.managed && item.id) managedConversations[item.id] = item;
    if (item && item.canonical && item.agent && !isGenericConvTitle(item.title)) mainConversationTitles[item.agent] = item.title;
  }
}

function relativeConvTime(stamp) {
  const value = Number(stamp) || 0;
  if (!value) return "";
  const diff = Math.max(0, Date.now() / 1000 - value);
  if (diff < 60) return "just now";
  if (diff < 3600) return `${Math.floor(diff / 60)} min ago`;
  if (diff < 86400) return `${Math.floor(diff / 3600)} h ago`;
  return `${Math.floor(diff / 86400)} d ago`;
}

async function refreshManagedConversations() {
  if (!state.current) return;
  try {
    const data = await api("/api/conversations?agent=" + encodeURIComponent(state.current));
    rememberManaged(data.conversations || []);
    updateConvLabel();
  } catch (error) { /* ignore */ }
}

async function switchToConversation(id, title) {
  stashVisibleTranscript();
  state.conversation = id || "";
  if (id && title) managedConversations[id] = { ...(managedConversations[id] || {}), id, title, managed: true };
  beginViewSwitch();
  const epoch = viewEpoch;
  try {
    await loadTranscript();
  } catch (error) {
    state.transcript = [];
  }
  if (epoch !== viewEpoch) return;
  drawTranscript();
  updateConvLabel(!state.conversation);
  scrollTranscriptToEnd();
  renderConvTabs();
  refreshConversationsThrottled(state.current);
}

async function startNewChat() {
  if (!state.current || state.creating) return;
  closeConvPanel();
  const button = $("conv-new");
  if (button) button.disabled = true;
  try {
    const data = await api("/api/conversations/new", { method: "POST", body: JSON.stringify({ agent: state.current }) });
    if (!data || !data.id) throw new Error("Could not create a new chat.");
    managedConversations[data.id] = { ...data, managed: true };
    addConvTab(state.current, data.id, data.title || "New chat");
    await switchToConversation(data.id, data.title || "New chat");
    closeConvPanel();
    $("message")?.focus();
  } catch (error) {
    setStatus(error.message || "Could not create a new chat.", true);
  } finally {
    if (button) button.disabled = false;
  }
}

function convActionButton(label, title, handler) {
  const button = document.createElement("button");
  button.type = "button";
  button.className = "conv-action";
  button.textContent = label;
  button.title = title;
  button.setAttribute("aria-label", title);
  button.addEventListener("click", (event) => {
    event.stopPropagation();
    handler();
  });
  return button;
}

function beginConvRename(entry, item) {
  const form = document.createElement("form");
  form.className = "conv-rename";
  const input = document.createElement("input");
  input.type = "text";
  input.maxLength = 80;
  input.value = item.title || "";
  input.setAttribute("aria-label", "Conversation title");
  const save = document.createElement("button");
  save.type = "submit";
  save.className = "conv-action";
  save.textContent = "Save";
  const cancel = document.createElement("button");
  cancel.type = "button";
  cancel.className = "conv-action";
  cancel.textContent = "Cancel";
  cancel.addEventListener("click", () => loadConversations().catch(() => {}));
  form.append(input, save, cancel);
  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    const title = input.value.trim();
    if (!title) return;
    try {
      await api("/api/conversations/rename", {
        method: "POST",
        body: JSON.stringify({ agent: item.agent || state.current, id: item.id, title }),
      });
      if (managedConversations[item.id]) managedConversations[item.id].title = title;
      updateConvLabel();
    } catch (error) {
      setStatus(error.message || "Could not rename the conversation.", true);
    }
    loadConversations().catch(() => {});
  });
  entry.innerHTML = "";
  entry.appendChild(form);
  input.focus();
  input.select();
}

async function deleteManagedConversation(item) {
  const title = item.title || "New chat";
  if (!window.confirm("Delete " + JSON.stringify(title) + "? Its messages will be removed. This cannot be undone.")) return;
  try {
    await api("/api/conversations/delete", {
      method: "POST",
      body: JSON.stringify({ agent: item.agent || state.current, id: item.id }),
    });
  } catch (error) {
    setStatus(error.message || "Could not delete the conversation.", true);
    return;
  }
  delete managedConversations[item.id];
  delete scopeTranscripts[viewScopeKey(item.agent || state.current, item.id)];
  {
    const owner = item.agent || state.current;
    const tabs = convTabsFor(owner);
    const at = tabs.findIndex((tab) => tab.id === item.id);
    if (at >= 0) { tabs.splice(at, 1); saveConvTabs(); }
    dropScopeDom(viewScopeKey(owner, item.id));
    renderConvTabs(true);
  }
  if (state.conversation === item.id) {
    await switchToConversation("", "");
  } else {
    loadConversations().catch(() => {});
  }
}

async function loadTranscript({ preserveLocal } = {}) {
  const reqAgent = state.current;
  const reqConv = state.conversation || "";
  const reqEpoch = viewEpoch;
  const key = viewScopeKey(reqAgent, reqConv);
  const seq = (scopeFetchSeq[key] = (scopeFetchSeq[key] || 0) + 1);
  const url = transcriptUrl({ limit: 120 });
  const localAtRequest = preserveLocal && !reqConv ? chatHistory().slice() : [];
  const data = await api(url);
  if (scopeFetchSeq[key] !== seq) return false; // a newer fetch for the same view superseded this one
  if (!viewStillCurrent(reqAgent, reqConv, reqEpoch)) {
    // Late response for a bot/conversation that is no longer on screen: keep it in THAT scope's cache only.
    const rows = filterDeletedRowsFor(reqAgent, data.messages || []);
    // Keep unpersisted live media rows that bot received in the background meanwhile.
    const kept = !reqConv && Array.isArray(scopeTranscripts[key]) ? scopeTranscripts[key] : [];
    const mergedLate = kept.length ? mergeScopedLiveRows(reqAgent, rows, kept) : rows;
    scopeTranscripts[key] = mergedLate;
    if (!reqConv && !activeChats[reqAgent]) state.transcriptCache[reqAgent] = mergedLate.slice();
    return false;
  }
  let local = localAtRequest;
  if (preserveLocal && !reqConv) {
    // Live events (e.g. Civitai images, which are never persisted) may have been appended while awaiting.
    const nowRows = chatHistory().slice();
    local = mergeTranscriptRows(localAtRequest, nowRows);
    const scoped = scopeTranscripts[key];
    if (Array.isArray(scoped) && scoped.length) local = mergeTranscriptRows(local, scoped);
  }
  state.transcript = preserveLocal && !reqConv ? mergeTranscriptRows(data.messages || [], local) : filterDeletedRows(data.messages || []);
  if (!reqConv && !preserveLocal) state.transcript = mergeScopedLiveRows(reqAgent, state.transcript, chatHistory().slice());
  if (!reqConv) state.transcript = restoreRememberedLiveMedia(reqAgent, state.transcript);
  if (!reqConv) applyTranscriptCache(reqAgent);
  scopeTranscripts[key] = state.transcript.slice();
  state.transcriptPaging.hasMore = Boolean(data.has_more);
  state.transcriptPaging.loadingOlder = false;
  state.hermesSession = data.session || "";
  if (typeof data.conversation_title === "string") {
    if (!reqConv || data.canonical) {
      if (data.conversation_title) mainConversationTitles[reqAgent] = data.conversation_title;
    } else if (managedConversations[reqConv] && data.conversation_title) {
      managedConversations[reqConv].title = data.conversation_title;
    }
  }
  updateConvLabel(Boolean(data.canonical) || !reqConv);
  return true;
}

// filterDeletedRows for a bot that is not on screen (deletedMemory belongs to the current bot).
function filterDeletedRowsFor(agentId, rows) {
  if (String(agentId || "") === String(state.current || "")) return filterDeletedRows(rows);
  let ids = new Set(), media = new Set();
  try {
    const raw = JSON.parse(sessionStorage.getItem("herdz-deleted:" + String(agentId || "")) || "{}");
    ids = new Set((raw.ids || []).map(String));
    media = new Set((raw.media || []).map(String));
  } catch (error) { /* ignore */ }
  if (!ids.size && !media.size) return rows || [];
  return (rows || []).filter((row) => {
    if (!row) return false;
    if (row.id && ids.has(String(row.id))) return false;
    const keys = mediaKeysInText(row.text);
    if (keys.length && keys.every((k) => media.has(k))) return false;
    return true;
  });
}

async function loadOlderTranscript() {
  const box = $("transcript");
  if (!box || state.transcriptPaging.loadingOlder || !state.transcriptPaging.hasMore) return;
  const oldest = state.transcript[0];
  if (!oldest || !oldest.id) return;
  state.transcriptPaging.loadingOlder = true;
  const prevHeight = box.scrollHeight;
  const prevTop = box.scrollTop;
  const reqAgent = state.current;
  const reqConv = state.conversation || "";
  const reqEpoch = viewEpoch;
  try {
    const data = await api(transcriptUrl({ limit: 40, before: oldest.id }));
    if (!viewStillCurrent(reqAgent, reqConv, reqEpoch)) return;
    const older = data.messages || [];
    if (!older.length) {
      state.transcriptPaging.hasMore = false;
      return;
    }
    state.transcript = filterDeletedRows(older).concat(state.transcript);
    state.transcriptPaging.hasMore = Boolean(data.has_more);
    drawTranscript({ preserveScroll: true, prevHeight, prevTop: prevTop });
  } finally {
    if (viewStillCurrent(reqAgent, reqConv, reqEpoch)) state.transcriptPaging.loadingOlder = false;
  }
}

function scrollTranscriptToEnd() {
  const box = $("transcript");
  if (!box) return;
  const app = $("app");
  if (app?.hidden) {
    state.transcriptScrollPending = true;
    return;
  }
  state.transcriptScrollPending = false;
  const jump = () => {
    box.scrollTop = box.scrollHeight;
  };
  jump();
  requestAnimationFrame(() => {
    jump();
    requestAnimationFrame(jump);
  });
}

function flushPendingTranscriptScroll() {
  if (!$("transcript")?.children?.length) return;
  scrollTranscriptToEnd();
  if (!state.transcriptScrollPending) return;
  requestAnimationFrame(() => {
    scrollTranscriptToEnd();
    requestAnimationFrame(scrollTranscriptToEnd);
  });
}

function maybeLoadOlderTranscript() {
  const box = $("transcript");
  if (!box || box.scrollTop > 96) return;
  loadOlderTranscript().catch(() => {});
}

function seenMap() {
  return readBox("cadu-seen");
}

function recentIds() {
  try {
    const raw = JSON.parse(localStorage.getItem("cadu-recent") || "[]");
    return Array.isArray(raw) ? raw.filter((id) => typeof id === "string") : [];
  } catch (error) {
    return [];
  }
}

function talkedStamp(agent) {
  const stamp = Date.parse((agent && agent.last_talked_at) || "");
  return Number.isFinite(stamp) ? stamp : 0;
}

function sortedAgents() {
  return [...state.agents].sort((a, b) => {
    const talked = talkedStamp(b) - talkedStamp(a);
    if (talked) return talked;
    const named = String(a.name || a.id).localeCompare(String(b.name || b.id));
    if (named) return named;
    return String(a.id).localeCompare(String(b.id));
  });
}

function orderedAgents() {
  const query = ($("agent-filter") && $("agent-filter").value || "").trim().toLowerCase();
  return sortedAgents().filter((agent) => !query || `${agent.name} ${agent.preview || ""}`.toLowerCase().includes(query));
}

function bumpAgent(id) {
  if (!id) return;
  const before = railTopId();
  const next = [id, ...recentIds().filter((item) => item !== id)].slice(0, 40);
  localStorage.setItem("cadu-recent", JSON.stringify(next));
  const agent = state.agents.find((item) => item.id === id);
  if (agent) agent.last_talked_at = new Date().toISOString();
  drawAgents(before !== id ? id : "");
}

function mergeTalkedAgents(rows) {
  const local = new Map((state.agents || []).map((agent) => [agent.id, agent.last_talked_at || ""]));
  return (rows || []).map((agent) => {
    const stamp = local.get(agent.id) || "";
    if (laterThan(stamp, agent.last_talked_at || "")) agent.last_talked_at = stamp;
    return agent;
  });
}

async function syncAgentTalked() {
  const data = await api("/api/agents");
  if (Array.isArray(data.agents) && data.agents.length) state.agents = mergeTalkedAgents(data.agents);
}

function openedMap() {
  return readBox("cadu-opened");
}

function markOpened(id) {
  if (!id) return;
  const map = openedMap();
  map[id] = new Date().toISOString();
  localStorage.setItem("cadu-opened", JSON.stringify(map));
}

function laterThan(left, right) {
  const a = Date.parse(left || "");
  const b = Date.parse(right || "");
  return Number.isFinite(a) && (!Number.isFinite(b) || a > b);
}

function isRunpodLive(agentId) {
  const row = (state.runpodLive || {})[agentId];
  if (!row || !row.at) return false;
  return Date.now() - row.at < 60000;
}

function agentDot(agent) {
  const live = (state.agentLive || {})[agent.id] || {};
  const attn = (state.runpodAttention || {})[agent.id];
  if (live.approval || live.error || attn) return "blue";
  const seen = seenMap();
  const preview = previewText(agent.preview || "");
  const openedAt = (openedMap()[agent.id] || "");
  const unread = agent.id !== state.current && Object.prototype.hasOwnProperty.call(seen, agent.id) && seen[agent.id] !== preview;
  const unseenDone = agent.id !== state.current && laterThan(live.completed_at, openedAt);
  if (unread || unseenDone) return "yellow";
  return "";
}

function railTopId() {
  const top = sortedAgents()[0];
  return top ? top.id : "";
}

function agentRunning(agent) {
  const live = (state.agentLive || {})[agent.id] || {};
  return Boolean(live.running || activeChats[agent.id] || isRunpodLive(agent.id));
}

function gridLoaderHtml() {
  return '<span class="grid-loader" aria-label="Working"><i></i><i></i><i></i><i></i><i></i><i></i><i></i><i></i><i></i></span>';
}

function captainAvatar() {
  return `<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M12 3.4c-3.3 0-5.8 2.4-5.8 5.5 0 1.8.8 3.2 2 4.1v1.7c0 .6.5 1.1 1.1 1.1h5.4c.6 0 1.1-.5 1.1-1.1V13c1.2-.9 2-2.3 2-4.1 0-3.1-2.5-5.5-5.8-5.5Z" fill="none" stroke="currentColor" stroke-width="1.7"/><path d="M9.4 8.6h.01M14.6 8.6h.01" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round"/></svg>`;
}

function captainStamp() {
  const map = openedMap();
  const raw = map && map.captain ? Date.parse(map.captain) : 0;
  return Number.isFinite(raw) ? raw : 0;
}

function drawAgents(liftId) {
  const query = ($("agent-filter") && $("agent-filter").value || "").trim().toLowerCase();
  const capOpen = captainsViewOpen();
  const gtermOpen = globalCmdOpen();
  const showCaptain = !query || "captain cockpit".includes(query);
  const captainItem = showCaptain ? [{ id: "captain", name: "Captain", preview: "Cockpit", last_talked_at: (openedMap() || {}).captain || "", _isCaptain: true }] : [];
  const list = orderedAgents().filter((agent) => agent.id !== "captain-first-mate" && agent.id !== "captain").concat(captainItem);
  list.sort((a, b) => {
    const ta = a._isCaptain ? captainStamp() : talkedStamp(a);
    const tb = b._isCaptain ? captainStamp() : talkedStamp(b);
    if (tb !== ta) return tb - ta;
    const recent = recentIds();
    const ra = recent.indexOf(a.id);
    const rb = recent.indexOf(b.id);
    if (ra !== rb) {
      if (ra === -1) return 1;
      if (rb === -1) return -1;
      return ra - rb;
    }
    return String(a.name || "").localeCompare(String(b.name || ""));
  });
  $("agents").innerHTML = list.map((agent) => {
    if (agent._isCaptain) {
      return '<li class="agent-row' + (liftId === "captain" ? " is-lift" : "") + '" data-id="captain">' +
        '<button class="agent agent-card ' + (capOpen ? "is-open" : "") + '" data-id="captain" type="button">' +
        '<span class="avatar">' + captainAvatar() + '</span>' +
        '<span class="agent-copy"><strong class="agent-title-row"><span class="agent-title-text">Captain</span></strong><span class="preview">Cockpit</span></span>' +
        '</button></li>';
    }
    const preview = previewText(agent.preview || "");
    const running = agentRunning(agent);
    const dot = running || agent.id === state.current ? "" : agentDot(agent);
    const dotLabel = dot === "blue" ? "Needs attention" : dot === "yellow" ? "Finished — not yet reviewed" : dot === "green" ? "Completed and reviewed" : "";
    const bars = running ? '<span class="think-bars think-bars--agent" aria-label="Working"><i></i><i></i><i></i></span>' : "";
    const gutterBars = "";
    const isSelected = !capOpen && !gtermOpen && agent.id === state.current;
    const dotHtml = dot ? '<span class="status-dot is-' + dot + '" aria-label="' + dotLabel + '"></span>' : "";
    const prevHtml = preview ? '<span class="preview">' + escapeHtml(preview) + '</span>' : "";
    return '<li class="agent-row' + (agent.id === liftId ? " is-lift" : "") + '" data-id="' + agent.id + '">' +
      '<button class="agent agent-card ' + (isSelected ? "is-open" : "") + ' ' + (agent.archived ? "is-archived" : "") + '" data-id="' + agent.id + '" type="button">' +
      '<span class="avatar">' + agent.avatar + dotHtml + '</span>' +
      '<span class="agent-copy"><strong class="agent-title-row"><span class="agent-title-text">' + escapeHtml(agent.name) + '</span></strong>' + (prevHtml || bars ? '<span class="agent-preview-row">' + prevHtml + bars + '</span>' : '') + '</span>' +
      '</button>' +
      '<button class="agent-more" type="button" aria-label="Panel for ' + escapeHtml(agent.name) + '">⋯</button>' +
      '</li>';
  }).join("");
  for (const button of document.querySelectorAll(".agent")) {
    button.addEventListener("click", (event) => {
      const row = button.closest(".agent-row");
      if (row && row.dataset.held === "1") {
        row.dataset.held = "";
        event.preventDefault();
        return;
      }
      if (button.dataset.id === "captain") {
        openCaptainCockpit();
        return;
      }
      selectAgent(button.dataset.id);
    });
  }
  for (const row of document.querySelectorAll(".agent-row")) {
    const more = row.querySelector(".agent-more");
    if (!more) return;
    more.addEventListener("click", (event) => {
      event.stopPropagation();
      openInfo("settings", row.dataset.id);
    });
  }
}

function errorFixHint(message) {
  const text = (message || "").toLowerCase();
  if (text.includes("409") && text.includes("unknown_execution")) {
    return "The Hermes gateway lost track of an execution (often a stale shared session). The panel should call the provider API directly with your selected model. Fix Now asks the agent to continue without re-uploading when possible.";
  }
  if (text.includes("timeout")) {
    return "A vision or model step timed out. Try fewer images, a faster model, or send again.";
  }
  return "Open the Logs tab for step timings, then retry with a smaller attachment or another model.";
}

function exportDownloadLabel(exp) {
  const kind = (exp.kind || "").toLowerCase();
  const name = (exp.name || "").toLowerCase();
  if (kind === "json" || name.endsWith(".json")) return "Download JSON";
  if (kind === "md" || name.endsWith(".md")) return "Download MD";
  if (kind === "csv" || name.endsWith(".csv")) return "Download CSV";
  if (kind === "pdf" || name.endsWith(".pdf")) return "Download PDF";
  if (kind === "txt" || name.endsWith(".txt")) return "Download TXT";
  return exp.name ? `Download ${exp.name}` : "Download file";
}

function inferClientExport(item, userItem) {
  const exp = item?.export;
  if (exp?.url) return exp;
  if (!userMessageWantsFileExport(userItem?.text)) return null;
  return extractClientExportBody(item, userItem);
}

async function tryRecoverCompletedReply(shown, prior, chat) {
  const owner = chat && chat.agent ? chat : { agent: state.current };
  try {
    const convPart = chat && chat.agent && chatConv(chat) ? "&session=" + encodeURIComponent(chatConv(chat)) : "";
    const data = await api(`/api/transcript?agent=${encodeURIComponent(owner.agent)}&limit=120${convPart}`);
    const items = filterDeletedRowsFor(owner.agent, (data && data.messages) || []);
    for (let i = items.length - 1; i >= 0; i--) {
      if (items[i].role !== "user" || items[i].text !== shown) continue;
      const next = items[i + 1];
      if (next?.role === "assistant" && (next.text || "").trim()) {
        if (chat && chat.agent) writeChatRows(chat, items);
        else {
          state.transcript = items;
          drawTranscript();
        }
        if (!chat || chatViewIsVisible(chat)) scrollTranscriptToEnd();
        return true;
      }
    }
  } catch (error) {
    return false;
  }
  return false;
}

function findAssistantForCopy(copyKey) {
  const key = String(copyKey || "");
  if (!key) return null;
  if (key.startsWith("idx:")) {
    const index = Number(key.slice(4));
    const row = chatHistory()[index];
    return row?.role === "assistant" ? row : null;
  }
  const row = chatHistory().find((item) => item.id && String(item.id) === key);
  return row?.role === "assistant" ? row : null;
}

let copyToastHideTimer = 0;
let copyToastRemoveTimer = 0;

function showCopyToast() {
  let toast = $("copy-toast");
  if (!toast) {
    toast = document.createElement("div");
    toast.id = "copy-toast";
    toast.className = "copy-toast";
    toast.setAttribute("role", "status");
    toast.setAttribute("aria-live", "polite");
    toast.textContent = "Copied to clipboard";
    document.body.appendChild(toast);
  }
  clearTimeout(copyToastHideTimer);
  clearTimeout(copyToastRemoveTimer);
  toast.hidden = false;
  toast.classList.remove("is-out");
  toast.classList.add("is-visible");
  copyToastHideTimer = window.setTimeout(() => {
    toast.classList.remove("is-visible");
    toast.classList.add("is-out");
    copyToastRemoveTimer = window.setTimeout(() => {
      toast.hidden = true;
      toast.classList.remove("is-out");
    }, 380);
  }, 1800);
}

async function copyAssistantMessage(copyKey, button) {
  const item = findAssistantForCopy(copyKey);
  const text = assistantPlaintext(item);
  if (!text) return;
  try {
    await navigator.clipboard.writeText(text);
  } catch (error) {
    const area = document.createElement("textarea");
    area.value = text;
    area.setAttribute("readonly", "");
    area.style.position = "fixed";
    area.style.left = "-9999px";
    document.body.appendChild(area);
    area.select();
    document.execCommand("copy");
    area.remove();
  }
  showCopyToast();
  if (button) {
    button.classList.add("is-copied");
    window.setTimeout(() => button.classList.remove("is-copied"), 1400);
  }
}

function downloadClientExport(exp) {
  const body = exp?.clientBody || "";
  if (!body) return;
  const name = exp.name || "export.md";
  const type = name.endsWith(".json") ? "application/json" : "text/markdown;charset=utf-8";
  const blob = new Blob([body], { type });
  const url = URL.createObjectURL(blob);
  const link = document.createElement("a");
  link.href = url;
  link.download = name;
  link.click();
  URL.revokeObjectURL(url);
}

const TURN_COPY_ICON =
  '<svg class="turn-copy-icon" width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><rect x="9" y="9" width="13" height="13" rx="2" ry="2"/><path d="M5 15H4a2 2 0 0 1-2-2V4a2 2 0 0 1 2-2h9a2 2 0 0 1 2 2v1"/></svg>';

const TURN_DELETE_ICON =
  '<svg class="turn-delete-icon" width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M18 6L6 18M6 6l12 12"/></svg>';

function assistantCopyKey(item, index) {
  return item?.id ? String(item.id) : `idx:${index}`;
}

function assistantPlaintext(item) {
  return splitAssistantMessage(item?.text || "").body.trim();
}

function turnCopyButton(copyKey, extraClass = "") {
  const cls = extraClass ? `turn-copy ${extraClass}` : "turn-copy";
  return `<button type="button" class="${cls}" data-copy-assistant="${escapeHtml(copyKey)}" title="Copy message text" aria-label="Copy message text">${TURN_COPY_ICON}</button>`;
}

function turnDeleteButton(item) {
  if (!item?.id) return "";
  return `<button type="button" class="turn-delete" data-delete-message="${escapeHtml(String(item.id))}" data-delete-role="${escapeHtml(item.role || "")}" title="Delete message" aria-label="Delete message">${TURN_DELETE_ICON}</button>`;
}

function bubbleTopActions(item, index) {
  const parts = [];
  const del = turnDeleteButton(item);
  if (del) parts.push(del);
  if (item.role === "assistant") parts.push(turnCopyButton(assistantCopyKey(item, index), "turn-copy--top"));
  if (!parts.length) return "";
  return `<div class="bubble-top-actions">${parts.join("")}</div>`;
}

function deleteMessageConfirmText(item) {
  const hasExport = Boolean(item?.export?.url || item?.export?.path);
  if (item?.role === "assistant" && hasExport) {
    return "Delete this assistant message from history? The model will not see it on future turns. The generated output file for this turn will also be removed. Uploaded input attachments are kept. This cannot be undone.";
  }
  return "Delete this message from history? The model will not see it on future turns. Uploaded input attachments are kept. This cannot be undone.";
}

async function deleteTranscriptMessage(messageId, item) {
  if (!messageId || !window.confirm(deleteMessageConfirmText(item))) return;
  const target = item || chatHistory().find((row) => String(row.id) === String(messageId));
  rememberDeleted(target || { id: messageId });
  state.transcript = filterDeletedRows(chatHistory().filter((row) => String(row.id) !== String(messageId)));
  syncTranscriptCache();
  drawTranscript();
  try {
    await api("/api/transcript/delete", {
      method: "POST",
      body: JSON.stringify({ agent: state.current, message_id: String(messageId), ...(isManagedConversation() ? { session: state.conversation } : {}) }),
    });
  } catch (error) {
    setStatus("Could not delete the message on the server.", true);
  }
  state.transcript = filterDeletedRows(chatHistory());
  syncTranscriptCache();
  if (infoState.tab === "session") {
    try {
      await loadSessionContext();
      renderInfo();
    } catch (error) {
      /* sidebar refresh is best-effort */
    }
  }
  drawTranscript();
}

function messageQaJudged(item) {
  if (item?.qa_judged || item?.qa) return true;
  const raw = String(item?.text || "");
  return (
    /\bJudge \([^)]+\):\s*(approve|review)\b/i.test(raw) ||
    /Changes: the principal rewrote the reply after the judge review\./i.test(raw) ||
    /\n- qa .+\n- correction /i.test(raw)
  );
}

function turnMetaHtml(item, meta, userItem, copyKey) {
  if (item.role !== "assistant") return "";
  const label = modelFooterLabel(meta, item);
  const runId = item.run_id ? escapeHtml(item.run_id) : "";
  const messageId = item.id ? escapeHtml(String(item.id)) : "";
  const exp = inferClientExport(item, userItem);
  const download = exp?.url
    ? `<a class="turn-meta-download" href="${escapeHtml(exp.url)}" download="${escapeHtml(exp.name || "export")}" title="Download ${escapeHtml(exp.name || "file")}">${escapeHtml(exportDownloadLabel(exp))}</a>`
    : exp?.clientBody
      ? `<button type="button" class="turn-meta-download" data-client-export="${escapeHtml(item.id ? String(item.id) : "")}" title="Download ${escapeHtml(exp.name || "file")}">${escapeHtml(exportDownloadLabel(exp))}</button>`
      : "";
  const qaBadge = messageQaJudged(item)
    ? `<span class="turn-meta-qa-judged" title="Reviewed by QA Judge before this text was saved">QA Judged</span>`
    : "";
  return `<footer class="turn-meta"><span class="turn-meta-model">${escapeHtml(label)}</span><div class="turn-meta-actions">${qaBadge}${download}<button type="button" class="turn-meta-log" data-run-log="${runId}" data-message-id="${messageId}" title="Open execution log for this turn in the right panel">View log</button>${turnCopyButton(copyKey, "turn-copy--footer")}</div></footer>`;
}

const USER_PREVIEW_CHARS = 520;

function userMessageKey(item, index) {
  return item.id ? String(item.id) : `local:${index}:${item.role}`;
}

function userInputImagesHtml(item) {
  const images = Array.isArray(item && item.input_images) ? item.input_images : [];
  const cells = images
    .filter((img) => img && typeof img.url === "string" && (/^\/api\//.test(img.url) || img.url.startsWith("blob:")))
    .slice(0, 4)
    .map((img) => {
      const label = escapeHtml(String(img.label || "Input image"));
      return `<a class="bubble-user-input" href="${escapeHtml(img.url)}" target="_blank" rel="noopener" title="${label}"><img src="${escapeHtml(img.url)}" alt="${label}" loading="lazy" /><span>${label}</span></a>`;
    });
  return cells.length ? `<span class="bubble-user-inputs">${cells.join("")}</span>` : "";
}

function userTurnInputImages(attachments, savedRef) {
  const out = [];
  for (const file of attachments || []) {
    if (!file || !isImageAttachment(file)) continue;
    try {
      out.push({ url: URL.createObjectURL(file), label: file.name || "Input image" });
    } catch (_err) {
      /* preview unavailable */
    }
  }
  if (!out.length && savedRef && savedRef.id) {
    out.push({ url: `/api/refs/${encodeURIComponent(savedRef.id)}/image`, label: `Ref: ${savedRef.label || ""}`.trim() });
  }
  return out.slice(0, 4);
}

function carryUserInputImages(rows, inputs, shown) {
  if (!Array.isArray(rows) || !inputs || !inputs.length) return rows;
  const head = String(shown || "").trim().split("\n")[0].trim();
  for (let i = rows.length - 1; i >= 0; i--) {
    const row = rows[i];
    if (!row || row.role !== "user") continue;
    const text = String(row.text || "").trim();
    if (!head || text === head || text.startsWith(head) || String(shown || "").trim().startsWith(text)) {
      if (!Array.isArray(row.input_images) || !row.input_images.length) rows[i] = { ...row, input_images: inputs };
    }
    break;
  }
  return rows;
}

function userBubbleHtml(item, index) {
  let text = stripDsml(item.text || "");
  if (text.startsWith("DeepSeek returned a tool call")) text = "Tool call";
  const key = userMessageKey(item, index);
  const body = text.length <= USER_PREVIEW_CHARS || state.expandedUser.has(key)
    ? escapeHtml(text)
    : `${escapeHtml(text.slice(0, USER_PREVIEW_CHARS))}… <button type="button" class="see-more" data-expand-user="${escapeHtml(key)}">See more</button>`;
  const tag = item.tag || (item.intake === "steer" ? "Added to current task" : item.intake === "next" ? "Next turn" : "");
  const inputs = userInputImagesHtml(item);
  const copy = `${inputs}<span class="bubble-user-copy">${body}</span>`;
  return tag ? `${copy}<span class="intake-tag">${escapeHtml(tag)}</span>` : copy;
}

const DSML_BLOCK = /<\s*(?:｜|\|)\s*(?:｜|\|)?\s*DSML\s*(?:｜|\|)\s*(?:｜|\|)?\s*(?:tool_)?calls\s*>[\s\S]*?<\s*\/\s*(?:｜|\|)\s*(?:｜|\|)?\s*DSML\s*(?:｜|\|)\s*(?:｜|\|)?\s*(?:tool_)?calls\s*>/gi;
const CONNECT_MARK = /\[\[herdz-connect:([a-z][a-z0-9-]{0,40})\]\]/gi;

function cleanMediaMarkers(text) {
  return String(text || "")
    .replace(/\[\[herdz-image:[^\]]*\]\]/g, " Image generated ")
    .replace(/\[\[civitai-image:[^\]]*\]\]/g, " Image generated ")
    .replace(/\[\[herdz-video:[^\]]*\]\]/g, " Video generated ")
    .replace(/\[\[herdz-zip:[^\]]*\]\]/g, " Batch ready ")
    .replace(/\[\[herdz-batch:[^\]]*\]\]/g, " Batch ready ")
    .replace(/(Image generated\s*){2,}/g, "Image generated ")
    .replace(/\s+/g, " ")
    .trim();
}

function previewText(text) {
  const cleaned = cleanMediaMarkers(stripDsml(String(text || ""))).replace(/\s+/g, " ").trim();
  if (!cleaned || cleaned.startsWith("DeepSeek returned a tool call")) return cleaned ? "Tool call" : "";
  return cleaned;
}

function stripDsml(text) {
  const raw = String(text || "");
  if (!/DSML/i.test(raw)) return raw;
  const stripped = raw.replace(DSML_BLOCK, "").replace(/<\s*(?:｜|\|)\s*(?:｜|\|)?\s*DSML[\s\S]*$/i, "").trim();
  if (stripped) return stripped;
  return "DeepSeek returned a tool call as text, so it was not executed. Restart the Hermes gateway so tool-call recovery can run the tool, then send the request again.";
}

function splitConnectMarkers(text) {
  const ids = [];
  const body = String(text || "").replace(CONNECT_MARK, (_all, id) => {
    ids.push(id);
    return "";
  });
  return { body: body.trim(), ids: [...new Set(ids)] };
}

function connectServiceLabel(id) {
  const presets = (state.connections && state.connections.presets) || [];
  const saved = ((state.connections && state.connections.connections) || []).find((item) => item.id === id);
  const preset = presets.find((item) => item.id === id);
  return (saved && saved.title) || (preset && preset.title) || (id === "gmail" ? "Gmail" : id);
}

function splitCouncilMarkers(text) {
  const ids = [];
  const body = String(text || "").replace(/\[\[herdz-council:(c[a-f0-9]{10})\]\]/g, (_all, id) => {
    ids.push(id);
    return "";
  });
  return { body: body.trim(), ids: [...new Set(ids)] };
}

function splitSwarmMarkers(text) {
  const ids = [];
  const body = String(text || "").replace(/\[\[herdz-swarm:(s[a-f0-9]{10})\]\]/g, (_all, id) => {
    ids.push(id);
    return "";
  });
  return { body: body.trim(), ids: [...new Set(ids)] };
}

const swarmCache = {};
let swarmList = [];
let swarmPoll = 0;

function swarmDotClass(status) {
  if (status === "error") return "is-red";
  if (status === "done") return "is-green";
  if (status === "skipped") return "is-skipped";
  if (status === "queued") return "is-queued";
  return "is-yellow";
}

function swarmMeta(row) {
  if (row.status === "skipped") return "skipped";
  const bits = [row.model || "deepseek-flash", row.status || "thinking"];
  if (row.cost) bits.push(String(row.cost).startsWith("$") ? row.cost : `$${row.cost}`);
  else if (row.tokens && (row.tokens.prompt || row.tokens.completion)) bits.push(`${row.tokens.prompt || 0}+${row.tokens.completion || 0} tok`);
  return bits.join(" · ");
}

function swarmRow(row, expanded) {
  const thinking = row.status === "thinking";
  const bars = thinking ? '<span class="think-bars" aria-hidden="true"><i></i><i></i><i></i></span>' : "";
  const body = expanded
    ? `<div class="swarm-log"><pre>${escapeHtml(row.log || "")}</pre>${row.output ? `<p>${escapeHtml(row.output)}</p>` : ""}</div>`
    : `<div class="swarm-log" hidden><pre>${escapeHtml(row.log || "")}</pre>${row.output ? `<p>${escapeHtml(row.output)}</p>` : ""}</div>`;
  const skipped = row.status === "skipped" ? " is-skipped" : "";
  return `<button type="button" class="swarm-worker${skipped}" data-worker="${escapeHtml(row.id || "")}" aria-expanded="${expanded ? "true" : "false"}"><span class="swarm-dot ${swarmDotClass(row.status)}"></span><span class="swarm-worker-copy"><strong>${escapeHtml(row.title || row.id || "Worker")}</strong>${bars}<small>${escapeHtml(swarmMeta(row))}</small></span></button>${body}`;
}

function paintSwarm(node, swarm) {
  if (!node) return;
  if (!swarm || swarm.error) {
    node.innerHTML = `<p class="hint">${escapeHtml((swarm && swarm.error) || "Swarm unavailable.")}</p>`;
    return;
  }
  const open = node.dataset.collapsed !== "1";
  const expanded = new Set((node.dataset.expanded || "").split(",").filter(Boolean));
  const workers = (swarm.workers || []).map((row) => swarmRow(row, expanded.has(row.id))).join("");
  const close = [swarm.verifier, swarm.synthesis].filter(Boolean).map((row) => swarmRow(row, expanded.has(row.id))).join("");
  node.innerHTML = `<button type="button" class="swarm-summary" aria-expanded="${open ? "true" : "false"}"><strong>Swarm</strong><span>${escapeHtml(swarm.goal || "")}</span></button><div class="swarm-thread"${open ? "" : " hidden"}>${workers}<div class="swarm-close">${close}</div></div>`;
  node.dataset.painted = "1";
}

function swarmThinking(swarm) {
  if (!swarm || swarm.error) return false;
  const rows = [...(swarm.workers || []), swarm.verifier, swarm.synthesis].filter(Boolean);
  return rows.some((row) => row.status === "thinking" || row.status === "queued") || swarm.status === "thinking" || swarm.status === "queued";
}

async function hydrateSwarms() {
  const nodes = [...document.querySelectorAll(".swarm-block[data-swarm]")];
  if (!nodes.length) return;
  await Promise.all(nodes.map(async (node) => {
    const id = node.dataset.swarm || "";
    if (!id || swarmCache[id]) return;
    try {
      const data = await api(`/api/swarm?id=${encodeURIComponent(id)}`);
      swarmCache[id] = data.swarm;
    } catch (error) {
      swarmCache[id] = { error: error.message };
    }
  }));
  for (const node of document.querySelectorAll(".swarm-block[data-swarm]")) {
    paintSwarm(node, swarmCache[node.dataset.swarm]);
  }
  const pending = Object.values(swarmCache).some((swarm) => swarmThinking(swarm));
  window.clearTimeout(swarmPoll);
  if (pending) swarmPoll = window.setTimeout(refreshSwarms, 3000);
}

async function refreshSwarms() {
  const ids = Object.keys(swarmCache).filter((id) => swarmThinking(swarmCache[id]));
  await Promise.all(ids.map(async (id) => {
    try {
      const data = await api(`/api/swarm?id=${encodeURIComponent(id)}`);
      swarmCache[id] = data.swarm;
    } catch (error) {
      swarmCache[id] = { error: error.message };
    }
  }));
  for (const node of document.querySelectorAll(".swarm-block[data-swarm]")) {
    if (swarmCache[node.dataset.swarm]) paintSwarm(node, swarmCache[node.dataset.swarm]);
  }
  if (Object.values(swarmCache).some((swarm) => swarmThinking(swarm))) swarmPoll = window.setTimeout(refreshSwarms, 3000);
}

const councilCache = {};

function paintCouncil(node, council) {
  if (!node) return;
  if (!council || council.error) {
    node.innerHTML = `<p class="hint">${escapeHtml((council && council.error) || "Council unavailable.")}</p>`;
    return;
  }
  const judge = council.judge || {};
  const agreements = (judge.agreements || []).map((item) => `<li>${escapeHtml(item)}</li>`).join("");
  const disagreements = (judge.disagreements || []).map((item) => `<li>${escapeHtml(item)}</li>`).join("");
  const open = new Set((node.dataset.expanded || "").split(",").filter(Boolean));
  const members = (council.members || []).map((row) => {
    const bits = [row.id || row.model || "", row.status || "done"];
    if (row.cost) bits.push(String(row.cost).startsWith("$") ? row.cost : `$${row.cost}`);
    else if (row.tokens && (row.tokens.prompt || row.tokens.completion)) bits.push(`${row.tokens.prompt || 0}+${row.tokens.completion || 0} tok`);
    const meta = bits.filter(Boolean).join(" · ");
    const shown = open.has(row.id);
    return `<button type="button" class="council-member" data-member="${escapeHtml(row.id)}" aria-expanded="${shown ? "true" : "false"}"><span class="swarm-dot ${swarmDotClass(row.status)}"></span><strong>${escapeHtml(row.label || row.id)}</strong><small>${escapeHtml(meta)}</small></button><div class="swarm-log"${shown ? "" : " hidden"}><p>${escapeHtml(row.output || row.error || "")}</p></div>`;
  }).join("");
  node.innerHTML = `<h3>Council</h3><p>${escapeHtml(council.prompt || "")}</p><h3>Agreements</h3>${agreements ? `<ul>${agreements}</ul>` : `<p class="hint">None noted.</p>`}<h3>Disagreements</h3>${disagreements ? `<ul>${disagreements}</ul>` : `<p class="hint">None noted.</p>`}<h3>Reconciled answer</h3><p>${escapeHtml(judge.output || "")}</p>${members}`;
}

async function hydrateCouncils() {
  const nodes = [...document.querySelectorAll(".council-block[data-council]")];
  await Promise.all(nodes.map(async (node) => {
    const id = node.dataset.council || "";
    if (!id) return;
    const cached = councilCache[id];
    const pending = cached && ((cached.members || []).some((row) => row.status === "queued" || row.status === "thinking") || cached.status === "queued" || cached.status === "thinking");
    if (cached && !pending) return;
    try {
      const data = await api(`/api/council?id=${encodeURIComponent(id)}`);
      councilCache[id] = data.council;
    } catch (error) {
      councilCache[id] = { error: error.message };
    }
  }));
  for (const node of nodes) paintCouncil(node, councilCache[node.dataset.council]);
}

function connectCardState(id) {
  if (id === "gmail") {
    const gmail = (state.connections && state.connections.gmail) || {};
    if (gmail.state === "connected") {
      if (gmail.tools === "not_loading") return "Connected, but agent tools not loading";
      return gmail.email ? `Connected as ${gmail.email}` : "Connected";
    }
  }
  const nous = ((state.nous && state.nous.apps) || []).find((item) => item.id === id);
  if (nous && nous.status === "connected") return "Connected";
  const saved = ((state.connections && state.connections.connections) || []).find((item) => item.id === id);
  if (saved && saved.enabled) return "Connected";
  return "";
}

function connectCardHtml(id) {
  const title = connectServiceLabel(id);
  const connected = connectCardState(id);
  if (connected) {
    return `<aside class="connect-card is-connected" data-connect-card="${escapeHtml(id)}">
    <header><strong>${escapeHtml(title)}</strong></header>
    <p>${escapeHtml(connected)}</p>
  </aside>`;
  }
  return `<aside class="connect-card" data-connect-card="${escapeHtml(id)}">
    <header><strong>Connect ${escapeHtml(title)}</strong></header>
    <p>The account is saved once for HERDZ and turned on for this agent.</p>
    <button type="button" class="is-primary" data-inline-connect="${escapeHtml(id)}">Connect ${escapeHtml(title)}</button>
    <p class="hint connect-card-status" role="status"></p>
  </aside>`;
}

function replyChoicesHtml(item, index) {
  const items = chatHistory();
  if (item.pending || index !== items.length - 1) return "";
  const text = String(item.text || "");
  const portuguese = /\b(não|voce|você|sim ou|escolha)\b/i.test(text);
  const options = [];
  for (const line of text.split("\n")) {
    const match = line.match(/^\s*([A-D])[).:\-]\s+(\S.*)$/);
    if (match) options.push(match[1]);
  }
  let choices = [];
  if (options.length >= 2) choices = options;
  else if (/\b(yes or no|yes\/no)\b/i.test(text)) choices = ["Yes", "No"];
  else if (/\b(sim ou n[aã]o)\b/i.test(text)) choices = ["Sim", "Não"];
  else if (/\b(reply ok|respond with ok|please confirm|acknowledg)/i.test(text)) choices = ["OK"];
  if (!choices.length) return "";
  if (portuguese && choices[0] === "Yes") choices = ["Sim", "Não"];
  return `<div class="reply-choices">${choices.map((choice) => `<button type="button" class="reply-choice" data-reply-choice="${escapeHtml(choice)}">${escapeHtml(choice)}</button>`).join("")}</div>`;
}

function isGenerationFailureText(text) {
  return /Generation failed\. No substitute media was delivered\./.test(String(text || ''));
}

function userRequestBefore(index) {
  const rows = chatHistory();
  for (let i = Math.min(index, rows.length - 1); i >= 0; i -= 1) {
    if (rows[i] && rows[i].role === 'user') return String(rows[i].text || '');
  }
  return '';
}

function bubbleHtml(item, index, userItem = null) {
  const text = item.text || "";
  if (item.role === "error") {
    const picks = Array.isArray(item.modelSuggestions) ? item.modelSuggestions : [];
    const suggest =
      picks.length > 0
        ? `<div class="model-suggest-row"><span class="model-suggest-label">Connected alternatives (switch selector, then Retry):</span>${picks
            .map(
              (row) =>
                `<button type="button" class="model-suggest-pick" data-use-model="${escapeHtml(row.id)}" data-use-provider="${escapeHtml(row.provider || "")}" title="${escapeHtml(row.label || row.id)}">${escapeHtml(shortLabelOf(row.id) || row.label || row.id)}</button>`,
            )
            .join("")}</div>`
        : "";
    return `<p class="chat-error">${escapeHtml(formatErrorText(text))}</p>${suggest}<div class="chat-error-actions"><button type="button" class="chat-retry" data-retry="1">Retry</button><button type="button" class="chat-fix" data-fix-now="1">Fix Now</button></div>`;
  }
  if (item.role === "assistant") {
    const cleaned = stripDsml(text);
    const marked = splitConnectMarkers(cleaned);
    const swarmSplit = splitSwarmMarkers(marked.body);
    const councilSplit = splitCouncilMarkers(swarmSplit.body);
    marked.body = councilSplit.body;
    if (!marked.ids.length && userItem && /\bconnect\b/i.test(userItem.text || "")) {
      const asked = String(userItem.text || "").toLowerCase();
      if (/\bgmail\b/.test(asked)) marked.ids.push("gmail");
      else {
        const presets = (state.connections && state.connections.presets) || [];
        const hit = presets.find((item) => asked.includes(String(item.id || "").toLowerCase()) || asked.includes(String(item.title || "").toLowerCase()));
        if (hit) marked.ids.push(hit.id);
      }
    }
    const split = splitAssistantMessage(marked.body);
    const hasEmbed = marked.ids.length || swarmSplit.ids.length || councilSplit.ids.length;
    if (!item.pending && !hasEmbed && !split.body.trim()) {
      split.body = cleaned.trim() || "DeepSeek returned a tool call as text, so it was not executed. Restart the Hermes gateway so tool-call recovery can run the tool, then send the request again.";
    }
    const copyKey = assistantCopyKey(item, index);
    if (item.pending) {
      const approval = state.liveApproval ? approvalCardHtml(state.liveApproval) : "";
      const bodyText = split.body.trim();
      const body = bodyText
        ? `<div class="bubble-body">${renderMarkdown(split.body)}${approval}</div>`
        : `<div class="bubble-body"><p class="transcript-loading" aria-live="polite"><span class="think-bars think-bars--bubble" aria-hidden="true"><i></i><i></i><i></i></span></p>${approval}</div>`;
      return `<div class="bubble-body-wrap">${bubbleTopActions(item, index)}${body}</div>`;
    }
    const rendered = `<div class="bubble-body-wrap">${bubbleTopActions(item, index)}<div class="bubble-body">${renderMarkdown(split.body)}</div></div>`;
    const cards = marked.ids.map((id) => connectCardHtml(id)).join("");
    const swarmHtml = swarmSplit.ids.map((id) => `<section class="swarm-block" data-swarm="${escapeHtml(id)}"><p class="hint">Loading swarm…</p></section>`).join("");
    const councilHtml = councilSplit.ids.map((id) => `<section class="council-block" data-council="${escapeHtml(id)}"><p class="hint">Loading council…</p></section>`).join("");
    const qa = split.qaTail ? `<aside class="qa-card"><strong>Judge</strong><pre>${escapeHtml(split.qaTail)}</pre></aside>` : "";
    const genFail = isGenerationFailureText(text)
      ? `<div class="chat-error-actions gen-failure-actions"><button type="button" class="chat-retry" data-gen-retry="${index}">Retry</button><button type="button" class="chat-fix" data-gen-fix="${index}">Fix Now</button></div>`
      : "";
    return rendered + genFail + replyChoicesHtml(item, index) + cards + swarmHtml + councilHtml + qa + turnMetaHtml(item, split.meta, userItem, copyKey);
  }
  if (item.role === "user") {
    const inner = userBubbleHtml(item, index);
    if (!item.id) return inner;
    return `<div class="bubble-body-wrap bubble-body-wrap--user">${bubbleTopActions(item, index)}<div class="bubble-user-text">${inner}</div></div>`;
  }
  return escapeHtml(text);
}

function isSingleMediaOnlyAssistant(item) {
  if (!item || item.role !== "assistant" || item.pending) return false;
  const cleaned = String(item.text || "").replace(/(?:^|\n)Model:\s*[^\n]+/gi, "").trim();
  return /^\[\[(?:herdz-image|civitai-image):[A-Za-z0-9_./-]+\]\]$/.test(cleaned);
}

function groupTranscriptTurns(items) {
  const turns = [];
  let index = 0;
  while (index < items.length) {
    const item = items[index];
    if (item.role === "user") {
      const assistant = items[index + 1]?.role === "assistant" ? items[index + 1] : null;
      turns.push({ user: item, assistant, userIndex: index, assistantIndex: assistant ? index + 1 : -1 });
      index += assistant ? 2 : 1;
      continue;
    }
    if (isSingleMediaOnlyAssistant(item)) {
      const batch = [item];
      let end = index + 1;
      while (end < items.length && isSingleMediaOnlyAssistant(items[end])) {
        batch.push(items[end]);
        end += 1;
      }
      if (batch.length >= 2) {
        const markers = batch.map((row) => String(row.text || "").replace(/(?:^|\n)Model:\s*[^\n]+/gi, "").trim());
        const modelMatch = batch.map((row) => String(row.text || "").match(/(?:^|\n)(Model:\s*[^\n]+)/i)).find(Boolean);
        const combinedText = markers.join("\n") + (modelMatch ? "\n" + modelMatch[1] : "");
        turns.push({
          user: null,
          assistant: { ...batch[batch.length - 1], text: combinedText },
          userIndex: -1,
          assistantIndex: index,
        });
        index = end;
        continue;
      }
    }
    turns.push({ user: null, assistant: item, userIndex: -1, assistantIndex: index });
    index += 1;
  }
  return turns;
}

function turnToHtml(turn) {
  if (turn.user && turn.assistant) {
    return `<div class="chat-turn">${bubbleArticle(turn.user, turn.userIndex)}${bubbleArticle(turn.assistant, turn.assistantIndex, turn.user)}</div>`;
  }
  if (turn.user) return `<div class="chat-turn">${bubbleArticle(turn.user, turn.userIndex)}</div>`;
  return bubbleArticle(turn.assistant, turn.assistantIndex);
}

function bubbleArticle(item, index, userItem = null) {
  const pending = item.pending ? " is-pending" : "";
  return `<article class="bubble ${item.role}${pending}" ${item.id ? `data-id="${escapeHtml(item.id)}"` : ""}>${bubbleHtml(item, index, userItem)}</article>`;
}


// Show each generated image/video only once per turn (live cards + final reply can both carry the same marker).
function dedupeTurnMedia(items) {
  const seen = new Set();
  const markerRe = /\[\[(?:herdz-image|herdz-video|civitai-image):([A-Za-z0-9_./-]+)\]\]/g;
  return (items || []).map((item) => {
    if (!item) return item;
    if (item.role === "user") {
      seen.clear();
      return item;
    }
    if (item.role !== "assistant") return item;
    const text = String(item.text || "");
    if (!text.includes("[[")) return item;
    let changed = false;
    const next = text.replace(markerRe, (all, path) => {
      if (seen.has(path)) {
        changed = true;
        return "";
      }
      seen.add(path);
      return all;
    });
    if (!changed) return item;
    const cleaned = next.replace(/[ \t]+\n/g, "\n").replace(/\n{3,}/g, "\n\n").trim();
    if (!cleaned.replace(/(?:^|\n)Model:\s*[^\n]+/gi, "").trim() && !item.pending) return null;
    return { ...item, text: cleaned };
  }).filter(Boolean);
}

let transcriptDrawScope = "";
function drawTranscript({ preserveScroll, prevHeight, prevTop } = {}) {
  // A redraw never carries scroll/animation state from another bot's chat.
  const drawScope = synthScopeKey();
  const scopeChanged = transcriptDrawScope !== drawScope;
  transcriptDrawScope = drawScope;
  if (scopeChanged) preserveScroll = false;
  const items = suppressDeliveryChatter(dedupeTurnMedia(chatHistory().filter((item) => !isInputPromptNote(item))));
  const head = state.transcriptPaging.loadingOlder
    ? `<p class="transcript-older">Loading earlier messages…</p>`
    : state.transcriptPaging.hasMore
      ? `<p class="transcript-older">Scroll up for earlier messages</p>`
      : "";
  let body = items.length
    ? groupTranscriptTurns(items).map((turn) => turnToHtml(turn)).join("")
    : `<p class="empty-chat">No messages yet.</p>`;
  const synthHtml = synthSlotsHtml();
  // Keep existing matrix <canvas> nodes alive across refreshes/heartbeats (no flicker):
  // only the message part is re-rendered, and slots are added/removed only when the count changes.
  const tbox0 = $("transcript");
  const keptSlots = scopeChanged ? null : tbox0.querySelector(":scope > article.synth-slots");
  if (keptSlots) keptSlots.remove();
  const messagesHtml = head + body;
  if (scopeChanged || tbox0.dataset.msgHtml !== messagesHtml || tbox0.querySelector(":scope > article.synth-slots")) {
    tbox0.innerHTML = messagesHtml;
    tbox0.dataset.msgHtml = messagesHtml;
  }
  reconcileSynthSlots(tbox0, keptSlots, Boolean(synthHtml), scopeChanged);
  markNewMediaFade();
  prepareImagePlaceholders();
  if (synthHtml) {
    const tbox = $("transcript");
    for (const pendingBubble of tbox.querySelectorAll(".bubble.assistant.is-pending")) {
      if (pendingBubble.querySelector(".transcript-loading") && !pendingBubble.querySelector("img, video")) pendingBubble.classList.add("is-synth-hidden");
    }
  }
  if (synthHtml) startSynthCanvas(); else stopSynthCanvas();
  refreshStatusIndicator();
  hydrateSwarms();
  hydrateCouncils();
  hydrateBatches();
  ensureMediaLive();
  syncChatTurnWidths();
  if (preserveScroll && prevHeight != null) {
    const box = $("transcript");
    box.scrollTop = box.scrollHeight - prevHeight + (prevTop || 0);
  } else {
    scrollTranscriptToEnd();
  }
}

const mediaSince = {};
let mediaLiveOn = false;
let mediaStreamCtl = null;

function ensureMediaLive() {
  if (mediaLiveOn) return;
  mediaLiveOn = true;
  const step = async () => {
    const wait = document.hidden ? 3000 : 250;
    try {
      if (state.current) {
        if (document.hidden) await pullMediaLive();
        else await streamMediaLive();
      }
    } catch (error) {
      try {
        await pullMediaLive();
      } catch (ignored) {
        return;
      }
    } finally {
      window.setTimeout(step, wait);
    }
  };
  document.addEventListener("visibilitychange", () => {
    if (!document.hidden) pullMediaLive().catch(() => {});
  });
  step();
}

async function pullMediaLive() {
  const agent = state.current;
  if (!agent) return;
  const since = mediaSince[agent];
  const data = await api(`/api/media/live?agent=${encodeURIComponent(agent)}&poll=1${since ? `&since=${since}` : ""}`);
  if (data && data.since) mediaSince[agent] = data.since;
  for (const event of (data && data.events) || []) applyLiveEvent(event && !event.agent ? { ...event, agent } : event, agent);
}

async function streamMediaLive() {
  const agent = state.current;
  if (!agent) return;
  const since = mediaSince[agent];
  const ctl = new AbortController();
  mediaStreamCtl = ctl;
  let response;
  try {
    response = await fetch(`/api/media/live?agent=${encodeURIComponent(agent)}${since ? `&since=${since}` : ""}`, {
      credentials: "same-origin",
      headers: { Accept: "text/event-stream" },
      signal: ctl.signal,
    });
  } catch (error) {
    if (mediaStreamCtl === ctl) mediaStreamCtl = null;
    if (error && error.name === "AbortError") return;
    throw error;
  }
  if (!response.ok || !response.body) {
    await pullMediaLive();
    return;
  }
  const reader = response.body.getReader();
  const decoder = new TextDecoder();
  let buffer = "";
  while (true) {
    let chunk;
    try {
      chunk = await reader.read();
    } catch (error) {
      if (error && error.name === "AbortError") break;
      throw error;
    }
    if (ctl.signal.aborted) break;
    if (chunk.done) break;
    buffer += decoder.decode(chunk.value, { stream: true });
    let split = buffer.indexOf("\n\n");
    while (split >= 0) {
      applyLiveBlock(buffer.slice(0, split), agent);
      buffer = buffer.slice(split + 2);
      split = buffer.indexOf("\n\n");
    }
  }
}

function applyLiveBlock(raw, streamAgent) {
  const owner = streamAgent || state.current;
  if (!raw.trim() || raw.trim().startsWith(":")) return;
  let name = "message";
  const dataLines = [];
  for (const line of raw.split("\n")) {
    if (line.startsWith("event:")) name = line.slice(6).trim();
    else if (line.startsWith("data:")) dataLines.push(line.slice(5).trim());
  }
  if (!dataLines.length) return;
  let payload = {};
  try {
    payload = JSON.parse(dataLines.join("\n"));
  } catch (error) {
    return;
  }
  if (name === "ping") {
    if (payload.since && owner) mediaSince[owner] = payload.since;
    return;
  }
  payload.kind = payload.kind || name;
  if (payload.seq && owner) mediaSince[owner] = payload.seq;
  if (!payload.agent) payload.agent = owner;
  applyLiveEvent(payload, owner);
}

function clearFinishedLiveNotice(label, agentId) {
  const owner = agentId || state.current;
  const slot = agentSlot(owner);
  if (owner !== state.current) {
    if (slot.liveStep && slot.liveStep.phase === "notice") slot.liveStep = null;
    if (slot.statusHold && String(label || "").trim() && String(slot.statusHold).startsWith(String(label).trim())) slot.statusHold = "";
    drawAgents();
    return;
  }
  const step = state.liveStep;
  const box = $("send-status");
  const shown = ($("send-status-text") && $("send-status-text").textContent) || "";
  const labelText = String(label || "").trim();
  const stepIsNotice = Boolean(step) && step.phase === "notice";
  const shownIsNotice = Boolean(labelText) && shown.startsWith(labelText);
  if (stepIsNotice) state.liveStep = null;
  if (!statusHold && (stepIsNotice || shownIsNotice || (!step && shownIsNotice))) setStatus("");
  if (!currentChat() && (!state.liveStep || state.liveStep.phase === "notice")) {
    if (!state.liveStep) stopLiveStatus();
    setComposerBusy(false);
  }
  if (box && !box.hidden && shownIsNotice && !statusHold) setStatus("");
  drawAgents();
}

function applyLiveEvent(event, streamAgent) {
  if (!event) return;
  const evAgent = event.agent || streamAgent || state.current;
  if (!event.agent) event = { ...event, agent: evAgent };
  rememberLiveMedia(evAgent, event);
  updateSynthFromEvent(event);
  if (synthStoppedFor(evAgent) && String(event.kind || "") === "image") {
    const stoppedSlot = agentSlot(evAgent);
    if (stoppedSlot.synth) {
      stoppedSlot.synth = null;
      if (evAgent === state.current) drawTranscript({ preserveScroll: true });
    }
  }
  const evVisible = evAgent === state.current;
  state.runpodLive = state.runpodLive || {};
  state.runpodAttention = state.runpodAttention || {};
  const evStatus = String(event.status || "").toLowerCase();
  const evLabel = String(event.label || "");
  if (evAgent && evLabel) {
    if (evStatus === "done" || /\bdone\b/i.test(evLabel)) {
      delete state.runpodLive[evAgent];
      drawAgents();
    } else if (evStatus === "stopped" || /\bstopped\b/i.test(evLabel)) {
      delete state.runpodLive[evAgent];
      state.runpodAttention[evAgent] = true;
      drawAgents();
    } else if (/generating|runpod/i.test(evLabel)) {
      state.runpodLive[evAgent] = { at: Date.now(), label: evLabel };
      drawAgents();
    }
  }
  // Events for a bot that is not on screen still update that bot's own slot (above/below) but never the visible DOM.
  if (event.batch && evVisible) {
    const status = document.querySelector(`.gen-batch[data-batch="${event.batch}"] .gen-batch-status`);
    if (status) status.textContent = `${event.done || 0}/${event.total || 0} · ${event.buzz || "0"} Buzz`;
  }
  if (event.label && (!event.agent || event.agent === state.current)) {
    const progressTotal = Number(event.total) || 0;
    const progressDone = Number(event.done) || 0;
    const isFinal =
      ["done", "stopped", "error", "failed", "cancelled", "canceled"].includes(evStatus) ||
      (progressTotal > 0 && progressDone >= progressTotal) ||
      /\b(done|stopped|failed)\b/i.test(evLabel);
    if (isFinal) {
      // Finished batch (live or replayed from history): never keep the loading indicator.
      clearFinishedLiveNotice(event.label, evAgent);
    } else if (!evVisible) {
      const slot = agentSlot(evAgent);
      slot.liveStep = acceptLiveStep(slot.liveStep, {
        phase: "notice",
        label: event.label,
        event_at: Date.now() / 1000,
        started_at: Number(event.started_at) || (slot.liveStep && slot.liveStep.phase === "notice" && Number(slot.liveStep.started_at)) || Date.now() / 1000,
        finalNotice: false,
        batch: event.batch,
        done: event.done,
        total: Number(event.total) || (slot.liveStep && Number(slot.liveStep.total)) || slot.batchTotal || 0,
        buzz: event.buzz,
      });
    } else {
      state.liveStep = acceptLiveStep(state.liveStep, {
        phase: "notice",
        label: event.label,
        event_at: Date.now() / 1000,
        started_at: Number(event.started_at) || (state.liveStep && state.liveStep.phase === "notice" && Number(state.liveStep.started_at)) || Date.now() / 1000,
        finalNotice: false,
      batch: event.batch,
      done: event.done,
      total: Number(event.total) || (state.liveStep && Number(state.liveStep.total)) || agentSlot(evAgent).batchTotal || 0,
      buzz: event.buzz,
    });
    armLiveStatus();
    paintLiveStatus();
    }
  }
  if (!evVisible) {
    // Media/text for a bot that is not on screen: never append into the visible bot's chat.
    const bgText = String(event.text || "").trim();
    if (bgText) {
      const key = viewScopeKey(evAgent, "");
      const rows = Array.isArray(scopeTranscripts[key]) ? scopeTranscripts[key] : (Array.isArray(state.transcriptCache[evAgent]) ? state.transcriptCache[evAgent] : null);
      const mid = String(event.message_id || "");
      if (rows && !(mid && rows.some((item) => String(item.id || "") === mid))) {
        const marker = bgText.split("\n").find((line) => line.startsWith("[["));
        const dup = (marker && rows.some((item) => (item.text || "").includes(marker)))
          || (event.persisted && rows.some((item) => item.role === "assistant" && String(item.text || "").trim() === bgText));
        if (!dup && filterDeletedRowsFor(evAgent, [{ id: mid, text: bgText }]).length) {
          const next = rows.concat([{ role: "assistant", text: bgText, id: mid }]);
          scopeTranscripts[key] = next;
          if (!activeChats[evAgent]) state.transcriptCache[evAgent] = next.slice();
        }
      }
    }
    return;
  }
  const text = String(event.text || "").trim();
  if (!text) return;
  if (liveEventDeleted(event)) return;
  const messageId = String(event.message_id || "");
  if (messageId && chatHistory().some((item) => String(item.id || "") === messageId)) return;
  if (event.persisted && chatHistory().some((item) => item.role === "assistant" && String(item.text || "").trim() === text)) return;
  const marker = text.split("\n").find((line) => line.startsWith("[["));
  if (marker && chatHistory().some((item) => (item.text || "").includes(marker))) return;
  const pending = chatHistory().find((item) => item.role === "assistant" && item.pending);
  if (pending && !event.persisted) {
    pending.text = `${pending.text || ""}\n${text}`.trim();
    drawTranscript({ preserveScroll: true });
    return;
  }
  state.transcript = chatHistory().concat([{ role: "assistant", text, id: event.message_id || "" }]);
  drawTranscript();
  scrollTranscriptToEnd();
}

function hydrateBatches() {
  for (const card of document.querySelectorAll(".gen-batch[data-batch]")) {
    const id = card.getAttribute("data-batch");
    if (!id || card.dataset.watching === "1") continue;
    card.dataset.watching = "1";
    const tick = async () => {
      try {
        const response = await fetch(`/api/media/batch?id=${id}`, { credentials: "same-origin" });
        if (!response.ok) return;
        const data = await response.json();
        const status = card.querySelector(".gen-batch-status");
        if (status) status.textContent = `${data.done || 0}/${data.total || 0} · ${data.buzz || "0"} Buzz · ${data.status || ""}`;
        if (data.status === "running") setTimeout(tick, 4000);
      } catch (error) {
        return;
      }
    };
    tick();
  }
}

function syncChatTurnWidths() {
  const apply = () => {
    const box = $("transcript");
    if (!box) return;
    for (const turn of box.querySelectorAll(".chat-turn")) {
      const user = turn.querySelector(".bubble.user");
      const assistant = turn.querySelector(".bubble.assistant");
      if (user) user.style.width = "";
      if (!assistant) continue;
      assistant.style.width = "";
      const pending = assistant.classList.contains("is-pending") || assistant.querySelector(".transcript-loading");
      if (pending) continue;
      const width = Math.ceil(assistant.getBoundingClientRect().width);
      const cap = Math.floor(box.clientWidth * 0.8);
      if (width >= 240 && cap > 0) assistant.style.width = `${Math.min(width, cap)}px`;
    }
  };
  apply();
  requestAnimationFrame(apply);
}

function showTranscriptLoading() {
  $("transcript").dataset.msgHtml = "";
  transcriptDrawScope = "";
  $("transcript").innerHTML = `<p class="transcript-loading"><span class="dots" aria-hidden="true"><i></i><i></i><i></i></span></p>`;
}

function stopRunLogPolling() {
  if (runLogPollTimer) {
    clearInterval(runLogPollTimer);
    runLogPollTimer = 0;
  }
}

function upsertRunLog(run) {
  if (!run?.id) return;
  if (!infoState.data) infoState.data = { run_logs: [] };
  const logs = infoState.data.run_logs || [];
  infoState.data.run_logs = [run, ...logs.filter((row) => row.id !== run.id)];
  if (!$("info-panel").hidden && infoState.tab === "runlog") {
    renderInfo();
    if (infoState.runFocus === run.id) {
      const target = $("info-body").querySelector(`details[data-run-id="${CSS.escape(run.id)}"]`);
      if (target) {
        target.open = true;
        target.scrollIntoView({ block: "nearest", behavior: "smooth" });
      }
    }
  }
}

function startRunLogPolling(runId) {
  stopRunLogPolling();
  if (!runId || !state.current) return;
  const tick = async () => {
    if (!currentChat()) {
      stopRunLogPolling();
      return;
    }
    try {
      const row = await api(`/api/run-log?agent=${encodeURIComponent(state.current)}&run=${encodeURIComponent(runId)}`);
      if (row.run) upsertRunLog(row.run);
    } catch (error) {
      /* polling is best-effort */
    }
  };
  tick();
  runLogPollTimer = window.setInterval(tick, 900);
}

function mergeStreamText(current, incoming) {
  const now = String(incoming || "");
  const prev = String(current || "");
  if (!now) return prev;
  if (!prev || now.startsWith(prev)) return now;
  if (prev.startsWith(now)) return prev;
  return prev + now;
}

function patchPendingText(text, chat) {
  const items = chat && chat.agent ? readChatRows(chat) : chatHistory();
  for (let i = items.length - 1; i >= 0; i -= 1) {
    if (items[i].role === "assistant" && items[i].pending) {
      const merged = mergeStreamText(items[i].text, text);
      if (merged === (items[i].text || "")) return;
      items[i] = { ...items[i], text: merged, statusHint: "" };
      if (chat && chat.agent) {
        writeChatRows(chat, items, { preserveScroll: true });
      } else {
        syncTranscriptCache();
        drawTranscript({ preserveScroll: true });
      }
      return;
    }
  }
}

function refreshRunLogIfOpen() {
  if ($("info-panel").hidden || infoState.tab !== "runlog") return;
  loadInfo().catch(() => {});
}

function fillEditor() {
  const agent = currentAgent();
  if (!agent && !state.creating) return;
  $("field-name").value = state.creating ? "" : agent.name;
  $("field-desc").value = state.creating ? "" : agent.description;
  $("field-soul").value = state.creating ? "" : agent.instructions;
  $("avatar").innerHTML = state.creating ? "" : agent.avatar;
  $("archive").hidden = state.creating || !agent || agent.id === "general";
  $("delete-agent").hidden = state.creating || !agent || agent.id === "general";
  $("delete-confirm").hidden = true;
  $("model-pane").textContent = state.creating ? "" : `Agent model: ${state.model}. The top selector applies to this conversation.`;
}

function openEditor(id, confirmDelete) {
  state.creating = false;
  if (id && id !== state.current) {
    state.current = id;
    document.body.dataset.agent = id;
  }
  fillEditor();
  showTab("geral");
  $("editor-drawer").hidden = false;
  if (confirmDelete) $("delete-confirm").hidden = false;
  loadAgentSettings();
}

function showTab(name) {
  for (const tab of document.querySelectorAll(".tab")) tab.classList.toggle("is-active", tab.dataset.tab === name);
  for (const pane of document.querySelectorAll("[data-pane]")) pane.hidden = pane.dataset.pane !== name;
}

function chatBody() {
  return document.querySelector(".chat-body");
}

function stopCaptains() {
  if (captainTimer) window.clearInterval(captainTimer);
  captainTimer = 0;
  if (!terminalViewOpen() && captainSwarmPoll) {
    window.clearInterval(captainSwarmPoll);
    captainSwarmPoll = 0;
  }
  disconnectCockpitPty();
}

function showChatChrome(visible) {
  const body = chatBody();
  if (body) body.hidden = !visible;
  const bar = $("conv-bar");
  if (bar) bar.hidden = !visible;
  if (!visible) {
    const panel = $("conv-panel");
    if (panel) panel.hidden = true;
    const toggle = $("conv-toggle");
    if (toggle) toggle.setAttribute("aria-expanded", "false");
  }
}

function showChat() {
  $("connections").hidden = true;
  $("settings").hidden = true;
  $("skills-page").hidden = true;
  if ($("creative-studio")) $("creative-studio").hidden = true;
  if ($("self-evolve")) $("self-evolve").hidden = true;
  document.body.classList.remove("creative-studio-open");
  document.body.classList.remove("self-evolve-open");
  $("captains").hidden = true;
  if ($("global-cmd")) $("global-cmd").hidden = true;
  setGlobalTermActive(false);
  if ($("top-global-term")) $("top-global-term").classList.remove("is-active");
  stopCaptains();
  showChatChrome(true);
  leaveCaptainChrome();
  syncPaidMediaPanel();
}

function agentScopes(saved) {
  if (!saved) return "";
  return state.agents.map((agent) => {
    const checked = (saved.agents || []).includes(agent.id) ? "checked" : "";
    return `<label><input type="checkbox" data-scope="${escapeHtml(saved.id)}" value="${escapeHtml(agent.id)}" ${checked}> ${escapeHtml(agent.name)}</label>`;
  }).join("");
}

function approvalList(items) {
  const pending = items || [];
  if (!pending.length) return "<li>No pending approvals</li>";
  return pending.map((item) => {
    const title = escapeHtml(item.title || item.name || item.action || "task");
    if (!item.id) return `<li>${title}</li>`;
    const id = escapeHtml(item.id);
    return `<li>${title} <button type="button" data-approval="${id}" data-decision="approve">Approve</button> <button type="button" data-approval="${id}" data-decision="deny">Deny</button></li>`;
  }).join("");
}

function githubCard(data) {
  const github = (data && data.github) || {};
  const connected = Boolean(github.connected);
  const pending = github.state === "pending" && github.user_code;
  const login = github.login ? `@${github.login}` : "";
  const orgs = (github.orgs || []).filter(Boolean);
  const orgText = orgs.length ? `${github.org_count || orgs.length} org${(github.org_count || orgs.length) === 1 ? "" : "s"}: ${orgs.join(", ")}` : (connected ? "No organizations listed" : "");
  const badge = connected ? "Connected" : (pending ? "Waiting for GitHub" : "Disconnected");
  const detail = connected
    ? `Connected as ${login}${github.source === "pat" ? " via GITHUB_PAT" : ""}`
    : (pending ? "Enter this code on GitHub to finish login." : "Connect GitHub for Captain personal, company, and partner repositories.");
  const device = pending ? `<p class="github-code"><strong>${escapeHtml(github.user_code)}</strong></p><p><a href="${escapeHtml(github.verification_uri || "https://github.com/login/device")}" target="_blank" rel="noopener">https://github.com/login/device</a></p><p class="hint">Waiting for GitHub authorization…</p>` : "";
  const author = `<form class="github-author" data-github-author>
      <label>Git author name <input name="author_name" value="${escapeHtml(github.author_name || github.name || "")}" autocomplete="name"></label>
      <label>Git author email <input name="author_email" type="email" value="${escapeHtml(github.author_email || github.email || "")}" autocomplete="email"></label>
      <label class="github-trailer"><input name="trailer_enabled" type="checkbox"${github.trailer_enabled ? " checked" : ""}> Add commit footer</label>
      <label>Footer <input name="trailer" value="${escapeHtml(github.trailer || "Built with HERDZ")}" autocomplete="off"></label>
      <button type="submit">Save git author</button>
    </form>`;
  const buttons = connected
    ? `<button type="button" data-github-reauth>Re-authenticate</button><button type="button" data-github-disconnect>Disconnect</button>`
    : `<button type="button" class="is-primary" data-github-connect>Connect GitHub</button>${github.pat_available ? `<button type="button" data-github-pat>Use GITHUB_PAT</button>` : ""}`;
  return `<article class="connection github-card" data-connection="github">
    <header><strong>GitHub</strong><span class="status github-badge ${connected ? "is-on" : "is-off"}">${escapeHtml(badge)}</span></header>
    <p>${escapeHtml(detail)}</p>
    ${login ? `<p class="github-login">${escapeHtml(login)}</p>` : ""}
    ${orgText ? `<p class="hint">${escapeHtml(orgText)}</p>` : ""}
    ${device}
    <div class="row">${buttons}</div>
    ${author}
    <p class="hint">Device login never shows a token. GITHUB_PAT stays in Apps/Secrets and is applied to Captain without being displayed.</p>
  </article>`;
}

let githubPollTimer = 0;

function stopGithubPoll() {
  if (githubPollTimer) window.clearTimeout(githubPollTimer);
  githubPollTimer = 0;
}

function startGithubPoll(interval) {
  stopGithubPoll();
  const wait = Math.max(3, Number(interval) || 5) * 1000;
  githubPollTimer = window.setTimeout(async () => {
    try {
      const github = await api("/api/connections/github/device");
      if (state.connections) state.connections.github = github;
      if (!$("connections").hidden) await drawConnections();
      else if (infoState.tab === "apps") renderInfo();
      if (github.state === "pending") startGithubPoll(github.interval || 5);
    } catch (error) {
      if ($("connection-error")) $("connection-error").textContent = error.message;
      if ($("info-error")) $("info-error").textContent = error.message;
    }
  }, wait);
}

async function refreshGithubViews() {
  await loadConnectionGrants();
  if ($("connections") && !$("connections").hidden) await drawConnections();
  else if (infoState.tab === "apps") renderInfo();
}

function bindGithubCard(root) {
  if (!root) return;
  for (const button of root.querySelectorAll("[data-github-connect], [data-github-reauth]")) {
    button.addEventListener("click", async () => {
      try {
        const github = await api("/api/connections/github/device", { method: "POST", body: "{}" });
        if (state.connections) state.connections.github = github;
        await refreshGithubViews();
        startGithubPoll(github.interval || 5);
      } catch (error) {
        if ($("connection-error")) $("connection-error").textContent = error.message;
        if ($("info-error")) $("info-error").textContent = error.message;
      }
    });
  }
  for (const button of root.querySelectorAll("[data-github-pat]")) {
    button.addEventListener("click", async () => {
      try {
        await api("/api/connections/github/pat", { method: "POST", body: "{}" });
        await refreshGithubViews();
      } catch (error) {
        if ($("connection-error")) $("connection-error").textContent = error.message;
        if ($("info-error")) $("info-error").textContent = error.message;
      }
    });
  }
  for (const button of root.querySelectorAll("[data-github-disconnect]")) {
    button.addEventListener("click", async () => {
      try {
        stopGithubPoll();
        await api("/api/connections/github/disconnect", { method: "POST", body: "{}" });
        await refreshGithubViews();
      } catch (error) {
        if ($("connection-error")) $("connection-error").textContent = error.message;
        if ($("info-error")) $("info-error").textContent = error.message;
      }
    });
  }
  for (const form of root.querySelectorAll("[data-github-author]")) {
    form.addEventListener("submit", async (event) => {
      event.preventDefault();
      const data = new FormData(form);
      try {
        await api("/api/connections/github/author", {
          method: "POST",
          body: JSON.stringify({
            author_name: String(data.get("author_name") || ""),
            author_email: String(data.get("author_email") || ""),
            trailer_enabled: Boolean(form.querySelector("[name=trailer_enabled]") && form.querySelector("[name=trailer_enabled]").checked),
            trailer: String(data.get("trailer") || "Built with HERDZ"),
          }),
        });
        await refreshGithubViews();
      } catch (error) {
        if ($("connection-error")) $("connection-error").textContent = error.message;
        if ($("info-error")) $("info-error").textContent = error.message;
      }
    });
  }
}

function gmailCard(preset, saved, data) {
  const gmail = data.gmail || { state: "disconnected", email: "" };
  const email = gmail.email || "";
  let status = "Not connected";
  let detail = preset.note;
  let buttons = `<button type="button" class="is-primary" data-gmail-connect>Connect Gmail</button>`;
  if (gmail.state === "connected") {
    status = gmail.tools === "not_loading" ? "Connected, but agent tools not loading" : "Connected";
    detail = gmail.tools === "not_loading" ? "Connected, but agent tools not loading" : email ? `Connected as ${email}` : "Connected";
    buttons = `<button type="button" data-gmail-disconnect>Disconnect</button>`;
  } else if (gmail.state === "reconnect") {
    status = "Reconnect";
    detail = email ? `Reconnect — ${email}` : "Reconnect";
    buttons = `<button type="button" class="is-primary" data-gmail-connect>Reconnect</button><button type="button" data-gmail-disconnect>Disconnect</button>`;
  }
  const telegram = gmail.state === "connected" ? "" : `<button type="button" data-gmail-telegram>Send to Telegram</button>`;
  const scopes = agentScopes(saved);
  const approvals = (data.approvals || []).filter((item) => item.connection_id === "gmail");
  const hint = gmail.gateway || "Restart the Hermes gateway after you choose which agents get Gmail. Token refresh does not need a restart.";
  return `<article class="connection" data-connection="gmail">
    <header><strong>${escapeHtml(preset.title)}</strong><span class="status">${escapeHtml(status)}</span></header>
    <p>${escapeHtml(detail)}</p>
    <p class="hint">${escapeHtml(hint)}</p>
    <div class="row">${buttons}${telegram}</div>
    ${approvals.length ? `<ul>${approvalList(approvals)}</ul>` : ""}
    ${scopes ? `<fieldset><legend>Agents</legend><div class="scopes">${scopes}</div></fieldset>` : ""}
  </article>`;
}

function paintRestart(data) {
  const needed = Boolean(data && data.restart_needed);
  const banner = $("restart-needed");
  if (banner) banner.hidden = !needed;
  if ((infoState.tab === "apps" || infoState.tab === "mcp") && !$("info-panel").hidden) renderInfo();
}

function renderSidebarConnections() {
  if ((infoState.tab === "apps" || infoState.tab === "mcp") && !$("info-panel").hidden) renderInfo();
}

const MCP_SERVERS = ["drive", "notion", "linear", "cloudflare", "vercel", "figma", "supabase", "stripe"];

async function loadConnectionGrants() {
  const data = await api("/api/connections");
  state.connections = data;
  paintRestart(data);
  renderSidebarConnections();
  try {
    state.nous = await api(`/api/nous/apps?agent=${encodeURIComponent(state.current || "")}`);
  } catch (error) {
    state.nous = { apps: [], error: error.message, limitation: "" };
  }
  if (infoState.tab === "apps" || infoState.tab === "mcp") renderInfo();
}

async function toggleAgentGrant(id, turnOn) {
  let saved = ((state.connections && state.connections.connections) || []).find((item) => item.id === id);
  if (!saved) {
    await api("/api/connections", { method: "POST", body: JSON.stringify({ preset: id }) });
    await loadConnectionGrants();
    saved = ((state.connections && state.connections.connections) || []).find((item) => item.id === id);
  }
  const agents = new Set((saved && saved.agents) || []);
  if (turnOn) agents.add(state.current);
  else agents.delete(state.current);
  await api(`/api/connections/${id}/agents`, { method: "POST", body: JSON.stringify({ agents: [...agents] }) });
  if (turnOn && id !== "gmail") {
    try {
      await api(`/api/connections/${id}/enable`, { method: "POST", body: "{}" });
    } catch (error) {
      /* The account can be granted before its secret exists. */
    }
  }
  await loadConnectionGrants();
}

async function startNousConnect(app, fromChat = false) {
  const started = await api("/api/nous/connect", {
    method: "POST",
    body: JSON.stringify({ app, agent: state.current, return_to: { agent: state.current, session: state.hermesSession || "" } }),
  });
  state.nousLink = { app, url: started.url || "", fromChat, expires: Date.now() + (started.expires_in || 600) * 1000 };
  if (infoState.tab === "apps") renderInfo();
  if (started.url) window.open(started.url, "_blank", "noopener");
  const tick = async () => {
    if (!state.nousLink || state.nousLink.app !== app) return;
    if (Date.now() > state.nousLink.expires) {
      state.nousLink = { app, url: "", expired: true };
      if (infoState.tab === "apps") renderInfo();
      return;
    }
    try {
      const status = await api(`/api/nous/status?app=${encodeURIComponent(app)}`);
      if (status.status === "connected") {
        const fromChat = Boolean(state.nousLink && state.nousLink.fromChat);
        state.nousLink = null;
        if (fromChat) {
          await api("/api/chat/connected-note", {
            method: "POST",
            body: JSON.stringify({ service: app, agent: state.current, session: state.hermesSession || "" }),
          });
          await loadTranscript();
          drawTranscript();
        }
        await loadConnectionGrants();
        return;
      }
      if (status.status === "expired") {
        state.nousLink = { app, url: "", expired: true };
        if (infoState.tab === "apps") renderInfo();
        return;
      }
    } catch (error) {
      state.nousLink.error = error.message;
    }
    window.setTimeout(tick, 3000);
  };
  window.setTimeout(tick, 3000);
}

async function startAgentConnect(id, opts = {}) {
  const back = { agent: state.current, session: state.hermesSession || "" };
  const addAccount = Boolean(opts && opts.addAccount);
  if (id !== "gmail" && !MCP_SERVERS.includes(id)) {
    await startNousConnect(id, true);
    return;
  }
  if (id === "gmail") {
    const started = await api("/api/connections/gmail/connect", {
      method: "POST",
      body: JSON.stringify({ agent: state.current, only: false, add_account: addAccount, return_to: back }),
    });
    if (started.authorize_url) {
      window.location.href = started.authorize_url;
      return;
    }
    throw new Error("Could not connect Gmail.");
  }
  const existingConn = ((state.connections && state.connections.connections) || []).find((item) => item.id === id);
  if (!existingConn) {
    await api("/api/connections", { method: "POST", body: JSON.stringify({ preset: id }) });
  }
  const mergedAgents = Array.from(new Set([...((existingConn && existingConn.agents) || []), state.current].filter(Boolean)));
  await api(`/api/connections/${id}/agents`, { method: "POST", body: JSON.stringify({ agents: mergedAgents }) });
  try {
    const data = await api(`/api/connections/${id}/connect`, {
      method: "POST",
      body: JSON.stringify({ agent: state.current, only: false, add_account: addAccount, return_to: back }),
    });
    if (data.authorize_url || data.connect_url) {
      window.location.href = data.authorize_url || data.connect_url;
      return;
    }
  } catch (error) {
    await loadConnectionGrants();
    throw error;
  }
  await loadConnectionGrants();
}

let statusTimer = 0;
const seenActivity = {};

function applyAgentStatus(rows) {
  let bump = "";
  for (const [id, row] of Object.entries(rows || {})) {
    const stamp = row.completed_at || (row.error ? row.ended : "");
    if (stamp && seenActivity[id] && seenActivity[id] !== stamp && id !== state.current) bump = id;
    if (stamp) seenActivity[id] = stamp;
    if (id === state.current && chatSurfaceOpen()) markOpened(id);
  }
  state.agentLive = rows || {};
  if (bump) bumpAgent(bump);
  else drawAgents();
}

let transcriptSyncTimer = 0;

function chatSurfaceOpen() {
  const body = document.querySelector(".chat-body");
  return Boolean(body && !body.hidden && state.current && state.current !== "captain");
}

function startTranscriptSync() {
  if (transcriptSyncTimer) return;
  const tick = async () => {
    if (document.hidden || !chatSurfaceOpen()) return;
    const pollAgent = state.current;
    const pollConv = state.conversation || "";
    const pollEpoch = viewEpoch;
    const before = (state.transcript || []).map((item) => `${item.id || ""}:${item.role || ""}:${item.text || ""}`).join("|");
    let applied = false;
    try {
      applied = await loadTranscript({ preserveLocal: true });
    } catch (error) {
      return;
    }
    if (applied === false || !viewStillCurrent(pollAgent, pollConv, pollEpoch)) return;
    const after = (state.transcript || []).map((item) => `${item.id || ""}:${item.role || ""}:${item.text || ""}`).join("|");
    try {
      const mData = await api("/api/model?session=" + encodeURIComponent(sessionKey()));
      if (!viewStillCurrent(pollAgent, pollConv, pollEpoch)) return;
      if (mData && mData.model && mData.model !== state.model) {
        showModel(mData.model);
      }
    } catch (error) {
      /* keep current model if briefly unavailable */
    }
    const lastItem = (state.transcript || [])[(state.transcript || []).length - 1];
    if (after !== before && lastItem && lastItem.role === "assistant") {
      releaseStatus();
      const sbox = $("send-status");
      if (sbox && (sbox.classList.contains("is-error") || !currentChat())) {
        setStatus("");
      }
    }
    if (after === before) return;
    drawTranscript();
    scrollTranscriptToEnd();
  };
  transcriptSyncTimer = window.setInterval(tick, 2500);
  document.addEventListener("visibilitychange", () => {
    if (!document.hidden) tick();
  });
}

function startAgentStatus() {
  if (statusTimer) return;
  const tick = async () => {
    if (document.hidden) return;
    try {
      const data = await api("/api/agents/status");
      try {
        await syncAgentTalked();
      } catch (error) {
        /* Keep the last order if the agent list is briefly unavailable. */
      }
      applyAgentStatus(data.agents || {});
    } catch (error) {
      /* Keep the last dots if the summary is briefly unavailable. */
    }
  };
  tick();
  statusTimer = window.setInterval(tick, 12000);
  document.addEventListener("visibilitychange", () => {
    if (!document.hidden) tick();
  });
}

async function drawConnections() {
  const data = await api("/api/connections");
  state.connections = data;
  paintRestart(data);
  renderSidebarConnections();
  const rows = [githubCard(data)].concat(data.presets.filter((preset) => preset.id === "gmail" || MCP_SERVERS.includes(preset.id)).map((preset) => {
    const saved = (data.connections || []).find((item) => item.id === preset.id);
    if (preset.id === "gmail") return gmailCard(preset, saved, data);
    if (preset.id === "drive") return driveCard(preset, saved, data);
    const status = preset.blocked ? "blocked" : (saved ? (saved.status === "saved" ? "saved, not started" : saved.status) : "available");
    const missing = saved && saved.missing && saved.missing.length ? `Needs ${saved.missing.join(", ")}` : "";
    const scopes = agentScopes(saved);
    return `<article class="connection">
      <header><strong>${escapeHtml(preset.title)}</strong><span class="status">${escapeHtml(status)}</span></header>
      <p>${escapeHtml(preset.note)}</p>
      <p>${escapeHtml(missing)}</p>
      <div class="row">
        ${preset.blocked || saved ? "" : `<button type="button" class="is-primary" data-preset="${preset.id}">Add</button>`}
        ${saved && !preset.blocked && saved.provider ? `<button type="button" class="is-primary" data-connect="${saved.id}">Connect</button>` : ""}
        ${saved && !preset.blocked ? `<button type="button" class="is-primary" data-toggle="${saved.id}" data-enabled="${saved.enabled ? "1" : "0"}">${saved.enabled ? "Disable" : "Enable"}</button>` : ""}
      </div>
      ${scopes ? `<fieldset><legend>Agents</legend><div class="scopes">${scopes}</div></fieldset>` : ""}
    </article>`;
  })).join("");
  const custom = (data.connections || []).filter((item) => !item.preset).map((item) => `
    <article class="connection">
      <header><strong>${escapeHtml(item.title)}</strong><span class="status">${escapeHtml(item.status === "saved" ? "saved, not started" : item.status)}</span></header>
      <p>${escapeHtml(item.target)}</p>
      ${agentScopes(item) ? `<fieldset><legend>Agents</legend><div class="scopes">${agentScopes(item)}</div></fieldset>` : ""}
    </article>`).join("");
  $("connection-list").innerHTML = rows + custom;
  bindGithubCard($("connection-list"));
  if (data.github && data.github.state === "pending") startGithubPoll(data.github.interval || 5);
  $("google-client-status").textContent = data.google_client || "";
  $("telegram-secret-status").textContent = data.telegram_secrets === "configured" ? "Saved. Select Connect, then enter only the code." : "";
  const waiting = (data.connections || []).some((item) => item.status === "needs_login");
  $("telegram-login").hidden = !waiting;
  for (const button of $("connection-list").querySelectorAll("[data-preset]")) {
    button.addEventListener("click", async () => {
      try {
        await api("/api/connections", { method: "POST", body: JSON.stringify({ preset: button.dataset.preset }) });
        $("connection-error").textContent = "";
        await drawConnections();
      } catch (error) {
        $("connection-error").textContent = error.message;
      }
    });
  }
  for (const button of $("connection-list").querySelectorAll("[data-drive-connect]")) {
    button.addEventListener("click", async () => {
      try {
        const started = await api("/api/connections/drive/connect", { method: "POST", body: "{}" });
        if (started.authorize_url) {
          window.location.href = started.authorize_url;
          return;
        }
        $("connection-error").textContent = "Could not connect Google Drive.";
      } catch (error) {
        $("connection-error").textContent = error.message;
      }
    });
  }
  for (const button of $("connection-list").querySelectorAll("[data-gmail-connect]")) {
    button.addEventListener("click", async () => {
      try {
        const started = await api("/api/connections/gmail/connect", { method: "POST", body: "{}" });
        if (started.authorize_url) {
          window.location.href = started.authorize_url;
          return;
        }
        $("connection-error").textContent = "Could not connect Gmail.";
      } catch (error) {
        $("connection-error").textContent = error.message;
      }
    });
  }
  for (const button of $("connection-list").querySelectorAll("[data-gmail-disconnect]")) {
    button.addEventListener("click", async () => {
      try {
        await api("/api/connections/gmail/disconnect", { method: "POST", body: "{}" });
        $("connection-error").textContent = "";
        await drawConnections();
      } catch (error) {
        $("connection-error").textContent = error.message;
      }
    });
  }
  for (const button of $("connection-list").querySelectorAll("[data-gmail-telegram]")) {
    button.addEventListener("click", async () => {
      try {
        await api("/api/connections/gmail/telegram", { method: "POST", body: "{}" });
        $("connection-error").textContent = "Sent to Telegram.";
      } catch (error) {
        $("connection-error").textContent = error.message;
      }
    });
  }
  for (const button of $("connection-list").querySelectorAll("[data-connect]")) {
    button.addEventListener("click", async () => {
      try {
        const data = await api(`/api/connections/${button.dataset.connect}/connect`, {
          method: "POST",
          body: JSON.stringify({ agent: state.current }),
        });
        if (data.desktop && data.authorize_url) {
          state.googleConnection = button.dataset.connect;
          $("google-paste").hidden = false;
          $("connection-error").textContent = "Use a Desktop OAuth client. Paste the complete callback URL from the address bar.";
          window.open(data.authorize_url, "_blank", "noopener");
          return;
        }
        if (data.authorize_url || data.connect_url) {
          window.location.href = data.authorize_url || data.connect_url;
          return;
        }
        if (data.login) {
          $("telegram-login").hidden = false;
          $("connection-error").textContent = "Enter only the code. The session is never displayed here.";
          return;
        }
        $("connection-error").textContent = data.ready ? "GitHub uses the GITHUB_PAT secret." : data.bearer ? "This server requires a bearer token. Its value is not added to the catalog." : "No connection flow is available.";
      } catch (error) {
        $("connection-error").textContent = error.message;
      }
    });
  }
  for (const button of $("connection-list").querySelectorAll("[data-toggle]")) {
    button.addEventListener("click", async () => {
      const turnOn = button.dataset.enabled !== "1";
      try {
        await api(`/api/connections/${button.dataset.toggle}/${turnOn ? "enable" : "disable"}`, { method: "POST", body: "{}" });
        $("connection-error").textContent = "";
        await drawConnections();
      } catch (error) {
        $("connection-error").textContent = error.message;
      }
    });
  }
  for (const box of $("connection-list").querySelectorAll("[data-scope]")) {
    box.addEventListener("change", async () => {
      const ident = box.dataset.scope;
      const agents = [...$("connection-list").querySelectorAll(`[data-scope="${ident}"]:checked`)].map((item) => item.value);
      try {
        await api(`/api/connections/${ident}/agents`, { method: "POST", body: JSON.stringify({ agents }) });
      } catch (error) {
        $("connection-error").textContent = error.message;
      }
    });
  }
}

function catalogRows() {
  return (state.catalog.models || []).concat(state.catalog.favorites || [], state.catalog.curated || []);
}

function runpodModeForModel(model) {
  if (!model || !runpodMode || !runpodMode.models) return "";
  if (runpodMode.models.obliterated && runpodMode.models.obliterated.id === model) return "obliterated";
  if (runpodMode.models.advanced && runpodMode.models.advanced.id === model) return "advanced";
  if (String(model).toLowerCase().includes("abliterate")) return "obliterated";
  return "";
}

function runpodModelLabel(model) {
  const mode = runpodModeForModel(model);
  if (mode === "obliterated") {
    return (runpodMode.models.obliterated && runpodMode.models.obliterated.display_label) || "Qwen Obliterated";
  }
  if (mode === "advanced") {
    return (runpodMode.models.advanced && runpodMode.models.advanced.display_label) || "RunPod Advanced";
  }
  return "";
}

function labelOf(model) {
  const rp = runpodModelLabel(model);
  if (rp) return rp;
  const row = catalogRows().find((item) => item.id === model);
  return (row && row.label) || KNOWN_MODELS[model] || model;
}

function shortLabelOf(model) {
  const rp = runpodModelLabel(model);
  if (rp) return rp;
  const row = catalogRows().find((item) => item.id === model);
  let text = (row && row.label) || KNOWN_MODELS[model] || model;
  text = text.replace(/\s*·\s*vision$/i, "");
  if (text.length > 42) text = `${text.slice(0, 40)}…`;
  return text;
}

function priceSnippet(priceLabel) {
  if (!priceLabel) return "";
  const raw = String(priceLabel).split("·")[0].replace(/^est\.\s*/i, "").trim();
  const match = raw.match(/([\d.]+)\s*\/\s*\$?([\d.]+)/);
  if (!match) return raw.length <= 12 ? raw : "";
  const fmt = (value) => {
    const number = Number(value);
    if (!Number.isFinite(number)) return value;
    if (number >= 10) return String(Math.round(number));
    if (number >= 1) return String(Math.round(number * 10) / 10);
    return String(Math.round(number * 100) / 100);
  };
  return `${fmt(match[1])}/${fmt(match[2])}`;
}

function splitModelRow(item) {
  const title = shortLabelOf(item.id) || item.label || item.id;
  const price = priceSnippet(item.price_label);
  return { title, price, id: item.id };
}

function providerOf(model) {
  const row = (state.catalog.models || []).find((item) => item.id === model);
  return row ? row.provider : "";
}

function showModel(model) {
  state.model = model;
  if (typeof runpodMode === "object" && runpodMode) {
    runpodMode.active = runpodModeForModel(model);
    if (typeof paintRunpodModes === "function") paintRunpodModes();
  }
  const label = labelOf(model);
  const row = catalogRows().find((item) => item.id === model);
  const price = priceSnippet(row && row.price_label);
  const pill = $("model-pill");
  if (pill) {
    const scale = Number(getComputedStyle(document.documentElement).getPropertyValue("--chrome-scale") || "1");
    const narrow = scale < 0.999 || window.matchMedia("(max-width: 640px)").matches;
    pill.textContent = narrow || !price ? shortLabelOf(model) : `${shortLabelOf(model)} · ${price}`;
    pill.title = `${label} (${model}). /flash = DeepSeek V4 Flash, /v4 = DeepSeek V4 Pro, /hydrogen = Gemini 4 Hydrogen, /modelo <id>.`;
  }
}

function modelPickerRows(query, { menu = false } = {}) {
  const needle = query.trim().toLowerCase();
  const pool = (state.catalog.models || []).filter((item) => item.kind === "chat" || !item.kind);
  if (menu) {
    const filtered = pool.filter((item) => {
      if (!needle) return true;
      return `${item.label} ${item.id} ${item.provider || ""}`.toLowerCase().includes(needle);
    });
    return filtered.slice(0, needle ? 60 : 120);
  }
  if (!needle && !state.showAllModels) {
    const curated = state.catalog.curated || [];
    if (curated.length) return curated.slice(0, 24);
  }
  return pool.filter((item) => {
    if (!needle) return state.showAllModels;
    return `${item.label} ${item.id} ${item.provider || ""}`.toLowerCase().includes(needle);
  }).slice(0, 40);
}

function isMediaModel(item) {
  const blob = `${item.id || ""} ${item.label || ""}`.toLowerCase();
  if (item.kind === "media") return true;
  return /flux|sdxl|image|video|ltx|seedream|imagen|dall-e|tts|whisper|embed/.test(blob);
}

const PROVIDER_RANK = { openai: 0, gemini: 1, deepseek: 2, deepinfra: 3, openrouter: 4, together: 5 };

function tierCatalogPool() {
  const all = state.catalog.models || [];
  const filtered = state.tierModalKind === "media"
    ? all.filter((item) => isMediaModel(item))
    : all.filter((item) => (item.kind === "chat" || !item.kind) && !isMediaModel(item));
  return filtered.slice().sort((left, right) => {
    const rank = (PROVIDER_RANK[left.provider] ?? 9) - (PROVIDER_RANK[right.provider] ?? 9);
    if (rank) return rank;
    return String(left.label || left.id).localeCompare(String(right.label || right.id));
  });
}

const PROVIDER_LABEL = {
  openai: "OpenAI",
  gemini: "Gemini",
  deepseek: "DeepSeek",
  deepinfra: "DeepInfra",
  openrouter: "OpenRouter",
  together: "Together",
  fal: "fal",
  runpod: "RunPod",
};

function modelTitle(item) {
  let text = String((item && item.label) || (item && item.id) || "");
  const prefix = PROVIDER_LABEL[item && item.provider] || "";
  if (prefix && text.toLowerCase().startsWith(`${prefix.toLowerCase()} `)) text = text.slice(prefix.length).trim();
  return text;
}

function providerTag(provider) {
  const name = PROVIDER_LABEL[provider] || provider || "";
  if (!name) return "";
  const kind = String(provider || "other").replace(/[^a-z0-9-]/g, "");
  return `<span class="prov-tag prov-${kind}">${escapeHtml(name)}</span>`;
}

function placeModelMenu() {
  const menu = $("model-menu");
  const pill = (state.captainModelPick && $("captain-model")) || $("model-pill");
  if (!menu || !pill || menu.hidden) return;
  const frame = viewportFrame();
  const rect = pill.getBoundingClientRect();
  const spaceAbove = rect.top - frame.top;
  const spaceBelow = frame.bottom - rect.bottom;
  if (spaceAbove > spaceBelow && spaceBelow < 220) {
    placeAboveButton(menu, pill);
    return;
  }
  liftPopover(menu);
  const gutter = frame.width <= 720 ? 8 : 10;
  const width = Math.min(frame.width <= 720 ? frame.width - gutter * 2 : 680, frame.width - gutter * 2);
  let left = frame.width <= 720 ? frame.left + gutter : rect.right - width;
  left = Math.max(frame.left + gutter, Math.min(left, frame.right - width - gutter));
  const maxHeight = Math.max(120, Math.min(spaceBelow - gutter, frame.height - gutter * 2));
  let top = rect.bottom + 6;
  if (top + maxHeight > frame.bottom - gutter) top = Math.max(frame.top + gutter, frame.bottom - gutter - maxHeight);
  menu.style.position = "fixed";
  menu.style.right = "auto";
  menu.style.bottom = "auto";
  menu.style.overflow = "auto";
  menu.style.zIndex = "80";
  menu.style.top = `${Math.round(top)}px`;
  menu.style.left = `${Math.round(left)}px`;
  menu.style.width = `${Math.round(width)}px`;
  menu.style.maxHeight = `${Math.round(maxHeight)}px`;
}

function closeModelMenu() {
  const menu = $("model-menu");
  if (menu) menu.hidden = true;
  $("model-pill")?.setAttribute("aria-expanded", "false");
}

function openModelMenu() {
  const menu = $("model-menu");
  if (!menu) return;
  menu.hidden = false;
  $("model-pill")?.setAttribute("aria-expanded", "true");
  placeModelMenu();
  drawTierPairs();
  drawModelResults($("model-query")?.value || "", { menu: true });
  const narrow = window.matchMedia("(max-width: 720px)").matches;
  if (!narrow) $("model-query")?.focus();
}

function pickModelFromTier(id, provider) {
  closeModelMenu();
  if (state.captainModelPick) {
    state.captainModelPick = false;
    api("/api/captain/model", { method: "POST", body: JSON.stringify({ model: id }) }).then(() => {
      cockpitState.activeModel = id;
      paintCaptainModel();
      return refreshCaptains();
    }).catch((error) => {
      $("captain-error").textContent = error.message;
    });
    return;
  }
  setModel(id, provider || providerOf(id));
}

function drawTierPairs() {
  const box = $("tier-pairs");
  const tiers = state.catalog.tiers || [];
  if (!box) return;
  box.innerHTML = "";
  box.hidden = state.tierModalKind === "media";
  if (state.tierModalKind === "media") return;
  for (const tier of tiers) {
    const row = document.createElement("div");
    row.className = "tier-pair-row";
    const head = document.createElement("div");
    head.className = "tier-pair-provider";
    head.textContent = (tier.provider || "").toUpperCase();
    row.appendChild(head);
    const cols = document.createElement("div");
    cols.className = "tier-pair-cols";
    const addCol = (id, side, price, title, provider) => {
      if (!id) return;
      const col = document.createElement("button");
      col.type = "button";
      col.className = `tier-pair-cell tier-pair-${side}`;
      const priceText = price && price.length <= 14 ? price : priceSnippet(price || "");
      col.innerHTML = `<span class="tier-pair-name">${escapeHtml(title || shortLabelOf(id))}</span><span class="tier-pair-price">${escapeHtml(priceText)}</span>`;
      col.title = `${title || labelOf(id)} (${id})`;
      col.addEventListener("click", () => pickModelFromTier(id, provider));
      cols.appendChild(col);
    };
    addCol(tier.economy, "economy", tier.economy_price, tier.economy_label, tier.economy_provider);
    addCol(tier.advanced, "advanced", tier.advanced_price, tier.advanced_label, tier.advanced_provider);
    row.appendChild(cols);
    if (cols.childNodes.length) box.appendChild(row);
  }
}

let runpodMode = {
  running: false,
  status: "",
  gpu: "",
  podId: "",
  uptime: "",
  cost: "0.24",
  configured: false,
  active: "",
  previous: "",
  models: { obliterated: { configured: false, id: "" }, advanced: { configured: false, id: "" } },
  reason: "",
  keepRunning: false,
};

function formatRunpodUptime(raw) {
  const sec = Number(raw);
  if (!Number.isFinite(sec) || sec <= 0) return "";
  const totalMin = Math.floor(sec / 60);
  const days = Math.floor(totalMin / 1440);
  const hours = Math.floor((totalMin % 1440) / 60);
  const mins = totalMin % 60;
  if (days > 0) return days + "d " + hours + "h " + mins + "m";
  if (hours > 0) return hours + "h " + mins + "m";
  return Math.max(1, mins) + "m";
}

function paintRunpodKeep() {
  const button = $("runpod-keep");
  if (!button) return;
  const running = Boolean(runpodMode.running);
  const locked = Boolean(runpodMode.keepRunning);
  const label = running ? "CLOUD GPU ON" : "CLOUD GPU OFF";
  const labelEl = button.querySelector(".cloud-gpu-label");
  if (labelEl) labelEl.textContent = label;
  else button.textContent = label;
  button.classList.toggle("is-active", running);
  button.setAttribute("aria-pressed", locked ? "true" : "false");
  button.setAttribute("aria-label", running ? "Cloud GPU on" : "Cloud GPU off");
  const lines = [];
  lines.push("Status: " + (runpodMode.status ? String(runpodMode.status).toUpperCase() : (running ? "RUNNING" : "OFF")));
  if (runpodMode.gpu) lines.push("GPU: " + runpodMode.gpu);
  if (runpodMode.cost) lines.push("Cost: $" + runpodMode.cost + "/hr");
  if (runpodMode.podId) lines.push("Pod ID: " + runpodMode.podId);
  const up = formatRunpodUptime(runpodMode.uptime);
  if (up) lines.push("Uptime: " + up);
  lines.push("Accumulated spend: not available");
  lines.push(locked ? "Idle shutdown: Disabled (keep-running lock ON)" : "Idle shutdown: Enabled (3 hours idle)");
  lines.push("Click to toggle the automatic idle shutdown lock (does not stop the GPU).");
  button.removeAttribute("title");
  paintRunpodTip(button, lines);
}

function paintRunpodTip(button, lines) {
  let tip = document.getElementById("runpod-tip");
  if (!tip) {
    tip = document.createElement("div");
    tip.id = "runpod-tip";
    tip.className = "runpod-tip";
    tip.setAttribute("role", "tooltip");
    tip.hidden = true;
    document.body.appendChild(tip);
    const show = () => {
      tip.hidden = false;
      const r = button.getBoundingClientRect();
      const w = tip.offsetWidth;
      let left = r.right - w;
      left = Math.max(8, Math.min(left, window.innerWidth - w - 8));
      tip.style.left = `${Math.round(left)}px`;
      tip.style.top = `${Math.round(r.bottom + 8)}px`;
    };
    const hide = () => { tip.hidden = true; };
    button.addEventListener("mouseenter", show);
    button.addEventListener("focus", show);
    button.addEventListener("mouseleave", hide);
    button.addEventListener("blur", hide);
    button.addEventListener("click", hide);
  }
  tip.innerHTML = lines.map((line, i) => `<div class="${i === 0 ? "runpod-tip-head" : ""}">${escapeHtml(line)}</div>`).join("");
}

async function toggleRunpodKeep() {
  await refreshRunpodModes();
  if (!runpodMode.running) {
    // GPU is off: this button is "RunPod On" -> show the confirmation prompt (never starts without Yes).
    runpodPendingMode = "";
    askRunpodStart("runpod-keep");
    return;
  }
  const next = !runpodMode.keepRunning;
  setRunpodNotice(next ? "Turning on keep-running lock…" : "Turning off keep-running lock…", "busy");
  try {
    const data = await api("/api/runpod/keep-running", { method: "POST", body: JSON.stringify({ keep_running: next }) });
    runpodMode.keepRunning = Boolean(data.keep_running);
    setRunpodNotice(runpodMode.keepRunning ? "Keep-running lock ON: idle shutdown disabled." : "Keep-running lock OFF: idle shutdown after 3 hours.", "ok");
  } catch (error) {
    setRunpodNotice(error.message || "Could not change the keep-running lock.", "error");
  }
  paintRunpodKeep();
}

function runpodModeReady(mode) {
  const row = (runpodMode.models && runpodMode.models[mode]) || {};
  return Boolean(runpodMode.running && row.configured && row.id);
}

function paintRunpodModes() {
  for (const [id, mode] of [["mode-obliterated", "obliterated"], ["mode-advanced", "advanced"]]) {
    const button = $(id);
    if (!button) continue;
    const ready = runpodModeReady(mode);
    const active = ready && runpodMode.active === mode;
    button.disabled = false;
    button.classList.toggle("is-inactive", !ready);
    button.classList.toggle("is-active", active);
    button.title = ready ? (active ? "Return to the previous model" : "Use this RunPod mode") : "Turn on RunPod? US$0.24/hour";
  }
}

async function refreshRunpodModes() {
  try {
    const data = await api("/api/runpod/status");
    const models = data.models || {};
    runpodMode.running = Boolean(data.running);
    runpodMode.status = String(data.status || "");
    runpodMode.gpu = String(data.gpu || "");
    runpodMode.podId = String(data.pod_id || "");
    runpodMode.uptime = data.uptime ?? "";
    runpodMode.models = {
      obliterated: models.obliterated || { configured: false, id: "" },
      advanced: models.advanced || { configured: false, id: "" },
    };
    runpodMode.configured = Boolean(runpodMode.models.obliterated.configured || runpodMode.models.advanced.configured);
    runpodMode.reason = data.reason || "";
    runpodMode.cost = data.cost_per_hr || "0.24";
    runpodMode.keepRunning = Boolean(data.keep_running);
    runpodMode.statusError = "";
  } catch (error) {
    runpodMode.running = false;
    runpodMode.configured = false;
    runpodMode.models = { obliterated: { configured: false, id: "" }, advanced: { configured: false, id: "" } };
    runpodMode.statusError = (error && error.message) || "Could not read RunPod status.";
  }
  if (state.model && runpodModeForModel(state.model)) showModel(state.model);
  paintRunpodModes();
  paintRunpodKeep();
}

let runpodPendingMode = "";
let runpodNoticeTimer = 0;
let runpodStartPoll = 0;

function setRunpodNotice(text, kind = "", { sticky = false } = {}) {
  const note = $("runpod-status");
  if (!note) return;
  window.clearTimeout(runpodNoticeTimer);
  if (!text) {
    note.hidden = true;
    note.textContent = "";
    return;
  }
  note.textContent = text;
  note.className = "runpod-status" + (kind ? " is-" + kind : "");
  note.hidden = false;
  placeRunpodFloating(note, $("runpod-keep") || $("mode-obliterated"), $("runpod-confirm") && !$("runpod-confirm").hidden ? $("runpod-confirm") : null);
  if (!sticky) runpodNoticeTimer = window.setTimeout(() => { note.hidden = true; }, kind === "error" ? 15000 : 8000);
}

function placeRunpodFloating(el, anchor, below) {
  if (!el || el.hidden) return;
  const margin = 8;
  let top = 56;
  let right = margin;
  if (below && !below.hidden) {
    const b = below.getBoundingClientRect();
    top = b.bottom + 6;
    right = Math.max(margin, window.innerWidth - b.right);
  } else if (anchor) {
    const a = anchor.getBoundingClientRect();
    if (a.width || a.height) {
      top = a.bottom + 8;
      right = Math.max(margin, window.innerWidth - a.right);
    }
  }
  el.style.top = Math.round(top) + "px";
  el.style.right = Math.round(right) + "px";
  el.style.left = "auto";
  const r = el.getBoundingClientRect();
  if (r.left < margin) {
    el.style.right = "auto";
    el.style.left = margin + "px";
  }
}

function runpodStatusLabel() {
  return runpodMode.status ? String(runpodMode.status).toUpperCase() : (runpodMode.running ? "RUNNING" : "OFF");
}

function askRunpodStart(anchorId = "mode-obliterated") {
  const box = $("runpod-confirm");
  if (!box) return;
  if (box.parentElement !== document.body) document.body.appendChild(box);
  const text = box.querySelector("[data-runpod-text]");
  if (text) text.textContent = "Turn on RunPod? US$" + (runpodMode.cost || "0.24") + "/hour";
  box.hidden = false;
  placeRunpodFloating(box, $(anchorId) || $("runpod-keep"));
  const err = runpodMode.statusError ? " (status check failed: " + runpodMode.statusError + ")" : "";
  setRunpodNotice("RunPod is " + runpodStatusLabel() + err + ". Confirm with Yes to start it.", "info", { sticky: true });
}

async function chooseRunpodMode(mode) {
  setRunpodNotice("Checking RunPod status…", "busy", { sticky: true });
  await refreshRunpodModes();
  if (runpodMode.active === mode && runpodModeReady(mode)) {
    runpodMode.active = "";
    if (runpodMode.previous) setModel(runpodMode.previous, providerOf(runpodMode.previous));
    paintRunpodModes();
    setRunpodNotice("");
    return;
  }
  if (!runpodMode.running) {
    runpodPendingMode = mode;
    askRunpodStart(mode === "advanced" ? "mode-advanced" : "mode-obliterated");
    return;
  }
  if (!runpodModeReady(mode)) {
    setRunpodNotice("RunPod is " + runpodStatusLabel() + ". " + (runpodMode.reason || "This RunPod model is not connected."), "error");
    return;
  }
  if (!runpodModeForModel(state.model)) runpodMode.previous = state.model;
  runpodMode.active = mode;
  const picked = runpodMode.models[mode] || {};
  if (picked.id) {
    showModel(picked.id);
    await setModel(picked.id, "runpod");
  }
  paintRunpodModes();
  setRunpodNotice("RunPod is RUNNING. " + (mode === "advanced" ? "Advanced" : "Obliterated") + " selected.", "ok");
}

function drawModelResults(query, { menu = false } = {}) {
  const list = $("model-results");
  if (!list) return;
  const needle = query.trim().toLowerCase();
  const pool = menu ? tierCatalogPool() : modelPickerRows(query, { menu });
  const rows = menu
    ? pool.filter((item) => !needle || `${item.label} ${item.id} ${item.provider || ""}`.toLowerCase().includes(needle))
    : pool;
  list.innerHTML = "";
  if (menu && !needle) {
    for (const mode of [{ id: "runpod-obliterated", label: "Obliterated" }, { id: "runpod-advanced", label: "Advanced" }]) {
      const inactive = !runpodModeReady(mode.id === "runpod-advanced" ? "advanced" : "obliterated");
      const entry = document.createElement("li");
      const button = document.createElement("button");
      button.type = "button";
      button.className = "model-choice";
      button.textContent = inactive ? `${mode.label} (inactive)` : mode.label;
      button.addEventListener("click", () => {
        closeModelMenu();
        chooseRunpodMode(mode.id === "runpod-advanced" ? "advanced" : "obliterated");
      });
      entry.appendChild(button);
      list.appendChild(entry);
    }
  }
  for (const item of rows) {
    const entry = document.createElement("li");
    const button = document.createElement("button");
    button.type = "button";
    button.className = "model-choice";
    const parts = splitModelRow(item);
    const title = modelTitle(item);
    button.title = `${item.label || title} (${item.id})`;
    button.innerHTML = `<span class="model-row-title">${escapeHtml(title)}</span><span class="model-row-side">${parts.price ? `<span class="model-row-price">${escapeHtml(parts.price)}</span>` : ""}${providerTag(item.provider)}</span>`;
    button.addEventListener("click", () => {
      if ($("model-query")) $("model-query").value = "";
      pickModelFromTier(item.id, item.provider || "");
    });
    entry.appendChild(button);
    list.appendChild(entry);
  }
  list.hidden = rows.length === 0 && !menu;
}

async function loadCatalog() {
  try {
    const data = await api("/api/models");
    state.catalog = data;
    drawTierPairs();
    const lines = (data.providers || []).map((item) => `${item.label}: ${item.status}`);
    const status = $("provider-status");
    if (status && !status.dataset.saved) status.textContent = lines.join(" · ");
    showModel(state.model);
  } catch (error) {
    $("model-pill").title = error.message;
  }
}

let switchEpoch = 0;

// ===== Multi-bot isolation (concurrent runs) =====
// Monotonic view token: bumped on every bot / conversation switch. Every async response
// captures {agent, conv, epoch} before awaiting and must match before touching the visible chat.
let viewEpoch = 0;
// Per-bot live UI state (status line, synth matrix, approval, held status), keyed by agent id.
const agentLiveState = Object.create(null);
function agentSlot(agentId) {
  const id = String(agentId || "");
  if (!agentLiveState[id]) {
    agentLiveState[id] = { liveStep: null, synth: null, liveApproval: null, statusHold: "", batchTotal: 0, startedAt: 0, retry: null, fix: null };
  }
  return agentLiveState[id];
}
const scopeTranscripts = Object.create(null);
const scopeFetchSeq = Object.create(null);
function viewScopeKey(agent = state.current, conversation = state.conversation) {
  return String(agent || "") + "::" + String(conversation || "");
}
function viewStillCurrent(agent, conversation, epoch) {
  return String(agent || "") === String(state.current || "")
    && String(conversation || "") === String(state.conversation || "")
    && epoch === viewEpoch;
}
function stashVisibleTranscript() {
  if (!state.current) return;
  const rows = Array.isArray(state.transcript) ? state.transcript.slice() : [];
  scopeTranscripts[viewScopeKey()] = rows;
  if (!state.conversation && (rows.length || activeChats[state.current])) state.transcriptCache[state.current] = rows;
}
function cachedScopeTranscript(agent, conversation) {
  const rows = scopeTranscripts[viewScopeKey(agent, conversation)];
  if (Array.isArray(rows) && rows.length) return rows.slice();
  if (!conversation && Array.isArray(state.transcriptCache[agent]) && state.transcriptCache[agent].length) return state.transcriptCache[agent].slice();
  return null;
}
// Called right after state.current / state.conversation change: never leave the previous bot's DOM on screen.
let lastViewScopeKey = "";
function beginViewSwitch() {
  viewEpoch += 1;
  abortMediaStream();
  if (lastViewScopeKey && lastViewScopeKey !== viewScopeKey()) stashScopeDom(lastViewScopeKey);
  lastViewScopeKey = viewScopeKey();
  syncComposerScope();
  const cached = cachedScopeTranscript(state.current, state.conversation);
  state.transcriptPaging = { hasMore: false, loadingOlder: false };
  if (cached) {
    state.transcript = cached;
    if (!restoreScopeDom(viewScopeKey())) drawTranscript();
  } else {
    state.transcript = [];
    showTranscriptLoading();
  }
  renderAgentStatusBar();
  syncConvBusy();
  renderConvTabs();
}
function renderAgentStatusBar() {
  const slot = agentSlot(state.current);
  const runningHere = activeChats[state.current];
  if (slot.statusHold && !(runningHere && !chatViewIsVisible(runningHere))) {
    setStatus(slot.statusHold, true, "end");
    return;
  }
  const running = activeChats[state.current];
  if (slot.liveStep && !(running && !chatViewIsVisible(running))) {
    armLiveStatus();
    paintLiveStatus();
    return;
  }
  setStatus("");
}
function abortMediaStream() {
  if (mediaStreamCtl) {
    try { mediaStreamCtl.abort(); } catch (error) { /* ignore */ }
    mediaStreamCtl = null;
  }
}

function setSwitching(on) {
  const veil = $("chat-switch");
  const chat = document.querySelector(".chat");
  if (chat) chat.classList.toggle("is-switching", Boolean(on));
  if (veil) veil.hidden = !on;
}

function paintSwitchIdentity(agent, id) {
  const name = agent ? agent.name : id;
  $("agent-name").textContent = name;
  $("agent-desc").textContent = agent ? agent.description : "";
  if ($("info-name") && $("info-name").contentEditable !== "true") $("info-name").textContent = name;
  if ($("info-avatar-art") && agent) $("info-avatar-art").innerHTML = agent.avatar || "";
  const form = $("context-form");
  if (!form || !agent) return;
  const nameInput = form.querySelector('input[name="name"]');
  const description = form.querySelector('textarea[name="description"]');
  const instructions = form.querySelector('textarea[name="instructions"]');
  if (nameInput) nameInput.value = agent.name || "";
  if (description) description.value = agent.description || "";
  if (instructions) instructions.value = agent.instructions || "";
}

async function selectAgent(id) {
  const epoch = ++switchEpoch;
  stashVisibleTranscript();
  state.current = id;
  state.conversation = "";
  refreshManagedConversations();
  state.creating = false;
  if (state.runpodAttention) delete state.runpodAttention[id];
  beginViewSwitch();
  document.body.dataset.agent = id;
  showChat();
  drawPending();
  if (id === "paid-media-expert") loadPaidMedia().catch(() => {});
  if ($("bot-term-dock") && !$("bot-term-dock").hidden) {
    refreshTerminal().catch(() => {});
  }
  const agent = currentAgent();
  paintSwitchIdentity(agent, id);
  const seen = seenMap();
  seen[id] = previewText(agent ? agent.preview || "" : "");
  localStorage.setItem("cadu-seen", JSON.stringify(seen));
  markOpened(id);
  drawAgents();
  fillEditor();
  renderSidebarConnections();
  const infoPromise = !$("info-panel").hidden ? loadInfo().catch(() => {}) : Promise.resolve();
  setSwitching(true);
  try {
    await loadTranscript({ preserveLocal: Boolean(state.transcriptCache?.[id]?.length) });
    if (epoch !== switchEpoch) return;
    drawTranscript();
  } finally {
    if (epoch === switchEpoch) setSwitching(false);
  }
  if (epoch !== switchEpoch) return;
  const modelReqAgent = state.current;
  const data = await api(`/api/model?session=${encodeURIComponent(sessionKey())}`);
  if (epoch !== switchEpoch || modelReqAgent !== state.current) return;
  showModel(data.model);
  refreshUsageToday().catch(() => {});
  await loadAgentModels();
  if (epoch !== switchEpoch) return;
  await infoPromise;
  document.body.dataset.agent = id;
  $("sidebar").classList.remove("is-open");
  loadConversations().catch(() => {});
  loadAccess().catch(() => {});
}

function closeAccessMenu() {
  const menu = $("access-menu");
  const arm = $("access-arm");
  if (menu) menu.hidden = true;
  if (arm) arm.setAttribute("aria-expanded", "false");
}

function paintAccess(data) {
  const arm = $("access-arm");
  const menu = $("access-menu");
  const confirm = $("access-confirm");
  if (!arm) return;
  const full = data && data.mode === "full";
  const long = arm.querySelector(".access-long");
  const short = arm.querySelector(".access-short");
  const phrase = full ? "Full access — never asks" : "Supervised — asks before running commands";
  if (long && short) {
    long.textContent = full ? "Full access" : "Supervised";
    short.textContent = full ? "Full" : "Ask";
  } else {
    arm.textContent = full ? "Full access" : "Supervised";
  }
  arm.title = phrase;
  arm.setAttribute("aria-label", phrase);
  if (menu) {
    menu.querySelectorAll("[data-access-mode]").forEach((button) => {
      button.classList.toggle("is-active", button.dataset.accessMode === (full ? "full" : "supervised"));
      button.setAttribute("aria-checked", button.dataset.accessMode === (full ? "full" : "supervised") ? "true" : "false");
    });
  }
  if (confirm) confirm.checked = !data || data.confirm_sends !== false;
}

async function loadAccess() {
  const arm = $("access-arm");
  const menu = $("access-menu");
  if (!arm) return;
  if (state.current === "captain-first-mate") {
    arm.hidden = true;
    if (menu) menu.hidden = true;
    return;
  }
  arm.hidden = false;
  try {
    const data = await api(`/api/access?agent=${encodeURIComponent(state.current)}`);
    if (!data.available) {
      arm.hidden = true;
      closeAccessMenu();
      return;
    }
    state.access = data;
    paintAccess(data);
  } catch (error) {
    arm.title = error.message;
  }
}

async function saveAccess(mode, confirmSends) {
  const saved = await api("/api/access", {
    method: "POST",
    body: JSON.stringify({ agent: state.current, mode, confirm_sends: confirmSends }),
  });
  state.access = saved;
  await loadAccess();
}

const CONV_BADGES = { telegram: "Telegram", panel: "Panel", cli: "CLI", api: "API", other: "Other" };

function convQuery() {
  if (state.convSource === "all") return "/api/conversations";
  const agent = `agent=${encodeURIComponent(state.current)}`;
  if (!state.convSource) return `/api/conversations?${agent}`;
  return `/api/conversations?${agent}&source=${encodeURIComponent(state.convSource)}`;
}

async function loadConversations() {
  const list = $("conv-list");
  if (!list) return;
  const convReqAgent = state.current;
  const data = await api(convQuery());
  if (convReqAgent !== state.current) return;
  const allRows = data.conversations || [];
  rememberManaged(allRows);
  seedConvTabs(state.current, allRows.filter((item) => (item.agent || state.current) === state.current));
  const rows = state.convSource === "api" ? allRows : allRows.filter((item) => !isInternalContextConversation(item));
  renderConvTabs();
  list.innerHTML = "";
  if (!rows.length) {
    const empty = document.createElement("li");
    empty.className = "conv-empty";
    empty.textContent = "No conversations";
    list.appendChild(empty);
    return;
  }
  for (const item of rows) {
    const entry = document.createElement("li");
    const button = document.createElement("button");
    button.type = "button";
    button.className = "conv-row";
    if (state.conversation ? item.id === state.conversation : item.canonical && item.agent === state.current) {
      button.classList.add("is-active");
    }
    const badge = CONV_BADGES[item.badge] || item.badge || "";
    const who = state.convSource === "all" && item.agent ? `${item.agent} · ` : "";
    const managed = Boolean(item.managed);
    const title = previewText(item.title || item.id || "");
    let preview = previewText(item.preview || "");
    if (managed) {
      const count = Number(item.message_count) || 0;
      const when = relativeConvTime(item.last_activity);
      preview = [count + (count === 1 ? " message" : " messages"), when, preview].filter(Boolean).join(" · ");
      button.classList.add("is-managed");
    }
    button.innerHTML = `<span class="conv-badge">${escapeHtml(managed ? "chat" : badge)}</span><span class="conv-copy"><strong>${escapeHtml(who + title)}</strong><span>${escapeHtml(preview)}</span></span>`;
    button.addEventListener("click", () => openConversation(item));
    entry.appendChild(button);
    if (managed && item.deletable && (item.agent || state.current) === state.current) {
      const actions = document.createElement("span");
      actions.className = "conv-actions";
      actions.appendChild(convActionButton("Rename", "Rename conversation", () => beginConvRename(entry, item)));
      actions.appendChild(convActionButton("Delete", "Delete conversation", () => deleteManagedConversation(item)));
      entry.classList.add("conv-entry-managed");
      entry.appendChild(actions);
    }
    list.appendChild(entry);
  }
}

async function openConversation(item) {
  closeConvPanel();
  if (!isInternalContextConversation(item)) addConvTab(item.agent || state.current, convTabIdOf(item, item.agent || state.current), previewText(item.title || ""));
  stashVisibleTranscript();
  const agentId = item.agent || state.current;
  const canonical = Boolean(item.canonical) && agentId === state.current;
  const switched = Boolean(agentId && agentId !== state.current);
  state.conversation = canonical ? "" : item.id || "";
  if (switched) {
    state.current = agentId;
    state.creating = false;
    document.body.dataset.agent = agentId;
    showChat();
    const agent = currentAgent();
    $("agent-name").textContent = agent ? agent.name : agentId;
    markOpened(agentId);
    drawAgents();
    if ($("info-name") && agent && $("info-name").contentEditable !== "true") $("info-name").textContent = agent.name;
    setSwitching(true);
  }
  beginViewSwitch();
  const convEpoch = viewEpoch;
  try {
    await loadTranscript();
    if (convEpoch !== viewEpoch) return;
    drawTranscript();
    if (switched) {
      const model = await api(`/api/model?session=${encodeURIComponent(sessionKey())}`);
      if (convEpoch !== viewEpoch) return;
      showModel(model.model);
      await loadAgentModels();
    }
  } finally {
    if (convEpoch === viewEpoch) setSwitching(false);
  }
  if (convEpoch !== viewEpoch) return;
  scrollTranscriptToEnd();
  renderConvTabs();
  loadConversations().catch(() => {});
}

async function loadAgentModels() {
  try {
    const data = await api(`/api/settings?agent=${encodeURIComponent(state.current)}`);
    if (data.models) state.agentModels = data.models;
    drawQaArm();
  } catch (error) {
    drawQaArm();
  }
}

async function setModel(model, provider) {
  const data = await api("/api/model", {
    method: "POST",
    body: JSON.stringify({ session: sessionKey(), model, provider: provider || providerOf(model) }),
  });
  showModel(data.model);
  try {
    await saveAgentQaModels({ principal: data.model });
  } catch (error) {
    /* session model is saved; dash principal sync is best-effort */
  }
}

function selectedTools() {
  return [...document.querySelectorAll("#tools input:checked")].map((input) => input.value);
}

async function boot({ fromLogin = false } = {}) {
  if (!fromLogin) {
    $("boot-loading").hidden = false;
  }
  const data = await api("/api/agents");
  state.agents = data.agents;
  if (!state.agents.length) {
    if (!fromLogin) $("boot-loading").hidden = true;
    return;
  }
  const top = orderedAgents()[0];
  await selectAgent((top && top.id) || state.agents[0].id);
  await loadCatalog();
  const tasks = await api("/api/tasks");
  const pending = [...(tasks.approvals || []), ...(tasks.tasks || [])];
  $("tasks").innerHTML = approvalList(pending);
  await loadAccount();
  $("app").hidden = false;
  $("login").hidden = true;
  fitChrome();
  if (!fromLogin) {
    $("boot-loading").hidden = true;
  }
  flushPendingTranscriptScroll();
  if (!$("info-panel").hidden) loadInfo().catch(() => {});
  loadConnectionGrants().catch(() => {});
  startAgentStatus();
  startTranscriptSync();
  refreshUsageToday().catch(() => {});
}

function setLoginBusy(busy) {
  $("login").classList.toggle("is-busy", busy);
  $("login-loading").hidden = !busy;
}

function showAccount(user) {
  const name = (user && user.name) || "";
  const detail = (user && (user.email || user.username)) || "";
  const title = $("account-name");
  const id = $("account-id");
  const mark = $("account-mark");
  if (title) title.textContent = name;
  if (id) id.textContent = detail;
  if (mark) mark.textContent = (name.trim().charAt(0) || detail.trim().charAt(0) || "").toUpperCase();
}

async function loadAccount() {
  try {
    showAccount(await api("/api/me"));
  } catch (error) {
    /* a valid agent list is enough to open the panel */
  }
}

let sessionEpoch = 0;

document.addEventListener("click", (event) => {
  const toggle = event.target.closest("[data-secret-toggle]");
  if (!toggle) return;
  event.preventDefault();
  toggleSecretField(toggle);
});
$("login-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const form = new FormData(event.target);
  $("login-error").textContent = "";
  setLoginBusy(true);
  const epoch = ++sessionEpoch;
  try {
    await api("/api/login", { method: "POST", body: JSON.stringify({ username: form.get("username"), password: form.get("password") }) });
    await boot({ fromLogin: true });
    if (epoch !== sessionEpoch) return;
    setLoginBusy(false);
  } catch (error) {
    if (epoch !== sessionEpoch) return;
    setLoginBusy(false);
    $("login-error").textContent = "Sign in failed";
  }
});

$("sign-out").addEventListener("click", async () => {
  const button = $("sign-out");
  button.disabled = true;
  try {
    await api("/api/logout", { method: "POST", body: "{}" });
    window.location.assign("/");
  } catch (error) {
    button.disabled = false;
    $("login-error").textContent = "Sign out failed";
  }
});

async function restoreSession() {
  const epoch = ++sessionEpoch;
  const params = new URLSearchParams(window.location.search);
  const flag = params.get("login");
  const openConnections = params.get("conexoes") || params.get("connections");
  const openApps = params.get("apps");
  const gmailFailed = params.get("gmail") === "failed";
  const oauthFailed = params.get("oauth") === "failed";
  const backChat = params.get("chat") === "1" ? params.get("agent") || "" : "";
  if (flag === "ok" || flag === "failed" || flag === "required" || openConnections || openApps || backChat) {
    history.replaceState(null, "", window.location.pathname);
  }
  if (flag === "required") {
    $("boot-loading").hidden = true;
    $("login").hidden = false;
    $("app").hidden = true;
    $("login-error").textContent = "Sign in to connect Gmail.";
    return;
  }
  if (flag === "failed") {
    $("boot-loading").hidden = true;
    $("login-error").textContent = "Sign in failed";
    return;
  }
  const fromLogin = flag === "ok";
  if (fromLogin) setLoginBusy(true);
  try {
    await boot({ fromLogin });
    if (epoch !== sessionEpoch) return;
    if (fromLogin) setLoginBusy(false);
    if (openConnections) {
      await showConnections();
      if (gmailFailed) $("connection-error").textContent = "Could not connect Gmail.";
      else if (oauthFailed) $("connection-error").textContent = "Could not finish that connection.";
    } else if (openApps) {
      await openInfo("apps");
      if (oauthFailed) $("info-error").textContent = "Could not finish that connection.";
    } else if (backChat) {
      await selectAgent(backChat);
    }
  } catch (error) {
    if (epoch !== sessionEpoch) return;
    if (fromLogin) setLoginBusy(false);
    $("boot-loading").hidden = true;
    $("app").hidden = true;
    $("login").hidden = false;
    if (fromLogin || !error || error.status !== 401) {
      $("login-error").textContent = fromLogin ? "Sign in failed" : "Could not restore the session";
    }
  }
}

restoreSession();

const pendingFiles = [];

function fileKey(file) {
  return `${file.name}:${file.size}:${file.lastModified}`;
}

function acceptFile(file) {
  return Boolean(file && file.name && file.size);
}

function formatSize(bytes) {
  if (bytes < 1024) return `${bytes} B`;
  if (bytes < 1024 * 1024) return `${Math.max(1, Math.round(bytes / 1024))} KB`;
  return `${(bytes / (1024 * 1024)).toFixed(1)} MB`;
}

// Image attachment thumbnails: one object URL per File, revoked once the file is no longer
// pending, kept for retry, or being uploaded.
const attachPreviewUrls = new Map();
const attachUploading = new Set();

function isImageAttachment(file) {
  if (!file) return false;
  if (typeof file.type === "string" && file.type.startsWith("image/")) return true;
  return /\.(png|jpe?g|gif|webp|bmp|avif|heic|heif)$/i.test(String(file.name || ""));
}

function attachPreviewUrl(file) {
  if (!isImageAttachment(file) || typeof URL === "undefined" || typeof URL.createObjectURL !== "function") return "";
  let url = attachPreviewUrls.get(file);
  if (!url) {
    try { url = URL.createObjectURL(file); } catch (error) { return ""; }
    attachPreviewUrls.set(file, url);
  }
  return url;
}

function pruneAttachPreviews() {
  if (!attachPreviewUrls.size) return;
  const keep = new Set(pendingFiles);
  for (const file of (lastRetry && lastRetry.files) || []) keep.add(file);
  for (const file of attachUploading) keep.add(file);
  for (const [file, url] of [...attachPreviewUrls]) {
    if (keep.has(file)) continue;
    try { URL.revokeObjectURL(url); } catch (error) { /* ignore */ }
    attachPreviewUrls.delete(file);
  }
}

function isRunpodComposer() {
  return /^runpod/i.test(String(state.current || ""));
}

function drawPending(ratio) {
  pruneAttachPreviews();
  const pct = typeof ratio === "number" ? Math.max(0, Math.min(100, Math.round(ratio * 100))) : null;
  const runpod = isRunpodComposer();
  const savedHtml = runpod && selectedSavedRef && !pendingFiles.some(isImageAttachment)
    ? `<li class="has-thumb is-large is-saved-ref"><img class="attach-thumb" src="${escapeHtml(selectedSavedRef.url)}" alt="" aria-hidden="true" decoding="async"><div class="attach-card-foot"><span class="attach-name" title="${escapeHtml(selectedSavedRef.label)}">Ref: ${escapeHtml(selectedSavedRef.label)}</span><span class="meta">saved</span><button type="button" data-remove-saved-ref="1" aria-label="Remove saved ref ${escapeHtml(selectedSavedRef.label)}">×</button></div></li>`
    : "";
  $("attach-list").innerHTML = savedHtml + pendingFiles
    .map((file, index) => {
      const bar = pct === null ? "" : `<span class="bar" style="width:${pct}%"></span>`;
      const preview = attachPreviewUrl(file);
      const thumb = preview ? `<img class="attach-thumb" src="${escapeHtml(preview)}" alt="" aria-hidden="true" decoding="async">` : "";
      if (preview) {
        const saveBtn = runpod && pct === null
          ? `<button type="button" class="attach-save-ref" data-save-ref="${index}" title="Save this photo as a reusable reference">Save Ref</button>`
          : "";
        return `<li class="has-thumb is-large">${bar}${thumb}<div class="attach-card-foot">${saveBtn}<span class="attach-name" title="${escapeHtml(file.name)}">${escapeHtml(file.name)}</span><span class="meta">${formatSize(file.size)}</span><button type="button" class="attach-remove" data-remove="${index}" aria-label="Remove ${escapeHtml(file.name)}">×</button></div></li>`;
      }
      return `<li>${bar}<span class="attach-name" title="${escapeHtml(file.name)}">${escapeHtml(file.name)}</span><span class="meta">${formatSize(file.size)}</span><button type="button" data-remove="${index}" aria-label="Remove ${escapeHtml(file.name)}">×</button></li>`;
    })
    .join("");
  drawSavedRefsBar();
}

// ---- Saved reference photos (Runpod Expert) ----
let selectedSavedRef = null;
let savedRefsCache = [];
let savedRefsLoaded = false;
let savedRefsOpen = false;

async function loadSavedRefs(force) {
  if (savedRefsLoaded && !force) return savedRefsCache;
  try {
    const data = await api("/api/refs");
    savedRefsCache = Array.isArray(data && data.refs) ? data.refs : [];
    savedRefsLoaded = true;
  } catch (error) {
    savedRefsCache = savedRefsCache || [];
  }
  return savedRefsCache;
}

function drawSavedRefsBar() {
  const box = $("saved-refs");
  if (!box) return;
  const show = isRunpodComposer() && savedRefsLoaded && savedRefsCache.length > 0;
  box.hidden = !show;
  if (isRunpodComposer() && !savedRefsLoaded) {
    loadSavedRefs().then(() => { if (savedRefsLoaded) drawSavedRefsBar(); });
  }
  if (!show) {
    if (savedRefsLoaded && !savedRefsCache.length) savedRefsOpen = false;
    return;
  }
  if (!savedRefsLoaded) {
    loadSavedRefs().then(() => { if (savedRefsLoaded) drawSavedRefsBar(); });
  }
  const count = $("saved-refs-count");
  if (count) count.textContent = String(savedRefsCache.length);
  const toggle = $("saved-refs-toggle");
  if (toggle) {
    toggle.setAttribute("aria-expanded", savedRefsOpen ? "true" : "false");
    toggle.classList.toggle("is-open", savedRefsOpen);
    toggle.classList.toggle("has-selection", Boolean(selectedSavedRef));
  }
  const panel = $("saved-refs-panel");
  if (panel) panel.hidden = !savedRefsOpen;
  const list = $("saved-refs-list");
  if (!list) return;
  if (!savedRefsCache.length) {
    list.innerHTML = '<p class="saved-refs-empty">No saved refs yet. Paste or attach a photo, then click Save Ref.</p>';
    return;
  }
  list.innerHTML = savedRefsCache
    .map((ref) => {
      const active = selectedSavedRef && selectedSavedRef.id === ref.id ? " is-active" : "";
      return `<div class="saved-ref-chip${active}" role="button" tabindex="0" data-use-ref="${escapeHtml(ref.id)}" title="Use ref ${escapeHtml(ref.label)}">`
        + `<img src="${escapeHtml(ref.url)}" alt="" aria-hidden="true" loading="lazy" decoding="async">`
        + `<span class="saved-ref-name">${escapeHtml(ref.label)}</span></div>`
    })
    .join("");
}

function defaultRefLabel(file) {
  const stem = String((file && file.name) || "").replace(/\.[a-z0-9]+$/i, "").replace(/^(?:image|img|screenshot|photo|pasted?|clipboard)[\s_\-]*/i, "").replace(/_/g, " ").trim();
  if (stem && !/^[\d\s\-]*$/.test(stem)) return stem.slice(0, 32);
  return "";
}

async function saveRefFromPending(index) {
  const file = pendingFiles[index];
  if (!file || !isImageAttachment(file)) return;
  const suggestion = defaultRefLabel(file);
  const answer = window.prompt("Name this reference (e.g. greta, sophie, trump):", suggestion);
  if (answer === null) return;
  const body = new FormData();
  body.append("file", file, file.name || "reference.png");
  body.append("label", String(answer || "").trim());
  try {
    setStatus("Saving reference…");
    const response = await fetch("/api/refs", { method: "POST", credentials: "same-origin", body });
    const data = await response.json().catch(() => ({}));
    if (!response.ok || !data.ref) throw new Error((data && data.error) || `HTTP ${response.status}`);
    await loadSavedRefs(true);
    selectedSavedRef = data.ref;
    pendingFiles.splice(index, 1);
    drawPending();
    setStatus(`Saved ref "${data.ref.label}". Click it in Refs to reuse it anytime.`);
  } catch (error) {
    setStatus(`Could not save reference: ${error.message || error}`, true);
  }
}

function useSavedRef(id) {
  const ref = savedRefsCache.find((item) => item.id === id);
  if (!ref) return;
  selectedSavedRef = ref;
  drawPending();
  const box = $("message");
  if (box) box.focus();
}

function mediaRefsHtml() {
  if (!savedRefsLoaded) loadSavedRefs().then(() => { if (savedRefsLoaded && infoState.tab === "media") loadInfo().catch(() => {}); });
  const chips = savedRefsCache.length
    ? savedRefsCache.map((ref) => `<div class="saved-ref-chip" role="button" tabindex="0" data-media-pick-ref="${escapeHtml(ref.id)}" title="Use ref ${escapeHtml(ref.label)} in the composer">`
        + `<img src="${escapeHtml(ref.url)}" alt="" aria-hidden="true" loading="lazy" decoding="async">`
        + `<span class="saved-ref-name">${escapeHtml(ref.label)}</span>`
        + `<button type="button" class="saved-ref-del" data-media-del-ref="${escapeHtml(ref.id)}" aria-label="Delete saved ref ${escapeHtml(ref.label)}" title="Delete">×</button></div>`).join("")
    : '<p class="saved-refs-empty">No saved refs yet. Use Save as Ref on any image, or upload one.</p>';
  return `<div class="media-refs"><div class="media-refs-head"><p class="lib-label">References</p>`
    + `<button type="button" class="media-ref-upload" data-media-upload-ref="1">Upload Ref</button>`
    + `<input type="file" accept="image/png,image/jpeg,image/webp" data-media-upload-input hidden></div>`
    + `<div class="saved-refs-list media-refs-grid">${chips}</div></div>`;
}

async function ensureRunpodComposer() {
  if (!isRunpodComposer() && (state.agents || []).some((agent) => agent && agent.id === "runpod-expert")) {
    await selectAgent("runpod-expert");
  }
}

async function postSavedRef(fields, file) {
  let response;
  if (file) {
    const body = new FormData();
    body.append("file", file, file.name || "reference.png");
    body.append("label", fields.label || "");
    response = await fetch("/api/refs", { method: "POST", credentials: "same-origin", body });
  } else {
    response = await fetch("/api/refs", { method: "POST", credentials: "same-origin", headers: { "Content-Type": "application/json" }, body: JSON.stringify(fields) });
  }
  const data = await response.json().catch(() => ({}));
  if (!response.ok || !data.ref) throw new Error((data && data.error) || `HTTP ${response.status}`);
  await loadSavedRefs(true);
  return data.ref;
}

async function activateSavedRef(ref) {
  await ensureRunpodComposer();
  selectedSavedRef = ref;
  drawPending();
  setStatus(`Reference "${ref.label}" loaded. Write the scene and send.`);
  const box = $("message");
  if (box) box.focus();
}

async function mediaUseAsRef(button) {
  const url = button.dataset.refUrl || "";
  const name = button.dataset.refName || "reference.png";
  try {
    setStatus("Loading reference…");
    const response = await fetch(url, { credentials: "same-origin" });
    if (!response.ok) throw new Error(`HTTP ${response.status}`);
    const blob = await response.blob();
    const file = new File([blob], name, { type: blob.type || "image/png" });
    await ensureRunpodComposer();
    selectedSavedRef = null;
    addPending([file]);
    setStatus("Reference loaded in the composer. Write the scene and send (Save Ref keeps it for later).");
    const box = $("message");
    if (box) box.focus();
  } catch (error) {
    setStatus(`Could not load reference: ${error.message || error}`, true);
  }
}

async function mediaSaveAsRef(button) {
  const name = button.dataset.refName || "reference.png";
  const suggestion = defaultRefLabel({ name });
  const answer = window.prompt("Name this reference (e.g. greta, sophie, trump):", suggestion);
  if (answer === null) return;
  const label = String(answer || "").trim();
  const path = button.dataset.mediaSaveRef || "";
  const fields = button.dataset.refOutput === "1"
    ? { media: path, label }
    : { library_path: path, agent: button.dataset.refAgent || "runpod-expert", label };
  try {
    setStatus("Saving reference…");
    let ref;
    try {
      ref = await postSavedRef(fields);
    } catch (error) {
      const response = await fetch(button.dataset.refUrl || "", { credentials: "same-origin" });
      if (!response.ok) throw error;
      const blob = await response.blob();
      ref = await postSavedRef({ label }, new File([blob], name, { type: blob.type || "image/png" }));
    }
    savedRefsOpen = true;
    drawSavedRefsBar();
    if (infoState.tab === "media") loadInfo().catch(() => {});
    setStatus(`Saved ref "${ref.label}". Use it with "use ref ${ref.label}" or from Refs.`);
  } catch (error) {
    setStatus(`Could not save reference: ${error.message || error}`, true);
  }
}

document.addEventListener("click", async (event) => {
  const target = event.target;
  if (!target || !target.closest) return;
  const useBtn = target.closest("[data-media-use-ref]");
  if (useBtn) { event.preventDefault(); event.stopPropagation(); await mediaUseAsRef(useBtn); return; }
  const saveBtn = target.closest("[data-media-save-ref]");
  if (saveBtn) { event.preventDefault(); event.stopPropagation(); await mediaSaveAsRef(saveBtn); return; }
  const uploadBtn = target.closest("[data-media-upload-ref]");
  if (uploadBtn) {
    const input = uploadBtn.parentElement && uploadBtn.parentElement.querySelector("[data-media-upload-input]");
    if (input) input.click();
    return;
  }
  const delBtn = target.closest("[data-media-del-ref]");
  if (delBtn) {
    event.stopPropagation();
    const id = delBtn.dataset.mediaDelRef;
    const ref = savedRefsCache.find((item) => item.id === id);
    if (!window.confirm(`Delete saved ref "${ref ? ref.label : id}"?`)) return;
    try {
      await api(`/api/refs/${encodeURIComponent(id)}`, { method: "DELETE" });
      if (selectedSavedRef && selectedSavedRef.id === id) selectedSavedRef = null;
      await loadSavedRefs(true);
      drawPending();
      if (infoState.tab === "media") loadInfo().catch(() => {});
    } catch (error) {
      setStatus(`Could not delete reference: ${error.message || error}`, true);
    }
    return;
  }
  const pick = target.closest("[data-media-pick-ref]");
  if (pick) {
    const ref = savedRefsCache.find((item) => item.id === pick.dataset.mediaPickRef);
    if (ref) await activateSavedRef(ref);
  }
});

document.addEventListener("change", async (event) => {
  const input = event.target;
  if (!input || !input.matches || !input.matches("[data-media-upload-input]")) return;
  const file = input.files && input.files[0];
  input.value = "";
  if (!file) return;
  const answer = window.prompt("Name this reference (e.g. greta, sophie, trump):", defaultRefLabel(file));
  if (answer === null) return;
  try {
    const ref = await postSavedRef({ label: String(answer || "").trim() }, file);
    drawSavedRefsBar();
    if (infoState.tab === "media") loadInfo().catch(() => {});
    setStatus(`Saved ref "${ref.label}".`);
  } catch (error) {
    setStatus(`Could not save reference: ${error.message || error}`, true);
  }
});

function addPending(list) {
  const known = new Set(pendingFiles.map(fileKey));
  for (const file of list) {
    if (!file || !acceptFile(file)) continue;
    const key = fileKey(file);
    if (known.has(key)) continue;
    known.add(key);
    pendingFiles.push(file);
  }
  drawPending();
}

let statusHoldOwner = "";
{
  // Held status ("Stopped", "Failed: ...") belongs to the bot where it happened.
  let legacyHold = "";
  Object.defineProperty(globalThis, "statusHold", {
    configurable: true,
    get() { return state.current ? agentSlot(state.current).statusHold : legacyHold; },
    set(v) { if (state.current) agentSlot(state.current).statusHold = v || ""; else legacyHold = v || ""; },
  });
}
{
  // state.liveStep / state.synth / state.liveApproval always read & write the CURRENT bot's slot.
  let legacyStep = null, legacySynth = null, legacyApproval = null;
  Object.defineProperty(state, "liveStep", {
    configurable: true,
    get() { return state.current ? agentSlot(state.current).liveStep : legacyStep; },
    set(v) { if (state.current) agentSlot(state.current).liveStep = v || null; else legacyStep = v || null; },
  });
  Object.defineProperty(state, "synth", {
    configurable: true,
    get() { return state.current ? agentSlot(state.current).synth : legacySynth; },
    set(v) { if (state.current) agentSlot(state.current).synth = v || null; else legacySynth = v || null; },
  });
  Object.defineProperty(state, "liveApproval", {
    configurable: true,
    get() { return state.current ? agentSlot(state.current).liveApproval : legacyApproval; },
    set(v) { if (state.current) agentSlot(state.current).liveApproval = v || null; else legacyApproval = v || null; },
  });
}

function holdStatus(text, agentId) {
  const owner = agentId || statusHoldOwner || state.current;
  if (owner && owner !== state.current) {
    agentSlot(owner).statusHold = text;
    agentSlot(owner).liveStep = null;
    agentSlot(owner).liveApproval = null;
    return;
  }
  statusHold = text;
  state.liveStep = null;
  state.liveApproval = null;
  stopLiveStatus();
  setStatus(text, true, "end");
}

function releaseStatus() {
  statusHold = "";
}

let lastStatusArgs = ["", false, ""];
function refreshStatusIndicator() {
  const box = $("send-status");
  if (!box) return;
  const synthActiveNow = Boolean(synthInCurrentScope(state.synth) && state.synth.active);
  if (box.hidden && synthActiveNow) {
    box.hidden = false;
    const lbl = $("send-status-text");
    if (lbl && !lbl.textContent.trim()) lbl.textContent = "RunPod: generating…";
  }
  if (box.hidden) return;
  const dotsEl = box.querySelector(".dots");
  const gridEl = box.querySelector(".grid-loader--status");
  if (!dotsEl || !gridEl) return;
  const [text, failed, tone] = lastStatusArgs;
  const synthVisible = Boolean(state.synth && state.synth.active);
  const synthActive = Boolean(synthInCurrentScope(state.synth) && state.synth.active);
  const useGrid = (Boolean(text) && !failed && tone !== "end" && !box.classList.contains("is-error")) || synthActive;
  dotsEl.hidden = useGrid;
  gridEl.hidden = !useGrid;
}

/* Clean up raw run errors (e.g. Python urllib "HTTP Error 524: <none>") for display. */
function formatErrorText(raw) {
  let text = String(raw == null ? "" : raw);
  text = text.replace(/&lt;\s*none\s*&gt;/gi, "<none>");
  text = text.replace(/:\s*(?:<\s*none\s*>|none)\s*$/i, "");
  text = text.replace(/:\s*$/, "");
  const gatewayMessages = {
    524: "Request timed out (model took too long to respond; try a smaller batch)",
    504: "Gateway timeout",
    502: "Bad gateway (upstream unavailable)",
    503: "Service temporarily unavailable",
    500: "Internal server error",
    429: "Rate limit reached",
  };
  text = text.replace(/(^|Failed:\s*)HTTP Error (\d{3})\s*(?::\s*(.*))?$/i, (whole, lead, code, rest) => {
    const detail = String(rest || "").trim();
    const mapped = gatewayMessages[Number(code)];
    if (mapped && (!detail || /^<?\s*none\s*>?$/i.test(detail))) return lead + "HTTP " + code + " \u2014 " + mapped;
    if (!detail) return lead + "HTTP " + code;
    return lead + "HTTP " + code + ": " + detail;
  });
  return text;
}

function isFailureStatusText(text) {
  return /^\s*Failed:/i.test(String(text || ""));
}

function setStatus(text, failed, tone) {
  lastStatusArgs = [text, failed, tone];
  if (statusHold && tone !== "end") return;
  const box = $("send-status");
  if (!box) return;
  const synthActiveStatus = Boolean(synthInCurrentScope(state.synth) && state.synth.active);
  box.hidden = !text && !synthActiveStatus;
  if (!text && synthActiveStatus) text = "RunPod: generating…";
  box.classList.toggle("is-error", Boolean(failed) && tone !== "end");
  box.classList.toggle("is-end", tone === "end");
  box.classList.toggle("is-failed", tone === "end" && isFailureStatusText(text));
  const dotsEl = box.querySelector(".dots");
  const gridEl = box.querySelector(".grid-loader--status");
  if (dotsEl && gridEl) {
    const synthVisible = Boolean(state.synth && state.synth.active);
    const synthActive = Boolean(synthInCurrentScope(state.synth) && state.synth.active);
  const useGrid = (Boolean(text) && !failed && tone !== "end" && !box.classList.contains("is-error")) || synthActive;
    dotsEl.hidden = useGrid;
    gridEl.hidden = !useGrid;
  }
  box.classList.toggle("is-stall", tone === "stall");
  const label = $("send-status-text");
  if (label) label.textContent = (failed || tone === "end" ? formatErrorText(text) : text) || "";
  const retry = $("send-retry");
  if (retry) retry.hidden = !(failed && lastRetry);
  const fix = $("send-fix-now");
  if (fix) fix.hidden = !(failed && lastFix);
}

function choiceLabel(choice) {
  const labels = {
    once: "Allow once",
    session: "Allow for this session",
    always: "Always allow",
    deny: "Deny",
    approve: "Allow once",
  };
  const key = String(choice || "").toLowerCase();
  if (labels[key]) return labels[key];
  const words = key.replace(/[_-]+/g, " ").trim();
  return words ? words.charAt(0).toUpperCase() + words.slice(1) : "Choose";
}

function approvalLeft(approval) {
  const end = Number(approval.expires) || Date.now() + (Number(approval.timeout) || 300) * 1000;
  const seconds = Math.max(0, Math.round((end - Date.now()) / 1000));
  const minutes = Math.floor(seconds / 60);
  return `${minutes}:${String(seconds % 60).padStart(2, "0")}`;
}

function approvalChoices(approval) {
  const offered = new Set((approval.choices || []).map((item) => String(item).toLowerCase()));
  const choices = ["once"];
  if (offered.has("session")) choices.push("session");
  choices.push("always", "deny");
  return choices;
}

function approvalCardHtml(approval) {
  if (!approval) return "";
  const choices = approvalChoices(approval);
  const buttons = choices
    .map((choice) => {
      const primary = choice === "once" || choice === "approve" ? " is-primary" : "";
      return `<button type="button" class="${primary.trim()}" data-approval-choice="${escapeHtml(choice)}">${escapeHtml(choiceLabel(choice))}</button>`;
    })
    .join("");
  return `<aside class="approval-card" data-approval-run="${escapeHtml(approval.run_id || "")}"><p>${escapeHtml(approval.summary || "This action needs approval.")}</p><p class="hint" data-approval-left>Time left ${approvalLeft(approval)}</p><div class="approval-actions">${buttons}</div></aside>`;
}

let liveStatusTimer = 0;
function genericPhase(step) {
  return Boolean(step) && (step.phase === "thinking" || step.phase === "analyzing");
}

function acceptLiveStep(previous, incoming) {
  if (!incoming) return previous || null;
  if (!previous) return { ...incoming, shown_at: Date.now() / 1000 };
  if (incoming.tool_phase === "completed" || incoming.tool_phase === "failed") {
    return { ...previous, tool_phase: incoming.tool_phase, event_at: incoming.event_at || previous.event_at, model: incoming.model || previous.model };
  }
  const specific = previous.phase === "tool" || previous.phase === "notice" || previous.phase === "approval";
  if (genericPhase(incoming) && specific) return { ...previous, elapsed: incoming.elapsed ?? previous.elapsed };
  if (previous.phase === "notice" && incoming.phase === "notice" && Number(previous.started_at)) {
    const inc = Number(incoming.started_at) || Number(previous.started_at);
    incoming = { ...incoming, started_at: Math.min(Number(previous.started_at), inc) };
  }
  if (incoming.label === previous.label && incoming.phase === previous.phase) {
    return { ...previous, ...incoming, shown_at: previous.shown_at };
  }
  return { ...previous, ...incoming, shown_at: Date.now() / 1000 };
}

function liveStatusBelongsElsewhere() {
  const running = activeChats[state.current];
  return Boolean(running && !chatViewIsVisible(running));
}
function paintLiveStatus() {
  if (liveStatusBelongsElsewhere()) return;
  if (statusHold || !state.liveStep) return;
  const quiet = state.liveStep.event_at ? Date.now() / 1000 - Number(state.liveStep.event_at) : 0;
  if (state.liveStep.phase === "notice") {
    const limit = state.liveStep.finalNotice ? 12 : 60;
    if (quiet >= limit) {
      state.liveStep = null;
      setStatus("");
      if (!currentChat()) stopLiveStatus();
      drawAgents();
      return;
    }
  }
  const approval = Boolean(state.liveApproval) || state.liveStep.phase === "approval";
  const stalled = !approval && state.liveStep.phase === "tool" && quiet >= 45;
  setStatus(approval ? "Waiting for approval" : phaseLabel(state.liveStep), false, stalled ? "stall" : "");
  const chat = currentChat();
  if (!approval && quiet >= 600 && chat && !chat.timedOut) {
    chat.timedOut = true;
    holdStatus("Stopped — no progress for 10 min");
    chat.abort.abort();
  }
  const left = document.querySelector("[data-approval-left]");
  if (left && state.liveApproval) left.textContent = `Time left ${approvalLeft(state.liveApproval)}`;
}
function armLiveStatus() {
  if (liveStatusTimer) return;
  liveStatusTimer = window.setInterval(paintLiveStatus, 400);
}
function stopLiveStatus() {
  if (!liveStatusTimer) return;
  window.clearInterval(liveStatusTimer);
  liveStatusTimer = 0;
}

function toolStatusText(name) {
  const key = String(name || "").trim().toLowerCase();
  const labels = {
    runpod_status: "Checking RunPod status…",
    runpod_start: "Starting RunPod pod…",
    runpod_stop: "Stopping RunPod pod…",
    runpod_ssh_exec: "Running command on RunPod…",
    runpod_generate_image: "Generating image on RunPod…",
    runpod_generate_video: "Generating video on RunPod…",
    terminal: "Running command…",
    shell: "Running command…",
    execute_code: "Running command…",
    web_search: "Searching the web…",
    search: "Searching the web…",
    read_file: "Reading files…",
  };
  return labels[key] || "";
}

function phaseLabel(data) {
  const images = Number(data.images) || 0;
  const files = Number(data.files) || 0;
  const elapsed = Number(data.elapsed) || 0;
  const modelLabel = data.model ? shortLabelOf(data.model) : "";
  const tail = [modelLabel, elapsed ? `${elapsed}s` : ""].filter(Boolean).join(" · ");
  const extra = tail ? ` · ${tail}` : "";
  if (data.phase === "reading") {
    const count = images || files || 1;
    if (data.native_vision) {
      return `Sending ${count} ${count === 1 ? "image" : "images"} to the chat model…${extra}`;
    }
    return `Reading ${count} ${count === 1 ? "image" : "images"} with Gemini…${extra}`;
  }
  if (data.phase === "evaluating") {
    return `QA Judge is reviewing the reply…${extra}`;
  }
  if (data.phase === "correcting") {
    return `Applying QA feedback…${extra}`;
  }
  if (data.phase === "cancelled") {
    return `Stopped.`;
  }
  if ((data.phase === "notice" || data.label) && data.label && !/^(Thinking|Analyzing|Typing)\b/.test(data.label)) {
    const started = Number(data.started_at) || Number(data.event_at) || 0;
    const waited = started ? Math.max(0, Math.round(Date.now() / 1000 - started)) : 0;
    return waited ? `${data.label} · ${formatSynthElapsed(waited)}` : data.label;
  }
  const quiet = data.event_at ? Date.now() / 1000 - Number(data.event_at) : 0;
  if (data.phase === "tool" && (data.tool || data.detail) && quiet >= 45) {
    return `No progress for ${Math.round(quiet)}s — waiting on ${data.tool || data.detail}`;
  }
  if (data.phase === "approval") {
    return `Waiting for approval${data.tool ? ` · ${data.tool}` : ""}`;
  }
  if (data.phase === "tool" && (data.tool || data.detail)) {
    const name = data.tool || data.detail;
    const started = Number(data.started) || Number(data.event_at) || Date.now() / 1000;
    const elapsed = Math.max(0, Date.now() / 1000 - started);
    const shown = elapsed < 10 ? `${elapsed.toFixed(1)}s` : `${Math.round(elapsed)}s`;
    const mapped = toolStatusText(name);
    if (mapped) return `${mapped} · ${shown}`;
    const verb = String(name).startsWith("execute_") ? "Running" : "Calling";
    return `${verb} ${name} · ${shown}`;
  }
  const words = { thinking: "Thinking", analyzing: "Analyzing", typing: "Typing" };
  return `${words[data.phase] || "Thinking"}…${extra}`;
}

function uploadPending(files, onProgress, runId, agentId) {
  const uploadAgent = agentId || state.current;
  const body = new FormData();
  body.append("session", agentId ? `panel:${agentId}` : sessionKey());
  if (state.model) body.append("model", state.model);
  for (const file of files) body.append("file", file, file.name);
  const query = new URLSearchParams({ agent: uploadAgent });
  if (runId) query.set("run", runId);
  return new Promise((resolve, reject) => {
    const xhr = new XMLHttpRequest();
    xhr.open("POST", `/api/attachments?${query.toString()}`);
    xhr.withCredentials = true;
    xhr.timeout = 600000;
    xhr.upload.onprogress = (event) => {
      if (event.lengthComputable && event.total) onProgress(event.loaded / event.total);
    };
    xhr.onload = () => {
      let data = {};
      try { data = JSON.parse(xhr.responseText || "{}"); } catch (error) { data = {}; }
      if (xhr.status >= 200 && xhr.status < 300 && data.id) resolve(data);
      else reject(new Error(errorFromResponse(xhr.status, xhr.responseText || "", data)));
    };
    xhr.onerror = () => reject(new Error("Upload failed: connection lost (the panel may have restarted). Your files are still attached — try send again."));
    xhr.ontimeout = () => reject(new Error("Upload timed out after 10 minutes. Try a smaller zip or send again."));
    xhr.send(body);
  });
}

const COMPOSER_MIN_HEIGHT = 48;
const COMPOSER_MAX_HEIGHT = 224;

function growMessage() {
  const box = $("message");
  if (!box) return;
  box.style.height = "auto";
  const max = Math.min(COMPOSER_MAX_HEIGHT, Math.round(window.innerHeight * 0.32));
  const next = Math.min(box.scrollHeight, max);
  box.style.height = `${Math.max(next, COMPOSER_MIN_HEIGHT)}px`;
  box.style.overflowY = box.scrollHeight > max ? "auto" : "hidden";
}

function resetComposerField() {
  const box = $("message");
  if (!box) return;
  box.value = "";
  box.style.height = `${COMPOSER_MIN_HEIGHT}px`;
  box.style.overflowY = "hidden";
}

$("message").addEventListener("input", growMessage);
$("message").addEventListener("keydown", (event) => {
  if (event.key === "Enter" && !event.shiftKey) {
    event.preventDefault();
    $("composer").requestSubmit();
  }
});

// --- Per-bot chat rows: a running chat writes into its OWN bot's rows, never into whatever bot is on screen ---
function chatConv(chat) {
  return String((chat && chat.conversation) || "");
}
function chatViewIsVisible(chat) {
  return Boolean(chat && chat.agent) && chat.agent === state.current
    && chatConv(chat) === String(state.conversation || "");
}
function readChatRows(chat) {
  if (chatViewIsVisible(chat)) return chatHistory();
  const key = viewScopeKey(chat.agent, chatConv(chat));
  if (Array.isArray(scopeTranscripts[key])) return scopeTranscripts[key].slice();
  if (Array.isArray(state.transcriptCache[chat.agent])) return state.transcriptCache[chat.agent].slice();
  return [];
}
function writeChatRows(chat, rows, { preserveScroll = false } = {}) {
  const next = Array.isArray(rows) ? rows : [];
  if (!chat || !chat.agent) return;
  scopeTranscripts[viewScopeKey(chat.agent, chatConv(chat))] = next.slice();
  if (!chatConv(chat)) state.transcriptCache[chat.agent] = next.slice();
  if (chatViewIsVisible(chat)) {
    state.transcript = next;
    drawTranscript({ preserveScroll });
  }
}
function chatIsVisibleAgent(chat) {
  return Boolean(chat && chat.agent) && chat.agent === state.current;
}

async function sendComposerMessage(text, files, options = {}) {
  let trimmed = (text || "").trim();
  const armed = $("swarm-arm")?.getAttribute("aria-pressed") === "true";
  const councilOn = $("council-arm")?.getAttribute("aria-pressed") === "true";
  if (armed && trimmed && !trimmed.toLowerCase().startsWith("/swarm")) trimmed = `/swarm ${trimmed}`;
  if (councilOn && trimmed && !trimmed.toLowerCase().startsWith("/council")) trimmed = `/council ${trimmed}`;
  const attachments = (files || []).slice();
  const optionSavedRef = options && options.savedRef && options.savedRef.id ? options.savedRef : null;
  const savedRefForTurn = optionSavedRef || (isRunpodComposer() && selectedSavedRef && !attachments.some(isImageAttachment) ? selectedSavedRef : null);
  if ((!trimmed && !attachments.length && !savedRefForTurn) || $("send").disabled) return;
  if (armed && $("swarm-arm")) {
    $("swarm-arm").setAttribute("aria-pressed", "false");
    if ($("message")) $("message").placeholder = "Message";
  }
  const rosterPick = (armed || councilOn) ? rosterSelection() : null;
  const councilPick = councilOn ? { members: rosterPick.rows, judge: rosterPick.tail } : null;
  const swarmPick = armed ? { workers: rosterPick.rows, verifier: rosterPick.tail } : null;
  if (councilOn && $("council-arm")) {
    $("council-arm").setAttribute("aria-pressed", "false");
    const menu = $("council-menu");
    if (menu) menu.hidden = true;
  }
  const live = activeChats[state.current];
  if (live && !live.stopping && !chatViewIsVisible(live) && !(options && options.continuation)) {
    setStatus("Another chat of this bot is still generating. Wait for it to finish.", true);
    return;
  }
  const decision = HerdzIntake.classifyIntake({
    active: Boolean(live && !live.stopping),
    text: trimmed,
    files: savedRefForTurn ? attachments.concat([{ savedRef: savedRefForTurn.id }]) : attachments,
    swarm: Boolean(swarmPick) || Boolean(live && live.kind === "swarm"),
    council: Boolean(councilPick) || Boolean(live && live.kind === "council"),
    runKind: live ? live.kind : "chat",
  });
  if (decision.action === "steer" || decision.action === "queue") {
    await foldIntoLiveRun(live, trimmed, attachments, decision, savedRefForTurn);
    if (attachments.length) {
      pendingFiles.splice(0, pendingFiles.length, ...pendingFiles.filter((file) => !attachments.includes(file)));
      for (const file of attachments) attachUploading.delete(file);
      drawPending();
    }
    return;
  }
  releaseStatus();
  if (state.conversation && !isManagedConversation()) {
    stashVisibleTranscript();
    state.conversation = "";
    viewEpoch += 1;
    const cached = cachedScopeTranscript(state.current, "");
    state.transcript = Array.isArray(cached) ? cached.slice() : [];
    updateConvLabel(true);
    lastViewScopeKey = viewScopeKey();
    syncComposerScope();
  }
  const shown = [trimmed, attachments.length ? attachments.map((file) => file.name).join(", ") : ""].filter(Boolean).join("\n");
  const turnInputImages = userTurnInputImages(attachments, savedRefForTurn);
  const prior = chatHistory();
  const savedMessage = text;
  const savedFiles = attachments.slice();
  lastRetry = { message: savedMessage, files: savedFiles, savedRef: savedRefForTurn };
  for (const file of attachments) attachUploading.add(file);
  pendingFiles.splice(0, pendingFiles.length);
  if (savedRefForTurn) selectedSavedRef = null;
  drawPending();
  const progress = (crypto.randomUUID ? crypto.randomUUID() : `${Date.now()}`).replace(/-/g, "").slice(0, 32);
  const continuation = Boolean(options && options.continuation);
  state.transcript = prior.concat(
    continuation
      ? [{ role: "assistant", text: "", pending: true, run_id: progress }]
      : [
          { role: "user", text: shown, local: true, input_images: turnInputImages },
          { role: "assistant", text: "", pending: true, run_id: progress },
        ],
  );
  resetComposerField();
  drawTranscript();
  scrollTranscriptToEnd();
  setComposerBusy(true);
  clearSynthStopped(state.current);
  state.liveApproval = null;
  state.liveStep = { phase: "thinking", event_at: Date.now() / 1000, model: state.model };
  state.synth = null;
  if (!continuation) { startSynthForRequest(state.current, trimmed, attachments); }
  armLiveStatus();
  setStatus(attachments.length ? `Uploading ${attachments.length} ${attachments.length === 1 ? "file" : "files"}…` : "Thinking…");
  const abort = new AbortController();
  const startedAt = Date.now();
  const stop = { done: false };
  const chat = {
    agent: state.current,
    priorRows: null,
    progress,
    abort,
    startedAt,
    stopping: false,
    kind: swarmPick ? "swarm" : councilPick ? "council" : "chat",
    continuation: [],
    conversation: isManagedConversation() ? state.conversation : "",
    pendingSteer: [],
    steerChain: Promise.resolve(),
    endWatch: () => {
      stop.done = true;
    },
  };
  chat.priorRows = prior.slice();
  activeChats[state.current] = chat;
  syncTranscriptCache();
  drawAgents();
  infoState.runFocus = progress;
  startRunLogPolling(progress);
  let progressErrors = 0;
  const watch = (async () => {
    while (!stop.done) {
      await new Promise((resolve) => setTimeout(resolve, 400));
      if (stop.done) return;
      try {
        const data = await api(`/api/chat/progress?id=${encodeURIComponent(progress)}`);
        progressErrors = 0;
        if (stop.done) return;
        if (data.phase) {
          const slot = agentSlot(chat.agent);
          const previous = Number((slot.liveStep && slot.liveStep.event_at) || 0);
          const incoming = Number(data.event_at) || previous;
          slot.liveStep = acceptLiveStep(slot.liveStep, { ...data, event_at: incoming || Date.now() / 1000, model: chatModel });
          if (data.approval && data.approval.run_id) {
            slot.liveApproval = slot.liveApproval && slot.liveApproval.run_id === data.approval.run_id
              ? slot.liveApproval
              : { ...data.approval, expires: Date.now() + (Number(data.approval.timeout) || 300) * 1000 };
          }
          if (chatViewIsVisible(chat)) paintLiveStatus();
          if (data.partial) patchPendingText(mergeStreamText("", String(data.partial)), chat);
          if (Array.isArray(data.pending_steer) && data.pending_steer.length) chat.pendingSteer = data.pending_steer.slice();
        }
      } catch (error) {
        if (stop.done) return;
        progressErrors += 1;
        if (agentSlot(chat.agent).statusHold) continue;
        if (progressErrors < 6) continue;
        if (chatViewIsVisible(chat)) setStatus("Still working…");
      }
    }
  })();
  try {
    let staged = "";
    if (attachments.length) {
      const uploaded = await uploadPending(attachments, (ratio) => drawPending(ratio), progress, chat.agent);
      staged = uploaded.id;
      const images = Number(uploaded.images) || 0;
      if (chatViewIsVisible(chat)) setStatus(images ? `Preparing ${images} ${images === 1 ? "image" : "images"}…` : "Reading files…");
    }
    const chatModel = state.model;
    const data = await postChat(
      {
        agent: chat.agent,
        message: trimmed,
        session: `panel:${chat.agent}`,
        conversation: chatConv(chat),
        model: chatModel,
        staged,
        saved_ref: savedRefForTurn ? savedRefForTurn.id : "",
        progress,
        qa: Boolean(state.agentModels.qa_enabled),
        council: councilPick,
        swarm: swarmPick,
        stream: true,
      },
      {
        signal: abort.signal,
        onDelta: (text) => {
          patchPendingText(text, chat);
          const slot = agentSlot(chat.agent);
          if (!slot.liveApproval) {
            slot.liveStep = acceptLiveStep(slot.liveStep, { phase: "typing", label: "Typing", event_at: Date.now() / 1000, model: chatModel });
            if (chatViewIsVisible(chat)) paintLiveStatus();
          }
        },
        onStatus: (payload) => {
          const slot = agentSlot(chat.agent);
          slot.liveStep = acceptLiveStep(slot.liveStep, { ...payload, model: chatModel, event_at: payload.event_at || Date.now() / 1000 });
          if (chatViewIsVisible(chat)) paintLiveStatus();
        },
        onApproval: (payload) => {
          const slot = agentSlot(chat.agent);
          slot.liveApproval = { ...payload, expires: Date.now() + (Number(payload.timeout) || 300) * 1000 };
          slot.liveStep = { phase: "approval", tool: payload.tool || "", event_at: Date.now() / 1000, model: chatModel };
          if (chatViewIsVisible(chat)) drawTranscript({ preserveScroll: true });
          if (chatViewIsVisible(chat)) paintLiveStatus();
        },
        onSteer: (payload) => {
          const pending = payload && payload.pending_steer;
          if (Array.isArray(pending) && pending.length) chat.pendingSteer = pending.slice();
        },
      },
    );
    if (Array.isArray(data.pending_steer) && data.pending_steer.length) chat.pendingSteer = data.pending_steer.slice();
    stop.done = true;
    {
      const slot = agentSlot(chat.agent);
      slot.liveApproval = null;
      slot.liveStep = null;
      slot.statusHold = "";
      slot.synth = null;
    }
    if (chatViewIsVisible(chat)) {
      releaseStatus();
      setStatus("");
    }
    const runId = data.run_id || progress || "";
    const turnPatch = {
      shown,
      reply: data.reply,
      runId,
      export: data.export || null,
      model: data.model,
      served_model: data.served_model,
      served_provider: data.served_provider,
      cost: data.cost,
    };
    writeChatRows(chat, ensureTranscriptTurn(readChatRows(chat), turnPatch));
    if (chatViewIsVisible(chat)) scrollTranscriptToEnd();
    if (chatViewIsVisible(chat)) {
      drawQaArm();
      showModel(data.model || chatModel || state.model);
    }
    async function refreshTranscriptFromServer() {
      const reqEpoch = viewEpoch;
      let data2;
      try {
        const convQueryPart = chatConv(chat) ? "&session=" + encodeURIComponent(chatConv(chat)) : "";
        data2 = await api(`/api/transcript?agent=${encodeURIComponent(chat.agent)}&limit=120${convQueryPart}`);
      } catch (error) {
        return;
      }
      const serverRows = filterDeletedRowsFor(chat.agent, (data2 && data2.messages) || []);
      const localRows = readChatRows(chat);
      let rows = mergeTranscriptRows(serverRows, localRows);
      const row = runId ? rows.find((item) => item.role === "assistant" && item.run_id === runId) : null;
      if (!(row?.id && (row.text || "").trim())) rows = ensureTranscriptTurn(rows, turnPatch);
      rows = filterDeletedRowsFor(chat.agent, rows);
      writeChatRows(chat, rows);
      if (chatViewIsVisible(chat) && reqEpoch === viewEpoch) scrollTranscriptToEnd();
    }
    await refreshTranscriptFromServer();
    window.setTimeout(refreshTranscriptFromServer, 2500);
    if (
      state.current === "ui-reverse" &&
      !data.export &&
      userMessageWantsFileExport(shown) &&
      (staged || attachments.length)
    ) {
      pollTranscriptForStudyExport(data.message_id || "", turnPatch, 0);
    }
    bumpAgent(chat.agent);
    if (chat.agent === state.current) scheduleConvTitleRefresh();
    refreshUsageToday().catch(() => {});
    if (chatViewIsVisible(chat)) {
      lastRetry = null;
      lastFix = null;
    }
    refreshRunLogIfOpen();
  } catch (error) {
    if (error && error.name === "AbortError") {
      if (chat.timedOut) {
        const reason = HerdzIntake.finalRunStatus("", "timeout");
        holdStatus(reason, chat.agent);
        writeChatRows(chat, prior.concat([{ role: "user", text: shown, input_images: turnInputImages }, { role: "error", text: reason }]));
        return;
      }
      const recovered = await tryRecoverCompletedReply(shown, prior, chat);
      if (recovered) {
        if (chatViewIsVisible(chat)) {
          releaseStatus();
          setStatus("");
        } else {
          agentSlot(chat.agent).statusHold = "";
        }
      } else {
        holdStatus(chat.stopping ? "Stopped" : "Interrupted", chat.agent);
        if (chat.stopping) markSynthStopped(chat.agent);
        writeChatRows(chat, prior.concat([{ role: "user", text: shown, input_images: turnInputImages }]));
      }
      return;
    }
    const recovered = await tryRecoverCompletedReply(shown, prior, chat);
    if (recovered) {
      if (chatViewIsVisible(chat)) {
        releaseStatus();
        setStatus("");
        lastRetry = null;
        lastFix = null;
      } else {
        agentSlot(chat.agent).statusHold = "";
      }
      return;
    }
    if (chatViewIsVisible(chat)) {
      $("message").value = savedMessage;
      pendingFiles.splice(0, pendingFiles.length, ...savedFiles);
      if (savedRefForTurn && !selectedSavedRef) selectedSavedRef = savedRefForTurn;
      growMessage();
      drawPending();
    } else if (chatViewIsVisible(chat)) {
      const key = composerScopeOf(chat.agent, chatConv(chat));
      const prev = composerScopes[key] || { draft: "", files: [], ref: null };
      composerScopes[key] = { draft: prev.draft || savedMessage, files: prev.files && prev.files.length ? prev.files : savedFiles, ref: prev.ref || savedRefForTurn || null };
    }
    const reason = HerdzIntake.finalRunStatus(error.message || "the run failed", "failed");
    const suggestions =
      error.data && error.data.code === "model_unavailable" && Array.isArray(error.data.suggestions)
        ? error.data.suggestions
        : [];
    if (chatIsVisibleAgent(chat)) lastFix = { error: reason, hint: errorFixHint(reason), task: savedMessage, files: savedFiles };
    holdStatus(reason, chat.agent);
    writeChatRows(chat, prior.concat([{ role: "error", text: reason, modelSuggestions: suggestions }]));
    refreshRunLogIfOpen();
  } finally {
    stop.done = true;
    stopLiveStatus();
    if (chat.stopping) {
      const stoppedSlot = agentSlot(chat.agent);
      stoppedSlot.synth = null;
      stoppedSlot.batchTotal = 0;
      stoppedSynthAgents[chat.agent] = stoppedSynthAgents[chat.agent] || Date.now() / 1000;
    }
    if (agentSlot(state.current).liveStep || (state.synth && state.synth.active)) armLiveStatus();
    stopRunLogPolling();
    await watch;
    const follow = HerdzIntake.continuationText(chat.continuation.map((text) => ({ text, continuation: true })), [
      ...(dataPending(chat)),
    ]);
    delete activeChats[chat.agent];
    for (const file of savedFiles) attachUploading.delete(file);
    pruneAttachPreviews();
    drawAgents();
    if (!currentChat() || !chatViewIsVisible(activeChats[state.current] || chat)) syncConvBusy();
    if (chat.stopping && chatViewIsVisible(chat)) {
      syncConvBusy();
      drawTranscript({ preserveScroll: true });
    }
    if (chatViewIsVisible(chat)) {
      const statusBox = $("send-status");
      if (!statusHold && statusBox && !statusBox.classList.contains("is-error") && !statusBox.classList.contains("is-end")) setStatus("");
      drawTranscript();
    } else if (!agentSlot(chat.agent).statusHold) {
      const slot = agentSlot(chat.agent);
      if (slot.liveStep && slot.liveStep.phase !== "notice") slot.liveStep = null;
    }
    const queuedFiles = chat.continuationFiles || [];
    const queuedSavedRef = chat.continuationSavedRef || null;
    chat.continuationSavedRef = null;
    // Never continue a queued follow-up inside a different bot than the one that queued it.
    if ((follow || queuedFiles.length) && !chat.stopping && chatViewIsVisible(chat)) {
      await sendComposerMessage(follow, queuedFiles, { continuation: true, savedRef: queuedSavedRef });
    } else if ((follow || queuedFiles.length) && !chat.stopping && chatIsVisibleAgent(chat)) {
      // The user moved to another tab of this bot: keep the queued follow-up as that tab's draft.
      const key = composerScopeOf(chat.agent, chatConv(chat));
      const prev = composerScopes[key] || { draft: "", files: [], ref: null };
      composerScopes[key] = { draft: [prev.draft, follow].filter(Boolean).join("\n"), files: (prev.files || []).concat(queuedFiles), ref: prev.ref || queuedSavedRef || null };
    }
  }
}

function dataPending(chat) {
  const fromEvent = Array.isArray(chat.pendingSteer) ? chat.pendingSteer : [];
  return fromEvent;
}

async function foldIntoLiveRun(chat, text, files, decision, savedRef) {
  const row = {
    role: "user",
    text: files.length ? `${text}\n${files.map((file) => file.name).join(", ")}`.trim() : text,
    local: true,
    intake: decision.action === "steer" ? "steer" : "next",
    tag: decision.tag,
  };
  if (chatViewIsVisible(chat)) {
    state.transcript = chatHistory().concat([row]);
    resetComposerField();
    drawTranscript();
    scrollTranscriptToEnd();
  } else {
    writeChatRows(chat, readChatRows(chat).concat([row]));
  }
  if (decision.action === "queue") {
    chat.continuation.push(text);
    if (files.length) chat.continuationFiles = (chat.continuationFiles || []).concat(files);
    if (savedRef && savedRef.id && !chat.continuationSavedRef) chat.continuationSavedRef = savedRef;
    return;
  }
  const task = chat.steerChain.then(async () => {
    let response = { accepted: false, reason: "finished" };
    try {
      response = await api("/api/chat/steer", {
        method: "POST",
        body: JSON.stringify({ agent: chat.agent, progress: chat.progress, text }),
      });
    } catch (error) {
      response = { accepted: false, reason: "finished" };
    }
    const noted = HerdzIntake.noteSteerResult(row, response);
    row.intake = noted.intake;
    row.tag = noted.tag;
    if (noted.continuation) {
      chat.continuation.push(text);
      if (savedRef && savedRef.id && !chat.continuationSavedRef) chat.continuationSavedRef = savedRef;
    }
    if (chatViewIsVisible(chat)) drawTranscript({ preserveScroll: true });
    else writeChatRows(chat, readChatRows(chat));
  });
  chat.steerChain = task.then(() => {}, () => {});
  await task;
}


function drawQaArm() {
  const button = $("qa-arm");
  if (!button) return;
  const judgeId = state.agentModels.qa || "deepseek-flash";
  const name = shortLabelOf(judgeId);
  const on = Boolean(state.agentModels.qa_enabled);
  const phrase = on ? `QA Judge on · ${labelOf(judgeId)}` : "QA Judge off · open to choose judge";
  const full = on ? `QA Judge · ${name}` : "QA Judge";
  button.dataset.qaFull = full;
  button.textContent = button.dataset.qaShort === "1" ? "QA" : full;
  button.title = phrase;
  button.setAttribute("aria-label", phrase);
  button.setAttribute("aria-pressed", on ? "true" : "false");
  fitChrome();
  const toggle = $("qa-enabled-toggle");
  const label = $("qa-toggle-label");
  if (toggle) toggle.checked = on;
  if (label) label.textContent = on ? "On" : "Off";
}

function placeQaMenu() {
  placeAboveButton($("qa-menu"), $("qa-arm"));
}

function closeQaMenu() {
  const menu = $("qa-menu");
  if (menu) menu.hidden = true;
  $("qa-arm")?.setAttribute("aria-expanded", "false");
  const err = $("qa-menu-error");
  if (err) err.hidden = true;
}

async function openQaMenu() {
  const menu = $("qa-menu");
  if (!menu) return;
  if (!(state.catalog.tiers || []).length) {
    try {
      await loadCatalog();
    } catch (error) {
      /* tier list may stay empty if catalog failed */
    }
  }
  closeModelMenu();
  menu.hidden = false;
  $("qa-arm")?.setAttribute("aria-expanded", "true");
  drawQaTierPairs();
  placeQaMenu();
  drawQaArm();
  window.requestAnimationFrame(() => placeQaMenu());
}

function drawQaTierPairs() {
  const box = $("qa-tier-pairs");
  const tiers = state.catalog.tiers || [];
  if (!box) return;
  box.innerHTML = "";
  for (const tier of tiers) {
    const row = document.createElement("div");
    row.className = "tier-pair-row";
    const head = document.createElement("div");
    head.className = "tier-pair-provider";
    head.textContent = (tier.provider || "").toUpperCase();
    row.appendChild(head);
    const cols = document.createElement("div");
    cols.className = "tier-pair-cols";
    const addCol = (id, side, price, title, provider) => {
      if (!id) return;
      const col = document.createElement("button");
      col.type = "button";
      col.className = `tier-pair-cell tier-pair-${side}`;
      if (id === state.agentModels.qa) col.classList.add("is-selected");
      const priceText = price && price.length <= 14 ? price : priceSnippet(price || "");
      col.innerHTML = `<span class="tier-pair-name">${escapeHtml(title || shortLabelOf(id))}</span><span class="tier-pair-price">${escapeHtml(priceText)}</span>`;
      col.title = `${title || labelOf(id)} (${id})`;
      col.addEventListener("click", () => pickQaJudge(id, provider || providerOf(id)));
      cols.appendChild(col);
    };
    addCol(tier.economy, "economy", tier.economy_price, tier.economy_label, tier.economy_provider);
    addCol(tier.advanced, "advanced", tier.advanced_price, tier.advanced_label, tier.advanced_provider);
    row.appendChild(cols);
    if (cols.childNodes.length) box.appendChild(row);
  }
}

async function saveAgentQaModels(patch) {
  const principal = patch.principal ?? state.model ?? state.agentModels.principal ?? "deepseek-flash";
  const body = {
    agent: state.current,
    kind: "models",
    principal,
    qa: patch.qa ?? state.agentModels.qa ?? "deepseek-flash",
    qa_enabled: patch.qa_enabled ?? Boolean(state.agentModels.qa_enabled),
    qa_rounds: patch.qa_rounds ?? Number(state.agentModels.qa_rounds || 1),
  };
  const data = await api("/api/settings", { method: "POST", body: JSON.stringify(body) });
  if (data.models) state.agentModels = data.models;
  drawQaArm();
}

async function pickQaJudge(id, provider) {
  const err = $("qa-menu-error");
  if (err) err.hidden = true;
  state.agentModels = { ...state.agentModels, qa: id };
  try {
    await saveAgentQaModels({ qa: id, qa_enabled: true });
    state.agentModels.qa_enabled = true;
    drawQaArm();
    closeQaMenu();
  } catch (error) {
    if (err) {
      err.textContent = error.message || "Could not save judge model";
      err.hidden = false;
    }
  }
}

$("compact-arm")?.addEventListener("click", () => {
  compactActiveAgent().catch((error) => { $("info-error").textContent = error.message; });
});
$("usage-today")?.addEventListener("click", () => {
  const pop = $("usage-pop");
  if (!pop) return;
  pop.hidden = !pop.hidden;
  $("usage-today").setAttribute("aria-expanded", pop.hidden ? "false" : "true");
  if (!pop.hidden) refreshUsageToday().catch(() => {});
});
$("usage-pop")?.addEventListener("click", (event) => {
  if (event.target.closest("#usage-refresh")) refreshUsageToday().catch(() => {});
});
document.addEventListener("click", (event) => {
  const pop = $("usage-pop");
  if (!pop || pop.hidden) return;
  if (event.target.closest("#usage-today") || event.target.closest("#usage-pop")) return;
  pop.hidden = true;
  $("usage-today")?.setAttribute("aria-expanded", "false");
});
$("qa-arm").addEventListener("click", (event) => {
  event.stopPropagation();
  const menu = $("qa-menu");
  if (!menu.hidden) closeQaMenu();
  else openQaMenu().catch(() => {});
});

$("qa-enabled-toggle")?.addEventListener("change", async (event) => {
  event.stopPropagation();
  const enabled = $("qa-enabled-toggle").checked;
  try {
    await saveAgentQaModels({ qa_enabled: enabled });
  } catch (error) {
    drawQaArm();
    const err = $("qa-menu-error");
    if (err) {
      err.textContent = error.message || "Could not update QA setting";
      err.hidden = false;
    }
  }
});

$("qa-menu")?.addEventListener("click", (event) => event.stopPropagation());

function pulseSendArrow() {
  const send = $("send");
  if (!send || send.disabled) return;
  send.classList.add("is-pressed");
  window.setTimeout(() => send.classList.remove("is-pressed"), 200);
}

let rosterCatalog = null;
let rosterMode = "council";

function rosterKey() {
  return rosterMode === "swarm" ? "herdz-roster-swarm" : "herdz-roster-council";
}

function rosterChoices(kind) {
  const rows = kind === "agent" ? (rosterCatalog.agents || []) : (rosterCatalog.models || []);
  return rows.map((row) => {
    const value = kind === "agent" ? row.id : `${row.provider}:${row.id}`;
    const note = row.free ? " · free" : "";
    return `<option value="${escapeHtml(value)}">${escapeHtml((row.label || row.id) + note)}</option>`;
  }).join("");
}

function rosterPickFrom(kindSelect, choiceSelect) {
  const kind = kindSelect.value;
  const value = choiceSelect.value || "";
  if (kind === "agent") return { kind, id: value, label: value };
  const [provider, ...rest] = value.split(":");
  return { kind, provider, id: rest.join(":"), label: choiceSelect.selectedOptions[0] ? choiceSelect.selectedOptions[0].textContent : value };
}

function fillRosterChoice(select, kind, pick) {
  select.innerHTML = `<option value="">Choose</option>${rosterChoices(kind)}`;
  if (!pick) return;
  const value = kind === "agent" ? pick.id : `${pick.provider}:${pick.id}`;
  if ([...select.options].some((option) => option.value === value)) select.value = value;
}

function rosterRow(pick) {
  const kind = pick && pick.kind === "model" ? "model" : "agent";
  const row = document.createElement("div");
  row.className = "roster-row";
  row.innerHTML = `<select class="roster-kind"><option value="agent">Agent</option><option value="model">Model</option></select><select class="roster-choice"></select><button type="button" data-roster-remove>Remove</button>`;
  const kindSelect = row.querySelector(".roster-kind");
  const choice = row.querySelector(".roster-choice");
  kindSelect.value = kind;
  fillRosterChoice(choice, kind, pick);
  kindSelect.addEventListener("change", () => {
    fillRosterChoice(choice, kindSelect.value, null);
    rememberRoster();
  });
  choice.addEventListener("change", rememberRoster);
  return row;
}

function rememberRoster() {
  const pick = rosterSelection();
  localStorage.setItem(rosterKey(), JSON.stringify(pick));
}

function rosterSelection() {
  const rows = [...document.querySelectorAll("#roster-rows .roster-row")].map((row) => rosterPickFrom(row.querySelector(".roster-kind"), row.querySelector(".roster-choice"))).filter((row) => row.id);
  const tailHost = $("roster-tail");
  const tail = tailHost ? rosterPickFrom(tailHost.querySelector(".roster-kind"), tailHost.querySelector(".roster-choice")) : null;
  return { rows, tail };
}

function paintRoster(saved) {
  const host = $("roster-rows");
  const tail = $("roster-tail");
  if (!host || !tail || !rosterCatalog) return;
  host.innerHTML = "";
  const picks = (saved && saved.rows) || [];
  (picks.length ? picks : [null]).forEach((pick) => host.append(rosterRow(pick)));
  tail.innerHTML = `<select class="roster-kind"><option value="agent">Agent</option><option value="model">Model</option></select><select class="roster-choice"></select>`;
  const kindSelect = tail.querySelector(".roster-kind");
  const choice = tail.querySelector(".roster-choice");
  const tailPick = (saved && saved.tail) || { kind: "model", provider: "deepseek", id: "deepseek-flash" };
  kindSelect.value = tailPick.kind === "agent" ? "agent" : "model";
  fillRosterChoice(choice, kindSelect.value, tailPick);
  kindSelect.addEventListener("change", () => {
    fillRosterChoice(choice, kindSelect.value, null);
    rememberRoster();
  });
  choice.addEventListener("change", rememberRoster);
}

async function loadRoster() {
  if (!rosterCatalog) rosterCatalog = await api("/api/council/models");
  const caps = rosterCatalog.limits || { parallel: 3, kanban_processes: 2 };
  const hint = $("roster-hint");
  if (hint) hint.textContent = rosterMode === "swarm"
    ? `Each row is an agent or a bare model. ${caps.kanban_processes} agents and ${caps.parallel} models run at once. The rest wait.`
    : `Members answer separately. ${caps.kanban_processes} agents and ${caps.parallel} models run at once. The rest wait.`;
  const label = $("roster-tail-label");
  if (label) label.textContent = rosterMode === "swarm" ? "Verifier" : "Judge";
  let saved = null;
  try { saved = JSON.parse(localStorage.getItem(rosterKey()) || "null"); } catch (error) { saved = null; }
  if (!saved || !saved.rows) saved = (rosterCatalog.last && rosterCatalog.last[rosterMode]) || null;
  if (saved && saved.picks && !saved.rows) saved = { rows: saved.picks, tail: saved.tail };
  paintRoster(saved);
  const presets = $("roster-presets");
  if (presets) {
    presets.innerHTML = `<option value="">Current selection</option>` + (rosterCatalog.presets || []).map((row) => `<option value="${escapeHtml(row.name)}">${escapeHtml(row.name)}</option>`).join("");
  }
}

function councilSelection() {
  const pick = rosterSelection();
  return { members: pick.rows, judge: pick.tail };
}

function viewportFrame() {
  const view = window.visualViewport;
  const width = view ? view.width : window.innerWidth;
  const height = view ? view.height : window.innerHeight;
  return {
    top: view ? view.offsetTop : 0,
    left: view ? view.offsetLeft : 0,
    width,
    height,
    bottom: (view ? view.offsetTop : 0) + height,
    right: (view ? view.offsetLeft : 0) + width,
  };
}

function liftPopover(menu) {
  if (menu && menu.parentElement !== document.body) document.body.append(menu);
}

function placeAboveButton(menu, button) {
  if (!menu || !button || menu.hidden) return;
  liftPopover(menu);
  const frame = viewportFrame();
  const margin = 8;
  const rect = button.getBoundingClientRect();
  const sidebar = $("info-panel");
  const rightEdge = sidebar && !sidebar.hidden
    ? Math.min(sidebar.getBoundingClientRect().left - margin, frame.right - margin)
    : frame.right - margin;
  const width = Math.min(420, Math.max(240, rightEdge - frame.left - margin));
  let left = rect.left;
  if (left + width > rightEdge) left = rightEdge - width;
  left = Math.max(frame.left + margin, Math.min(left, frame.right - width - margin));
  const spaceAbove = Math.max(0, rect.top - frame.top - margin * 2);
  const cap = Math.max(0, Math.min(spaceAbove, frame.height - margin * 2));
  menu.style.position = "fixed";
  menu.style.right = "auto";
  menu.style.bottom = "auto";
  menu.style.margin = "0";
  menu.style.zIndex = "80";
  menu.style.overflow = "auto";
  menu.style.maxHeight = `${Math.floor(cap)}px`;
  menu.style.width = `${Math.round(width)}px`;
  menu.style.left = `${Math.round(left)}px`;
  const used = Math.min(menu.scrollHeight || cap, cap);
  let top = rect.top - margin - used;
  const minTop = frame.top + margin;
  if (top < minTop) top = minTop;
  if (top + used > rect.top - margin) top = Math.max(minTop, rect.top - margin - used);
  const maxTop = frame.bottom - margin - used;
  if (top > maxTop) top = Math.max(minTop, maxTop);
  menu.style.top = `${Math.round(top)}px`;
}

function placeRosterMenu() {
  const menu = $("council-menu");
  const button = rosterMode === "swarm" ? $("swarm-arm") : $("council-arm");
  placeAboveButton(menu, button);
}

async function openRoster(mode) {
  rosterMode = mode;
  const menu = $("council-menu");
  const council = $("council-arm");
  const swarm = $("swarm-arm");
  if (council) council.setAttribute("aria-pressed", mode === "council" ? "true" : "false");
  if (swarm) swarm.setAttribute("aria-pressed", mode === "swarm" ? "true" : "false");
  if (menu) menu.hidden = false;
  if ($("message")) $("message").placeholder = mode === "swarm" ? "Swarm goal" : "Council prompt";
  try { await loadRoster(); } catch (error) { if ($("info-error")) $("info-error").textContent = error.message; }
  placeRosterMenu();
  $("message")?.focus();
}
$("council-arm")?.addEventListener("click", async () => {
  const on = $("council-arm").getAttribute("aria-pressed") !== "true";
  if (!on) {
    $("council-arm").setAttribute("aria-pressed", "false");
    const menu = $("council-menu");
    if (menu) menu.hidden = true;
    if ($("message")) $("message").placeholder = "Message";
    return;
  }
  await openRoster("council");
});
$("roster-add")?.addEventListener("click", () => {
  const host = $("roster-rows");
  if (host) host.append(rosterRow(null));
  rememberRoster();
  placeRosterMenu();
});
$("roster-rows")?.addEventListener("click", (event) => {
  const button = event.target.closest("[data-roster-remove]");
  if (!button) return;
  button.closest(".roster-row")?.remove();
  rememberRoster();
  placeRosterMenu();
});
$("roster-save")?.addEventListener("click", async () => {
  const name = window.prompt("Preset name");
  if (!name) return;
  const pick = rosterSelection();
  try {
    await api("/api/council/presets", { method: "POST", body: JSON.stringify({ name, members: pick.rows, judge: pick.tail }) });
    rosterCatalog = null;
    await loadRoster();
  } catch (error) {
    if ($("info-error")) $("info-error").textContent = error.message;
  }
});
$("roster-presets")?.addEventListener("change", () => {
  const name = $("roster-presets").value;
  const preset = ((rosterCatalog && rosterCatalog.presets) || []).find((row) => row.name === name);
  if (!preset) return;
  paintRoster({ rows: preset.members || [], tail: preset.judge });
  rememberRoster();
});
$("access-arm")?.addEventListener("click", (event) => {
  event.stopPropagation();
  if (state.current === "captain-first-mate") return;
  const menu = $("access-menu");
  if (!menu) return;
  const open = menu.hidden;
  menu.hidden = !open;
  $("access-arm").setAttribute("aria-expanded", open ? "true" : "false");
  if (open) placeAboveButton(menu, $("access-arm"));
});
$("access-menu")?.addEventListener("click", (event) => event.stopPropagation());
$("access-menu")?.addEventListener("click", async (event) => {
  const choice = event.target.closest("[data-access-mode]");
  if (!choice) return;
  const mode = choice.dataset.accessMode;
  const confirm = $("access-confirm") ? $("access-confirm").checked : true;
  try {
    await saveAccess(mode, confirm);
    closeAccessMenu();
  } catch (error) {
    setStatus(error.message, true);
  }
});
$("access-confirm")?.addEventListener("change", async () => {
  const mode = state.access && state.access.mode === "full" ? "full" : "supervised";
  try {
    await saveAccess(mode, $("access-confirm").checked);
  } catch (error) {
    setStatus(error.message, true);
  }
});
$("swarm-arm")?.addEventListener("click", async () => {
  const on = $("swarm-arm").getAttribute("aria-pressed") !== "true";
  if (!on) {
    $("swarm-arm").setAttribute("aria-pressed", "false");
    const menu = $("council-menu");
    if (menu) menu.hidden = true;
    if ($("message")) $("message").placeholder = "Message";
    return;
  }
  await openRoster("swarm");
});
$("composer").addEventListener("submit", async (event) => {
  event.preventDefault();
  pulseSendArrow();
  if (micTranscribing) return;
  if (micRecorder && micRecorder.state === "recording") {
    micSendAfterStop = true;
    micTranscribing = true;
    stopMic();
    return;
  }
  await sendComposerMessage($("message").value, pendingFiles.slice());
});

$("send-retry").addEventListener("click", async () => {
  if (!lastRetry || $("send").disabled) return;
  $("message").value = lastRetry.message || "";
  pendingFiles.splice(0, pendingFiles.length, ...(lastRetry.files || []));
  if (lastRetry.savedRef && lastRetry.savedRef.id) selectedSavedRef = lastRetry.savedRef;
  growMessage();
  drawPending();
  await sendComposerMessage($("message").value, pendingFiles.slice());
});

async function runFixNow() {
  if (!lastFix || $("send").disabled) return;
  const prompt = [
    "The previous panel turn failed. Recover automatically if you can.",
    `Error (redacted): ${lastFix.error}`,
    `Likely cause: ${lastFix.hint}`,
    `Original user request: ${(lastFix.task || "").trim() || "(see conversation)"}`,
    "Do not ask the operator to re-upload files that are already on disk unless they are missing. Continue the task.",
  ].join("\n\n");
  $("message").value = prompt;
  growMessage();
  pendingFiles.splice(0, pendingFiles.length);
  drawPending();
  await sendComposerMessage(prompt, []);
}

$("transcript").addEventListener("scroll", () => {
  maybeLoadOlderTranscript();
}, { passive: true });

$("transcript").addEventListener("click", async (event) => {
  const reply = event.target.closest("[data-reply-choice]");
  if (reply) {
    await sendComposerMessage(reply.dataset.replyChoice || "", []);
    return;
  }
  const opener = event.target.closest(".gen-open");
  if (opener) {
    event.preventDefault();
    openLightbox(opener.dataset.full || "", opener.dataset.alt || "");
    return;
  }
  const summary = event.target.closest(".swarm-summary");
  if (summary) {
    const block = summary.closest(".swarm-block");
    const thread = block && block.querySelector(".swarm-thread");
    if (thread) {
      const collapsed = !thread.hidden;
      thread.hidden = collapsed;
      block.dataset.collapsed = collapsed ? "1" : "";
      summary.setAttribute("aria-expanded", collapsed ? "false" : "true");
    }
    return;
  }
  const member = event.target.closest(".council-member");
  if (member) {
    const log = member.nextElementSibling;
    if (log && log.classList.contains("swarm-log")) {
      log.hidden = !log.hidden;
      member.setAttribute("aria-expanded", log.hidden ? "false" : "true");
      const block = member.closest(".council-block");
      if (block) {
        const open = [...block.querySelectorAll(".council-member[aria-expanded='true']")].map((node) => node.dataset.member || "");
        block.dataset.expanded = open.filter(Boolean).join(",");
      }
    }
    return;
  }
  const worker = event.target.closest(".swarm-worker");
  if (worker) {
    const log = worker.nextElementSibling;
    if (log && log.classList.contains("swarm-log")) {
      log.hidden = !log.hidden;
      worker.setAttribute("aria-expanded", log.hidden ? "false" : "true");
      const block = worker.closest(".swarm-block");
      if (block) {
        const open = [...block.querySelectorAll(".swarm-worker[aria-expanded='true']")].map((node) => node.dataset.worker || "");
        block.dataset.expanded = open.filter(Boolean).join(",");
      }
    }
    return;
  }
  const approvalChoice = event.target.closest("[data-approval-choice]");
  if (approvalChoice) {
    const card = approvalChoice.closest(".approval-card");
    const runId = (card && card.dataset.approvalRun) || (state.liveApproval && state.liveApproval.run_id) || "";
    approvalChoice.disabled = true;
    try {
      await api("/api/chat/approval", {
        method: "POST",
        body: JSON.stringify({ run_id: runId, choice: approvalChoice.dataset.approvalChoice, agent: state.current }),
      });
      if (card) card.querySelectorAll("button").forEach((button) => { button.disabled = true; });
    } catch (error) {
      approvalChoice.disabled = false;
      const hint = card && card.querySelector("[data-approval-left]");
      if (hint) hint.textContent = error.message;
    }
    return;
  }
  const connect = event.target.closest("[data-inline-connect]");
  if (connect) {
    const card = connect.closest(".connect-card");
    const status = card ? card.querySelector(".connect-card-status") : null;
    connect.disabled = true;
    try {
      await startAgentConnect(connect.dataset.inlineConnect || "gmail");
      if (status) status.textContent = "Saved for this agent. Restart the Hermes gateway if the tool list just changed.";
    } catch (error) {
      if (status) status.textContent = error.message;
      connect.disabled = false;
    }
    return;
  }
  const more = event.target.closest("[data-expand-user]");
  if (more) {
    state.expandedUser.add(more.dataset.expandUser || "");
    drawTranscript();
    return;
  }
  const clientExport = event.target.closest("[data-client-export]");
  if (clientExport) {
  const id = clientExport.dataset.clientExport || "";
    const item = chatHistory().find((row) => id && String(row.id) === id) || [...chatHistory()].reverse().find((row) => row.role === "assistant");
    const priorUser = (() => {
      const idx = chatHistory().findIndex((row) => id && String(row.id) === id);
      if (idx > 0 && chatHistory()[idx - 1]?.role === "user") return chatHistory()[idx - 1];
      return [...chatHistory()].reverse().find((row) => row.role === "user") || null;
    })();
    const exp = item ? inferClientExport(item, priorUser) : null;
    if (exp?.clientBody) downloadClientExport(exp);
    return;
  }
  const deleteButton = event.target.closest("[data-delete-message]");
  if (deleteButton) {
    event.preventDefault();
    const messageId = deleteButton.dataset.deleteMessage || "";
    const item =
      chatHistory().find((row) => messageId && String(row.id) === messageId) ||
      chatHistory().find((row) => row.id && String(row.id) === messageId);
    if (item) await deleteTranscriptMessage(messageId, item);
    return;
  }
  const copyButton = event.target.closest("[data-copy-assistant]");
  if (copyButton) {
    event.preventDefault();
    await copyAssistantMessage(copyButton.dataset.copyAssistant || "", copyButton);
    return;
  }
  const logButton = event.target.closest(".turn-meta-log");
  if (logButton) {
    event.preventDefault();
    await openRunLog(logButton.dataset.runLog || "", logButton.dataset.messageId || "", logButton);
    return;
  }
  const genRetry = event.target.closest("[data-gen-retry]");
  if (genRetry) {
    if ($("send").disabled) return;
    const task = userRequestBefore(Number(genRetry.dataset.genRetry));
    if (!task) return;
    lastRetry = { message: task, files: [] };
    $("message").value = task;
    pendingFiles.splice(0, pendingFiles.length);
    growMessage();
    drawPending();
    await sendComposerMessage(task, []);
    return;
  }
  const genFix = event.target.closest("[data-gen-fix]");
  if (genFix) {
    if ($("send").disabled) return;
    const idx = Number(genFix.dataset.genFix);
    const task = userRequestBefore(idx);
    const failure = String((chatHistory()[idx] || {}).text || "").slice(0, 1500);
    lastFix = { error: failure, hint: "A RunPod generation step failed; see the telemetry in the failure message.", task };
    await runFixNow();
    return;
  }
  if (event.target.closest("[data-fix-now]")) {
    await runFixNow();
    return;
  }
  const pickModel = event.target.closest("[data-use-model]");
  if (pickModel) {
    event.preventDefault();
    await setModel(pickModel.dataset.useModel, pickModel.dataset.useProvider || "");
    setStatus(`Active model set to ${shortLabelOf(pickModel.dataset.useModel)}. Press Retry to send again.`);
    return;
  }
  const button = event.target.closest("[data-retry]");
  if (!button || !lastRetry || $("send").disabled) return;
  $("message").value = lastRetry.message || "";
  pendingFiles.splice(0, pendingFiles.length, ...(lastRetry.files || []));
  if (lastRetry.savedRef && lastRetry.savedRef.id) selectedSavedRef = lastRetry.savedRef;
  growMessage();
  drawPending();
  await sendComposerMessage($("message").value, pendingFiles.slice());
});

$("send-fix-now").addEventListener("click", () => runFixNow());

$("attach-button").addEventListener("click", () => $("attach").click());
$("attach").addEventListener("change", () => {
  addPending([...$("attach").files]);
  $("attach").value = "";
});
$("attach-list").addEventListener("click", (event) => {
  const saveRef = event.target.closest("button[data-save-ref]");
  if (saveRef) {
    saveRefFromPending(Number(saveRef.dataset.saveRef));
    return;
  }
  if (event.target.closest("button[data-remove-saved-ref]")) {
    selectedSavedRef = null;
    drawPending();
    return;
  }
  const button = event.target.closest("button[data-remove]");
  if (!button) return;
  pendingFiles.splice(Number(button.dataset.remove), 1);
  drawPending();
});
{
  const refsToggle = $("saved-refs-toggle");
  if (refsToggle) refsToggle.addEventListener("click", () => {
    savedRefsOpen = !savedRefsOpen;
    if (savedRefsOpen) loadSavedRefs(true).then(drawSavedRefsBar);
    drawSavedRefsBar();
  });
  const refsList = $("saved-refs-list");
  if (refsList) {
    refsList.addEventListener("click", async (event) => {
      const del = event.target.closest("button[data-del-ref]");
      if (del) {
        event.stopPropagation();
        const id = del.dataset.delRef;
        const ref = savedRefsCache.find((item) => item.id === id);
        if (!window.confirm(`Delete saved ref "${ref ? ref.label : id}"?`)) return;
        try {
          await api(`/api/refs/${encodeURIComponent(id)}`, { method: "DELETE" });
          if (selectedSavedRef && selectedSavedRef.id === id) selectedSavedRef = null;
          await loadSavedRefs(true);
          drawPending();
        } catch (error) {
          setStatus(`Could not delete reference: ${error.message || error}`, true);
        }
        return;
      }
      const chip = event.target.closest("[data-use-ref]");
      if (chip) useSavedRef(chip.dataset.useRef);
    });
    refsList.addEventListener("keydown", (event) => {
      if (event.key !== "Enter" && event.key !== " ") return;
      const chip = event.target.closest("[data-use-ref]");
      if (!chip || event.target.closest("button")) return;
      event.preventDefault();
      useSavedRef(chip.dataset.useRef);
    });
  }
}
$("message").addEventListener("paste", (event) => {
  const files = [...(event.clipboardData ? event.clipboardData.files : [])];
  if (!files.length) return;
  addPending(files);
});
for (const target of [$("composer"), $("transcript")]) {
  target.addEventListener("dragover", (event) => {
    event.preventDefault();
    target.classList.add("is-dropping");
  });
  target.addEventListener("dragleave", () => target.classList.remove("is-dropping"));
  target.addEventListener("drop", (event) => {
    event.preventDefault();
    target.classList.remove("is-dropping");
    addPending([...(event.dataTransfer ? event.dataTransfer.files : [])]);
  });
}
document.addEventListener("dragover", (event) => event.preventDefault());
document.addEventListener("drop", (event) => event.preventDefault());

$("model-query").addEventListener("input", () => drawModelResults($("model-query").value));
$("pin-favorite").addEventListener("click", async () => {
  const current = (state.catalog.favorites || []).map((item) => item.id).filter((id) => id !== state.model);
  const chosen = [state.model, ...current].slice(0, 6);
  try {
    await api("/api/models/favorites", { method: "POST", body: JSON.stringify({ favorites: chosen }) });
    await loadCatalog();
  } catch (error) {
    $("model-pill").title = error.message;
  }
});
$("provider-key").addEventListener("submit", async (event) => {
  event.preventDefault();
  const provider = $("provider-name").value;
  const key = $("provider-secret").value;
  try {
    const data = await api("/api/connections/provider-key", { method: "POST", body: JSON.stringify({ provider, key }) });
    $("provider-status").dataset.saved = "1";
    $("provider-status").textContent = data.status || "Key saved";
    $("connection-error").textContent = "";
    await loadCatalog();
  } catch (error) {
    $("connection-error").textContent = error.message;
  } finally {
    $("provider-secret").value = "";
  }
});
$("new-agent").addEventListener("click", () => {
  $("add-menu").hidden = true;
  state.creating = true;
  fillEditor();
  showTab("geral");
  $("editor-drawer").hidden = false;
});
document.querySelector(".tabs").addEventListener("click", (event) => {
  const tab = event.target.closest(".tab");
  if (!tab) return;
  showTab(tab.dataset.tab);
  if (tab.dataset.tab === "conexoes" || tab.dataset.tab === "ferramentas" || tab.dataset.tab === "memoria") loadAgentSettings();
});
$("close-editor").addEventListener("click", () => { $("editor-drawer").hidden = true; });
$("editor").addEventListener("submit", async (event) => {
  event.preventDefault();
  const payload = {
    name: $("field-name").value,
    description: $("field-desc").value,
    instructions: $("field-soul").value,
  };
  try {
    const data = state.creating
      ? await api("/api/agents", { method: "POST", body: JSON.stringify(payload) })
      : await api(`/api/agents/${state.current}`, { method: "PATCH", body: JSON.stringify(payload) });
    if ($("memory-enabled") && !state.creating) {
      await api("/api/settings", { method: "POST", body: JSON.stringify({ agent: data.agent.id, kind: "memory", enabled: $("memory-enabled").checked }) });
    }
    const index = state.agents.findIndex((agent) => agent.id === data.agent.id);
    if (index >= 0) state.agents[index] = data.agent;
    else state.agents.push(data.agent);
    state.creating = false;
    await selectAgent(data.agent.id);
    $("editor-drawer").hidden = true;
    $("form-error").textContent = "";
  } catch (error) {
    $("form-error").textContent = error.message;
  }
});
async function archiveAgent(id) {
  await api(`/api/agents/${id}/archive`, { method: "POST", body: "{}" });
  state.agents = state.agents.filter((agent) => agent.id !== id);
  $("editor-drawer").hidden = true;
  if (state.current === id) await selectAgent("general");
  else drawAgents();
}
$("archive").addEventListener("click", () => archiveAgent(state.current).catch((error) => { $("form-error").textContent = error.message; }));
$("delete-agent").addEventListener("click", () => { $("delete-confirm").hidden = false; $("delete-name").focus(); });
$("delete-go").addEventListener("click", async () => {
  try {
    await api(`/api/agents/${state.current}/delete`, { method: "POST", body: JSON.stringify({ confirm: $("delete-name").value }) });
    state.agents = state.agents.filter((agent) => agent.id !== state.current);
    $("editor-drawer").hidden = true;
    await selectAgent("general");
  } catch (error) {
    $("form-error").textContent = error.message;
  }
});
$("regen").addEventListener("click", async () => {
  if (state.creating) return;
  const data = await api(`/api/agents/${state.current}/avatar`, { method: "POST", body: "{}" });
  const index = state.agents.findIndex((agent) => agent.id === data.agent.id);
  if (index >= 0) state.agents[index] = data.agent;
  drawAgents();
  fillEditor();
});
function chatModelOptions() {
  const rows = (state.agentModels.available || []).length
    ? state.agentModels.available
    : (state.catalog.chat_models || state.catalog.models || []).filter((item) => item.kind !== "media");
  return rows;
}

function fillAgentModelSelects(principalSelect, qaSelect, saved) {
  const rows = chatModelOptions();
  const vision = rows.filter((item) => item.vision);
  const qaRows = vision.length ? vision : rows;
  const principal = (saved && saved.principal) || state.model || state.agentModels.principal || "deepseek-flash";
  const qa = (saved && saved.qa) || state.agentModels.qa || "deepseek-flash";
  const options = (pool, selected) => pool.map((item) => `<option value="${escapeHtml(item.id)}" ${item.id === selected ? "selected" : ""}>${escapeHtml(item.label || item.id)}</option>`).join("");
  if (principalSelect) principalSelect.innerHTML = options(rows, principal) || `<option value="${escapeHtml(principal)}">${escapeHtml(labelOf(principal))}</option>`;
  if (qaSelect) qaSelect.innerHTML = options(qaRows, qa) || `<option value="${escapeHtml(qa)}">${escapeHtml(labelOf(qa))}</option>`;
}

function renderConfig(data) {
  const skills = (data.skills || []).map((item) => {
    const status = item.status || (item.enabled ? "enabled" : "disabled");
    const note = item.error || item.note || item.description || status;
    return `<li>${escapeHtml(item.name)} <span class="skill-status">${escapeHtml(status)}</span> ${item.enabled ? "" : ""}<small>${escapeHtml(note)}</small> <button type="button" data-skill="${escapeHtml(item.name)}" data-enabled="${item.enabled ? "0" : "1"}">${item.enabled ? "Disable" : "Enable"}</button></li>`;
  }).join("") || "<li>No skills installed</li>";
  const mcp = (data.mcp || []).map((item) => `<li>${escapeHtml(item.name)} ${escapeHtml(item.url)} <button type="button" data-mcp="${escapeHtml(item.name)}">Remove</button></li>`).join("") || "<li>No MCP servers</li>";
  const enabled = ((data.toolsets && data.toolsets.enabled) || []).map((name) => `<li>${escapeHtml(name)} <button type="button" data-tool="${escapeHtml(name)}" data-enabled="0">Disable</button></li>`).join("");
  const disabled = ((data.toolsets && data.toolsets.disabled) || []).map((name) => `<li>${escapeHtml(name)} <button type="button" data-tool="${escapeHtml(name)}" data-enabled="1">Enable</button></li>`).join("");
  if ($("cfg-agent")) $("cfg-agent").textContent = data.agent || state.current;
  $("cfg-skills").innerHTML = skills;
  if (data.models) state.agentModels = data.models;
  fillAgentModelSelects($("cfg-principal"), $("cfg-qa"), data.models);
  if ($("cfg-qa-enabled") && data.models) $("cfg-qa-enabled").checked = Boolean(data.models.qa_enabled);
  if ($("cfg-qa-rounds") && data.models) $("cfg-qa-rounds").value = String(data.models.qa_rounds || 1);
  drawQaArm();
  $("cfg-mcp").innerHTML = mcp;
  $("cfg-tools").innerHTML = enabled + disabled || "<li>No toolsets available</li>";
  $("cfg-memory").checked = Boolean(data.memory_enabled);
  $("cfg-cron").textContent = data.cron === "ligado" ? "Cron is enabled." : "Cron is disabled.";
  $("cfg-cron").dataset.enabled = data.cron === "ligado" ? "1" : "0";
}

function usageOverviewHtml(data) {
  const overview = (data && data.overview) || {};
  const rows = ["today", "last_7_days", "last_30_days"].map((key) => {
    const block = overview[key] || {};
    return `<div class="usage-window"><h4>${escapeHtml(key.replace(/_/g, " "))}</h4>
      <p class="usage-total">$${Number(block.total_usd || 0).toFixed(4)}</p>
      <p class="hint">By provider: ${escapeHtml(Object.entries(block.by_provider || {}).map(([k, v]) => `${k} $${v}`).join(" · ") || "—")}</p></div>`;
  }).join("");
  const cap = Number(data.daily_media_cap_usd || 2);
  const spent = Number(data.media_spend_today_usd || 0);
  return `<section class="connection usage-panel"><h3>Usage</h3><div class="usage-grid">${rows}</div>
    <p class="hint">Media spend today: $${spent.toFixed(4)} / cap $${cap.toFixed(2)}
    <label>Daily media cap (USD) <input id="usage-media-cap" type="number" min="0" step="0.5" value="${cap}"></label>
    <button type="button" id="usage-save-cap">Save cap</button>
    <a href="/api/usage/export.csv" target="_blank" rel="noopener">Export telemetry CSV</a></p></section>`;
}

function formatTokens(count) {
  const value = Number(count) || 0;
  if (value >= 1000) return `${(value / 1000).toFixed(1).replace(/\.0$/, "")}k`;
  return String(value);
}

function formatUsd(value) {
  const amount = Number(value) || 0;
  return `$${amount.toFixed(3)}`;
}

async function refreshUsageToday() {
  const pill = $("usage-today");
  if (!pill) return;
  const data = await api("/api/usage/today");
  // Cumulative across every model and day for this agent, so switching models never resets it.
  // Per-model detail stays in the usage logs.
  let tokens = Number(data.tokens) || 0;
  let usd = Number(data.usd) || 0;
  const usageAgent = state.current || "";
  try {
    const log = await api(`/api/usage?section=telemetry&limit=2000${usageAgent ? `&agent=${encodeURIComponent(usageAgent)}` : ""}`);
    const rows = (log && log.telemetry) || [];
    if (rows.length) {
      tokens = 0;
      usd = 0;
      for (const row of rows) {
        if (usageAgent && row.agent && row.agent !== usageAgent) continue;
        tokens += (Number(row.prompt_tokens) || 0) + (Number(row.completion_tokens) || 0);
        usd += Number(row.cost_usd) || 0;
      }
    }
  } catch (error) {
    /* fall back to today's total */
  }
  pill.title = usageAgent ? "Tokens and cost for this agent, all models combined" : "Tokens";
  const compactCost = captainMobileViewport() && document.body.classList.contains("captain-open");
  pill.innerHTML = compactCost
    ? `<span class="usage-label">Tokens</span> <span class="usage-nums">${formatUsd(usd)}</span>`
    : `<span class="usage-label">Tokens</span> <span class="usage-nums">${formatUsd(usd)} · ${formatTokens(tokens)}</span>`;
  refreshRunpodModes().catch(() => {});
  const pop = $("usage-pop");
  if (!pop || pop.hidden) return;
  const period = (label, row) => {
    if (!row || !row.available) return `<p>${label} · Unavailable</p>`;
    return `<p>${label} · <span class="usage-nums">${formatUsd(row.usd)} · ${formatTokens(row.tokens)}</span></p>`;
  };
  const periods = data.periods || {};
  pop.innerHTML = `${period("Tokens today", periods.today)}${period("7 days", periods.days_7)}${period("30 days", periods.days_30)}<button type="button" id="usage-refresh">Refresh</button>`;
}

async function compactActiveAgent() {
  const data = await api("/api/context/compact", { method: "POST", body: JSON.stringify({ agent: state.current }) });
  const saved = Number(data.saved_tokens) || 0;
  const label = saved >= 1000 ? `${(saved / 1000).toFixed(1)}k` : String(saved);
  holdStatus(data.compacted ? `Compacted · saved ~${label} tokens` : "Nothing to compact");
  const reqEpoch = viewEpoch;
  await loadSessionContext();
  if (infoState.tab === "session") renderInfo();
  await loadTranscript({ preserveLocal: false });
  if (reqEpoch !== viewEpoch) return;
  drawTranscript();
}

async function loadUsageTelemetry() {
  const target = $("usage-telemetry");
  if (!target) return;
  try {
    const data = await api("/api/usage?section=telemetry&limit=80");
    const rows = (data.telemetry || []).map((row) => `<tr>
      <td>${escapeHtml(row.ts || "")}</td>
      <td>${escapeHtml(row.agent || "")}</td>
      <td>${escapeHtml(row.kind || "")}</td>
      <td>${escapeHtml(row.requested_model || "")} → ${escapeHtml(row.served_model || "")}</td>
      <td>${escapeHtml(row.served_provider || "")}</td>
      <td>${row.prompt_tokens || 0}+${row.completion_tokens || 0}</td>
      <td>${row.cost_usd != null ? `$${row.cost_usd}${row.cost_estimated ? " est" : ""}` : "—"}</td>
      <td>${row.model_mismatch ? "⚠" : ""}${escapeHtml(row.status || "")}</td>
    </tr>`).join("");
    target.innerHTML = `<table class="usage-table"><thead><tr><th>Time</th><th>Agent</th><th>Kind</th><th>Models</th><th>Provider</th><th>Tokens</th><th>Cost</th><th>Status</th></tr></thead><tbody>${rows || "<tr><td colspan='8'>No calls yet</td></tr>"}</tbody></table>`;
  } catch (error) {
    target.textContent = error.message;
  }
}

async function openSettings() {
  document.body.dataset.agent = state.current;
  showChatChrome(false);
  $("connections").hidden = true;
  $("captains").hidden = true;
  if ($("global-cmd")) $("global-cmd").hidden = true;
  setGlobalTermActive(false);
  $("skills-page").hidden = true;
  if ($("creative-studio")) $("creative-studio").hidden = true;
  if ($("self-evolve")) $("self-evolve").hidden = true;
  stopCaptains();
  leaveCaptainChrome();
  $("settings").hidden = false;
  $("editor-drawer").hidden = true;
  if ($("info-panel")) $("info-panel").hidden = true;
  $("app")?.classList.remove("has-info");
  $("info-toggle")?.setAttribute("aria-pressed", "false");
  $("agent-name").textContent = "Settings";
    $("agent-desc").textContent = "Usage, skills, MCP hub, models, toolsets, memory, cron, and approvals";
  $("sidebar").classList.remove("is-open");
  try {
    const [native, models, tasks, usage] = await Promise.all([
      api(`/api/settings?agent=${encodeURIComponent(state.current)}`),
      api("/api/models"),
      api("/api/tasks"),
      api("/api/usage"),
      loadHubTokens(),
    ]);
    renderConfig(native);
    loadSecretsVault().catch(() => {});
    state.catalog = { ...state.catalog, ...models };
    const providers = models.providers || [];
    $("cfg-models").innerHTML = providers.map((item) => `<li>${escapeHtml(item.label || item.id)}: ${escapeHtml(item.status || (item.connected ? "Connected" : "Not connected"))}</li>`).join("") || "<li>No providers</li>";
    fillAgentModelSelects($("cfg-principal"), $("cfg-qa"), native.models);
    const pending = [...(tasks.approvals || []), ...(tasks.tasks || [])];
    $("tasks").innerHTML = approvalList(pending);
    $("cfg-error").textContent = "";
    const usageHost = $("usage-host");
    if (usageHost) {
      usageHost.innerHTML = usageOverviewHtml(usage);
      const saveCap = $("usage-save-cap");
      if (saveCap) {
        saveCap.onclick = async () => {
          const value = Number($("usage-media-cap").value || 2);
          await api("/api/usage/settings", { method: "POST", body: JSON.stringify({ daily_media_cap_usd: value }) });
          await openSettings();
        };
      }
      await loadUsageTelemetry();
    }
  } catch (error) {
    $("cfg-error").textContent = error.message;
  }
}

function drawSettings(data) {
  const skills = (data.skills || []).map((item) => `<li>${escapeHtml(item.name)} <button type="button" data-skill="${escapeHtml(item.name)}" data-enabled="${item.enabled ? "0" : "1"}">${item.enabled ? "Disable" : "Enable"}</button></li>`).join("") || "<li>No skills installed</li>";
  const mcp = (data.mcp || []).map((item) => `<li>${escapeHtml(item.name)} ${escapeHtml(item.url)} <button type="button" data-mcp="${escapeHtml(item.name)}">Remove</button></li>`).join("") || "<li>No MCP servers</li>";
  const enabled = (data.toolsets && data.toolsets.enabled || []).map((name) => `<li>${escapeHtml(name)} <button type="button" data-tool="${escapeHtml(name)}" data-enabled="0">Disable</button></li>`).join("");
  const disabled = (data.toolsets && data.toolsets.disabled || []).map((name) => `<li>${escapeHtml(name)} <button type="button" data-tool="${escapeHtml(name)}" data-enabled="1">Enable</button></li>`).join("");
  $("settings-body").innerHTML = `
    <section class="connection"><h3>Skills</h3><ul>${skills}</ul></section>
    <section class="connection"><h3>MCP</h3><ul>${mcp}</ul><p class="hint">Cron: ${escapeHtml(data.cron || "")}.</p></section>`;
  $("tools").innerHTML = `<ul>${enabled}${disabled}</ul>` || "<p>No toolsets available</p>";
  $("memory-enabled").checked = Boolean(data.memory_enabled);
}

async function loadAgentSettings() {
  if (state.creating) return;
  try {
    drawSettings(await api(`/api/settings?agent=${encodeURIComponent(state.current)}`));
    $("settings-error").textContent = "";
  } catch (error) {
    $("settings-error").textContent = error.message;
  }
}

$("open-settings").addEventListener("click", () => openSettings());
$("cfg-skills").addEventListener("click", async (event) => {
  const button = event.target.closest("button[data-skill]");
  if (!button) return;
  try {
    renderConfig(await api("/api/settings", { method: "POST", body: JSON.stringify({ agent: state.current, kind: "skill", name: button.dataset.skill, enabled: button.dataset.enabled === "1" }) }));
  } catch (error) {
    $("cfg-error").textContent = error.message;
  }
});
$("cfg-mcp").addEventListener("click", async (event) => {
  const button = event.target.closest("button[data-mcp]");
  if (!button) return;
  try {
    renderConfig(await api("/api/settings", { method: "POST", body: JSON.stringify({ agent: state.current, kind: "mcp-remove", name: button.dataset.mcp }) }));
  } catch (error) {
    $("cfg-error").textContent = error.message;
  }
});
$("cfg-tools").addEventListener("click", async (event) => {
  const button = event.target.closest("button[data-tool]");
  if (!button) return;
  try {
    renderConfig(await api("/api/settings", { method: "POST", body: JSON.stringify({ agent: state.current, kind: "toolset", name: button.dataset.tool, enabled: button.dataset.enabled === "1" }) }));
  } catch (error) {
    $("cfg-error").textContent = error.message;
  }
});
$("cfg-mcp-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  try {
    renderConfig(await api("/api/settings", { method: "POST", body: JSON.stringify({ agent: state.current, kind: "mcp-add", name: $("cfg-mcp-name").value.trim(), url: $("cfg-mcp-url").value.trim() }) }));
    event.target.reset();
  } catch (error) {
    $("cfg-error").textContent = error.message;
  }
});
$("cfg-memory").addEventListener("change", async () => {
  try {
    renderConfig(await api("/api/settings", { method: "POST", body: JSON.stringify({ agent: state.current, kind: "memory", enabled: $("cfg-memory").checked }) }));
  } catch (error) {
    $("cfg-error").textContent = error.message;
  }
});
$("cfg-cron-toggle").addEventListener("click", async () => {
  const enabled = $("cfg-cron").dataset.enabled !== "1";
  try {
    renderConfig(await api("/api/settings", { method: "POST", body: JSON.stringify({ agent: state.current, kind: "toolset", name: "cronjob", enabled }) }));
  } catch (error) {
    $("cfg-error").textContent = error.message;
  }
});
$("cfg-agent-models").addEventListener("submit", async (event) => {
  event.preventDefault();
  const principal = $("cfg-principal").value;
  const qa = $("cfg-qa").value;
  try {
    const saved = await api("/api/settings", {
      method: "POST",
      body: JSON.stringify({
        agent: state.current,
        kind: "models",
        principal,
        qa,
        qa_enabled: $("cfg-qa-enabled").checked,
        qa_rounds: Number($("cfg-qa-rounds").value || 1),
      }),
    });
    renderConfig(saved);
    await setModel(principal, providerOf(principal));
    $("cfg-error").textContent = "";
  } catch (error) {
    $("cfg-error").textContent = error.message;
  }
});
async function toggleTool(button) {
  const payload = { agent: state.current, kind: "toolset", name: button.dataset.tool, enabled: button.dataset.enabled === "1" };
  drawSettings(await api("/api/settings", { method: "POST", body: JSON.stringify(payload) }));
}
$("tools").addEventListener("click", async (event) => {
  const button = event.target.closest("button[data-tool]");
  if (!button) return;
  try {
    await toggleTool(button);
  } catch (error) {
    $("settings-error").textContent = error.message;
  }
});
$("settings-body").addEventListener("click", async (event) => {
  const button = event.target.closest("button");
  if (!button) return;
  const payload = { agent: state.current };
  if (button.dataset.skill) {
    payload.kind = "skill";
    payload.name = button.dataset.skill;
    payload.enabled = button.dataset.enabled === "1";
  } else if (button.dataset.mcp) {
    payload.kind = "mcp-remove";
    payload.name = button.dataset.mcp;
  } else   if (button.dataset.tool) {
    payload.kind = "toolset";
    payload.name = button.dataset.tool;
    payload.enabled = button.dataset.enabled === "1";
  } else return;
  try {
    drawSettings(await api("/api/settings", { method: "POST", body: JSON.stringify(payload) }));
  } catch (error) {
    $("settings-error").textContent = error.message;
  }
});
$("settings-mcp").addEventListener("submit", async (event) => {
  event.preventDefault();
  try {
    drawSettings(await api("/api/settings", { method: "POST", body: JSON.stringify({ agent: state.current, kind: "mcp-add", name: $("settings-mcp-name").value.trim(), url: $("settings-mcp-url").value.trim() }) }));
    event.target.reset();
  } catch (error) {
    $("settings-error").textContent = error.message;
  }
});
function drawHubTokens(data) {
  $("mcp-public-url").textContent = data.public_mcp || "";
  $("mcp-tailscale-url").textContent = data.tailscale_mcp || "";
  const rows = (data.tokens || []).map((token) => {
    const dead = token.revoked_at ? "revoked" : token.scope;
    const button = token.revoked_at ? "" : `<button type="button" data-revoke-token="${escapeHtml(token.id)}">Revoke</button>`;
    return `<li><strong>${escapeHtml(token.name)}</strong> <span class="captain-meta">${escapeHtml(token.prefix)}… · ${escapeHtml(dead)}</span> ${button}</li>`;
  }).join("");
  $("mcp-token-list").innerHTML = rows || "<li>No tokens yet</li>";
}

async function loadHubTokens() {
  const data = await api("/api/mcp-tokens");
  drawHubTokens(data);
  return data;
}

const CLOUD_CAPTAIN_ID = "cloud-sandbox";
let captainsSnapshot = { captains: [], tasks: [] };
let captainTab = "mission";
let cockpitTermLine = "";
let cockpitState = {
  view: "cockpit",
  split: true,
  picker: "",
  prompt: "",
  command: "",
  chat: [],
  mainOutput: "",
  ompOutput: "",
  spaces: [],
  captainRunning: false,
  lanesPaused: false,
  costs: {},
  cockpitLanes: [],
  skills: [],
  memories: [],
  missionBrief: "",
  memoryPreview: "",
  skillPreview: "",
  rail: { spaces: true, lanes: true },
  railCollapsed: false,
  inspectorPeek: false,
  focusMode: false,
  orchestration: null,
  orchAt: 0,
  selectedProject: "",
  selectedLane: "",
  missionView: "split",
  execMode: "standard",
  swarmSchedule: "parallel",
  councilModels: [],
  resultsScope: "today",
  expandedProjects: {},
  openProjects: [],
  commandTarget: "global",
  telemetry: {},
  alerts: [],
  activeModel: "deepseek/deepseek-v4-flash",
  models: [],
  contextPct: 0,
};
let captainStopArmedUntil = 0;
let captainStopTimer = 0;

function previewHref(url) {
  const text = String(url || "");
  if (!text) return "";
  return text.endsWith("/") ? text : `${text}/`;
}

function captainAgentChoices() {
  return (state.agents || []).filter((agent) => agent.id !== "captain-first-mate");
}

function openAppHtml(url) {
  const href = previewHref(url);
  return href ? `<a class="open-app" href="${escapeHtml(href)}" target="_blank" rel="noopener">Open App ↗</a>` : "";
}

function swarmBoardHtml(swarms) {
  return (swarms || []).map((swarm) => {
    const cards = (swarm.lanes || []).map((lane) => {
      const turn = Number(lane.max_turns) ? Math.min(100, Math.round((Number(lane.turn) || 0) / Number(lane.max_turns) * 100)) : 0;
      return `<article class="swarm-card"><header><strong>${escapeHtml(lane.agent || lane.lane)}</strong> <span class="term-pill">${escapeHtml(lane.status || "")}</span></header><div class="swarm-bar"><i style="width:${turn}%"></i></div><p class="hint">Turn ${lane.turn || 0}/${lane.max_turns || 0} · ${lane.elapsed_sec || 0}s</p><p class="hint">${escapeHtml(lane.last_step || "")}</p><pre class="swarm-tail">${escapeHtml(lane.output || "")}</pre><button type="button" class="term-pill" data-lane="${escapeHtml(lane.lane)}">Focus</button>${openAppHtml(lane.preview_url)}</article>`;
    }).join("");
    const synthesis = swarm.synthesis ? `<section class="info-card"><h3>Synthesis</h3><pre class="swarm-tail">${escapeHtml(swarm.synthesis)}</pre></section>` : "";
    return `<section class="info-card"><div class="term-head"><span class="term-pill">${escapeHtml(swarm.mode === "council" ? "Council" : "Swarm")}</span><span>${(swarm.counts && swarm.counts.done) || 0}/${(swarm.counts && swarm.counts.total) || 0} done</span><span>${swarm.elapsed_sec || 0}s</span><button type="button" class="term-pill" data-swarm-stop="${escapeHtml(swarm.swarm_id)}">Stop Swarm</button></div><div class="swarm-bar"><i style="width:${swarm.percent || 0}%"></i></div><div class="swarm-grid">${cards}</div>${synthesis}</section>`;
  }).join("");
}

function sessionTone(status, stalled) {
  const value = String(status || "").toLowerCase();
  if (stalled || ["error", "failed", "crashed", "dead", "stalled"].includes(value)) return "error";
  if (["running", "working", "active"].includes(value)) return "running";
  return "idle";
}

function captainSpacesHtml() {
  const workspaces = ((cockpitState.orchestration || {}).workspaces || []);
  if (workspaces.length) {
    return workspaces.map((space) => {
      const preview = space.has_preview ? previewHref(space.preview_url) : "";
      const open = preview ? `<a class="rail-icon" href="${escapeHtml(preview)}" target="_blank" rel="noopener" title="Open preview" aria-label="Open preview">↗</a>` : "";
      return `<div class="rail-row"><button type="button" class="rail-name" data-captain-space="${escapeHtml(space.name)}"><span class="term-dot${space.active ? " is-on" : ""}"></span><span>${escapeHtml(space.name)}</span></button>${open}</div>`;
    }).join("");
  }
  const lanes = (cockpitState.cockpitLanes && cockpitState.cockpitLanes.length) ? cockpitState.cockpitLanes : [];
  return lanes.map((lane) => {
    const preview = previewHref(lane.preview_url || lane.app_url || "");
    const open = preview ? `<a class="rail-icon" href="${escapeHtml(preview)}" target="_blank" rel="noopener" title="Open preview" aria-label="Open preview">↗</a>` : "";
    return `<div class="rail-row"><button type="button" class="rail-name" data-lane="${escapeHtml(lane.name)}"><span class="term-dot${lane.status === "running" || lane.status === "working" ? " is-on" : ""}"></span><span>${escapeHtml(lane.name)}</span></button>${open}</div>`;
  }).join("") || `<p class="hint">No workspaces.</p>`;
}

function captainLanesHtml(lanes) {
  const sessions = ((cockpitState.orchestration || {}).tmux_sessions || []);
  if (sessions.length) {
    return sessions.map((session) => {
      const name = session.name === "captain-main" ? "captain-main" : session.name;
      const active = (!terminalState.active && name === "captain-main") || terminalState.active === name || terminalState.active === name.replace(/^lane-/, "");
      const tone = sessionTone(session.status, false);
      return `<div class="rail-row"><button type="button" class="rail-name${active ? " is-active" : ""}" data-captain-session="${escapeHtml(name)}"><span class="term-dot is-${escapeHtml(tone)}"></span><span>${escapeHtml(name)}</span><span class="rail-meta">${escapeHtml(session.command || session.status || "")}</span></button></div>`;
    }).join("");
  }
  return (lanes || []).map((lane) => {
    const paused = cockpitState.lanesPaused && ["running", "working"].includes(String(lane.status || ""));
    const status = paused ? "paused" : (lane.status || "idle");
    const tone = sessionTone(status, lane.stalled);
    return `<div class="rail-row"><button type="button" class="rail-name${lane.name === terminalState.active ? " is-active" : ""}" data-lane="${escapeHtml(lane.name)}"><span class="term-dot is-${escapeHtml(tone)}"></span><span>${escapeHtml(lane.name)}</span><span class="rail-meta">${escapeHtml(status)}</span></button><button type="button" class="rail-icon" data-lane-stop="${escapeHtml(lane.name)}" title="Stop" aria-label="Stop lane">■</button></div>`;
  }).join("") || `<p class="hint">No live sessions.</p>`;
}

function railSectionHtml(key, title, body, extra) {
  const open = cockpitState.rail[key] !== false;
  return `<section class="rail-section${open ? " is-open" : ""}"><div class="rail-head"><button type="button" class="rail-toggle" data-rail-toggle="${escapeHtml(key)}" aria-expanded="${open ? "true" : "false"}">${escapeHtml(title)}</button>${extra || ""}</div><div class="rail-body"${open ? "" : " hidden"}>${body}</div></section>`;
}

function money(value) {
  return `$${Number(value || 0).toFixed(2)}`;
}

function costReadoutText(compact) {
  const row = compact || {};
  const tel = cockpitState.telemetry || {};
  const pct = Math.round(Number(cockpitState.contextPct || tel.context_pct || 0) * 100);
  return `Today ${money(row.today)} · 7D ${money(row.last_7_days)} · 30D ${money(row.last_30_days)} · Total ${money(row.all_time)} · ${tel.uptime || "UP 0m"} · ${Number(tel.tokens_today || 0)} tokens today · Context ${pct}%`;
}

function paintCostReadouts(compact) {
  const text = costReadoutText(compact);
  if ($("captain-cost-readout")) $("captain-cost-readout").textContent = text;
  if ($("captain-today-cost")) $("captain-today-cost").textContent = money((compact || {}).today);
}

function captainMobileViewport() {
  return window.innerWidth <= 768;
}

function paintCaptainAlerts() {
  const host = $("captain-alerts");
  if (!host) return;
  const rows = cockpitState.alerts || [];
  if (!rows.length) {
    host.hidden = true;
    host.textContent = "";
    return;
  }
  host.hidden = false;
  host.textContent = rows.map((row) => row.text || `[${row.owner || "captain"}] ${row.action || "review"}`).join(" · ");
}

function captainModelLabel(model) {
  const id = String(model || cockpitState.activeModel || "deepseek/deepseek-v4-flash");
  if (typeof shortLabelOf === "function") {
    const labeled = shortLabelOf(id);
    if (labeled) return labeled;
  }
  if (id.includes("v4-pro")) return "DeepSeek V4 Pro";
  if (id.includes("v4-flash") || id.includes("deepseek-v4-flash")) return "DeepSeek V4 Flash";
  if (id.includes("openrouter")) return "OpenRouter fallback";
  return id.split("/").pop() || id;
}

function paintCaptainModel() {
  const pill = $("captain-model");
  if (!pill) return;
  pill.textContent = captainModelLabel(cockpitState.activeModel);
}

function armCaptainStop(button) {
  const now = Date.now();
  if (now < captainStopArmedUntil) {
    captainStopArmedUntil = 0;
    if (captainStopTimer) window.clearTimeout(captainStopTimer);
    captainStopTimer = 0;
    if (button) button.textContent = "Stop";
    return true;
  }
  captainStopArmedUntil = now + 5000;
  if (button) button.textContent = "CONFIRM STOP";
  if (captainStopTimer) window.clearTimeout(captainStopTimer);
  captainStopTimer = window.setTimeout(() => {
    captainStopArmedUntil = 0;
    const stopBtn = $("captain-stop");
    if (stopBtn) stopBtn.textContent = "Stop";
  }, 5000);
  return false;
}

function captainPaneVisible() {
  return captainTab === "mission" || captainTab === "split" || captainTab === "terminal" || captainTab === "cockpit" || captainTab === "chat" || captainTab === "swarm" || captainTab === "council";
}

const CAPTAIN_MORE_TABS = [];
const CAPTAIN_GROUP_ORDER = ["CredityUp Suite", "Arcade Games", "Prototypes"];

function setHtmlPreservingScroll(el, html) {
  if (!el) return false;
  if ((el.dataset.paintSig || "") === html) return false;
  const top = el.scrollTop;
  const left = el.scrollLeft;
  const page = $("captains");
  const pageTop = page ? page.scrollTop : 0;
  const pageLeft = page ? page.scrollLeft : 0;
  const fields = {};
  for (const input of el.querySelectorAll("input, textarea, select")) {
    const key = input.id || input.name;
    if (!key) continue;
    fields[key] = {
      value: input.value,
      start: input.selectionStart,
      end: input.selectionEnd,
      focused: document.activeElement === input,
    };
  }
  el.innerHTML = html;
  el.dataset.paintSig = html;
  el.scrollTop = top;
  el.scrollLeft = left;
  if (page) {
    page.scrollTop = pageTop;
    page.scrollLeft = pageLeft;
  }
  for (const input of el.querySelectorAll("input, textarea, select")) {
    const key = input.id || input.name;
    const saved = key && fields[key];
    if (!saved) continue;
    input.value = saved.value;
    if (saved.focused) {
      input.focus({ preventScroll: true });
      if (saved.start != null && typeof input.setSelectionRange === "function") {
        try { input.setSelectionRange(saved.start, saved.end); } catch (error) { /* ignore unsupported inputs */ }
      }
    }
  }
  return true;
}

function loadCaptainFolders() {
  try {
    const raw = JSON.parse(localStorage.getItem("cadu-captain-folders") || "{}");
    return raw && typeof raw === "object" ? raw : {};
  } catch (error) {
    return {};
  }
}

function saveCaptainFolders(state) {
  localStorage.setItem("cadu-captain-folders", JSON.stringify(state || {}));
}

function loadOpenProjects() {
  try {
    const raw = JSON.parse(localStorage.getItem("cadu-captain-open-projects") || "[]");
    if (Array.isArray(raw)) return raw.map((id) => String(id || "")).filter(Boolean);
    if (raw && Array.isArray(raw.ids)) return raw.ids.map((id) => String(id || "")).filter(Boolean);
  } catch (error) {
    return [];
  }
  return [];
}

function saveOpenProjects() {
  localStorage.setItem("cadu-captain-open-projects", JSON.stringify({
    ids: cockpitState.openProjects || [],
    active: cockpitState.selectedProject || "",
  }));
}

function projectGroupName(project) {
  return String((project && project.group) || "Prototypes");
}

function openProjectTab(id) {
  const ident = String(id || "");
  if (!ident) return;
  if (!cockpitState.openProjects.includes(ident)) cockpitState.openProjects = cockpitState.openProjects.concat(ident);
  cockpitState.selectedProject = ident;
  saveOpenProjects();
}

function closeProjectTab(id) {
  const ident = String(id || "");
  cockpitState.openProjects = (cockpitState.openProjects || []).filter((row) => row !== ident);
  if (cockpitState.selectedProject === ident) {
    cockpitState.selectedProject = cockpitState.openProjects[cockpitState.openProjects.length - 1] || ((((cockpitState.orchestration || {}).projects || [])[0] || {}).id || "");
    cockpitState.commandTarget = cockpitState.selectedProject || "global";
  }
  saveOpenProjects();
}

function closeCaptainMore() {}
function toggleCaptainMore() {}

function loadCaptainPanes() {
  try {
    return JSON.parse(localStorage.getItem("cadu-captain-panes") || "{}") || {};
  } catch (error) {
    return {};
  }
}

function saveCaptainPanes(state) {
  localStorage.setItem("cadu-captain-panes", JSON.stringify(state || {}));
}

function applyCaptainPanes() {
  const saved = loadCaptainPanes();
  const body = document.querySelector(".cockpit-body");
  if (!body) return;
  if (window.innerWidth <= 860) {
    body.style.gridTemplateColumns = "";
  } else {
    const rail = Number(saved.railWidth) || 260;
    body.style.gridTemplateColumns = `${cockpitState.railCollapsed ? 28 : rail}px 6px minmax(0, 1fr)`;
  }
  const mission = $("mission-panel");
  if (mission && saved.missionWidth) mission.style.flexBasis = `${saved.missionWidth}px`;
}

function setCaptainLayout(name) {
  const layout = name || "split";
  cockpitState.missionView = layout;
  if (layout === "full") cockpitState.railCollapsed = false;
  if (layout === "mission" || layout === "terminal" || layout === "split" || layout === "grid4" || layout === "grid6") {
    if (layout !== "full") cockpitState.railCollapsed = layout === "mission" || layout === "terminal" || layout === "grid4" || layout === "grid6" ? cockpitState.railCollapsed : cockpitState.railCollapsed;
  }
  if (layout === "split" || layout === "full") cockpitState.railCollapsed = layout === "full" ? false : cockpitState.railCollapsed;
  if (layout === "mission" || layout === "terminal") {
    /* keep rail available unless user collapsed it */
  }
  for (const button of document.querySelectorAll("[data-captain-layout]")) {
    button.classList.toggle("is-active", button.dataset.captainLayout === layout);
  }
  applyMissionView();
  paintMosaicGrid();
  applyCaptainPanes();
  scheduleCockpitFit();
}

function mosaicHtml() {
  return `<span class="grid-loader captain-mosaic" aria-hidden="true"><i></i><i></i><i></i><i></i><i></i><i></i><i></i><i></i><i></i></span>`;
}

function statusWord(status) {
  const value = String(status || "idle");
  if (value === "needs_you") return "Needs You";
  if (value === "running") return "Running";
  if (value === "ready") return "Ready";
  return "Idle";
}

function selectedProject() {
  const projects = ((cockpitState.orchestration || {}).projects || []);
  return projects.find((row) => row.id === cockpitState.selectedProject) || projects[0] || null;
}

function progressPct(project) {
  const progress = (project && project.progress) || {};
  const total = Math.max(1, Number(progress.total) || 1);
  return Math.max(0, Math.min(100, Math.round((Number(progress.done) || 0) / total * 100)));
}

function previewLinkHtml(project) {
  if (!project || !project.has_preview) return "";
  return `<a class="rail-icon tree-preview" data-preview-open href="${escapeHtml(previewHref(project.preview_url))}" target="_blank" rel="noopener" title="Preview ↗" aria-label="Preview ${escapeHtml(project.title || project.name)}">↗</a>`;
}

function projectRowHtml(project, selectedId) {
  const open = cockpitState.expandedProjects[project.id] !== false;
  const selected = selectedId === project.id;
  const lanes = open ? (project.lanes || []).map((lane) => `<button type="button" class="tree-lane${cockpitState.selectedLane === (lane.tmux_session || lane.id) ? " is-active" : ""}" data-project-lane="${escapeHtml(lane.tmux_session || lane.id)}" data-project-id="${escapeHtml(project.id)}"><span class="tree-status is-${escapeHtml(lane.status || "idle")}">${escapeHtml(statusWord(lane.status))}</span><span>${escapeHtml(lane.name || lane.id)}</span><span class="tree-summary">${escapeHtml(lane.current_task || lane.role || "")}</span></button>`).join("") : "";
  return `<section class="tree-project${selected ? " is-selected" : ""}"><div class="tree-project-head"><button type="button" class="tree-expand" data-project-expand="${escapeHtml(project.id)}">${open ? "▾" : "▸"}</button><button type="button" class="tree-project-btn" data-project-id="${escapeHtml(project.id)}"><strong>${escapeHtml(project.title || project.name)}</strong><span class="tree-status is-${escapeHtml(project.status || "idle")}">${escapeHtml(statusWord(project.status))}</span><span class="tree-count">${escapeHtml(String((project.progress || {}).done || 0))}/${escapeHtml(String((project.progress || {}).total || 0))}</span></button>${previewLinkHtml(project)}</div>${lanes}</section>`;
}

function paintProjectTree() {
  const host = $("cockpit-spaces");
  if (!host) return;
  const collapsed = Boolean(cockpitState.railCollapsed);
  host.classList.toggle("is-collapsed", collapsed);
  const body = host.closest(".cockpit-body");
  if (body) body.classList.toggle("is-rail-collapsed", collapsed);
  if (collapsed) {
    if (captainMobileViewport()) {
      const projects = ((cockpitState.orchestration || {}).projects || []);
      const selected = selectedProject();
      const title = selected ? (selected.title || selected.name || "") : "";
      setHtmlPreservingScroll(host, `<button type="button" class="mobile-projects-bar" id="cockpit-rail-toggle" title="Expand projects" aria-label="Expand projects" aria-expanded="false">▸ Projects (${projects.length})${title ? ` · ${escapeHtml(title)}` : ""}</button>`);
      return;
    }
    setHtmlPreservingScroll(host, `<button type="button" class="rail-icon" id="cockpit-rail-toggle" title="Expand projects" aria-label="Expand projects">»</button>`);
    return;
  }
  const projects = ((cockpitState.orchestration || {}).projects || []);
  const selectedId = cockpitState.selectedProject || (projects[0] && projects[0].id) || "";
  const urgent = projects.filter((project) => project.status === "needs_you" || project.status === "running" || (project.needs_you || []).length);
  const folders = loadCaptainFolders();
  const grouped = {};
  for (const project of projects) {
    const group = projectGroupName(project);
    if (!grouped[group]) grouped[group] = [];
    grouped[group].push(project);
  }
  const groupNames = [...CAPTAIN_GROUP_ORDER.filter((name) => grouped[name]), ...Object.keys(grouped).filter((name) => !CAPTAIN_GROUP_ORDER.includes(name)).sort()];
  const live = urgent.length ? `<section class="tree-live"><div class="rail-head"><strong>Live</strong></div>${urgent.map((project) => `<div class="tree-live-row"><button type="button" class="tree-project-btn" data-project-id="${escapeHtml(project.id)}"><strong>${escapeHtml(project.title || project.name)}</strong><span class="tree-status is-${escapeHtml(project.status || "idle")}">${escapeHtml(statusWord(project.status))}</span></button>${previewLinkHtml(project)}</div>`).join("")}</section>` : "";
  const rows = groupNames.map((name) => {
    const open = folders[name] !== false;
    const bodyHtml = open ? grouped[name].map((project) => projectRowHtml(project, selectedId)).join("") : "";
    return `<section class="tree-folder${open ? " is-open" : ""}"><button type="button" class="tree-folder-toggle" data-folder-toggle="${escapeHtml(name)}" aria-expanded="${open ? "true" : "false"}">${open ? "▾" : "▸"} ${escapeHtml(name)} <span class="tree-count">${grouped[name].length}</span></button><div class="tree-folder-body"${open ? "" : " hidden"}>${bodyHtml}</div></section>`;
  }).join("") || `<p class="hint">No projects yet.</p>`;
  setHtmlPreservingScroll(host, `<div class="rail-head"><button type="button" class="rail-icon" id="cockpit-rail-toggle" title="Collapse projects" aria-label="Collapse projects">«</button><strong>Projects</strong></div>${live}${rows}`);
}

function paintProjectTabs() {
  const host = $("project-tabs");
  if (!host) return;
  const projects = ((cockpitState.orchestration || {}).projects || []);
  const byId = Object.fromEntries(projects.map((row) => [row.id, row]));
  const ids = (cockpitState.openProjects || []).filter((id) => byId[id]);
  if (ids.join("|") !== (cockpitState.openProjects || []).join("|")) {
    cockpitState.openProjects = ids;
    saveOpenProjects();
  }
  const html = ids.map((id) => {
    const project = byId[id] || { id, title: id, status: "idle" };
    const active = (cockpitState.selectedProject || "") === id;
    return `<div class="conv-tab project-tab${active ? " is-active" : ""}" data-project-tab="${escapeHtml(id)}" role="tab" aria-selected="${active ? "true" : "false"}"><span class="term-dot is-${escapeHtml(project.status === "running" || project.status === "needs_you" ? "running" : "idle")}"></span><span class="conv-tab-title">${escapeHtml(project.title || project.name || id)}</span><button type="button" class="conv-tab-close" data-project-tab-close="${escapeHtml(id)}" aria-label="Close ${escapeHtml(project.title || project.name || id)}">×</button></div>`;
  }).join("");
  setHtmlPreservingScroll(host, html);
}

function paintMissionPanel() {
  const host = $("mission-panel");
  if (!host) return;
  const project = selectedProject();
  if (!project) {
    setHtmlPreservingScroll(host, `<p class="hint">No project selected.</p>`);
    return;
  }
  const needs = [];
  for (const row of ((cockpitState.orchestration || {}).projects || [])) {
    for (const item of (row.needs_you || [])) needs.push({ project: row, item });
  }
  const banner = needs.length ? `<section class="needs-banner"><strong>Needs You</strong><p>${escapeHtml(needs[0].item.prompt)}</p><form id="needs-reply" class="needs-reply"><input name="reply" placeholder="Reply to Captain..." autocomplete="off"><button type="submit">Send</button></form></section>` : "";
  const pct = progressPct(project);
  const preview = project.has_preview ? `<a class="open-app mission-preview" href="${escapeHtml(previewHref(project.preview_url))}" target="_blank" rel="noopener">Open Preview ↗</a>` : "";
  const commit = project.last_commit || {};
  const lanes = (project.lanes || []).map((lane) => {
    const running = lane.status === "running";
    return `<button type="button" class="lane-progress${cockpitState.selectedLane === (lane.tmux_session || lane.id) ? " is-active" : ""}" data-project-lane="${escapeHtml(lane.tmux_session || lane.id)}" data-project-id="${escapeHtml(project.id)}"><span>${running ? mosaicHtml() : ""} ${escapeHtml(lane.name || lane.id)}</span><span class="tree-summary">${escapeHtml(lane.current_task || "")}</span><span class="mc-bar${running ? " is-live" : ""}"><i style="width:${Number(lane.progress_pct) || 0}%"></i></span></button>`;
  }).join("") || `<p class="hint">No parallel lanes yet.</p>`;
  const tasks = (project.tasks || []).map((task) => `<li><span class="tree-status is-${escapeHtml(String(task.status || "idle").replace(" ", "_"))}">${escapeHtml(task.status || "idle")}</span> ${escapeHtml(task.title || task.id)}${task.lane ? ` · ${escapeHtml(task.lane)}` : ""}</li>`).join("") || `<li>No tasks listed.</li>`;
  setHtmlPreservingScroll(host, `${banner}<header class="mission-head"><div><h3>${escapeHtml(project.title || project.name)}</h3><p>${escapeHtml(project.summary || "")}</p><p class="hint">${escapeHtml(project.group || "")}${project.group ? " · " : ""}${escapeHtml(project.branch || "no branch")} · ${escapeHtml(commit.hash || "")} ${escapeHtml(commit.subject || "")} · ${money(project.cost_usd)}</p></div>${project.status === "running" ? mosaicHtml() : ""}${preview}</header><div class="mission-progress"><span>Project progress ${escapeHtml(String((project.progress || {}).done || 0))}/${escapeHtml(String((project.progress || {}).total || 0))}</span><span class="mc-bar${project.status === "running" ? " is-live" : ""}"><i style="width:${pct}%"></i></span></div><div class="mission-lanes">${lanes}</div><ul class="mission-tasks">${tasks}</ul>`);
}

function relativeAge(seconds) {
  const value = Math.max(0, Number(seconds) || 0);
  if (value < 60) return `${value}s ago`;
  if (value < 3600) return `${Math.round(value / 60)}m ago`;
  if (value < 86400) return `${Math.round(value / 3600)}h ago`;
  return `${Math.round(value / 86400)}d ago`;
}

function missionPill(kind) {
  const label = kind === "action" ? "Needs You" : (kind === "running" ? "Running" : "Ready");
  return `<span class="mc-pill is-${escapeHtml(kind)}">${label}</span>`;
}

function paintOrchestrationStrip() {
  const host = $("cockpit-orch-strip");
  if (!host) return;
  const data = cockpitState.orchestration || {};
  const needed = data.action_needed || [];
  const proc = (data.active_processes || [])[0];
  const workspace = data.active_workspace || "";
  const lastFile = data.last_file || "";
  const preview = previewHref(data.preview_url || "");
  const cost = money((cockpitState.costs || {}).today);
  const focusBtn = `<button type="button" class="rail-icon" data-term-focus-live title="Focus terminal">TERM</button>`;
  const orchBtn = `<button type="button" class="rail-icon" data-captain-tab="mission">ORCH</button>`;
  const previewBtn = preview ? `<a class="rail-icon" href="${escapeHtml(preview)}" target="_blank" rel="noopener">PREV ↗</a>` : "";
  if (needed.length) {
    const first = needed[0] || {};
    setHtmlPreservingScroll(host, `${missionPill("action")}<span class="orch-needs">Needs You · ${escapeHtml(first.title || first.detail || "Action needed")}${needed.length > 1 ? ` · +${needed.length - 1}` : ""}</span><span class="mc-meta">${escapeHtml(cost)}</span>${previewBtn}${focusBtn}${orchBtn}`);
    return;
  }
  if (data.idle || (!proc && !workspace && !lastFile)) {
    setHtmlPreservingScroll(host, `${missionPill("go")}<span class="orch-ok">No action needed</span><span class="orch-idle">Standing by — idle</span><span class="mc-meta">${escapeHtml(cost)}</span>${focusBtn}${orchBtn}`);
    return;
  }
  const bits = [];
  if (proc) bits.push(`${proc.label || "worker"} ${proc.elapsed || ""}`.trim());
  if (workspace) bits.push(workspace);
  if (lastFile) bits.push(lastFile);
  setHtmlPreservingScroll(host, `${missionPill("running")}<span class="orch-live">${escapeHtml(bits.join(" · "))}</span><span class="mc-meta">${escapeHtml(cost)}</span>${previewBtn}${focusBtn}${orchBtn}`);
}

function paintCaptainLibrary() {
  const skillsHost = $("captain-skills");
  if (skillsHost) setHtmlPreservingScroll(skillsHost, `<div class="library-list">${cockpitSkillsHtml()}</div>`);
  const memoriesHost = $("captain-memories");
  if (memoriesHost) setHtmlPreservingScroll(memoriesHost, `<div class="library-list">${cockpitMemoriesHtml()}</div>`);
  const orchHost = $("captain-orchestration");
  if (!orchHost) return;
  const data = cockpitState.orchestration || {};
  const needed = data.action_needed || [];
  const neededHtml = needed.length
    ? `<table class="mc-table"><tbody>${needed.map((row) => `<tr><td>${missionPill("action")}</td><td>${escapeHtml(row.title || "Action needed")}</td><td>${escapeHtml(row.detail || "")}</td></tr>`).join("")}</tbody></table>`
    : `<div class="mc-quiet">${missionPill("go")}<span class="orch-ok">No action needed</span></div>`;
  const processes = (data.active_processes || []).map((row) => `<tr><td>${missionPill("running")}</td><td>${escapeHtml(row.label || "")}</td><td>${escapeHtml(row.elapsed || "")}</td><td>pid ${escapeHtml(String(row.pid || ""))}</td><td class="mc-cmd">${escapeHtml(row.command || "")}</td></tr>`).join("") || `<tr><td colspan="5">No worker processes.</td></tr>`;
  const sessions = (data.tmux_sessions || []).map((row) => `<tr><td>${missionPill(row.status === "running" ? "running" : "go")}</td><td><button type="button" class="mc-link" data-captain-session="${escapeHtml(row.name || "")}">${escapeHtml(row.name || "")}</button></td><td>${escapeHtml(row.command || row.status || "")}</td><td>att ${escapeHtml(String(row.attached || 0))}</td></tr>`).join("") || `<tr><td colspan="4">No tmux sessions.</td></tr>`;
  const activeSpaces = (data.workspaces || []).filter((row) => row.active);
  const activeHtml = activeSpaces.map((row) => {
    const file = (row.recent_files || [])[0] || {};
    const preview = row.has_preview ? `<a class="rail-icon" href="${escapeHtml(previewHref(row.preview_url))}" target="_blank" rel="noopener">PREV ↗</a>` : "";
    return `<tr><td>${missionPill("running")}</td><td>${escapeHtml(row.name || "")}</td><td>${escapeHtml(file.path || "updating")}</td><td>${escapeHtml(relativeAge(file.age_sec))}</td><td>${preview}</td></tr>`;
  }).join("") || `<tr><td colspan="5">No workspace is changing right now.</td></tr>`;
  const workspaces = (data.workspaces || []).map((row) => {
    const file = (row.recent_files || [])[0] || {};
    const preview = row.has_preview ? `<a class="rail-icon" href="${escapeHtml(previewHref(row.preview_url))}" target="_blank" rel="noopener">Open Preview ↗</a>` : "";
    const commit = row.last_commit || {};
    return `<tr><td>${missionPill(row.active ? "running" : "go")}</td><td>${escapeHtml(row.name || "")}</td><td>${escapeHtml(row.branch || "—")}</td><td>${escapeHtml(commit.hash || "—")} ${escapeHtml(commit.subject || "")}</td><td>${escapeHtml(file.path || "—")}</td><td>${preview}</td></tr>`;
  }).join("") || `<tr><td colspan="6">No workspaces yet.</td></tr>`;
  const runs = (data.recent_runs || []).map((row) => `<tr><td>${escapeHtml(row.ts || "")}</td><td>${escapeHtml(row.status || "")}</td><td>${escapeHtml(row.actor || "")}</td><td>${escapeHtml(row.model || "")}</td><td>${escapeHtml(row.summary || "")}</td><td>${money(row.cost_usd)}</td></tr>`).join("") || `<tr><td colspan="6">No recent runs.</td></tr>`;
  setHtmlPreservingScroll(orchHost, `<section class="orch-section orch-priority-1"><header class="mc-head">${needed.length ? missionPill("action") : missionPill("go")}<h3>Needs You</h3></header>${neededHtml}</section><section class="orch-section orch-priority-2"><header class="mc-head">${missionPill((data.active_processes || []).length ? "running" : "go")}<h3>In Progress</h3></header><table class="mc-table"><thead><tr><th></th><th>PROC</th><th>ELAPSED</th><th>PID</th><th>CMD</th></tr></thead><tbody>${processes}</tbody></table><table class="mc-table"><thead><tr><th></th><th>WORKSPACE</th><th>LAST FILE</th><th>AGE</th><th></th></tr></thead><tbody>${activeHtml}</tbody></table><table class="mc-table"><thead><tr><th></th><th>TMUX</th><th>CMD</th><th>ATT</th></tr></thead><tbody>${sessions}</tbody></table></section><section class="orch-section orch-priority-3"><header class="mc-head">${missionPill("go")}<h3>Previews &amp; History</h3></header><table class="mc-table"><thead><tr><th></th><th>WORKSPACE</th><th>BRANCH</th><th>COMMIT</th><th>LAST FILE</th><th></th></tr></thead><tbody>${workspaces}</tbody></table><table class="mc-table"><thead><tr><th>TIME</th><th>STATUS</th><th>ACTOR</th><th>MODEL</th><th>SUMMARY</th><th>COST</th></tr></thead><tbody>${runs}</tbody></table></section>`);
}

function setCaptainTab(name) {
  captainTab = name || "mission";
  if (captainTab === "inspector") captainTab = "orchestration";
  closeCaptainMore();
  if (captainTab === "chat") {
    cockpitState.view = "chat";
    cockpitState.picker = "";
  } else if (captainTab === "swarm") {
    cockpitState.view = "cockpit";
    cockpitState.picker = "swarm";
  } else if (captainTab === "council") {
    cockpitState.view = "cockpit";
    cockpitState.picker = "council";
  } else if (captainTab === "mission" || captainTab === "cockpit" || captainTab === "split" || captainTab === "terminal") {
    if (captainTab === "split") cockpitState.missionView = "split";
    if (captainTab === "terminal") cockpitState.missionView = "terminal";
    captainTab = captainTab === "cockpit" ? "mission" : (captainTab === "split" || captainTab === "terminal" ? "mission" : captainTab);
    cockpitState.view = "cockpit";
    cockpitState.picker = "";
    if (cockpitState.focusMode) setCaptainFocus(false);
  }
  for (const button of document.querySelectorAll("[data-captain-tab]")) {
    const tab = button.dataset.captainTab;
    button.classList.toggle("is-active", tab === captainTab || (tab === "inspector" && captainTab === "orchestration"));
  }
  const cockpitPane = $("captain-cockpit");
  if (cockpitPane) cockpitPane.hidden = !captainPaneVisible();
  if ($("captain-pane-costs")) $("captain-pane-costs").hidden = captainTab !== "costs";
  if ($("captain-pane-queue")) $("captain-pane-queue").hidden = captainTab !== "queue";
  if ($("captain-pane-events")) $("captain-pane-events").hidden = captainTab !== "events";
  if ($("captain-pane-results")) $("captain-pane-results").hidden = captainTab !== "results";
  if ($("captain-pane-orchestration")) $("captain-pane-orchestration").hidden = captainTab !== "orchestration";
  if ($("captain-pane-skills")) $("captain-pane-skills").hidden = captainTab !== "skills";
  if ($("captain-pane-memories")) $("captain-pane-memories").hidden = captainTab !== "memories";
  if (captainTab === "skills" || captainTab === "memories" || captainTab === "orchestration") paintCaptainLibrary();
  if (captainTab === "queue") loadCaptainQueue().catch(() => {});
  if (captainTab === "results") loadCaptainResults().catch(() => {});
  if (captainPaneVisible()) {
    if (captainsViewOpen()) drawCaptains(captainsSnapshot);
    scheduleCockpitFit();
    if (cockpitPty.ws && cockpitPty.ws.readyState === 1) {
      cockpitPty.ws.send(JSON.stringify({ type: "redraw" }));
    }
  }
  if (captainTab === "costs") loadCostsView().catch((error) => {
    if ($("captain-error")) $("captain-error").textContent = error.message;
  });
  if (captainTab === "queue") loadCaptainQueue().catch(() => {});
  if (captainTab === "events") loadCaptainEvents().catch(() => {});
  if (captainTab === "results") loadCaptainResults().catch(() => {});
  if (captainTab === "orchestration") loadCaptainOrchestration().catch(() => {});
}

function costPresetRange(preset) {
  const today = new Date();
  const iso = (value) => value.toISOString().slice(0, 10);
  if (preset === "today") return { from: iso(today), to: iso(today) };
  if (preset === "7d") {
    const start = new Date(today);
    start.setUTCDate(start.getUTCDate() - 6);
    return { from: iso(start), to: iso(today) };
  }
  if (preset === "30d") {
    const start = new Date(today);
    start.setUTCDate(start.getUTCDate() - 29);
    return { from: iso(start), to: iso(today) };
  }
  return { from: "", to: "" };
}

function costsQuery() {
  const params = new URLSearchParams();
  if ($("costs-from") && $("costs-from").value) params.set("from", $("costs-from").value);
  if ($("costs-to") && $("costs-to").value) params.set("to", $("costs-to").value);
  params.set("source", ($("costs-source") && $("costs-source").value) || "all");
  if ($("costs-agent") && $("costs-agent").value.trim()) params.set("agent", $("costs-agent").value.trim());
  return params;
}

function breakdownTable(title, rows) {
  const body = Object.entries(rows || {}).map(([name, slot]) => {
    const item = slot && typeof slot === "object" ? slot : { cost_usd: slot };
    return `<tr><td>${escapeHtml(name)}</td><td>${money(item.cost_usd)}</td><td>${item.input_tokens || 0}</td><td>${item.output_tokens || 0}</td><td>${item.cache_read_tokens || 0}/${item.cache_write_tokens || 0}</td></tr>`;
  }).join("");
  return `<div class="costs-table-wrap"><h4>${escapeHtml(title)}</h4><table><thead><tr><th>Name</th><th>USD</th><th>In</th><th>Out</th><th>Cache</th></tr></thead><tbody>${body || "<tr><td colspan='5'>None</td></tr>"}</tbody></table></div>`;
}

async function loadCostsView() {
  const summary = await api("/api/costs/summary");
  paintCostReadouts(summary.compact || {});
  const cards = [
    ["Today", summary.today],
    ["7-Day", summary.last_7_days],
    ["30-Day", summary.last_30_days],
    ["All-Time Total", summary.all_time],
  ].map(([label, block]) => `<article class="costs-card"><h4>${label}</h4><p>${money(block && block.cost_usd)}</p><p class="hint">in ${block?.input_tokens || 0} · out ${block?.output_tokens || 0} · cache ${block?.cache_read_tokens || 0}/${block?.cache_write_tokens || 0}</p></article>`).join("");
  if ($("costs-summary-cards")) $("costs-summary-cards").innerHTML = cards;
  const params = costsQuery();
  const logs = await api(`/api/costs/logs?${params.toString()}&format=json`);
  const totals = logs.totals || {};
  if ($("costs-breakdown")) {
    $("costs-breakdown").innerHTML = breakdownTable("By agent / project", totals.by_agent) + breakdownTable("By model", totals.by_model);
  }
  const rows = (logs.logs || []).map((row) => `<tr>
    <td>${escapeHtml(row.ts || "")}</td>
    <td>${escapeHtml(row.source || "")}</td>
    <td>${escapeHtml(row.project || row.agent || "")}</td>
    <td>${escapeHtml(row.model || "")}</td>
    <td>${escapeHtml(row.provider || "")}</td>
    <td>${row.input_tokens || 0}/${row.output_tokens || 0}</td>
    <td>${money(row.cost_usd)}</td>
  </tr>`).join("");
  if ($("costs-log")) {
    $("costs-log").innerHTML = `<p class="hint">Range total ${money(totals.cost_usd)} · ${logs.count || 0} events</p>
      <table><thead><tr><th>Time</th><th>Source</th><th>Agent</th><th>Model</th><th>Provider</th><th>Tokens</th><th>Cost</th></tr></thead>
      <tbody>${rows || "<tr><td colspan='7'>No spend in this range.</td></tr>"}</tbody></table>`;
  }
}

async function loadCaptainQueue() {
  const data = await api("/api/captain/queue");
  const active = (data.active || data.queue || []).map((lane) => `<article class="queue-card"><header><strong>${escapeHtml(lane.name || lane.id || "")}</strong><span class="tree-status is-running">${escapeHtml(lane.status === "needs you" ? "Needs You" : "Running")}</span></header><p>${escapeHtml(lane.last_step || lane.prompt || "")}</p></article>`).join("");
  const idle = (data.idle || []).map((row) => `<article class="queue-card"><header><strong>${escapeHtml(row.name || row.id || "")}</strong><span class="tree-status is-${escapeHtml(row.status || "idle")}">${escapeHtml(row.status === "ready" ? "Ready" : "Idle")}</span></header><p>${escapeHtml(row.summary || "")}</p><div class="row">${row.preview_url ? `<a class="open-app" href="${escapeHtml(previewHref(row.preview_url))}" target="_blank" rel="noopener">Open Preview</a>` : ""}<button type="button" data-project-id="${escapeHtml(row.id || "")}">Inspect</button></div></article>`).join("");
  if ($("captain-queue")) {
    $("captain-queue").innerHTML = `<section class="queue-section"><h3>Active / Queued Jobs</h3>${active || `<p class="hint">No active jobs queued</p>`}</section><section class="queue-section"><h3>Idle Workspaces</h3>${idle || `<p class="hint">No idle workspaces.</p>`}</section>`;
  }
}

async function loadCaptainEvents() {
  const data = await api("/api/captain/events");
  const rows = (data.events || []).map((event) => `<li><span class="term-pill">${escapeHtml((event.direction || "outbound").toUpperCase())}</span> <strong>${escapeHtml(event.kind || "")}</strong> ${escapeHtml(event.ts || "")} · ${escapeHtml(event.detail || "")}</li>`).join("");
  if ($("captain-events")) $("captain-events").innerHTML = `<ul>${rows || "<li>No events yet.</li>"}</ul>`;
}

async function loadCaptainResults() {
  const scope = cockpitState.resultsScope || "today";
  const data = await api(`/api/captain/results?scope=${encodeURIComponent(scope)}`);
  const rows = (data.results || []).map((item) => `<article class="results-card"><header><strong>${escapeHtml(item.title || item.id || "")}</strong><span class="tree-status is-${escapeHtml(item.status === "ready" ? "ready" : "ready")}">${escapeHtml(item.status === "ready" ? "Ready" : (item.status || item.kind || "Ready"))}</span></header><p>${escapeHtml(item.detail || "")}</p><p class="hint">${escapeHtml(item.ts || "")} · ${money(item.cost_usd)} · ${escapeHtml(item.commit || "")} ${escapeHtml(item.verification || "")}</p>${item.preview_url ? `<a class="open-app" href="${escapeHtml(previewHref(item.preview_url))}" target="_blank" rel="noopener">Open Preview</a>` : ""}</article>`).join("");
  if ($("captain-results")) {
    $("captain-results").innerHTML = `<div class="results-filters"><button type="button" data-results-scope="today"${scope === "today" ? " class=\"is-active\"" : ""}>Today</button><button type="button" data-results-scope="all"${scope === "all" ? " class=\"is-active\"" : ""}>All Ready</button></div>${rows || `<p class="hint">No ready results in this view.</p>`}`;
  }
}

function cockpitPickerHtml() {
  if (!cockpitState.picker) return "";
  const chips = captainAgentChoices().map((agent) => `<button type="button" class="term-pill${terminalState.picked.includes(agent.id) ? " is-active" : ""}" data-captain-agent="${escapeHtml(agent.id)}">${escapeHtml(agent.name || agent.id)}</button>`).join("");
  const label = cockpitState.picker === "council" ? "Launch Council" : "Launch Swarm";
  return `<form id="cockpit-launch" class="info-card info-form"><div class="term-lanes"><button type="button" class="term-pill" data-captain-pick="all">Select All</button><button type="button" class="term-pill" data-captain-pick="clear">Clear</button>${chips}</div><label>${cockpitState.picker === "council" ? "Question" : "Mission"}<textarea name="prompt" rows="3" required>${escapeHtml(cockpitState.prompt)}</textarea></label><button type="submit">${label}</button></form>`;
}

function cockpitSessionName() {
  const active = String(terminalState.active || "").trim();
  if (!active) return "captain-main";
  if (active === "captain-main" || active === "global-cmd" || active.startsWith("lane-") || active.startsWith("agent-")) return active;
  return `lane-${active}`;
}

function cockpitAltHtml() {
  if (cockpitState.view === "chat") {
    const lines = (cockpitState.chat || []).map((line) => `<p>${escapeHtml(line)}</p>`).join("") || `<p class="hint">No captain notes yet.</p>`;
    return `<div class="cockpit-standby">${lines}</div>`;
  }
  const liveSwarm = (terminalState.swarms || []).find((swarm) => swarm.mode === "swarm" && Number((swarm.counts || {}).running) > 0) || (terminalState.swarms || []).find((swarm) => swarm.mode === "swarm");
  const liveCouncil = (terminalState.swarms || []).find((swarm) => swarm.mode === "council");
  if (cockpitState.picker === "council" && liveCouncil && !cockpitState.prompt) {
    const takes = (liveCouncil.takes || liveCouncil.lanes || []).map((row) => `<article class="swarm-card"><header><strong>${escapeHtml(row.agent || row.lane)}</strong></header><p>${escapeHtml(row.take || row.last_step || row.status || "")}</p></article>`).join("");
    return `<section><div class="term-head"><strong>Council Debate & Captain Verdict</strong></div><div class="cockpit-split">${takes}</div><section class="info-card"><h3>Captain Verdict</h3><pre class="swarm-tail">${escapeHtml(liveCouncil.verdict || liveCouncil.synthesis || "Waiting for council takes.")}</pre><button type="button" class="term-pill" data-council-dispatch="${escapeHtml(liveCouncil.swarm_id)}">Dispatch winning plan</button></section></section>`;
  }
  if (liveSwarm && cockpitState.split && (liveSwarm.lanes || []).length) {
    const panes = (liveSwarm.lanes || []).map((lane) => {
      const turn = Number(lane.max_turns) ? Math.min(100, Math.round((Number(lane.turn) || 0) / Number(lane.max_turns) * 100)) : 0;
      const tone = lane.status || "idle";
      return `<article class="cockpit-pane"><header class="term-head"><span class="term-dot is-${escapeHtml(tone)}"></span><strong>${escapeHtml(lane.agent || lane.lane)}</strong><span class="term-pill">${escapeHtml(lane.status || "")}</span><span class="hint">Turn ${lane.turn || 0}/${lane.max_turns || 0}</span></header><div class="swarm-bar"><i style="width:${turn}%"></i></div><pre class="swarm-tail">${escapeHtml(lane.output || "")}</pre><div class="term-head"><button type="button" class="term-pill" data-lane="${escapeHtml(lane.lane)}">Focus</button>${openAppHtml(lane.preview_url)}</div></article>`;
    }).join("");
    return `<div class="term-head"><button type="button" class="term-pill${cockpitState.split ? " is-active" : ""}" data-split="1">Split View</button><button type="button" class="term-pill" data-split="0">Single</button><button type="button" class="term-pill" data-swarm-stop="${escapeHtml(liveSwarm.swarm_id)}">Stop Swarm</button></div><div class="cockpit-split">${panes}</div>`;
  }
  return "";
}

function cockpitMainHtml() {
  const alt = cockpitAltHtml();
  if (alt) return alt;
  if (cockpitPty.fallback) {
    if (terminalState.active) {
      return `<pre id="cockpit-term" class="term-view">${escapeHtml(terminalState.output || "")}</pre>`;
    }
    const start = cockpitState.captainRunning ? "" : `<div class="cockpit-standby"><p>Captain · Stopped</p><button type="button" class="term-pill" data-captain-start>Start Captain</button><p class="hint">Existing lanes and previews stay available. The live omp terminal stays attached below.</p></div>`;
    return `${start}<div class="cockpit-omp term-shell"><pre id="cockpit-term-view" class="term-view is-live" tabindex="0" aria-label="Live omp terminal">${escapeHtml(cockpitState.ompOutput || "")}</pre><div class="term-prompt-bar" data-term-focus="cockpit"><span class="term-prompt-prefix">builder@sandbox:/workspace $</span><span id="cockpit-term-typed" class="term-prompt-typed">${escapeHtml(cockpitTermLine)}</span><span class="term-cursor" aria-hidden="true"></span></div><input id="cockpit-term-keys" class="term-keys" autocomplete="off" autocapitalize="off" spellcheck="false" aria-label="Captain terminal input"></div>`;
  }
  return cockpitTermShellHtml();
}

function cockpitTermShellHtml() {
  const session = cockpitSessionName();
  const latency = cockpitPty.latency ? `${cockpitPty.latency} ms` : "—";
  return `<div id="cockpit-xterm-wrap" class="cockpit-xterm-wrap">
    <div id="cockpit-orch-strip" class="cockpit-orch-strip"></div>
    <div class="cockpit-term-meta">
      <span id="cockpit-session-pill" class="cockpit-session-pill">${escapeHtml(session)}</span>
      <span id="cockpit-latency-pill" class="cockpit-latency-pill">${escapeHtml(latency)}</span>
    </div>
    <div id="cockpit-xterm" class="cockpit-xterm" aria-label="Captain terminal"></div>
    <pre id="cockpit-fallback-view" class="term-view" hidden></pre>
    <div class="cockpit-touch-keys" role="toolbar" aria-label="Terminal keys">
      <button type="button" data-pty-key="esc">Esc</button>
      <button type="button" data-pty-key="tab">Tab</button>
      <button type="button" data-pty-key="ctrlc">Ctrl+C</button>
      <button type="button" data-pty-key="up">↑</button>
      <button type="button" data-pty-key="down">↓</button>
      <button type="button" data-pty-key="enter">Enter</button>
      <button type="button" data-pty-key="clear">Clear</button>
    </div>
  </div>`;
}

function cockpitSkillsHtml() {
  const rows = (cockpitState.skills || []).map((skill) => {
    const preview = cockpitState.skillPreview === skill.id ? `<pre class="cockpit-preview">${escapeHtml(skill.title || skill.id)}</pre>` : "";
    return `<div class="rail-row cockpit-skill"><button type="button" class="rail-name" data-captain-skill="${escapeHtml(skill.id)}">${escapeHtml(skill.title || skill.id)}</button><button type="button" class="rail-icon" data-captain-skill-send="${escapeHtml(skill.trigger || skill.command || skill.id)}" title="Send" aria-label="Send skill">Send</button>${preview}</div>`;
  }).join("") || `<p class="hint">No skills found.</p>`;
  return rows;
}

function cockpitMemoriesHtml() {
  const brief = cockpitState.missionBrief ? `<article class="mission-brief"><h4>Reconciled Mission Brief</h4><pre>${escapeHtml(cockpitState.missionBrief)}</pre></article>` : "";
  const rows = (cockpitState.memories || []).map((item) => {
    const preview = cockpitState.memoryPreview === item.id ? `<pre class="cockpit-preview">${escapeHtml(item.preview || item.path || "")}</pre>` : "";
    return `<div class="rail-row cockpit-memory"><button type="button" class="rail-name" data-captain-memory="${escapeHtml(item.id)}">${escapeHtml(item.title || item.id)}</button><button type="button" class="rail-icon" data-captain-memory-send="${escapeHtml(item.inject || ("@" + (item.path || item.id)))}" title="Insert" aria-label="Insert memory">Insert</button>${preview}</div>`;
  }).join("") || `<p class="hint">No context files yet.</p>`;
  return `${brief}<form id="mission-memory-form" class="mission-memory-form"><input name="text" placeholder="Add a mission instruction" autocomplete="off"><button type="submit">Append</button></form>${rows}`;
}

function disconnectCockpitPty() {
  cockpitPty.closing = true;
  if (cockpitPty.pingTimer) window.clearInterval(cockpitPty.pingTimer);
  cockpitPty.pingTimer = 0;
  if (cockpitPty.fitTimer) window.clearTimeout(cockpitPty.fitTimer);
  cockpitPty.fitTimer = 0;
  if (cockpitPty.ws) {
    try { cockpitPty.ws.close(); } catch (error) { /* ignore */ }
  }
  cockpitPty.ws = null;
  cockpitPty.connected = false;
  cockpitPty.opening = false;
}

function paintCockpitLatency() {
  const pill = $("cockpit-latency-pill");
  if (pill) pill.textContent = cockpitPty.latency ? `${cockpitPty.latency} ms` : "—";
  const session = $("cockpit-session-pill");
  if (session) session.textContent = cockpitPty.session || cockpitSessionName();
}

function cockpitHostReady(host) {
  if (!host || host.hidden) return false;
  const rect = host.getBoundingClientRect();
  return rect.width >= 40 && rect.height >= 40;
}

function scheduleCockpitFit() {
  if (cockpitPty.fitTimer) window.clearTimeout(cockpitPty.fitTimer);
  const run = () => fitCockpitPty();
  requestAnimationFrame(() => {
    run();
    requestAnimationFrame(run);
  });
  cockpitPty.fitTimer = window.setTimeout(run, 80);
  window.setTimeout(run, 220);
  window.setTimeout(() => {
    run();
    if (cockpitPty.ws && cockpitPty.ws.readyState === 1) {
      cockpitPty.ws.send(JSON.stringify({ type: "redraw" }));
    }
  }, 480);
}

function fitCockpitPty() {
  const host = $("cockpit-xterm");
  if (!cockpitPty.fit || !cockpitPty.term || !cockpitHostReady(host)) return;
  try {
    cockpitPty.fit.fit();
  } catch (error) {
    return;
  }
  if (cockpitPty.ws && cockpitPty.ws.readyState === 1 && cockpitPty.term.cols > 1 && cockpitPty.term.rows > 0) {
    cockpitPty.ws.send(JSON.stringify({ type: "resize", cols: cockpitPty.term.cols, rows: cockpitPty.term.rows }));
  }
}

function sendCockpitPty(data) {
  if (cockpitPty.fallback) return false;
  if (!cockpitPty.ws || cockpitPty.ws.readyState !== 1) return false;
  cockpitPty.ws.send(data);
  return true;
}

function injectCockpitPty(text) {
  const payload = String(text || "");
  if (!payload) return;
  if (sendCockpitPty(payload)) {
    if (cockpitPty.term) cockpitPty.term.focus();
    return;
  }
  cockpitState.command = payload;
  const field = document.querySelector("#cockpit-send input[name='text']");
  if (field) field.value = payload;
}

function enableCockpitFallback() {
  cockpitPty.fallback = true;
  disconnectCockpitPty();
  const host = $("cockpit-xterm");
  if (host) host.hidden = true;
  const fallback = $("cockpit-fallback-view");
  if (fallback) {
    fallback.hidden = false;
    fallback.textContent = cockpitState.ompOutput || terminalState.output || "";
  }
}

function mountCockpitTerm() {
  const host = $("cockpit-xterm");
  if (!host || typeof Terminal === "undefined") {
    enableCockpitFallback();
    return false;
  }
  if (cockpitPty.term && host.contains(cockpitPty.term.element)) {
    fitCockpitPty();
    return false;
  }
  if (cockpitPty.term) {
    try { cockpitPty.term.dispose(); } catch (error) { /* ignore */ }
  }
  const term = new Terminal({
    cursorBlink: true,
    convertEol: true,
    fontFamily: "ui-monospace, SFMono-Regular, Menlo, Consolas, monospace",
    fontSize: window.innerWidth <= 860 ? 12 : 13,
    scrollback: 8000,
    theme: {
      background: "#0c0c0c",
      foreground: "#d7d7d7",
      cursor: "#9ff6fb",
      cursorAccent: "#0c0c0c",
      selectionBackground: "#264f4f",
      black: "#0c0c0c",
      red: "#f07178",
      green: "#8fbf9a",
      yellow: "#e8b85c",
      blue: "#7aa2f7",
      magenta: "#c792ea",
      cyan: "#9ff6fb",
      white: "#d7d7d7",
    },
  });
  const FitCtor = (typeof FitAddon !== "undefined" && (FitAddon.FitAddon || FitAddon)) || null;
  const fit = FitCtor ? new FitCtor() : null;
  if (fit) term.loadAddon(fit);
  term.open(host);
  bindTermClipboard(term);
  host.addEventListener("click", () => term.focus());
  host.addEventListener("wheel", (event) => {
    event.stopPropagation();
  }, { passive: true });
  term.onData((data) => { sendCockpitPty(data); });
  cockpitPty.term = term;
  cockpitPty.fit = fit;
  if (cockpitPty.resizeObs) cockpitPty.resizeObs.disconnect();
  if (typeof ResizeObserver !== "undefined") {
    cockpitPty.resizeObs = new ResizeObserver(() => fitCockpitPty());
    cockpitPty.resizeObs.observe(host);
  }
  fitCockpitPty();
  scheduleCockpitFit();
  return true;
}

function connectCockpitPty(session) {
  const name = session || cockpitSessionName();
  if (cockpitPty.fallback) return;
  if (typeof Terminal === "undefined") {
    enableCockpitFallback();
    return;
  }
  const remounted = mountCockpitTerm();
  if (!remounted && cockpitPty.connected && cockpitPty.session === name && cockpitPty.ws && cockpitPty.ws.readyState <= 1) return;
  disconnectCockpitPty();
  cockpitPty.closing = false;
  cockpitPty.session = name;
  cockpitPty.opening = true;
  paintCockpitLatency();
  const cols = (cockpitPty.term && cockpitPty.term.cols) || 80;
  const rows = (cockpitPty.term && cockpitPty.term.rows) || 24;
  const proto = location.protocol === "https:" ? "wss:" : "ws:";
  const url = `${proto}//${location.host}/api/captain/ws/pty?session=${encodeURIComponent(name)}&cols=${cols}&rows=${rows}`;
  let socket;
  try {
    socket = new WebSocket(url);
  } catch (error) {
    enableCockpitFallback();
    return;
  }
  socket.binaryType = "arraybuffer";
  cockpitPty.ws = socket;
  const failTimer = window.setTimeout(() => {
    if (!cockpitPty.connected) enableCockpitFallback();
  }, 2500);
  socket.addEventListener("open", () => {
    cockpitPty.connected = true;
    cockpitPty.opening = false;
    cockpitPty.retries = 0;
    window.clearTimeout(failTimer);
    if (cockpitPty.term) cockpitPty.term.reset();
    fitCockpitPty();
    scheduleCockpitFit();
    if (cockpitPty.pingTimer) window.clearInterval(cockpitPty.pingTimer);
    cockpitPty.pingTimer = window.setInterval(() => {
      if (!cockpitPty.ws || cockpitPty.ws.readyState !== 1) return;
      cockpitPty.ws.send(JSON.stringify({ type: "ping", t: Date.now() }));
    }, 2000);
    socket.send(JSON.stringify({ type: "ping", t: Date.now() }));
    socket.send(JSON.stringify({ type: "redraw" }));
    paintCockpitLatency();
  });
  socket.addEventListener("message", (event) => {
    if (typeof event.data === "string") {
      if (event.data.startsWith("{")) {
        try {
          const message = JSON.parse(event.data);
          if (message && message.type === "pong") {
            const sent = Number(message.t) || 0;
            cockpitPty.latency = sent ? Math.max(0, Date.now() - sent) : cockpitPty.latency;
            paintCockpitLatency();
            return;
          }
          if (message && (message.type === "ready" || message.type === "resize" || message.type === "redraw")) return;
          if (message && message.type === "error") {
            enableCockpitFallback();
            return;
          }
        } catch (error) {
          /* terminal text */
        }
      }
      if (cockpitPty.term) cockpitPty.term.write(event.data);
      return;
    }
    const bytes = event.data instanceof ArrayBuffer ? new Uint8Array(event.data) : event.data;
    if (cockpitPty.term) cockpitPty.term.write(bytes);
  });
  socket.addEventListener("close", () => {
    window.clearTimeout(failTimer);
    if (cockpitPty.ws === socket) {
      cockpitPty.connected = false;
      cockpitPty.ws = null;
      if (cockpitPty.closing || cockpitPty.fallback || !captainsViewOpen()) return;
      cockpitPty.retries = (cockpitPty.retries || 0) + 1;
      if (cockpitPty.retries <= 4) {
        window.setTimeout(() => {
          if (!cockpitPty.fallback && captainsViewOpen()) connectCockpitPty(cockpitPty.session || cockpitSessionName());
        }, 200 * cockpitPty.retries);
        return;
      }
      enableCockpitFallback();
    }
  });
  socket.addEventListener("error", () => {
    window.clearTimeout(failTimer);
    if (cockpitPty.closing) return;
    if ((cockpitPty.retries || 0) < 4) return;
    enableCockpitFallback();
  });
}

function paintCockpitSidebar() {
  paintProjectTree();
  paintProjectTabs();
  paintMissionPanel();
  applyMissionView();
}

function applyMissionView() {
  const main = document.querySelector(".cockpit-main");
  if (!main) return;
  const view = cockpitState.missionView || "split";
  main.classList.remove("is-split", "is-mission", "is-terminal", "is-focus", "is-full", "is-grid4", "is-grid6");
  main.classList.add(`is-${view}`);
  if (view === "focus") setCaptainFocus(true);
  const body = document.querySelector(".cockpit-body");
  if (body) body.classList.toggle("is-rail-collapsed", Boolean(cockpitState.railCollapsed) || view === "mission" && false);
  paintMosaicGrid();
  applyCaptainPanes();
  scheduleCockpitFit();
}

const mosaicTerms = {};
let mosaicSignature = "";

function laneSessionName(lane) {
  const raw = String((lane && (lane.tmux_session || lane.session || lane.name || lane.id)) || "").trim();
  if (!raw || raw === "captain-main") return raw;
  return raw.startsWith("lane-") || raw.startsWith("agent-") ? raw : `lane-${raw}`;
}

function mosaicLaneRows() {
  const rows = [];
  const seen = new Set(["captain-main"]);
  const add = (lane) => {
    const id = laneSessionName(lane);
    if (!id || seen.has(id)) return;
    seen.add(id);
    rows.push({
      id,
      title: lane.name || lane.id || id,
      status: lane.status || "idle",
      detail: lane.command || lane.current_task || lane.output || "",
      command: lane.command || "",
    });
  };
  for (const session of ((cockpitState.orchestration || {}).tmux_sessions || [])) add(session);
  for (const lane of (cockpitState.cockpitLanes || terminalState.lanes || [])) add(lane);
  for (const project of ((cockpitState.orchestration || {}).projects || [])) {
    for (const lane of (project.lanes || [])) add(lane);
  }
  return rows;
}

function mosaicSlots() {
  const projects = ((cockpitState.orchestration || {}).projects || []);
  const rank = (row) => {
    const status = String(row.status || "").toLowerCase();
    if (["running", "working", "live"].includes(status)) return 0;
    if (row.command || row.detail) return 1;
    return 2;
  };
  const ordered = mosaicLaneRows().slice().sort((a, b) => rank(a) - rank(b));
  const slots = [{ id: "captain-main", title: "captain-main", status: cockpitState.captainRunning ? "running" : "idle", detail: "Captain", live: true }];
  for (const lane of ordered) {
    const status = String(lane.status || "idle").toLowerCase();
    const idleShell = ["", "bash", "sh", "zsh", "dash"].includes(String(lane.command || "").toLowerCase());
    const live = ["running", "working", "live"].includes(status) || (Boolean(lane.detail) && !idleShell);
    slots.push({ id: lane.id, title: lane.title, status: lane.status || "idle", detail: lane.detail || "", live });
  }
  for (const project of projects) {
    if (slots.length >= 6) break;
    if (!slots.some((row) => row.id === project.id)) {
      slots.push({ id: project.id, title: project.title || project.name, status: project.status || "idle", detail: project.summary || "", live: false });
    }
  }
  return slots;
}

function missionStripHtml() {
  const projects = ((cockpitState.orchestration || {}).projects || []);
  const active = projects.find((row) => row.status === "running" || row.status === "needs_you") || projects[0] || {};
  const running = mosaicLaneRows().filter((row) => ["running", "working", "live"].includes(String(row.status || "").toLowerCase())).length;
  const progress = active.progress || {};
  return `<div class="mosaic-mission-strip"><strong>${escapeHtml(active.title || active.name || "No active project")}</strong><span>${escapeHtml(String(progress.done || 0))}/${escapeHtml(String(progress.total || 0))} · ${running} live lanes</span><span>${escapeHtml(active.summary || active.status || "Ready")}</span></div>`;
}

function paintMosaicGrid() {
  const main = document.querySelector(".cockpit-main");
  if (!main) return;
  let host = $("captain-mosaic");
  const view = cockpitState.missionView || "split";
  if (view !== "grid4" && view !== "grid6") {
    if (host) host.hidden = true;
    disposeMosaicTerms();
    mosaicSignature = "";
    return;
  }
  if (!host) {
    host = document.createElement("div");
    host.id = "captain-mosaic";
    host.className = "captain-mosaic-grid";
    main.insertBefore(host, $("mission-panel"));
  }
  host.hidden = false;
  host.className = "captain-mosaic-grid";
  const count = view === "grid6" ? 6 : 4;
  const slots = mosaicSlots();
  const signature = `${view}:${slots.slice(0, count).map((row) => row.id + ":" + (row.live ? "1" : "0")).join("|")}`;
  if (signature === mosaicSignature && host.querySelector(".mosaic-pane")) {
    const strip = host.querySelector(".mosaic-mission-strip");
    if (strip) strip.outerHTML = missionStripHtml();
    mountMosaicTerms();
    return;
  }
  disposeMosaicTerms();
  mosaicSignature = signature;
  const panes = [missionStripHtml()];
  for (let i = 0; i < count; i += 1) {
    const slot = slots[i];
    if (!slot || (!slot.live && slot.id !== "captain-main")) {
      panes.push(`<article class="mosaic-pane is-ready"><header><strong>${escapeHtml((slot && slot.title) || "Ready slot")}</strong><span class="tree-status is-idle">Ready</span></header><div class="mosaic-ready"><p>No live output yet. Focus Captain or send a command.</p><button type="button" data-mosaic-focus="captain-main">Focus Captain</button></div><form class="mosaic-input" data-mosaic-session="${escapeHtml((slot && slot.id) || "captain-main")}"><input name="text" placeholder="Send to this tile" autocomplete="off"><button type="submit">Send</button></form></article>`);
      continue;
    }
    panes.push(`<article class="mosaic-pane${slot.id === "captain-main" ? " is-captain" : ""}" data-mosaic-session="${escapeHtml(slot.id)}"><header><strong>${escapeHtml(slot.title)}</strong><span class="tree-status is-${escapeHtml(slot.status || "idle")}">${escapeHtml(statusWord(slot.status))}</span></header><div class="mosaic-term" data-mosaic-term="${escapeHtml(slot.id)}"></div><form class="mosaic-input" data-mosaic-session="${escapeHtml(slot.id)}"><input name="text" placeholder="Send to ${escapeHtml(slot.title)}" autocomplete="off"><button type="submit">Send</button></form></article>`);
  }
  host.innerHTML = panes.join("");
  mountMosaicTerms();
}

function bindTermClipboard(term) {
  if (!term || term._herdzClipboard) return;
  term._herdzClipboard = true;
  term.attachCustomKeyEventHandler((event) => {
    const key = String(event.key || "").toLowerCase();
    const mod = event.ctrlKey || event.metaKey;
    if (!mod) return true;
    if (key === "c") {
      const selected = term.getSelection ? term.getSelection() : "";
      if (selected) {
        if (event.type === "keydown" && navigator.clipboard) navigator.clipboard.writeText(selected).catch(() => {});
        return false;
      }
      if (event.shiftKey || event.metaKey) return false;
      return true;
    }
    if (key === "v") {
      if (event.type === "keydown" && navigator.clipboard) {
        navigator.clipboard.readText().then((text) => {
          if (text) term.paste(text);
        }).catch(() => {});
      }
      return false;
    }
    return true;
  });
}

function disposeMosaicTerms() {
  for (const key of Object.keys(mosaicTerms)) {
    const row = mosaicTerms[key];
    try { if (row.ws) row.ws.close(); } catch (error) { /* ignore */ }
    try { if (row.term) row.term.dispose(); } catch (error) { /* ignore */ }
    delete mosaicTerms[key];
  }
}

function mountMosaicTerms() {
  if (typeof Terminal === "undefined") return;
  for (const host of document.querySelectorAll("[data-mosaic-term]")) {
    const session = host.dataset.mosaicTerm;
    if (!session) continue;
    if (mosaicTerms[session] && host.contains(mosaicTerms[session].term && mosaicTerms[session].term.element)) continue;
    const term = new Terminal({
      cursorBlink: true,
      convertEol: true,
      fontFamily: "ui-monospace, SFMono-Regular, Menlo, Consolas, monospace",
      fontSize: 11,
      scrollback: 8000,
      theme: { background: "#0c0c0c", foreground: "#d7d7d7", cursor: "#9ff6fb" },
    });
    const FitCtor = (typeof FitAddon !== "undefined" && (FitAddon.FitAddon || FitAddon)) || null;
    const fit = FitCtor ? new FitCtor() : null;
    if (fit) term.loadAddon(fit);
    term.open(host);
    bindTermClipboard(term);
    host.addEventListener("click", () => term.focus());
    const proto = location.protocol === "https:" ? "wss:" : "ws:";
    const ws = new WebSocket(`${proto}//${location.host}/api/captain/ws/pty?session=${encodeURIComponent(session)}&cols=80&rows=16`);
    ws.binaryType = "arraybuffer";
    ws.addEventListener("open", () => {
      ws.send(JSON.stringify({ type: "redraw" }));
      try { if (fit) fit.fit(); } catch (error) { /* ignore */ }
    });
    ws.addEventListener("message", (event) => {
      if (typeof event.data === "string") {
        if (event.data.startsWith("{")) {
          try {
            const message = JSON.parse(event.data);
            if (message && ["ready", "pong", "resize", "redraw"].includes(message.type)) return;
          } catch (error) {
            /* terminal text */
          }
        }
        term.write(event.data);
        return;
      }
      const bytes = event.data instanceof ArrayBuffer ? new Uint8Array(event.data) : event.data;
      term.write(bytes);
    });
    term.onData((data) => {
      if (ws.readyState === 1) ws.send(data);
    });
    mosaicTerms[session] = { term, fit, ws };
    try { if (fit) fit.fit(); } catch (error) { /* ignore */ }
  }
}

function paintCockpitSidebarLegacy() {
  const host = $("cockpit-spaces");
  if (!host) return;
  const lanes = (cockpitState.cockpitLanes && cockpitState.cockpitLanes.length) ? cockpitState.cockpitLanes : terminalState.lanes;
  const collapsed = Boolean(cockpitState.railCollapsed);
  host.classList.toggle("is-collapsed", collapsed);
  const body = $("cockpit-spaces")?.closest(".cockpit-body");
  if (body) body.classList.toggle("is-rail-collapsed", collapsed);
  if (collapsed) {
    setHtmlPreservingScroll(host, `<button type="button" class="rail-icon" id="cockpit-rail-toggle" title="Expand rail" aria-label="Expand rail">»</button>`);
    return;
  }
  setHtmlPreservingScroll(host, `<div class="rail-head"><button type="button" class="rail-icon" id="cockpit-rail-toggle" title="Collapse rail" aria-label="Collapse rail">«</button></div>${railSectionHtml("spaces", "Spaces", captainSpacesHtml())}${railSectionHtml("lanes", "Agents / Lanes", captainLanesHtml(lanes), `<button type="button" class="rail-icon rail-add" id="lane-add" title="Add lane">+</button>`)}`);
}

function paintCaptainChrome() {
  const running = Boolean(cockpitState.captainRunning);
  const paused = Boolean(cockpitState.lanesPaused);
  const dot = $("captain-status-dot");
  if (dot) dot.classList.toggle("is-on", running && !paused);
  const startBtn = $("captain-start");
  if (startBtn) startBtn.hidden = running;
  const inspector = $("captain-inspector");
  if (inspector) inspector.setAttribute("aria-pressed", cockpitState.inspectorPeek ? "true" : "false");
  const focus = $("captain-focus");
  if (focus) {
    focus.setAttribute("aria-pressed", cockpitState.focusMode ? "true" : "false");
    focus.textContent = cockpitState.focusMode ? "Exit Focus" : "Focus";
  }
  document.body.classList.toggle("captain-open", captainsViewOpen());
  document.body.classList.toggle("captain-fullscreen", Boolean(cockpitState.focusMode && captainsViewOpen()));
}

function setCaptainInspector(open) {
  cockpitState.inspectorPeek = Boolean(open);
  if (!$("info-panel")) return;
  if (open && window.innerWidth > 960) {
    $("info-panel").hidden = false;
    $("app")?.classList.add("has-info");
    $("info-toggle")?.setAttribute("aria-pressed", "true");
    loadInfo().catch(() => {});
  } else {
    $("info-panel").hidden = true;
    $("app")?.classList.remove("has-info");
    $("info-toggle")?.setAttribute("aria-pressed", "false");
  }
  paintCaptainChrome();
  scheduleCockpitFit();
}

function setCaptainFocus(on) {
  cockpitState.focusMode = Boolean(on);
  paintCaptainChrome();
  scheduleCockpitFit();
}

function leaveCaptainChrome() {
  cockpitState.inspectorPeek = false;
  cockpitState.focusMode = false;
  document.body.classList.remove("captain-open", "captain-fullscreen", "captain-controls-open");
  applyInfo();
  refreshUsageToday().catch(() => {});
}

function drawCaptains(data) {
  captainsSnapshot = data || captainsSnapshot;
  const host = $("captain-cockpit");
  if (!host) return;
  const running = Boolean(cockpitState.captainRunning);
  const paused = Boolean(cockpitState.lanesPaused);
  const label = captainMobileViewport() ? "Captain" : (paused ? "Captain · Paused" : (running ? "Captain · Running" : "Captain · Stopped"));
  if ($("captain-run-label")) $("captain-run-label").textContent = label;
  paintCostReadouts(cockpitState.costs || {});
  paintCaptainChrome();
  const alt = cockpitAltHtml();
  const showingAlt = Boolean($("cockpit-alt") && $("cockpit-alt").innerHTML.trim());
  const hasTerm = Boolean($("cockpit-xterm-wrap") || $("cockpit-term-view") || $("cockpit-term"));
  const shellReady = Boolean($("cockpit-spaces") && $("cockpit-send") && $("mission-panel") && $("captain-mosaic") && $("rail-split"));
  const needsRebuild = !shellReady || Boolean(alt) !== showingAlt || (!alt && !hasTerm);
  if (needsRebuild) {
    host.innerHTML = `<div class="cockpit">
    <div class="cockpit-body">
      <aside class="cockpit-spaces" id="cockpit-spaces"></aside>
      <div class="pane-split" id="rail-split" title="Resize projects"></div>
      <div class="cockpit-main is-split"><div id="project-tabs" class="conv-tabs project-tabs" role="tablist" aria-label="Open projects"></div><div id="cockpit-picker">${cockpitPickerHtml()}</div><div id="cockpit-alt">${alt}</div><div id="captain-mosaic" class="captain-mosaic-grid" hidden></div><div id="mission-panel" class="mission-panel"></div>${alt ? "" : cockpitMainHtml()}<form id="cockpit-send" class="term-input mission-command"><div class="captain-mode-bar"><button type="button" data-exec-mode="standard"${cockpitState.execMode === "standard" ? " class=\"is-active\"" : ""}>Standard</button><button type="button" data-exec-mode="swarm"${cockpitState.execMode === "swarm" ? " class=\"is-active\"" : ""}>Swarm</button><button type="button" data-exec-mode="council"${cockpitState.execMode === "council" ? " class=\"is-active\"" : ""}>Council</button><button type="button" data-swarm-schedule="parallel"${cockpitState.swarmSchedule === "parallel" ? " class=\"is-active\"" : ""}>Parallel (Async)</button><button type="button" data-swarm-schedule="serial"${cockpitState.swarmSchedule === "serial" ? " class=\"is-active\"" : ""}>Serial</button></div><select id="command-target" aria-label="Command target"><option value="global">Captain (Global)</option></select><input name="text" value="${escapeHtml(cockpitState.command)}" placeholder="Send instruction, /swarm mission, or reply to Captain..." autocomplete="off"><button type="submit">Send</button></form></div>
    </div>
  </div>`;
  } else if (!needsRebuild) {
    const picker = $("cockpit-picker");
    if (picker) setHtmlPreservingScroll(picker, cockpitPickerHtml());
    const altHost = $("cockpit-alt");
    if (altHost) setHtmlPreservingScroll(altHost, alt);
    if (cockpitPty.fallback) {
      const fallback = $("cockpit-term-view") || $("cockpit-fallback-view") || $("cockpit-term");
      if (fallback) fallback.textContent = terminalState.active ? (terminalState.output || "") : (cockpitState.ompOutput || cockpitState.mainOutput || "");
    }
  }
  paintCockpitSidebar();
  paintCockpitLatency();
  paintOrchestrationStrip();
  paintCaptainLibrary();
  if (!alt && !cockpitPty.fallback && captainsViewOpen() && captainPaneVisible() && captainTab !== "chat") {
    connectCockpitPty(cockpitSessionName());
  }
}

async function loadCaptainOrchestration() {
  try {
    cockpitState.orchestration = await api("/api/captain/orchestration");
    cockpitState.orchAt = Date.now();
  } catch (error) {
    cockpitState.orchestration = cockpitState.orchestration || { idle: true, projects: [], workspaces: [], tmux_sessions: [], active_processes: [], recent_runs: [] };
  }
  if (!cockpitState.openProjects.length) cockpitState.openProjects = loadOpenProjects();
  if (!cockpitState.selectedProject) {
    const stored = (() => {
      try { return (JSON.parse(localStorage.getItem("cadu-captain-open-projects") || "{}") || {}).active || ""; } catch (error) { return ""; }
    })();
    const first = ((cockpitState.orchestration || {}).projects || [])[0];
    cockpitState.selectedProject = stored || (first && first.id) || "";
  }
  if (cockpitState.selectedProject) openProjectTab(cockpitState.selectedProject);
  const target = $("command-target");
  if (target) {
    const projects = ((cockpitState.orchestration || {}).projects || []);
    const current = cockpitState.commandTarget || "global";
    const html = `<option value="global">Captain (Global)</option>${projects.map((row) => `<option value="${escapeHtml(row.id)}">${escapeHtml(row.title || row.name)}</option>`).join("")}`;
    if (target.dataset.paintSig !== html) {
      target.innerHTML = html;
      target.dataset.paintSig = html;
    }
    target.value = current;
  }
  paintOrchestrationStrip();
  paintCaptainLibrary();
  paintCockpitSidebar();
  paintMosaicGrid();
}

async function refreshCaptainState() {
  try {
    const cloud = await api("/api/captain/status");
    terminalState.online = Boolean(cloud.container_running);
    terminalState.lanes = cloud.lanes || [];
    cockpitState.captainRunning = Boolean(cloud.captain_running);
    cockpitState.spaces = cloud.spaces || [];
    cockpitState.lanesPaused = Boolean(cloud.lanes_paused);
    cockpitState.costs = cloud.costs || cockpitState.costs || {};
    cockpitState.cockpitLanes = cloud.cockpit_lanes || cloud.lanes || [];
    paintMosaicGrid();
    cockpitState.telemetry = cloud.telemetry || cockpitState.telemetry || {};
    cockpitState.alerts = cloud.alerts || [];
    cockpitState.activeModel = cloud.active_model || cockpitState.activeModel;
    cockpitState.models = cloud.models || cockpitState.models || [];
    cockpitState.contextPct = Number((cloud.context || {}).context_pct || (cloud.telemetry || {}).context_pct || 0);
    paintCaptainAlerts();
    paintCaptainModel();
  } catch (error) {
    const lanes = await api("/api/captain/lanes");
    terminalState.online = Boolean(lanes.container_running);
    terminalState.lanes = lanes.lanes || [];
    cockpitState.captainRunning = Boolean(lanes.captain_running);
    cockpitState.spaces = lanes.spaces || [];
  }
  try {
    const costs = await api("/api/costs/summary");
    cockpitState.costs = costs.compact || cockpitState.costs || {};
    paintCostReadouts(cockpitState.costs);
  } catch (error) {
    paintCostReadouts(cockpitState.costs || {});
  }
  try {
    const skills = await api("/api/captain/skills");
    cockpitState.skills = skills.skills || [];
  } catch (error) {
    cockpitState.skills = cockpitState.skills || [];
  }
  try {
    const memories = await api("/api/captain/memories");
    cockpitState.memories = memories.memories || [];
    try {
      const mission = await api("/api/captain/mission-memory");
      cockpitState.missionBrief = mission.brief || "";
    } catch (error) {
      cockpitState.missionBrief = cockpitState.missionBrief || "";
    }
  } catch (error) {
    cockpitState.memories = cockpitState.memories || [];
  }
  if (!cockpitState.orchAt || Date.now() - cockpitState.orchAt > 5000) {
    await loadCaptainOrchestration();
  }
  if (cockpitPty.fallback || !cockpitPty.connected) {
    try {
      const omp = await api("/api/captain/main");
      cockpitState.ompOutput = omp.output || "";
      cockpitState.mainOutput = omp.output || cockpitState.mainOutput || "";
    } catch (error) {
      cockpitState.ompOutput = cockpitState.ompOutput || "";
    }
  }
  try {
    const groups = await api("/api/captain/swarms");
    terminalState.swarms = groups.swarms || [];
  } catch (error) {
    terminalState.swarms = terminalState.swarms || [];
  }
  if ((cockpitPty.fallback || !cockpitPty.connected) && cockpitState.captainRunning && terminalState.online) {
    try {
      const main = await api("/api/captain/main");
      cockpitState.mainOutput = main.output || "";
    } catch (error) {
      cockpitState.mainOutput = "";
    }
  } else if (!cockpitState.captainRunning) {
    cockpitState.mainOutput = "";
  }
  if ((cockpitPty.fallback || !cockpitPty.connected) && terminalState.active) {
    try {
      const lane = await api(`/api/captain/lanes/${encodeURIComponent(terminalState.active)}/output?lines=120`);
      terminalState.output = lane.output || "";
    } catch (error) {
      terminalState.output = "";
    }
  }
  syncSwarmPoll();
}

async function refreshCaptains() {
  let data = captainsSnapshot;
  try {
    data = await api("/api/captains");
  } catch (error) {
    data = captainsSnapshot.captains ? captainsSnapshot : { captains: [], tasks: [] };
  }
  await refreshCaptainState();
  if (captainsViewOpen()) drawCaptains(data);
  if (infoState.tab === "terminal" && !$("info-panel").hidden) {
    refreshTerminal().catch(() => {});
  }
}

async function openCaptainCockpit() {
  document.body.dataset.agent = "captain";
  showChatChrome(false);
  $("settings").hidden = true;
  $("connections").hidden = true;
  $("skills-page").hidden = true;
  if ($("global-cmd")) $("global-cmd").hidden = true;
  setGlobalTermActive(false);
  $("captains").hidden = false;
  cockpitPty.fallback = false;
  $("agent-name").textContent = "Captain";
  $("agent-desc").textContent = "Cockpit";
  setCaptainTab(captainTab || "mission");
  if (captainMobileViewport()) {
    cockpitState.railCollapsed = true;
    document.body.classList.remove("captain-controls-open");
    const toggle = $("captain-controls-toggle");
    if (toggle) toggle.setAttribute("aria-expanded", "false");
  }
  setCaptainLayout(cockpitState.missionView || "split");
  $("sidebar").classList.remove("is-open");
  markOpened("captain");
  if ($("top-global-term")) $("top-global-term").classList.remove("is-active");
  cockpitState.inspectorPeek = false;
  setCaptainInspector(false);
  paintCaptainChrome();
  refreshUsageToday().catch(() => {});
  drawAgents("captain");
  stopCaptains();
  try {
    await refreshCaptains();
    $("captain-error").textContent = "";
    captainTimer = window.setInterval(() => {
      if (document.hidden) return;
      refreshCaptains().catch((error) => {
        $("captain-error").textContent = error.message;
      });
    }, 1000);
  } catch (error) {
    $("captain-error").textContent = error.message;
  }
}

function setGlobalTermActive(active) {
  const tab = $("top-global-term");
  if (!tab) return;
  tab.classList.toggle("is-active", active);
  tab.setAttribute("aria-expanded", active ? "true" : "false");
}

function placeGlobalTermOverlay() {
  const page = $("global-cmd");
  const bar = document.querySelector(".chat-bar");
  if (!page || !bar || page.hidden) return;
  page.style.top = `${Math.round(bar.offsetHeight)}px`;
}

function closeGlobalCmd() {
  if ($("global-cmd")) $("global-cmd").hidden = true;
  setGlobalTermActive(false);
  if (globalTermPoll) {
    window.clearInterval(globalTermPoll);
    globalTermPoll = 0;
  }
}

async function openGlobalCmd() {
  // Overlay on top of whatever is open: keep the header, chat and right sidebar as they are.
  if (globalCmdOpen()) {
    closeGlobalCmd();
    return;
  }
  $("global-cmd").hidden = false;
  placeGlobalTermOverlay();
  setGlobalTermActive(true);
  globalTermLine = "";
  await refreshGlobalCmd();
  startGlobalTermPoll();
  if ($("global-term-keys")) $("global-term-keys").focus();
}

async function refreshGlobalCmd() {
  const host = $("global-cmd-view");
  if (!host) return;
  const data = await api("/api/captain/global-terminal");
  const keep = document.activeElement && host.contains(document.activeElement) && document.activeElement.tagName === "INPUT";
  const draft = keep ? document.activeElement.value : "";
  const existing = $("global-term-view");
  if (existing && $("global-term-keys")) {
    existing.textContent = data.output || "";
    existing.scrollTop = existing.scrollHeight;
    const typed = $("global-term-typed");
    if (typed) typed.textContent = globalTermLine;
    if (document.activeElement && (document.activeElement.id === "global-term-view" || document.activeElement.id === "global-term-keys")) {
      document.activeElement.focus();
    }
    return;
  }
  host.innerHTML = `<div class="global-term term-shell"><pre id="global-term-view" class="term-view is-live" tabindex="0" aria-label="Global Terminal">${escapeHtml(data.output || "")}</pre><div class="term-prompt-bar" data-term-focus="global"><span class="term-prompt-prefix">builder@sandbox:/workspace $</span><span id="global-term-typed" class="term-prompt-typed">${escapeHtml(globalTermLine)}</span><span class="term-cursor" aria-hidden="true"></span></div><input id="global-term-keys" class="term-keys" autocomplete="off" autocapitalize="off" spellcheck="false" aria-label="Terminal input"></div>`;
  const view = $("global-term-view");
  if (view) view.scrollTop = view.scrollHeight;
  if (keep && $("global-term-keys")) $("global-term-keys").focus();
}

$("mcp-token-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  try {
    const created = await api("/api/mcp-tokens", {
      method: "POST",
      body: JSON.stringify({ name: $("mcp-token-name").value.trim(), scope: $("mcp-token-scope").value }),
    });
    $("mcp-token-once").hidden = false;
    $("mcp-token-once").textContent = `Copy this token now. It is not shown again: ${created.token}`;
    $("mcp-token-error").textContent = "";
    event.target.reset();
    await loadHubTokens();
  } catch (error) {
    $("mcp-token-error").textContent = error.message;
  }
});

$("mcp-token-list").addEventListener("click", async (event) => {
  const button = event.target.closest("[data-revoke-token]");
  if (!button) return;
  if (!window.confirm("Revoke this token?")) return;
  try {
    await api(`/api/mcp-tokens/${button.dataset.revokeToken}/revoke`, { method: "POST", body: "{}" });
    $("mcp-token-error").textContent = "";
    await loadHubTokens();
  } catch (error) {
    $("mcp-token-error").textContent = error.message;
  }
});

$("open-skills").addEventListener("click", () => {
  openSkills().catch((error) => {
    $("skills-error").textContent = error.message;
  });
});

$("skills-page").addEventListener("click", async (event) => {
  const button = event.target.closest("button[data-revert]");
  if (!button) return;
  try {
    await api("/api/hermes-skills", { method: "POST", body: JSON.stringify({ revert: button.dataset.revert }) });
    await openSkills();
  } catch (error) {
    $("skills-error").textContent = error.message;
  }
});

$("skills-compare").addEventListener("submit", async (event) => {
  event.preventDefault();
  try {
    const data = await api(`/api/hermes-skills/compare?agent=${encodeURIComponent($("skills-compare-agent").value)}&skill=${encodeURIComponent($("skills-compare-skill").value)}`);
    $("skills-compare-out").innerHTML = compareHtml(data);
    $("skills-error").textContent = "";
  } catch (error) {
    $("skills-error").textContent = error.message;
  }
});

$("open-captains").addEventListener("click", () => {
  openCaptainCockpit().catch((error) => {
    $("captain-error").textContent = error.message;
  });
});

$("open-global-cmd").addEventListener("click", () => {
  openGlobalCmd().catch((error) => {
    $("global-cmd-error").textContent = error.message;
  });
});

async function launchCockpitGroup(mode, prompt) {
  let agents = terminalState.picked.filter((id) => id !== "captain-first-mate");
  const models = (cockpitState.councilModels || []).slice();
  if (mode === "council" && !agents.length) {
    const catalog = (typeof catalogRows === "function" ? catalogRows() : []).slice(0, 4).map((row) => row.id);
    agents = (models.length ? models : catalog).map((id) => String(id).replace(/[^a-z0-9_-]+/gi, "-").toLowerCase()).filter(Boolean);
  }
  if (mode === "swarm" && !agents.length) agents = ["lane-a", "lane-b", "lane-c"].slice(0, cockpitState.missionView === "grid6" ? 6 : 4);
  if (!agents.length) throw new Error("Choose at least one agent");
  const started = await api("/api/captain/swarm", { method: "POST", body: JSON.stringify({ mode, prompt, agents, schedule: cockpitState.swarmSchedule || "parallel", models }) });
  terminalState.active = "";
  cockpitState.picker = mode === "council" ? "council" : "";
  cockpitState.prompt = "";
  cockpitState.split = mode === "swarm";
  cockpitState.chat = (cockpitState.chat || []).concat(`${mode} · ${prompt}`);
  return started;
}

async function handleCockpitCommand(text) {
  const raw = String(text || "").trim();
  if (!raw) return;
  if (cockpitState.execMode === "swarm" && !raw.startsWith("/")) {
    await launchCockpitGroup("swarm", raw);
    setCaptainLayout(cockpitState.missionView === "grid6" ? "grid6" : "grid4");
    return;
  }
  if (cockpitState.execMode === "council" && !raw.startsWith("/")) {
    await launchCockpitGroup("council", raw);
    setCaptainLayout("grid4");
    return;
  }
  if (raw.startsWith("/swarm ")) {
    cockpitState.picker = "swarm";
    cockpitState.prompt = raw.slice(7).trim();
    drawCaptains(captainsSnapshot);
    return;
  }
  if (raw.startsWith("/council ")) {
    cockpitState.picker = "council";
    cockpitState.prompt = raw.slice(9).trim();
    drawCaptains(captainsSnapshot);
    return;
  }
  const target = ($("command-target") && $("command-target").value) || cockpitState.commandTarget || "global";
  cockpitState.commandTarget = target;
  if (target === "global" && sendCockpitPty(`${raw}\r`)) {
    cockpitState.chat = (cockpitState.chat || []).concat(raw);
    return;
  }
  try {
    await api("/api/captain/command", { method: "POST", body: JSON.stringify({ target, lane: cockpitState.selectedLane || "", message: raw }) });
    cockpitState.chat = (cockpitState.chat || []).concat(raw);
    return;
  } catch (error) {
    if (sendCockpitPty(`${raw}\r`)) return;
    throw error;
  }
  if (terminalState.active) {
    await api(`/api/captain/lanes/${encodeURIComponent(terminalState.active)}/input`, { method: "POST", body: JSON.stringify({ text: raw, enter: true }) });
  } else {
    const sent = await api("/api/captain/global-terminal/send", { method: "POST", body: JSON.stringify({ text: raw }) });
    if (sent.output) cockpitState.ompOutput = sent.output;
  }
  cockpitState.chat = (cockpitState.chat || []).concat(raw);
}

$("captains").addEventListener("click", async (event) => {
  try {
    const layoutBtn = event.target.closest("[data-captain-layout]");
    if (layoutBtn) {
      setCaptainLayout(layoutBtn.dataset.captainLayout);
      return;
    }
    if (event.target.closest("#captain-controls-toggle")) {
      const open = !document.body.classList.contains("captain-controls-open");
      document.body.classList.toggle("captain-controls-open", open);
      const toggle = $("captain-controls-toggle");
      if (toggle) {
        toggle.setAttribute("aria-expanded", open ? "true" : "false");
        toggle.textContent = open ? "Controls ▴" : "Controls ▾";
      }
      scheduleCockpitFit();
      return;
    }
    const modeBtn = event.target.closest("[data-exec-mode]");
    if (modeBtn) {
      cockpitState.execMode = modeBtn.dataset.execMode;
      drawCaptains(captainsSnapshot);
      return;
    }
    const scheduleBtn = event.target.closest("[data-swarm-schedule]");
    if (scheduleBtn) {
      cockpitState.swarmSchedule = scheduleBtn.dataset.swarmSchedule;
      drawCaptains(captainsSnapshot);
      return;
    }
    const resultsScope = event.target.closest("[data-results-scope]");
    if (resultsScope) {
      cockpitState.resultsScope = resultsScope.dataset.resultsScope;
      loadCaptainResults().catch(() => {});
      return;
    }
    const previewOpen = event.target.closest("[data-preview-open]");
    if (previewOpen) {
      event.stopPropagation();
      return;
    }
    const tabBtn = event.target.closest("[data-captain-tab]");
    if (tabBtn) {
      setCaptainTab(tabBtn.dataset.captainTab);
      return;
    }
    if (event.target.closest("#captain-inspector")) {
      setCaptainInspector(!cockpitState.inspectorPeek);
      return;
    }
    if (event.target.closest("#captain-focus")) {
      setCaptainFocus(!cockpitState.focusMode);
      closeCaptainMore();
      const more = $("captain-more");
      if (more) more.classList.toggle("is-active", CAPTAIN_MORE_TABS.includes(captainTab) || Boolean(cockpitState.focusMode));
      return;
    }
    const folderBtn = event.target.closest("[data-folder-toggle]");
    if (folderBtn) {
      const folders = loadCaptainFolders();
      const name = folderBtn.dataset.folderToggle;
      folders[name] = folders[name] === false;
      saveCaptainFolders(folders);
      paintProjectTree();
      return;
    }
    const closeTab = event.target.closest("[data-project-tab-close]");
    if (closeTab) {
      event.stopPropagation();
      closeProjectTab(closeTab.dataset.projectTabClose);
      paintCockpitSidebar();
      return;
    }
    const projectTab = event.target.closest("[data-project-tab]");
    if (projectTab) {
      openProjectTab(projectTab.dataset.projectTab);
      cockpitState.commandTarget = cockpitState.selectedProject;
      cockpitState.selectedLane = "";
      paintCockpitSidebar();
      return;
    }
    const railBtn = event.target.closest("[data-rail-toggle]");
    if (railBtn) {
      const key = railBtn.dataset.railToggle;
      cockpitState.rail[key] = cockpitState.rail[key] === false;
      paintCockpitSidebar();
      scheduleCockpitFit();
      return;
    }
    if (event.target.closest("#captain-pause")) {
      await api("/api/captain/pause", { method: "POST", body: "{}" });
      await refreshCaptains();
      return;
    }
    if (event.target.closest("#captain-resume")) {
      await api("/api/captain/resume", { method: "POST", body: "{}" });
      await refreshCaptains();
      return;
    }
    if (event.target.closest("#captain-stop")) {
      if (!armCaptainStop(event.target.closest("#captain-stop"))) return;
      await api("/api/captain/stop", { method: "POST", body: "{}" });
      terminalState.active = "";
      await refreshCaptains();
      return;
    }
    if (event.target.closest("#captain-reload")) {
      await api("/api/captain/reload", { method: "POST", body: "{}" });
      await refreshCaptains();
      return;
    }
    if (event.target.closest("#captain-start") || event.target.closest("[data-captain-start]")) {
      await api("/api/captain/start", { method: "POST", body: "{}" });
      await refreshCaptains();
      return;
    }
    if (event.target.closest("#cockpit-rail-toggle")) {
      cockpitState.railCollapsed = !cockpitState.railCollapsed;
      paintCockpitSidebar();
      scheduleCockpitFit();
      return;
    }
    const expandBtn = event.target.closest("[data-project-expand]");
    if (expandBtn) {
      const id = expandBtn.dataset.projectExpand;
      cockpitState.expandedProjects[id] = cockpitState.expandedProjects[id] === false;
      paintProjectTree();
      return;
    }
    const projectBtn = event.target.closest("[data-project-id]");
    if (projectBtn && !event.target.closest("[data-project-lane]")) {
      openProjectTab(projectBtn.dataset.projectId);
      cockpitState.commandTarget = cockpitState.selectedProject;
      cockpitState.selectedLane = "";
      paintCockpitSidebar();
      return;
    }
    const laneFocus = event.target.closest("[data-project-lane]");
    if (laneFocus) {
      openProjectTab(laneFocus.dataset.projectId || cockpitState.selectedProject);
      cockpitState.selectedLane = laneFocus.dataset.projectLane;
      cockpitState.commandTarget = cockpitState.selectedProject || "global";
      terminalState.active = cockpitState.selectedLane;
      cockpitPty.fallback = false;
      connectCockpitPty(cockpitSessionName());
      paintCockpitSidebar();
      return;
    }
    const viewBtnMission = event.target.closest("[data-mission-view]");
    if (viewBtnMission) {
      cockpitState.missionView = viewBtnMission.dataset.missionView;
      if (cockpitState.missionView !== "focus") setCaptainFocus(false);
      applyMissionView();
      paintMissionPanel();
      return;
    }
    if (event.target.closest("#captain-refresh")) {
      cockpitPty.fallback = false;
      await api("/api/captain/refresh", { method: "POST", body: "{}" });
      await refreshCaptains();
      connectCockpitPty(cockpitSessionName());
      return;
    }
    if (event.target.closest("#captain-sync")) {
      await api("/api/captain/sync", { method: "POST", body: "{}" });
      await refreshCaptains();
      return;
    }
    if (event.target.closest("#captain-compact")) {
      await api("/api/captain/compact", { method: "POST", body: JSON.stringify({ reason: "manual" }) });
      await refreshCaptains();
      return;
    }
    const presetBtn = event.target.closest("[data-cost-preset]");
    if (presetBtn) {
      const range = costPresetRange(presetBtn.dataset.costPreset);
      if ($("costs-from")) $("costs-from").value = range.from;
      if ($("costs-to")) $("costs-to").value = range.to;
      await loadCostsView();
      return;
    }
    if (event.target.closest("#costs-apply")) {
      await loadCostsView();
      return;
    }
    if (event.target.closest("#costs-export")) {
      const params = costsQuery();
      params.set("format", "csv");
      window.open(`/api/costs/logs?${params.toString()}`, "_blank", "noopener");
      return;
    }
    if (event.target.closest("[data-captain-stop]")) {
      await api("/api/captain/stop", { method: "POST", body: "{}" });
      terminalState.active = "";
      await refreshCaptains();
      return;
    }
    const viewBtn = event.target.closest("[data-cockpit-view]");
    if (viewBtn) {
      cockpitState.view = viewBtn.dataset.cockpitView;
      drawCaptains(captainsSnapshot);
      return;
    }
    const pickerBtn = event.target.closest("[data-cockpit-picker]");
    if (pickerBtn) {
      cockpitState.picker = pickerBtn.dataset.cockpitPicker;
      cockpitState.view = "cockpit";
      drawCaptains(captainsSnapshot);
      return;
    }
    const splitBtn = event.target.closest("[data-split]");
    if (splitBtn) {
      cockpitState.split = splitBtn.dataset.split === "1";
      drawCaptains(captainsSnapshot);
      return;
    }
    const pickBtn = event.target.closest("[data-captain-pick]");
    if (pickBtn) {
      terminalState.picked = pickBtn.dataset.captainPick === "all" ? captainAgentChoices().map((agent) => agent.id) : [];
      drawCaptains(captainsSnapshot);
      return;
    }
    const agentBtn = event.target.closest("[data-captain-agent]");
    if (agentBtn) {
      const id = agentBtn.dataset.captainAgent;
      if (id === "captain-first-mate") return;
      terminalState.picked = terminalState.picked.includes(id) ? terminalState.picked.filter((item) => item !== id) : terminalState.picked.concat(id);
      drawCaptains(captainsSnapshot);
      return;
    }
    if (event.target.closest("#lane-add")) {
      const name = window.prompt("Lane name");
      if (!name) return;
      await api("/api/captain/lanes", { method: "POST", body: JSON.stringify({ name: name.trim(), project: name.trim() }) });
      terminalState.active = name.trim();
      await refreshCaptains();
      return;
    }
    const dispatchBtn = event.target.closest("[data-council-dispatch]");
    if (dispatchBtn) {
      await api(`/api/captain/council/${encodeURIComponent(dispatchBtn.dataset.councilDispatch)}/dispatch`, { method: "POST", body: "{}" });
      await refreshCaptains();
      return;
    }
    const stopAll = event.target.closest("[data-swarm-stop]");
    if (stopAll) {
      await api(`/api/captain/swarms/${encodeURIComponent(stopAll.dataset.swarmStop)}/stop`, { method: "POST", body: "{}" });
      await refreshCaptains();
      return;
    }
    const stopBtn = event.target.closest("[data-lane-stop]");
    if (stopBtn) {
      await api(`/api/captain/lanes/${encodeURIComponent(stopBtn.dataset.laneStop)}`, { method: "DELETE" });
      if (terminalState.active === stopBtn.dataset.laneStop) terminalState.active = "";
      await refreshCaptains();
      return;
    }
    const spaceBtn = event.target.closest("[data-captain-space]");
    if (spaceBtn) {
      const space = spaceBtn.dataset.captainSpace;
      terminalState.active = space && space !== "captain-main" ? space : "";
      cockpitState.split = false;
      cockpitPty.fallback = false;
      connectCockpitPty(space && space !== "cloud" && space !== "local" ? cockpitSessionName() : "captain-main");
      paintCockpitLatency();
      return;
    }
    const sessionBtn = event.target.closest("[data-captain-session]");
    if (sessionBtn) {
      const session = sessionBtn.dataset.captainSession;
      terminalState.active = session === "captain-main" ? "" : session;
      cockpitState.split = false;
      cockpitPty.fallback = false;
      if (captainTab !== "terminal") setCaptainTab("terminal");
      connectCockpitPty(session || "captain-main");
      paintCockpitSidebar();
      paintCockpitLatency();
      return;
    }
    const skillBtn = event.target.closest("[data-captain-skill]");
    if (skillBtn) {
      cockpitState.skillPreview = cockpitState.skillPreview === skillBtn.dataset.captainSkill ? "" : skillBtn.dataset.captainSkill;
      paintCaptainLibrary();
      return;
    }
    const skillSend = event.target.closest("[data-captain-skill-send]");
    if (skillSend) {
      injectCockpitPty(`${skillSend.dataset.captainSkillSend} `);
      return;
    }
    const memoryBtn = event.target.closest("[data-captain-memory]");
    if (memoryBtn) {
      const ident = memoryBtn.dataset.captainMemory;
      cockpitState.memoryPreview = cockpitState.memoryPreview === ident ? "" : ident;
      if (cockpitState.memoryPreview) {
        try {
          const detail = await api(`/api/captain/memories?id=${encodeURIComponent(ident)}`);
          const row = (cockpitState.memories || []).find((item) => item.id === ident);
          if (row) row.preview = detail.content || detail.preview || row.preview;
        } catch (error) {
          $("captain-error").textContent = error.message;
        }
      }
      paintCaptainLibrary();
      return;
    }
    const memorySend = event.target.closest("[data-captain-memory-send]");
    if (memorySend) {
      injectCockpitPty(`${memorySend.dataset.captainMemorySend} `);
      return;
    }
    if (event.target.closest("[data-term-focus-live]")) {
      if (cockpitPty.term) cockpitPty.term.focus();
      return;
    }
    const ptyKey = event.target.closest("[data-pty-key]");
    if (ptyKey) {
      const map = { esc: "\x1b", tab: "\t", ctrlc: "\x03", up: "\x1b[A", down: "\x1b[B", enter: "\r", clear: "\x0c" };
      sendCockpitPty(map[ptyKey.dataset.ptyKey] || "");
      if (cockpitPty.term) cockpitPty.term.focus();
      return;
    }
    const laneBtn = event.target.closest("[data-lane]");
    if (laneBtn) {
      terminalState.active = laneBtn.dataset.lane;
      cockpitState.split = false;
      cockpitPty.fallback = false;
      connectCockpitPty(cockpitSessionName());
      paintCockpitSidebar();
      paintCockpitLatency();
      await refreshCaptains();
    }
  } catch (error) {
    $("captain-error").textContent = error.message;
  }
});

document.addEventListener("click", (event) => {
  if (!event.target.closest(".captain-more")) closeCaptainMore();
});
document.addEventListener("keydown", (event) => {
  if (event.key === "Escape") closeCaptainMore();
});

(() => {
  const split = () => $("rail-split");
  let dragging = false;
  document.addEventListener("mousedown", (event) => {
    if (event.target !== split()) return;
    dragging = true;
    event.preventDefault();
  });
  document.addEventListener("mousemove", (event) => {
    if (!dragging) return;
    const body = document.querySelector(".cockpit-body");
    if (!body || window.innerWidth <= 860) return;
    const left = body.getBoundingClientRect().left;
    const width = Math.max(180, Math.min(420, event.clientX - left));
    const saved = loadCaptainPanes();
    saved.railWidth = width;
    saveCaptainPanes(saved);
    applyCaptainPanes();
  });
  document.addEventListener("mouseup", () => { dragging = false; });
})();

$("captain-layout-more")?.addEventListener("change", (event) => {
  const value = event.target.value;
  if (value) setCaptainLayout(value);
  event.target.value = "";
});

$("captain-model")?.addEventListener("click", async (event) => {
  event.stopPropagation();
  state.captainModelPick = true;
  const menu = $("model-menu");
  if (!menu) return;
  if (!menu.hidden) {
    closeModelMenu();
    state.captainModelPick = false;
    return;
  }
  if (!(state.catalog && (state.catalog.models || []).length)) {
    try {
      state.catalog = await api("/api/models");
    } catch (error) {
      $("captain-error").textContent = error.message;
    }
  }
  openModelMenu();
  placeModelMenu();
});

$("captains").addEventListener("submit", async (event) => {
  const form = event.target;
  if (!(form instanceof HTMLFormElement)) return;
  event.preventDefault();
  try {
    if (form.id === "cockpit-launch") {
      await launchCockpitGroup(cockpitState.picker === "council" ? "council" : "swarm", String(new FormData(form).get("prompt") || "").trim());
    } else if (form.id === "cockpit-send") {
      const text = String(new FormData(form).get("text") || "");
      cockpitState.command = "";
      await handleCockpitCommand(text);
    } else if (form.id === "needs-reply") {
      const text = String(new FormData(form).get("reply") || "");
      await handleCockpitCommand(text);
    } else {
      return;
    }
    $("captain-error").textContent = "";
    await refreshCaptains();
  } catch (error) {
    $("captain-error").textContent = error.message;
  }
});

let globalTermLine = "";
let agentTermLine = "";
let globalTermPoll = 0;

function globalCmdOpen() {
  return Boolean($("global-cmd") && !$("global-cmd").hidden);
}

function startGlobalTermPoll() {
  if (globalTermPoll) return;
  globalTermPoll = window.setInterval(() => {
    if (!globalCmdOpen() || document.hidden) return;
    refreshGlobalCmd().catch(() => {});
  }, 700);
}

async function sendTerminalKeys(scope, payload) {
  if (scope === "global" || scope === "cockpit") {
    await api("/api/captain/global-terminal/keys", { method: "POST", body: JSON.stringify(payload) });
    return;
  }
  if (terminalState.active) {
    await api(`/api/captain/lanes/${encodeURIComponent(terminalState.active)}/keys`, { method: "POST", body: JSON.stringify(payload) });
    return;
  }
  if (state.current && state.current !== "captain-first-mate") {
    await api(`/api/captain/agent-terminal/${encodeURIComponent(state.current)}/keys`, { method: "POST", body: JSON.stringify(payload) });
  }
}

async function handleTerminalKey(event, scope) {
  const key = event.key;
  if (event.ctrlKey && !event.metaKey && key.length === 1) {
    const mapped = `C-${key.toLowerCase()}`;
    if (["C-c", "C-d", "C-l", "C-u", "C-a", "C-e", "C-k", "C-w"].includes(mapped)) {
      event.preventDefault();
      if (scope === "global") globalTermLine = "";
      else if (scope === "cockpit") cockpitTermLine = "";
      else agentTermLine = "";
      await sendTerminalKeys(scope, { key: mapped });
      if (scope === "global") await refreshGlobalCmd();
      else if (scope === "cockpit") await refreshCaptains();
      else await refreshTerminal();
    }
    return;
  }
  const special = { Enter: "Enter", Backspace: "BSpace", Tab: "Tab", Escape: "Escape", ArrowUp: "Up", ArrowDown: "Down", ArrowLeft: "Left", ArrowRight: "Right", Home: "Home", End: "End", PageUp: "PPage", PageDown: "NPage", Delete: "DC" };
  if (special[key]) {
    event.preventDefault();
    if ((scope === "global" || scope === "cockpit") && key === "Enter") {
      const command = (scope === "cockpit" ? cockpitTermLine : globalTermLine).trim();
      if (scope === "cockpit") cockpitTermLine = "";
      else globalTermLine = "";
      if (["captain start", "captain stop", "captain status", "captain lanes"].includes(command)) {
        await sendTerminalKeys(scope, { key: "C-u" });
        await api("/api/captain/global-terminal/send", { method: "POST", body: JSON.stringify({ text: command }) });
      } else {
        await sendTerminalKeys(scope, { key: "Enter" });
      }
      if (scope === "cockpit") await refreshCaptains();
      else await refreshGlobalCmd();
      return;
    }
    if (scope === "global" && key === "Backspace") globalTermLine = globalTermLine.slice(0, -1);
    if (scope === "cockpit" && key === "Backspace") cockpitTermLine = cockpitTermLine.slice(0, -1);
    if (scope !== "global" && scope !== "cockpit" && key === "Backspace") agentTermLine = agentTermLine.slice(0, -1);
    if (scope !== "global" && scope !== "cockpit" && key === "Enter") agentTermLine = "";
    await sendTerminalKeys(scope, { key: special[key] });
    if (scope === "global") await refreshGlobalCmd();
    else if (scope === "cockpit") await refreshCaptains();
    else await refreshTerminal();
    return;
  }
  if (key.length === 1 && !event.metaKey && !event.altKey) {
    event.preventDefault();
    if (scope === "global") globalTermLine += key;
    else if (scope === "cockpit") cockpitTermLine += key;
    else agentTermLine += key;
    const typedEl = scope === "global" ? $("global-term-typed") : (scope === "cockpit" ? $("cockpit-term-typed") : $("agent-term-typed"));
    if (typedEl) typedEl.textContent = scope === "global" ? globalTermLine : (scope === "cockpit" ? cockpitTermLine : agentTermLine);
    await sendTerminalKeys(scope, { text: key });
    if (scope === "global") await refreshGlobalCmd();
    else if (scope === "cockpit") await refreshCaptains();
    else await refreshTerminal();
  }
}

document.addEventListener("keydown", (event) => {
  const target = event.target;
  if (!(target instanceof HTMLElement)) return;
  if (target.id === "term-keys" || target.id === "term-view") {
    handleTerminalKey(event, "agent").catch((error) => { $("info-error").textContent = error.message; });
  }
  if (target.id === "global-term-keys" || target.id === "global-term-view") {
    handleTerminalKey(event, "global").catch((error) => { $("global-cmd-error").textContent = error.message; });
  }
  if (target.id === "cockpit-term-keys" || target.id === "cockpit-term-view") {
    handleTerminalKey(event, "cockpit").catch((error) => { $("captain-error").textContent = error.message; });
  }
});

window.addEventListener("resize", () => {
  if (captainsViewOpen()) fitCockpitPty();
});

document.addEventListener("click", (event) => {
  if ((event.target.closest("#term-view") || event.target.closest('[data-term-focus="agent"]')) && $("term-keys")) $("term-keys").focus();
  if ((event.target.closest("#global-term-view") || event.target.closest('[data-term-focus="global"]')) && $("global-term-keys")) $("global-term-keys").focus();
  if ((event.target.closest("#cockpit-term-view") || event.target.closest('[data-term-focus="cockpit"]')) && $("cockpit-term-keys")) $("cockpit-term-keys").focus();
});

$("global-cmd-close")?.addEventListener("click", () => {
  closeGlobalCmd();
});

document.addEventListener("keydown", (event) => {
  if (event.key !== "Escape" || !globalCmdOpen()) return;
  const target = event.target;
  // While typing in the terminal, Escape still goes to the shell.
  if (target instanceof HTMLElement && (target.id === "global-term-keys" || target.id === "global-term-view")) return;
  event.preventDefault();
  closeGlobalCmd();
});

window.addEventListener("resize", () => placeGlobalTermOverlay());
if (window.ResizeObserver) {
  const chatBarEl = document.querySelector(".chat-bar");
  if (chatBarEl) new ResizeObserver(() => placeGlobalTermOverlay()).observe(chatBarEl);
}

$("top-global-term")?.addEventListener("click", () => {
  openGlobalCmd().catch((error) => {
    if ($("global-cmd-error")) $("global-cmd-error").textContent = error.message;
  });
});

$("bot-term-toggle")?.addEventListener("click", async () => {
  const dock = $("bot-term-dock");
  const btn = $("bot-term-toggle");
  if (!dock || !btn) return;
  const opening = dock.hidden;
  dock.hidden = !opening;
  btn.setAttribute("aria-expanded", opening ? "true" : "false");
  if (opening) {
    agentTermLine = "";
    paintBotTermDock();
    startTerminalPoll();
    await refreshTerminal().catch(() => {});
    paintBotTermDock();
    if ($("term-keys")) $("term-keys").focus();
  } else {
    stopTerminalPoll();
  }
});

$("bot-term-dock-close")?.addEventListener("click", () => {
  const dock = $("bot-term-dock");
  const btn = $("bot-term-toggle");
  if (dock) dock.hidden = true;
  if (btn) btn.setAttribute("aria-expanded", "false");
  stopTerminalPoll();
});

async function showConnections() {
  document.body.dataset.agent = "";
  showChatChrome(false);
  $("settings").hidden = true;
  $("captains").hidden = true;
  if ($("global-cmd")) $("global-cmd").hidden = true;
  setGlobalTermActive(false);
  $("skills-page").hidden = true;
  stopCaptains();
  leaveCaptainChrome();
  $("connections").hidden = false;
  $("agent-name").textContent = "Connections";
  $("agent-desc").textContent = "MCP, presets, and REST tokens";
  $("connection-error").textContent = "";
  try {
    await drawConnections();
  } catch (error) {
    $("connection-error").textContent = error.message;
  }
  $("sidebar").classList.remove("is-open");
}

$("open-connections").addEventListener("click", () => {
  showConnections();
});
$("restart-ack")?.addEventListener("click", () => {
  api("/api/gateway-restart/ack", { method: "POST", body: "{}" }).then(() => loadConnectionGrants()).catch((error) => {
    $("connection-error").textContent = error.message;
  });
});
$("info-panel")?.addEventListener("change", async (event) => {
  const toggle = event.target.closest("[data-context-toggle]");
  if (toggle) {
    try {
      await api("/api/context/settings", { method: "POST", body: JSON.stringify({ agent: state.current, [toggle.dataset.contextToggle]: toggle.checked }) });
      await loadSessionContext();
      renderInfo();
    } catch (error) {
      $("info-error").textContent = error.message;
    }
    return;
  }
  const swarmFilter = event.target.closest("#swarm-log-filter");
  if (swarmFilter) {
    infoState.swarmId = swarmFilter.value;
    renderInfo();
    return;
  }
  const nousBox = event.target.closest("[data-nous-grant]");
  if (nousBox) {
    try {
      $("info-error").textContent = "";
      await api("/api/nous/grant", { method: "POST", body: JSON.stringify({ app: nousBox.dataset.nousGrant, agent: state.current, enabled: nousBox.checked }) });
      await loadConnectionGrants();
    } catch (error) {
      $("info-error").textContent = error.message;
      nousBox.checked = !nousBox.checked;
    }
    return;
  }
  const googleBox = event.target.closest("[data-google-grant]");
  if (googleBox) {
    try {
      $("info-error").textContent = "";
      await api("/api/google-accounts/grant", {
        method: "POST",
        body: JSON.stringify({
          service: googleBox.dataset.googleGrant,
          account_id: googleBox.dataset.accountId,
          agent: state.current,
          enabled: googleBox.checked,
        }),
      });
      await loadConnectionGrants();
    } catch (error) {
      $("info-error").textContent = error.message;
      googleBox.checked = !googleBox.checked;
    }
    return;
  }
  const box = event.target.closest("[data-app-grant]");
  if (!box) return;
  try {
    $("info-error").textContent = "";
    await toggleAgentGrant(box.dataset.appGrant, box.checked);
  } catch (error) {
    $("info-error").textContent = error.message;
    box.checked = !box.checked;
  }
});
$("info-panel")?.addEventListener("submit", async (event) => {
  const memoryForm = event.target.closest("#memory-search");
  if (memoryForm) {
    event.preventDefault();
    try {
      const query = String(new FormData(memoryForm).get("query") || "");
      const data = await api("/api/context/search", { method: "POST", body: JSON.stringify({ agent: state.current, query }) });
      infoState.memoryHits = data.error || (data.results || []).map((row) => row.content).join(" · ") || "No memories found.";
      renderInfo();
    } catch (error) {
      $("info-error").textContent = error.message;
    }
    return;
  }
  const taskForm = event.target.closest("#captain-task");
  const termForm = event.target.closest("#term-send");
  if (taskForm || termForm) {
    event.preventDefault();
    try {
      $("info-error").textContent = "";
      if (taskForm) {
        const fields = new FormData(taskForm);
        const project = String(fields.get("project") || "").trim();
        const prompt = String(fields.get("prompt") || "");
        const agent = state.current === "captain-first-mate" ? "" : state.current;
        await api("/api/captain/lanes", { method: "POST", body: JSON.stringify({ name: project, project, prompt, agent }) });
        terminalState.active = project;
        terminalState.taskOpen = false;
      } else {
        const text = String(new FormData(termForm).get("text") || "");
        if (!text) return;
        if (terminalState.active) {
          await api(`/api/captain/lanes/${encodeURIComponent(terminalState.active)}/input`, { method: "POST", body: JSON.stringify({ text, enter: true }) });
        } else if (state.current && state.current !== "captain-first-mate") {
          await api(`/api/captain/agent-terminal/${encodeURIComponent(state.current)}/send`, { method: "POST", body: JSON.stringify({ text }) });
        }
      }
      await refreshTerminal();
    } catch (error) {
      $("info-error").textContent = error.message;
    }
    return;
  }
  const apiForm = event.target.closest("#api-link");
  const sshForm = event.target.closest("#ssh-link");
  const loraForm = event.target.closest("#lora-add");
  if (apiForm || sshForm || loraForm) {
    event.preventDefault();
    try {
      $("info-error").textContent = "";
      if (apiForm) {
        const fields = new FormData(apiForm);
        state.linkStore = await api("/api/link-store", { method: "POST", body: JSON.stringify({ kind: "api", name: fields.get("api-label"), key: fields.get("api-token"), agent: state.current }) });
      } else if (sshForm) {
        const fields = new FormData(sshForm);
        state.linkStore = await api("/api/link-store", { method: "POST", body: JSON.stringify({
          kind: "ssh",
          label: fields.get("ssh-label"),
          host: fields.get("host"),
          port: fields.get("port"),
          username: fields.get("ssh-adv-user"),
          private_key: fields.get("ssh-secret"),
          password: fields.get("ssh-adv-pass"),
          pod_id: fields.get("pod_id"),
          loras_dir: fields.get("loras_dir"),
          agent: state.current,
        }) });
      } else if (loraForm) {
        const fields = new FormData(loraForm);
        const file = fields.get("file");
        if (file && file.name) {
          await fetch("/api/loras/upload", { method: "POST", credentials: "same-origin", headers: { "X-Filename": file.name }, body: file });
        }
        const data = await api("/api/loras", { method: "POST", body: JSON.stringify({ name: fields.get("name"), trigger: fields.get("trigger"), base: fields.get("base"), urn: fields.get("urn") }) });
        state.loras = data.loras || [];
      }
      renderInfo();
    } catch (error) {
      $("info-error").textContent = error.message;
    }
    return;
  }
  const form = event.target.closest("#mcp-official-connect");
  if (!form) return;
  event.preventDefault();
  const service = new FormData(form).get("service");
  try {
    $("info-error").textContent = "";
    await startAgentConnect(String(service || ""));
  } catch (error) {
    $("info-error").textContent = error.message;
  }
});
$("info-panel")?.addEventListener("click", async (event) => {
  const linkGrant = event.target.closest("[data-link-grant]");
  if (linkGrant) {
    try {
      state.linkStore = await api("/api/link-store", { method: "POST", body: JSON.stringify({ action: "grant", kind: linkGrant.dataset.linkGrant, id: linkGrant.dataset.linkId, agent: state.current, enabled: linkGrant.checked }) });
      renderInfo();
    } catch (error) {
      $("info-error").textContent = error.message;
    }
    return;
  }
  const drop = event.target.closest("[data-link-delete]");
  if (drop) {
    try {
      state.linkStore = await api("/api/link-store", { method: "POST", body: JSON.stringify({ action: "delete", kind: drop.dataset.linkDelete, id: drop.dataset.linkId }) });
      renderInfo();
    } catch (error) {
      $("info-error").textContent = error.message;
    }
    return;
  }
  if (event.target.closest("#info-restart-ack")) {
    try {
      await api("/api/gateway-restart/ack", { method: "POST", body: "{}" });
      await loadConnectionGrants();
    } catch (error) {
      $("info-error").textContent = error.message;
    }
    return;
  }
  const nousConnect = event.target.closest("[data-nous-connect]");
  if (nousConnect) {
    try {
      $("info-error").textContent = "";
      if (nousConnect.dataset.nousOn === "1") {
        await api("/api/nous/disconnect", { method: "POST", body: JSON.stringify({ app: nousConnect.dataset.nousConnect }) });
        await loadConnectionGrants();
      } else {
        await startNousConnect(nousConnect.dataset.nousConnect || "");
      }
    } catch (error) {
      $("info-error").textContent = error.message;
    }
    return;
  }
  const connect = event.target.closest("[data-sidebar-connect]");
  if (connect) {
    try {
      $("info-error").textContent = "";
      await startAgentConnect(connect.dataset.sidebarConnect || "", { addAccount: connect.dataset.addAccount === "1" });
    } catch (error) {
      $("info-error").textContent = error.message;
    }
    return;
  }
  const grant = event.target.closest("[data-grant]");
  if (!grant) return;
  try {
    $("info-error").textContent = "";
    await toggleAgentGrant(grant.dataset.grant, grant.dataset.on !== "1");
  } catch (error) {
    $("info-error").textContent = error.message;
  }
});
$("google-client").addEventListener("submit", async (event) => {
  event.preventDefault();
  const file = $("google-client-file").files && $("google-client-file").files[0];
  if (!file) return;
  const client = await file.text();
  try {
    const data = await api("/api/connections/google-client", { method: "POST", body: JSON.stringify({ client }) });
    $("google-client-status").textContent = data.status || "cliente configurado";
    $("connection-error").textContent = "";
    await drawConnections();
  } catch (error) {
    $("connection-error").textContent = error.message;
  } finally {
    $("google-client-file").value = "";
  }
});
$("telegram-secrets").addEventListener("submit", async (event) => {
  event.preventDefault();
  const payload = {
    api_id: $("telegram-api-id").value,
    api_hash: $("telegram-api-hash").value,
    phone: $("telegram-phone").value,
  };
  try {
    await api("/api/connections/telegram-secrets", { method: "POST", body: JSON.stringify(payload) });
    $("connection-error").textContent = "";
    await drawConnections();
  } catch (error) {
    $("connection-error").textContent = error.message;
  } finally {
    $("telegram-api-id").value = "";
    $("telegram-api-hash").value = "";
    $("telegram-phone").value = "";
  }
});
document.body.addEventListener("click", async (event) => {
  const button = event.target.closest("[data-approval]");
  if (!button) return;
  button.disabled = true;
  try {
    await api(`/api/approvals/${button.dataset.approval}/decide`, {
      method: "POST",
      body: JSON.stringify({ decision: button.dataset.decision }),
    });
    if (!$("connections").hidden) await drawConnections();
    if (!$("settings").hidden) await openSettings();
  } catch (error) {
    const slot = !$("connections").hidden ? $("connection-error") : $("cfg-error");
    if (slot) slot.textContent = error.message;
  }
});

$("google-paste").addEventListener("submit", async (event) => {
  event.preventDefault();
  const redirect = $("google-redirect").value.trim();
  if (!redirect || !state.googleConnection) return;
  try {
    await api(`/api/connections/${state.googleConnection}/google`, { method: "POST", body: JSON.stringify({ redirect }) });
    $("google-redirect").value = "";
    $("connection-error").textContent = "Google connected. The code was not displayed.";
    await drawConnections();
  } catch (error) {
    $("connection-error").textContent = error.message;
  }
});
$("telegram-login").addEventListener("submit", async (event) => {
  event.preventDefault();
  const code = $("telegram-code").value.trim();
  if (!code) return;
  try {
    await api("/api/connections/telegram-user/login", {
      method: "POST",
      body: JSON.stringify({ code, password: $("telegram-password").value }),
    });
    $("telegram-code").value = "";
    $("telegram-password").value = "";
    $("connection-error").textContent = "Login saved. The session was not displayed.";
    await drawConnections();
  } catch (error) {
    $("connection-error").textContent = error.message;
  }
});

$("connection-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const kind = $("connection-kind").value;
  const target = $("connection-target").value.trim();
  const secret = $("connection-secret").value.trim();
  const payload = { kind, title: $("connection-title").value.trim(), secrets: secret ? [secret] : [] };
  if (kind === "stdio") payload.command = ["npx", "-y", target];
  else payload.url = target;
  try {
    await api("/api/connections", { method: "POST", body: JSON.stringify(payload) });
    event.target.reset();
    await drawConnections();
  } catch (error) {
    $("connection-error").textContent = error.message;
  }
});
$("open-sidebar").addEventListener("click", () => $("sidebar").classList.add("is-open"));
$("close-sidebar").addEventListener("click", () => $("sidebar").classList.remove("is-open"));

const sidebarKey = "cadu-sidebar";
const drawerKey = "cadu-drawer";
function readBox(key) {
  try { return JSON.parse(localStorage.getItem(key) || "{}"); } catch (error) { return {}; }
}
let chromeFitting = false;

function boxContains(inner, outer) {
  if (!inner || !outer) return true;
  const a = inner.getBoundingClientRect();
  const b = outer.getBoundingClientRect();
  return a.width > 0 && a.left >= b.left - 0.5 && a.right <= b.right + 0.5;
}

function chromeFits() {
  const header = document.querySelector(".chat-bar");
  const row = document.querySelector("#composer .input-row");
  const chipsBox = document.querySelector("#composer .input-chips");
  const chips = [...document.querySelectorAll("#composer .input-chips .qa-arm")];
  const actions = [...document.querySelectorAll("#composer .input-actions .composer-circle-btn, #composer .clip")].filter((el) => el.offsetParent !== null);
  const labels = [...document.querySelectorAll(".mode-pill, .usage-pill, .model-pill--active")];
  if (chips.length !== 5) return false;
  const modelWrap = document.querySelector(".model-active-wrap");
  const modelSwitch = document.querySelector(".model-switch");
  if (header && header.scrollWidth > header.clientWidth + 1) return false;
  if (modelWrap && modelWrap.scrollWidth > modelWrap.clientWidth + 1) return false;
  if (modelSwitch && modelSwitch.scrollWidth > modelSwitch.clientWidth + 1) return false;
  if (chipsBox && chipsBox.scrollWidth > chipsBox.clientWidth + 1) return false;
  if (row && row.scrollWidth > row.clientWidth + 1) return false;
  if (chips.some((chip) => chip.scrollWidth > chip.clientWidth + 1 || chip.textContent.trim() === "" || !boxContains(chip, chipsBox) || !boxContains(chip, row))) return false;
  if (actions.some((button) => !boxContains(button, row))) return false;
  if (labels.some((pill) => pill.scrollWidth > pill.clientWidth + 1 || !boxContains(pill, header))) return false;
  return true;
}

function setQaChipShort(short) {
  const button = $("qa-arm");
  if (!button) return;
  const full = button.dataset.qaFull || "QA Judge";
  button.dataset.qaShort = short ? "1" : "0";
  button.textContent = short ? "QA" : full;
}

function applyChromeScale(scale) {
  const root = document.documentElement;
  const next = Math.max(0, Math.min(1, scale));
  root.style.setProperty("--chrome-scale", next.toFixed(3));
  root.dataset.chromeFit = next < 0.92 ? "tight" : "roomy";
}

function fitChrome() {
  if (chromeFitting) return;
  if (document.body.classList.contains("captain-open")) {
    applyChromeScale(1);
    return;
  }
  chromeFitting = true;
  try {
    const available = Math.round(document.querySelector(".chat")?.clientWidth || window.innerWidth);
    const settle = (next) => {
      applyChromeScale(next);
      if (state.model) showModel(state.model);
      void document.querySelector("#composer .input-row")?.offsetWidth;
      return chromeFits();
    };
    const fitScale = () => {
      let scale = available >= 920 ? 1 : Math.max(0, Math.min(1, (available - 300) / 520));
      if (!settle(scale)) {
        for (let step = 0; step < 24 && scale > 0; step += 1) {
          scale = Math.max(0, scale - 0.04);
          if (settle(scale)) break;
        }
      }
      while (scale < 1) {
        const grown = Math.min(1, scale + 0.04);
        if (!settle(grown)) {
          settle(scale);
          break;
        }
        scale = grown;
      }
      return chromeFits();
    };
    setQaChipShort(false);
    if (!fitScale()) {
      setQaChipShort(true);
      fitScale();
    }
  } finally {
    chromeFitting = false;
  }
}

function applySidebar() {
  const saved = readBox(sidebarKey);
  const width = Math.min(420, Math.max(220, Number(saved.width) || 300));
  document.documentElement.style.setProperty("--sidebar-width", `${width}px`);
  $("app").classList.toggle("is-rail", Boolean(saved.rail));
  fitChrome();
  const drawer = readBox(drawerKey);
  if (drawer.width) $("editor-drawer").style.width = `${Math.min(640, Math.max(280, Number(drawer.width)))}px`;
}
applySidebar();
function toggleAddMenu(anchor) {
  const menu = $("add-menu");
  const same = !menu.hidden && menu.dataset.anchor === anchor.id;
  if (same) {
    menu.hidden = true;
    return;
  }
  menu.hidden = false;
  menu.dataset.anchor = anchor.id;
  const rect = anchor.getBoundingClientRect();
  const height = menu.offsetHeight;
  const top = rect.bottom + height + 12 > window.innerHeight ? rect.top - height - 8 : rect.bottom + 8;
  menu.style.top = `${Math.max(8, top)}px`;
  menu.style.left = `${Math.max(8, Math.min(rect.left, window.innerWidth - menu.offsetWidth - 8))}px`;
}
$("sidebar-add").addEventListener("click", (event) => {
  event.stopPropagation();
  toggleAddMenu(event.currentTarget);
});
$("sidebar-add-top").addEventListener("click", (event) => {
  event.stopPropagation();
  toggleAddMenu(event.currentTarget);
});
$("agent-search").addEventListener("click", () => {
  const wrap = $("agent-filter-wrap");
  wrap.hidden = !wrap.hidden;
  $("agent-search").setAttribute("aria-pressed", wrap.hidden ? "false" : "true");
  if (wrap.hidden) {
    $("agent-filter").value = "";
    drawAgents();
  } else {
    $("agent-filter").focus();
  }
});
$("agent-filter").addEventListener("input", () => drawAgents());
for (const button of document.querySelectorAll("[data-tier-kind]")) {
  button.addEventListener("click", (event) => {
    event.stopPropagation();
    state.tierModalKind = button.dataset.tierKind || "reasoning";
    for (const peer of document.querySelectorAll("[data-tier-kind]")) peer.classList.toggle("is-active", peer === button);
    drawTierPairs();
    drawModelResults($("model-query")?.value || "", { menu: true });
  });
}
$("mode-obliterated")?.addEventListener("click", () => { chooseRunpodMode("obliterated").catch((error) => setRunpodNotice((error && error.message) || "Could not open Obliterated.", "error")); });
$("mode-advanced")?.addEventListener("click", () => { chooseRunpodMode("advanced").catch((error) => setRunpodNotice((error && error.message) || "Could not open Advanced.", "error")); });
$("runpod-keep")?.addEventListener("click", () => { toggleRunpodKeep().catch((error) => setRunpodNotice((error && error.message) || "Could not check RunPod.", "error")); });
async function watchRunpodStarting(pendingMode) {
  window.clearInterval(runpodStartPoll);
  const startedAt = Date.now();
  const tick = async () => {
    await refreshRunpodModes();
    const secs = Math.round((Date.now() - startedAt) / 1000);
    if (runpodMode.running) {
      window.clearInterval(runpodStartPoll);
      runpodStartPoll = 0;
      paintRunpodKeep();
      if (pendingMode && runpodModeReady(pendingMode)) {
        if (!runpodModeForModel(state.model)) runpodMode.previous = state.model;
        runpodMode.active = pendingMode;
        const picked = runpodMode.models[pendingMode] || {};
        if (picked.id) {
          showModel(picked.id);
          try { await setModel(picked.id, "runpod"); } catch (error) { /* model switch is best effort */ }
        }
        paintRunpodModes();
        setRunpodNotice("RunPod is RUNNING. " + (pendingMode === "advanced" ? "Advanced" : "Obliterated") + " selected.", "ok");
      } else {
        setRunpodNotice("RunPod is RUNNING." + (pendingMode ? " Click " + (pendingMode === "advanced" ? "Advanced" : "Obliterated") + " to use it." : ""), "ok");
      }
      return;
    }
    if (secs > 300) {
      window.clearInterval(runpodStartPoll);
      runpodStartPoll = 0;
      setRunpodNotice("RunPod is still " + runpodStatusLabel() + " after 5 min. Check the RunPod console.", "error");
      return;
    }
    setRunpodNotice("Starting RunPod… status " + runpodStatusLabel() + " (" + secs + "s)", "busy", { sticky: true });
  };
  runpodStartPoll = window.setInterval(() => { tick().catch(() => {}); }, 5000);
}

$("runpod-confirm")?.addEventListener("click", async (event) => {
  const box = $("runpod-confirm");
  if (event.target.closest("[data-runpod-no]")) {
    if (box) box.hidden = true;
    runpodPendingMode = "";
    setRunpodNotice("RunPod start cancelled. GPU stays off.", "info");
    return;
  }
  if (!event.target.closest("[data-runpod-yes]")) return;
  const pendingMode = runpodPendingMode;
  runpodPendingMode = "";
  const yes = box ? box.querySelector("[data-runpod-yes]") : null;
  if (yes) yes.disabled = true;
  setRunpodNotice("Starting RunPod… sending start request", "busy", { sticky: true });
  try {
    const data = await api("/api/runpod/start", { method: "POST", body: JSON.stringify({ confirm: true }) });
    if (box) box.hidden = true;
    await refreshRunpodModes();
    const st = String((data && data.status) || runpodMode.status || "").toUpperCase();
    if (runpodMode.running) {
      setRunpodNotice("RunPod is RUNNING.", "ok");
      if (pendingMode) await chooseRunpodMode(pendingMode);
    } else {
      setRunpodNotice("Start request sent. RunPod status: " + (st || "STARTING") + "…", "busy", { sticky: true });
      watchRunpodStarting(pendingMode);
    }
  } catch (error) {
    if (box) box.hidden = true;
    const runpodDetail =
      (error && error.data && typeof error.data.error === "string" && error.data.error.trim()) ||
      (error && error.message) ||
      "unknown error";
    setRunpodNotice("Could not start RunPod: " + runpodDetail, "error", { sticky: true });
  } finally {
    if (yes) yes.disabled = false;
  }
});
$("model-pill").addEventListener("click", (event) => {
  event.stopPropagation();
  const menu = $("model-menu");
  if (!menu.hidden) closeModelMenu();
  else openModelMenu();
});
$("model-query")?.addEventListener("input", () => {
  drawModelResults($("model-query").value || "", { menu: true });
});
document.addEventListener("click", (event) => {
  const inside = $("add-menu").contains(event.target) || event.target === $("sidebar-add") || event.target === $("sidebar-add-top") || event.target.closest("#sidebar-add, #sidebar-add-top");
  if (!inside) $("add-menu").hidden = true;
  const inModel = $("model-menu")?.contains(event.target) || event.target === $("model-pill") || event.target === $("captain-model");
  if (!inModel) closeModelMenu();
  const inQa = $("qa-menu")?.contains(event.target) || event.target === $("qa-arm") || event.target.closest?.(".qa-arm-wrap");
  if (!inQa) closeQaMenu();
  const inAccess = $("access-menu")?.contains(event.target) || event.target === $("access-arm");
  if (!inAccess) closeAccessMenu();
});
document.addEventListener("keydown", (event) => {
  if (event.key !== "Escape") return;
  if ($("access-menu") && !$("access-menu").hidden) closeAccessMenu();
  if ($("model-menu") && !$("model-menu").hidden) {
    closeModelMenu();
    state.captainModelPick = false;
  }
});
function placeOpenComposerMenus() {
  if (!$("model-menu")?.hidden) placeModelMenu();
  if (!$("qa-menu")?.hidden) placeQaMenu();
  if (!$("access-menu")?.hidden) placeAboveButton($("access-menu"), $("access-arm"));
  if (!$("council-menu")?.hidden) placeRosterMenu();
}
window.addEventListener("resize", () => {
  placeOpenComposerMenus();
  fitChrome();
});
window.visualViewport?.addEventListener("resize", () => {
  placeOpenComposerMenus();
  fitChrome();
});
window.visualViewport?.addEventListener("scroll", placeOpenComposerMenus);
if (window.ResizeObserver) {
  const chromeWatch = new ResizeObserver(() => fitChrome());
  if (document.querySelector(".chat")) chromeWatch.observe(document.querySelector(".chat"));
}
$("sidebar-collapse").addEventListener("click", () => {
  const saved = readBox(sidebarKey);
  saved.rail = !$("app").classList.contains("is-rail");
  localStorage.setItem(sidebarKey, JSON.stringify(saved));
  applySidebar();
});
$("sidebar-resizer").addEventListener("pointerdown", (event) => {
  event.preventDefault();
  const move = (ev) => {
    const width = Math.min(420, Math.max(220, ev.clientX));
    document.documentElement.style.setProperty("--sidebar-width", `${width}px`);
    $("app").classList.remove("is-rail");
    localStorage.setItem(sidebarKey, JSON.stringify({ width, rail: false }));
  };
  const stop = () => {
    window.removeEventListener("pointermove", move);
    window.removeEventListener("pointerup", stop);
  };
  window.addEventListener("pointermove", move);
  window.addEventListener("pointerup", stop);
});
$("drawer-resizer").addEventListener("pointerdown", (event) => {
  event.preventDefault();
  const move = (ev) => {
    const width = Math.min(640, Math.max(280, window.innerWidth - ev.clientX));
    $("editor-drawer").style.width = `${width}px`;
    localStorage.setItem(drawerKey, JSON.stringify({ width }));
  };
  const stop = () => {
    window.removeEventListener("pointermove", move);
    window.removeEventListener("pointerup", stop);
  };
  window.addEventListener("pointermove", move);
  window.addEventListener("pointerup", stop);
});
$("agent-icon").addEventListener("change", async () => {
  const file = $("agent-icon").files && $("agent-icon").files[0];
  const agent = $("agent-icon").dataset.agent;
  $("agent-icon").value = "";
  if (!file || !agent) return;
  const body = new FormData();
  body.append("file", file);
  const status = $("avatar-status");
  const action = $("info-icon");
  if (status) {
    status.textContent = "Uploading…";
    status.className = "";
  }
  if (action) action.disabled = true;
  try {
    const response = await fetch(`/api/agents/${encodeURIComponent(agent)}/avatar-file`, { method: "POST", body, credentials: "same-origin" });
    const data = await response.json();
    if (!response.ok) throw new Error(data.error || "Could not save icon");
    const known = state.agents.find((item) => item.id === agent);
    if (known) known.avatar = data.avatar;
    drawAgents();
    if ($("info-avatar-art")) $("info-avatar-art").innerHTML = data.avatar;
    if (status) {
      status.textContent = "Saved";
      status.className = "is-success";
    }
  } catch (error) {
    if (status) {
      status.textContent = error.message;
      status.className = "is-error";
    }
  } finally {
    if (action) action.disabled = false;
  }
});

const infoKey = "cadu-info";
const INFO_TABS = new Set(["dash", "session", "media", "runlog", "models", "cron", "mcp", "apps", "skills"]);
const infoState = {
  swarmId: "",
  tab: "dash",
  filter: "all",
  mediaBucket: "output",
  mediaShown: 9,
  query: "",
  shown: 24,
  data: null,
  avatarAgent: "",
  runFocus: "",
  sessionAgent: "",
  sessionMessages: null,
  sessionHasMore: false,
  sessionMeta: null,
};

function normalizeInfoTab(tab) {
  if (tab === "context") return "dash";
  if (tab === "memory") return "session";
  return tab;
}

function saveInfo() {
  const saved = readBox(infoKey);
  saved.collapsed = $("info-panel").hidden;
  delete saved.open;
  saved.tab = infoState.tab;
  saved.width = Number(String(getComputedStyle(document.documentElement).getPropertyValue("--info-width")).replace("px", "")) || saved.width || 340;
  localStorage.setItem(infoKey, JSON.stringify(saved));
}

function applyInfo() {
  const saved = readBox(infoKey);
  const width = Math.min(520, Math.max(280, Number(saved.width) || 340));
  document.documentElement.style.setProperty("--info-width", `${width}px`);
  const storedTab = normalizeInfoTab(saved.tab || "");
  infoState.tab = INFO_TABS.has(storedTab) ? storedTab : "dash";
  const open = saved.collapsed !== true;
  $("app").classList.toggle("has-info", open);
  $("info-panel").hidden = !open;
  $("info-toggle").setAttribute("aria-pressed", open ? "true" : "false");
}
applyInfo();

function matchesQuery(text) {
  const query = infoState.query.trim().toLowerCase();
  return !query || String(text || "").toLowerCase().includes(query);
}

function renderInfo() {
  const data = infoState.data;
  const agent = currentAgent();
  if (!data || !agent) return;
  if (infoState.avatarAgent !== agent.id) {
    infoState.avatarAgent = agent.id;
    $("avatar-actions").hidden = true;
    $("info-avatar").setAttribute("aria-expanded", "false");
    $("avatar-status").textContent = "";
    $("avatar-status").className = "";
  }
  $("info-avatar-art").innerHTML = agent.avatar || "";
  if ($("info-name").contentEditable !== "true") {
    $("info-name").textContent = data.name || agent.name;
  }
  for (const tab of $("info-tabs").querySelectorAll("button")) {
    tab.classList.toggle("is-active", tab.dataset.info === infoState.tab);
  }
  const body = $("info-body");
  if (infoState.tab === "runlog") body.innerHTML = runLogHtml(data);
  else if (infoState.tab === "session") body.innerHTML = sessionContextHtml();
  else if (infoState.tab === "models") body.innerHTML = modelsHtml(agent, data);
  else if (infoState.tab === "cron") body.innerHTML = jobsHtml(data);
  else if (infoState.tab === "mcp") body.innerHTML = mcpHtml(data);
  else if (infoState.tab === "apps") {
    body.innerHTML = appsHtml();
    bindGithubCard(body);
    if (state.connections && state.connections.github && state.connections.github.state === "pending") startGithubPoll(state.connections.github.interval || 5);
  }
  else if (infoState.tab === "terminal") body.innerHTML = terminalHtml();
  else if (infoState.tab === "apis") body.innerHTML = apisHtml();
  else if (infoState.tab === "loras") body.innerHTML = lorasHtml();
  else if (infoState.tab === "skills") body.innerHTML = skillsHtml(data);
  else if (infoState.tab === "media") body.innerHTML = mediaHtml(data, agent);
  else body.innerHTML = dashHtml(data, agent);
  if (infoState.tab === "skills") loadHermesSkills(agent.id);
  if ((infoState.tab === "apps" || infoState.tab === "mcp") && !state.connections) loadConnectionGrants().catch((error) => { $("info-error").textContent = error.message; });
  if (infoState.tab === "apis") loadLinkStore().catch((error) => { $("info-error").textContent = error.message; });
  if (infoState.tab === "loras") loadLoras().catch((error) => { $("info-error").textContent = error.message; });
  if (infoState.tab === "terminal") startTerminalPoll();
  else stopTerminalPoll();
}

function dashHtml(data, agent) {
  const danger = agent.id === "general" ? "" : `
    <details class="info-danger">
      <summary>Danger zone</summary>
      <button type="button" id="info-archive">Archive agent</button>
      <label>Type ${escapeHtml(agent.name)} to delete<input id="info-delete-name" autocomplete="off"></label>
      <button type="button" id="info-delete">Delete agent</button>
    </details>`;
  return `<form id="context-form" class="info-card info-form">
    <label>Display name<input name="name" value="${escapeHtml(agent.name)}"></label>
    <label>Description<textarea name="description" rows="2">${escapeHtml(data.description || "")}</textarea></label>
    <label>Agent instructions<textarea name="instructions" rows="10">${escapeHtml(data.instructions || "")}</textarea></label>
    <button type="submit">Save changes</button>
    <span class="info-save-status" role="status"></span>
  </form>${danger}`;
}

function formatBytes(size) {
  const n = Number(size) || 0;
  if (n < 1024) return `${n} B`;
  if (n < 1024 * 1024) return `${(n / 1024).toFixed(1)} KB`;
  return `${(n / (1024 * 1024)).toFixed(1)} MB`;
}

function isVideoItem(item) {
  const name = String(item.name || "").toLowerCase();
  return /\.(mp4|webm|mov|m4v)$/.test(name);
}

function isImageItem(item) {
  const name = String(item.name || "").toLowerCase();
  if (isVideoItem(item)) return true;
  return item.kind === "media" && /\.(png|jpe?g|webp|gif|bmp)$/.test(name);
}

function mediaHtml(data, agent) {
  const zipAgent = agent && agent.id ? encodeURIComponent(agent.id) : "";
  const bucket = infoState.mediaBucket === "output" ? "output" : "inbound";
  const items = (data.library || []).filter((item) => {
    const direction = item.direction === "output" ? "output" : "inbound";
    if (direction !== bucket) return false;
    return matchesQuery(`${item.name} ${item.path || ""}`);
  });
  const images = items.filter(isImageItem);
  const files = items.filter((item) => !isImageItem(item));
  const buckets = [
    ["inbound", "Inbox"],
    ["output", "Output"],
  ].map(([id, label]) => `<button type="button" data-media-bucket="${id}" class="${bucket === id ? "is-active" : ""}">${label}</button>`).join("");
  const shownImages = images.slice(0, infoState.mediaShown);
  const grid = shownImages.length
    ? `<div class="media-grid">${shownImages.map((item) => {
        const isVid = isVideoItem(item);
        const url = String(item.url || "");
        const dl = url ? `${url}${url.includes("?") ? "&" : "?"}download=1` : "#";
        const inner = isVid
          ? `<video src="${escapeHtml(url)}" muted playsinline preload="metadata"></video><span class="media-play" aria-hidden="true">&#9654;</span>`
          : `<img src="${escapeHtml(url)}" alt="${escapeHtml(item.name)}" loading="lazy">`;
        const refPath = escapeHtml(String(item.path || ""));
        const refAgent = escapeHtml(String((agent && agent.id) || ""));
        const refActions = isVid ? "" : `<span class="media-ref-actions"><button type="button" data-media-use-ref="${refPath}" data-ref-url="${escapeHtml(url)}" data-ref-name="${escapeHtml(item.name)}" title="Use as reference in the composer">Use as Ref</button><button type="button" data-media-save-ref="${refPath}" data-ref-url="${escapeHtml(url)}" data-ref-name="${escapeHtml(item.name)}" data-ref-agent="${refAgent}" data-ref-output="${item.direction === "output" ? "1" : "0"}" title="Save as a named reference">Save as Ref</button></span>`;
        return `<div class="media-cell"><button type="button" class="media-tile${isVid ? " is-video" : ""}" data-media-open="${escapeHtml(url)}" data-media-name="${escapeHtml(item.name)}" title="${escapeHtml(item.name)}">${inner}</button>${refActions}<a class="media-dl" href="${escapeHtml(dl)}" download="${escapeHtml(item.name)}" title="Download" aria-label="Download ${escapeHtml(item.name)}"><svg viewBox="0 0 24 24" width="12" height="12" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M12 4v12"/><path d="m6 11 6 6 6-6"/><path d="M5 20h14"/></svg></a></div>`;
      }).join("")}</div>${images.length > shownImages.length ? `<button type="button" class="show-more" data-more="1">Show more</button>` : ""}`
    : `<p class="hint">No images or videos in ${bucket === "output" ? "Output" : "Inbox"} yet.</p>`;
  const fileRows = files.slice(0, infoState.shown).map((item) => `
    <div class="lib-row media-file-row">
      <i class="lib-thumb file" aria-hidden="true"></i>
      <span class="media-file-name" title="${escapeHtml(item.path || item.name)}">${escapeHtml(item.name)}</span>
      <small>${formatBytes(item.size)}</small>
      <a class="media-download" href="${escapeHtml(item.url || "#")}" download="${escapeHtml(item.name)}">Download</a>
    </div>`).join("");
  const fileCard = files.length
    ? `<p class="lib-label">Files</p><div class="lib-card">${fileRows}</div>${files.length > infoState.shown ? `<button type="button" class="show-more" data-more="1">Show more files</button>` : ""}`
    : `<p class="lib-label">Files</p><p class="hint">No documents in this bucket.</p>`;
  const zip = zipAgent ? `<p class="gen-zip"><a class="gen-download" href="/api/media/zip?agent=${zipAgent}">Download all (.zip)</a></p>` : "";
  // Saved references are inputs: show them only in the Inbox view, never with generated Output.
  const refsBlock = bucket === "output" ? "" : mediaRefsHtml();
  return `${refsBlock}<div class="lib-filters media-buckets">${buckets}</div>
    ${zip}
    <p class="lib-label">${bucket === "output" ? "Generated media" : "Uploaded media"}</p>
    ${grid}
    ${fileCard}`;
}

function jobsHtml(data) {
  const jobs = (data.jobs || []).filter((job) => matchesQuery(`${job.name} ${job.prompt} ${job.schedule}`));
  const cards = jobs.map((job) => `
    <form class="job-card" data-job="${escapeHtml(job.id)}">
      <label>Name<input name="name" value="${escapeHtml(job.name)}"></label>
      <label>Schedule<input name="schedule" value="${escapeHtml(job.schedule)}" placeholder="0 9 * * *"></label>
      <label>Prompt<textarea name="prompt" rows="3">${escapeHtml(job.prompt)}</textarea></label>
      <p class="hint">${job.enabled ? "Active" : "Paused"}${job.last_status ? ` · ${escapeHtml(job.last_status)}` : ""}</p>
      <div class="job-actions">
        <button type="submit">Save</button>
        <button type="button" data-cron="pause">Pause</button>
        <button type="button" data-cron="resume">Resume</button>
        <button type="button" data-cron="run">Run now</button>
        <button type="button" data-cron="delete">Delete</button>
      </div>
      <label data-confirm hidden>Type the job name to delete<input name="confirm" autocomplete="off"></label>
    </form>`).join("");
  return `${cards || `<p class="hint">No cron jobs yet.</p>`}
    <form id="job-create" class="info-card info-form">
      <h3>New cron job</h3>
      <label>Name<input name="name" placeholder="Name"></label>
      <label>Schedule<input name="schedule" placeholder="0 9 * * *"></label>
      <label>Prompt<textarea name="prompt" rows="3"></textarea></label>
      <button type="submit">Create job</button>
    </form>`;
}

function sessionContextHtml() {
  const rows = (infoState.sessionMessages || []).filter((row) => matchesQuery(row.text));
  const totalChars = rows.reduce((sum, row) => sum + String(row.text || "").length, 0);
  const estTokens = Math.round(totalChars / 4);
  const sessionLabel = escapeHtml(String(infoState.sessionMeta?.session || "—"));
  const meter = infoState.contextStatus || {};
  const engines = `<section class="info-card">
      <h3>Context meter</h3>
      <p class="hint">${meter.messages || rows.length} messages · ~${Number(meter.tokens || estTokens).toLocaleString()} tokens · ${meter.percent || 0}% of window</p>
      <p class="hint">Last compacted: ${escapeHtml(meter.last_compacted_at || "never")}</p>
    </section>
    <section class="info-card">
      <h3>Context engines</h3>
      <label class="lib-row"><input type="checkbox" data-context-toggle="ponytail" ${meter.ponytail && meter.ponytail.enabled ? "checked" : ""}><span class="skill-copy"><strong>Ponytail</strong><small>${meter.ponytail && meter.ponytail.available ? "Available" : "Not installed"}</small></span></label>
      <label class="lib-row"><input type="checkbox" data-context-toggle="graphify" ${meter.graphify && meter.graphify.enabled ? "checked" : ""}><span class="skill-copy"><strong>Graphify</strong><small>${meter.graphify && meter.graphify.available ? "Available" : "Not installed"} · local only</small></span></label>
      <label class="lib-row"><input type="checkbox" data-context-toggle="supermemory_autosave" ${meter.supermemory && meter.supermemory.autosave ? "checked" : ""}><span class="skill-copy"><strong>Supermemory</strong><small>${escapeHtml((meter.supermemory && meter.supermemory.status) || "Not connected")}</small></span></label>
      <form id="memory-search" class="info-form"><label>Recall<input name="query" autocomplete="off" placeholder="Search memory"></label><button type="submit">Search</button></form>
      <p class="hint" id="memory-hits">${escapeHtml(infoState.memoryHits || "")}</p>
    </section>`;
  const windowNote =
    rows.length > 40
      ? `<p class="hint">Each turn sends the latest <strong>40</strong> active messages to the model. Older rows stay in storage until you delete them.</p>`
      : "";
  const list = rows
    .map((row) => {
      const preview = previewText(row.text || "");
      const short = preview.length > 240 ? `${preview.slice(0, 240)}…` : preview;
      const chars = String(row.text || "").length.toLocaleString();
      return `<article class="ctx-row">
      <header class="ctx-row-head">
        <span class="ctx-role ctx-role--${escapeHtml(row.role)}">${escapeHtml(row.role)}</span>
        <span class="ctx-chars">${chars} chars</span>
        <button type="button" class="ctx-delete" data-session-delete="${escapeHtml(String(row.id))}" title="Delete message" aria-label="Delete message">×</button>
      </header>
      <pre class="ctx-preview">${escapeHtml(short)}</pre>
    </article>`;
    })
    .join("");
  return `${engines}<section class="info-card session-context-card">
    <div class="session-context-head">
      <div>
        <h3>Session context</h3>
        <p class="hint">Hermes chat history for this agent (<code>state.db</code>). Shared with the linked Telegram topic when one exists.</p>
        <p class="hint">${rows.length} messages · ~${estTokens.toLocaleString()} est. tokens · session <code>${sessionLabel}</code>${infoState.sessionHasMore ? " · showing latest page" : ""}</p>
      </div>
      <button type="button" class="session-clear" id="session-clear-all" ${rows.length ? "" : "disabled"}>Delete all context</button>
    </div>
    ${windowNote}
    <div class="session-context-list">${list || `<p class="hint">No messages stored for this session yet.</p>`}</div>
  </section>`;
}

async function loadSessionContext() {
  const agent = currentAgent();
  if (!agent) return;
  const data = await api(`/api/transcript?agent=${encodeURIComponent(agent.id)}&limit=120`);
  infoState.sessionAgent = agent.id;
  infoState.sessionMessages = data.messages || [];
  infoState.sessionHasMore = Boolean(data.has_more);
  infoState.sessionMeta = { session: data.session || "", profile: data.profile || "" };
  try {
    infoState.contextStatus = await api(`/api/context/status?agent=${encodeURIComponent(agent.id)}`);
  } catch (error) {
    infoState.contextStatus = {};
  }
}

async function clearAllSessionContext() {
  if (
    !window.confirm(
      "Delete all session context for this agent? Every stored user and assistant message will be removed from model history. Linked output files for these turns will be removed. Uploaded inbox files are kept. This cannot be undone.",
    )
  ) {
    return;
  }
  await api("/api/transcript/clear", {
    method: "POST",
    body: JSON.stringify({ agent: state.current }),
  });
  infoState.sessionMessages = [];
  await loadTranscript({ preserveLocal: false });
  await loadSessionContext();
  renderInfo();
  drawTranscript();
}

async function deleteSessionContextMessage(messageId) {
  const item = (infoState.sessionMessages || []).find((row) => String(row.id) === String(messageId));
  if (!item) return;
  if (!window.confirm(deleteMessageConfirmText(item))) return;
  const chatRow = chatHistory().find((row) => String(row.id) === String(messageId));
  rememberDeleted(chatRow || item);
  state.transcript = filterDeletedRows(chatHistory().filter((row) => String(row.id) !== String(messageId)));
  syncTranscriptCache();
  drawTranscript();
  try {
    await api("/api/transcript/delete", {
      method: "POST",
      body: JSON.stringify({ agent: state.current, message_id: String(messageId), ...(isManagedConversation() ? { session: state.conversation } : {}) }),
    });
  } catch (error) {
    setStatus("Could not delete the message on the server.", true);
  }
  await loadSessionContext();
  renderInfo();
  drawTranscript();
}

function appAccountRow(id, title, status, on) {
  return `<label class="lib-row"><input type="checkbox" data-app-grant="${escapeHtml(id)}" ${on ? "checked" : ""}><span class="skill-copy"><strong>${escapeHtml(title)}</strong><small>${escapeHtml(status)}</small></span></label>`;
}

async function loadLinkStore() {
  if (state.linkStore || state.linkStoreLoading) return;
  state.linkStoreLoading = true;
  try {
    state.linkStore = await api("/api/link-store");
  } finally {
    state.linkStoreLoading = false;
  }
  const body = $("info-body");
  if (body && infoState.tab === "apis") body.innerHTML = apisHtml();
}

async function loadLoras() {
  if (state.loras || state.lorasLoading) return;
  state.lorasLoading = true;
  try {
    const data = await api("/api/loras");
    state.loras = data.loras || [];
  } finally {
    state.lorasLoading = false;
  }
  const body = $("info-body");
  if (body && infoState.tab === "loras") body.innerHTML = lorasHtml();
}

const HIDDEN_NOUS_GOOGLE_APPS = new Set([
  "gmail",
  "googledrive",
]);
const NOUS_APP_TITLES = {
  googlecalendar: "Google Calendar",
  googledocs: "Google Docs",
  googlesheets: "Google Sheets",
  googleslides: "Google Slides",
  googletasks: "Google Tasks",
};

function renderGoogleServiceRows(service, title, statusObj, fallbackAgents, currentAgentId) {
  const rawAccounts = Array.isArray(statusObj && statusObj.accounts) ? statusObj.accounts : [];
  let accounts = rawAccounts;
  if (!accounts.length && statusObj && statusObj.state === "connected") {
    accounts = [{ id: (statusObj.email || "primary").toLowerCase(), email: statusObj.email || "", state: "connected", agents: fallbackAgents || [] }];
  }
  const rows = [];
  for (const acct of accounts) {
    const email = acct.email || acct.id || "Connected account";
    if (!matchesQuery(service + " " + title + " " + email)) continue;
    const on = Array.isArray(acct.agents) ? acct.agents.includes(currentAgentId) : Boolean((fallbackAgents || []).includes(currentAgentId));
    let sub = "Not connected";
    if (acct.state === "connected") {
      if (service === "gmail" && statusObj && statusObj.tools === "not_loading") {
        sub = "Connected, but agent tools not loading";
      } else {
        sub = on ? "Connected (enabled for this bot)" : "Connected (off for this bot)";
      }
    } else if (acct.state === "reconnect") {
      sub = "Reconnect needed";
    }
    rows.push(
      `<label class="lib-row"><input type="checkbox" data-google-grant="${escapeHtml(service)}" data-account-id="${escapeHtml(acct.id || email)}" ${on ? "checked" : ""}><span class="skill-copy"><strong>${escapeHtml(email)}</strong><small>${escapeHtml(sub)}</small></span></label>`
    );
  }
  const addLabel = accounts.length ? "Add account" : ("Connect " + title);
  const header = `<div class="google-service-head"><strong>${escapeHtml(title)}</strong><button type="button" class="apps-add-btn" data-sidebar-connect="${escapeHtml(service)}" data-add-account="1">${escapeHtml(addLabel)}</button></div>`;
  const empty = accounts.length
    ? (rows.length ? "" : `<p class="hint">Hidden by search.</p>`)
    : `<p class="hint">No ${escapeHtml(title)} account connected yet.</p>`;
  return header + rows.join("") + empty;
}

function appsHtml() {
  const data = state.connections;
  if (!data) return `<section class="info-card"><h3>Accounts</h3><p class="hint">Loading accounts…</p></section>`;
  const agent = state.current;
  const saved = data.connections || [];
  const gmail = data.gmail || { state: "disconnected", accounts: [] };
  const gmailSaved = saved.find((item) => item.id === "gmail");
  const driveAuth = data.drive || { state: "disconnected", email: "", accounts: [] };
  const driveSaved = saved.find((item) => item.id === "drive" || item.preset === "drive");
  const gmailBlock = renderGoogleServiceRows("gmail", "Gmail", gmail, (gmailSaved && gmailSaved.agents) || [], agent);
  const driveBlock = renderGoogleServiceRows("drive", "Google Drive", driveAuth, (driveSaved && driveSaved.agents) || [], agent);
  const nous = ((state.nous && state.nous.apps) || []).filter(
    (item) => !HIDDEN_NOUS_GOOGLE_APPS.has(String(item.id || "").toLowerCase())
  );
  const nousRows = nous.filter((item) => matchesQuery(`${item.title || ""} ${item.id}`)).map((item) => {
    const link = state.nousLink && state.nousLink.app === item.id ? state.nousLink : null;
    const extra = link && link.url ? ` <a href="${escapeHtml(link.url)}" target="_blank" rel="noopener">Open the Nous link</a>` : "";
    const expired = link && link.expired ? " Link expired. Try again." : "";
    const status = item.status === "connected" ? "Connected" : "Not connected";
    const action = item.status === "connected" ? "Disconnect" : "Connect";
    return `<div class="lib-row"><input type="checkbox" data-nous-grant="${escapeHtml(item.id)}" ${item.enabled ? "checked" : ""}><span class="skill-copy"><strong>${escapeHtml(NOUS_APP_TITLES[String(item.id || "").toLowerCase()] || item.title || item.id)}</strong><small>${escapeHtml(status)}${extra}${escapeHtml(expired)}</small></span><button type="button" data-nous-connect="${escapeHtml(item.id)}" data-nous-on="${item.status === "connected" ? "1" : "0"}">${action}</button></div>`;
  });
  const nousError = state.nous && state.nous.error ? `<p class="hint">${escapeHtml(state.nous.error)}</p>` : "";
  return `<section class="info-card apps-card"><h3>Google accounts</h3>${gmailBlock}<hr class="apps-divider">${driveBlock}</section>
    <section class="info-card apps-card"><h3>GitHub</h3>${githubCard(data)}</section>
    <section class="info-card apps-card"><h3>Nous apps</h3>${nousError}${nousRows.join("") || `<p class="hint">No Nous apps in the cache yet.</p>`}</section>`;
}

let terminalState = { lanes: [], active: "", output: "", online: false, taskOpen: false, pinned: true, mode: "single", picked: [], swarms: [] };

function terminalHtml() {
  const agent = currentAgent();
  const slug = agent && agent.id !== "captain-first-mate" ? agent.id : "";
  const lanes = (terminalState.lanes || []).filter((lane) => !slug || lane.agent === slug || (!lane.agent && lane.name.startsWith(`${slug}-`)));
  const pills = lanes.map((lane) => {
    const tone = lane.stalled ? "stalled" : (lane.status || "idle");
    return `<button type="button" class="term-pill${lane.name === terminalState.active ? " is-active" : ""}" data-lane="${escapeHtml(lane.name)}"><span class="term-dot is-${escapeHtml(tone)}"></span> ${escapeHtml(lane.name)}</button>${openAppHtml(lane.preview_url)}<button type="button" class="term-pill" data-lane-stop="${escapeHtml(lane.name)}">Stop</button>`;
  }).join("");
  const task = terminalState.taskOpen ? `<form id="captain-task" class="info-card info-form term-task"><label>Project<input name="project" autocomplete="off" required></label><label>Task<textarea name="prompt" rows="3" required></textarea></label><button type="submit">Launch</button></form>` : "";
  const status = terminalState.online ? `${agent ? agent.name : "Agent"} · Online` : "Sandbox offline";
  return `<section class="info-card"><div class="term-head"><span class="term-dot${terminalState.online ? " is-on" : ""}"></span><span>${escapeHtml(status)}</span><button type="button" class="term-pill" id="lane-add">+ Lane</button><button type="button" class="term-pill" id="task-toggle">+ Task</button></div></section>
    ${task}
    <div class="term-lanes">${pills || `<p class="hint">No lanes for this agent.</p>`}</div>
    <div class="term-shell"><pre id="term-view" class="term-view is-live" tabindex="0" aria-label="Terminal">${escapeHtml(terminalState.output || "")}</pre>
    <div class="term-prompt-bar" data-term-focus="agent"><span class="term-prompt-prefix">builder@sandbox:/workspace/${escapeHtml(slug || "bot")} $</span><span id="agent-term-typed" class="term-prompt-typed">${escapeHtml(agentTermLine)}</span><span class="term-cursor" aria-hidden="true"></span></div>
    <input id="term-keys" class="term-keys" autocomplete="off" autocapitalize="off" spellcheck="false" aria-label="Terminal input"></div>`;
}

function captainsViewOpen() {
  return Boolean($("captains") && !$("captains").hidden);
}

function botTermDockOpen() {
  return Boolean($("bot-term-dock") && !$("bot-term-dock").hidden);
}

function terminalViewOpen() {
  return botTermDockOpen() || (infoState.tab === "terminal" && $("info-panel") && !$("info-panel").hidden);
}

function stopTerminalPoll() {
  if (terminalPoll) window.clearInterval(terminalPoll);
  terminalPoll = 0;
  if (!captainsViewOpen() && captainSwarmPoll) {
    window.clearInterval(captainSwarmPoll);
    captainSwarmPoll = 0;
  }
}

function syncSwarmPoll() {
  const live = (terminalState.swarms || []).some((swarm) => Number((swarm.counts || {}).running) > 0);
  const watching = captainsViewOpen() || terminalViewOpen();
  if (!live || !watching) {
    if (captainSwarmPoll) window.clearInterval(captainSwarmPoll);
    captainSwarmPoll = 0;
    return;
  }
  if (captainSwarmPoll) return;
  captainSwarmPoll = window.setInterval(() => {
    if (document.hidden) return;
    if (terminalViewOpen()) refreshTerminal().catch(() => {});
    else if (captainsViewOpen()) refreshCaptains().catch(() => {});
  }, 1200);
}

function paintBotTermDock() {
  const host = $("bot-term-dock-body");
  if (!host || !botTermDockOpen()) return;
  const agent = currentAgent();
  const slug = agent && agent.id !== "captain-first-mate" ? agent.id : "bot";
  const title = $("bot-term-dock-title");
  if (title) title.textContent = `${agent ? agent.name : "Bot"} · Sandbox Terminal${terminalState.online ? " (Online)" : " (Offline)"}`;
  const existing = $("term-view");
  if (existing && host.contains(existing) && $("term-keys")) {
    existing.textContent = terminalState.output || "";
    existing.scrollTop = existing.scrollHeight;
    const typed = $("agent-term-typed");
    if (typed) typed.textContent = agentTermLine;
    return;
  }
  host.innerHTML = `<div class="term-shell"><pre id="term-view" class="term-view is-live" tabindex="0" aria-label="Bot terminal">${escapeHtml(terminalState.output || "")}</pre><div class="term-prompt-bar" data-term-focus="agent"><span class="term-prompt-prefix">builder@sandbox:/workspace/${escapeHtml(slug)} $</span><span id="agent-term-typed" class="term-prompt-typed">${escapeHtml(agentTermLine)}</span><span class="term-cursor" aria-hidden="true"></span></div><input id="term-keys" class="term-keys" autocomplete="off" autocapitalize="off" spellcheck="false" aria-label="Terminal input"></div>`;
  const view = $("term-view");
  if (view) view.scrollTop = view.scrollHeight;
}

function startTerminalPoll() {
  refreshTerminal().catch(() => {});
  if (terminalPoll) return;
  terminalPoll = window.setInterval(() => {
    if (!terminalViewOpen() || document.hidden) return;
    refreshTerminal().catch(() => {});
  }, 700);
}

async function refreshTerminal() {
  await refreshCaptainState();
  const slug = state.current && state.current !== "captain-first-mate" ? state.current : "";
  const scoped = (terminalState.lanes || []).filter((lane) => !slug || lane.agent === slug);
  if (terminalState.active && !scoped.some((lane) => lane.name === terminalState.active)) terminalState.active = "";
  if (terminalState.active) {
    const view = $("term-view");
    const pinned = !view || view.scrollTop + view.clientHeight >= view.scrollHeight - 12;
    const lane = await api(`/api/captain/lanes/${encodeURIComponent(terminalState.active)}/output?lines=120`);
    terminalState.output = lane.output || "";
    terminalState.pinned = pinned;
  } else if (slug && terminalState.online) {
    const session = await api(`/api/captain/agent-terminal/${encodeURIComponent(slug)}`);
    terminalState.output = session.output || "";
    terminalState.lanes = session.lanes || scoped;
  } else {
    terminalState.output = terminalState.online ? "" : "Sandbox offline.";
  }
  if (botTermDockOpen()) paintBotTermDock();
  if (captainsViewOpen()) drawCaptains(captainsSnapshot);
  const body = $("info-body");
  if (!body || infoState.tab !== "terminal") return;
  const active = document.activeElement;
  const keepTerm = active && (active.id === "term-view" || active.id === "term-keys");
  const keep = active && body.contains(active) && (active.tagName === "INPUT" || active.tagName === "TEXTAREA") && active.id !== "term-keys";
  const draft = keep ? active.value : "";
  const name = keep ? active.name : "";
  const existing = $("term-view");
  if (existing && $("term-keys") && !terminalState.taskOpen) {
    existing.textContent = terminalState.output || "";
    if (terminalState.pinned) existing.scrollTop = existing.scrollHeight;
    const status = body.querySelector(".term-head span:not(.term-dot)");
    const agent = currentAgent();
    if (status) status.textContent = terminalState.online ? `${agent ? agent.name : "Agent"} · Online` : "Sandbox offline";
    const dot = body.querySelector(".term-head .term-dot");
    if (dot) dot.classList.toggle("is-on", Boolean(terminalState.online));
    if (keepTerm) active.focus();
    return;
  }
  body.innerHTML = terminalHtml();
  const next = $("term-view");
  if (next && terminalState.pinned) next.scrollTop = next.scrollHeight;
  if (keepTerm && $("term-keys")) $("term-keys").focus();
  if (keep && name) {
    const field = body.querySelector(`[name="${name}"]`);
    if (field) {
      field.value = draft;
      field.focus();
    }
  }
}

function apisHtml() {
  if (!state.linkStore) return `<section class="info-card"><h3>APIs & SSH</h3><p class="hint">Loading connections…</p></section>`;
  return linkSectionsHtml();
}

function linkSectionsHtml() {
  const store = state.linkStore || { apis: [], ssh: [] };
  const agent = state.current;
  const apis = (store.apis || []).map((item) => {
    const on = (item.agents || []).includes(agent);
    return `<div class="lib-row"><input type="checkbox" data-link-grant="api" data-link-id="${escapeHtml(item.id)}" ${on ? "checked" : ""}><span class="skill-copy"><strong>${escapeHtml(item.name || item.id)}</strong><small>${item.saved ? "Saved" : "No key"}</small></span><button type="button" data-link-delete="api" data-link-id="${escapeHtml(item.id)}">Delete</button></div>`;
  }).join("");
  const ssh = (store.ssh || []).map((item) => {
    const on = (item.agents || []).includes(agent);
    return `<div class="lib-row"><input type="checkbox" data-link-grant="ssh" data-link-id="${escapeHtml(item.id)}" ${on ? "checked" : ""}><span class="skill-copy"><strong>${escapeHtml(item.label || item.id)}</strong><small>${escapeHtml(item.host || "")}</small></span><button type="button" data-link-delete="ssh" data-link-id="${escapeHtml(item.id)}">Delete</button></div>`;
  }).join("");
  return `<section class="info-card"><h3>APIs</h3><div class="link-list">${apis || `<p class="hint">No API connections.</p>`}</div></section>
    <form id="api-link" class="info-card info-form" autocomplete="off"><h3>Add API</h3><label>Name<input name="api-label" autocomplete="off" data-lpignore="true" data-1p-ignore="true" required></label><label>Key<span class="secret-field"><input name="api-token" type="password" autocomplete="new-password" data-lpignore="true" data-1p-ignore="true" required>${secretToggleHtml()}</span></label><button type="submit">Save</button></form>
    <section class="info-card"><h3>SSH</h3><div class="link-list">${ssh || `<p class="hint">No SSH connections.</p>`}</div></section>
    <form id="ssh-link" class="info-card info-form" autocomplete="off"><h3>Add SSH</h3><label>Name<input name="ssh-label" autocomplete="off" data-lpignore="true" data-1p-ignore="true" placeholder="RunPod SSH" required></label><label>Key<span class="secret-field"><textarea name="ssh-secret" class="is-masked" rows="3" autocomplete="new-password" data-lpignore="true" data-1p-ignore="true" required></textarea>${secretToggleHtml()}</span></label><details class="ssh-advanced"><summary>Advanced (optional)</summary><label>Host<input name="host" autocomplete="off" data-lpignore="true" data-1p-ignore="true"></label><label>Port<input name="port" autocomplete="off" data-lpignore="true" data-1p-ignore="true"></label><label>Username<input name="ssh-adv-user" autocomplete="off" data-lpignore="true" data-1p-ignore="true"></label><label>Password<span class="secret-field"><input name="ssh-adv-pass" type="password" autocomplete="new-password" data-lpignore="true" data-1p-ignore="true">${secretToggleHtml()}</span></label><label>Pod id<input name="pod_id" autocomplete="off" data-lpignore="true" data-1p-ignore="true"></label><label>LoRA directory<input name="loras_dir" value="/workspace/ComfyUI/models/loras" autocomplete="off" data-lpignore="true" data-1p-ignore="true"></label></details><button type="submit">Save</button></form>`;
}

function secretToggleHtml() {
  return `<button type="button" class="secret-toggle" data-secret-toggle aria-label="Show secret"><svg viewBox="0 0 24 24" aria-hidden="true"><path d="M2.5 12s3.5-6.5 9.5-6.5S21.5 12 21.5 12 18 18.5 12 18.5 2.5 12 2.5 12Z" fill="none" stroke="currentColor" stroke-width="1.7"/><circle cx="12" cy="12" r="2.4" fill="none" stroke="currentColor" stroke-width="1.7"/></svg></button>`;
}

function toggleSecretField(button) {
  const field = button && button.parentElement && button.parentElement.querySelector("input, textarea");
  if (!field) return;
  const hidden = field.classList.contains("is-masked") || field.type === "password";
  if (field.tagName === "TEXTAREA") field.classList.toggle("is-masked", !hidden);
  else field.type = hidden ? "text" : "password";
  button.setAttribute("aria-label", hidden ? "Hide secret" : "Show secret");
}

function loraIdentityOn(item) {
  if (typeof item.inject_identity === "boolean") return item.inject_identity;
  return Boolean(String(item.identity_prompt || "").trim());
}

function lorasHtml() {
  state.loraIdentityDraft = state.loraIdentityDraft || {};
  const open = state.loraIdentityOpen || "";
  const rows = (state.loras || []).map((item) => {
    const id = String(item.id || "");
    const safeId = escapeHtml(id);
    const draft = state.loraIdentityDraft[id];
    const prompt = draft ? draft.identity_prompt : String(item.identity_prompt || "");
    const inject = draft ? Boolean(draft.inject_identity) : loraIdentityOn(item);
    const expanded = open === id;
    const badge = loraIdentityOn(item) && String(item.identity_prompt || "").trim() ? `<span class="lora-identity-badge">Identity on</span>` : "";
    const editor = expanded ? `<div class="lora-identity" data-lora-identity="${safeId}">
        <label class="lora-inject"><input type="checkbox" data-lora-inject="${safeId}" ${inject ? "checked" : ""}> <span>Always inject identity prompt</span></label>
        <label class="lora-identity-label">Identity prompt<textarea data-lora-prompt="${safeId}" rows="5" placeholder="e.g. young adult woman with fair skin and freckles, ...">${escapeHtml(prompt)}</textarea></label>
        <div class="lora-identity-actions"><button type="button" class="lora-identity-save" data-lora-save="${safeId}">Save</button><span class="lora-identity-status" data-lora-status="${safeId}" role="status" aria-live="polite">${escapeHtml((state.loraIdentityStatus || {})[id] || "")}</span></div>
      </div>` : "";
    return `<div class="lora-card${expanded ? " is-open" : ""}"><div class="lib-row lora-row" data-lora-toggle="${safeId}" role="button" tabindex="0" aria-expanded="${expanded ? "true" : "false"}"><span class="skill-copy"><strong>${escapeHtml(item.name || item.id)}${badge}</strong><small>${escapeHtml(item.trigger || "")} · ${escapeHtml(item.base || "")} · ${escapeHtml(item.filename || "")} · ${escapeHtml(item.status || "pending")}</small></span><label class="lora-active"><input type="checkbox" data-lora-active="${safeId}" ${item.active ? "checked" : ""}> Active</label></div>${editor}</div>`;
  }).join("");
  return `<section class="info-card"><h3>LoRAs</h3>${rows || `<p class="hint">No LoRAs yet.</p>`}</section>
    <form id="lora-add" class="info-card info-form"><h3>Add LoRA</h3><label>Name<input name="name" required></label><label>Trigger<input name="trigger"></label><label>Base<input name="base" placeholder="sdxl or z-image-turbo"></label><label>Civitai URN<input name="urn"></label><label>File<input name="file" type="file" accept=".safetensors"></label><button type="submit">Save</button></form>`;
}

function rerenderLoras() {
  const body = $("info-body");
  if (body && infoState.tab === "loras") body.innerHTML = lorasHtml();
}

function toggleLoraIdentity(id) {
  state.loraIdentityOpen = state.loraIdentityOpen === id ? "" : id;
  rerenderLoras();
}

function rememberLoraDraft(target) {
  const promptId = target.dataset ? target.dataset.loraPrompt : "";
  const injectId = target.dataset ? target.dataset.loraInject : "";
  const id = promptId || injectId;
  if (!id) return;
  state.loraIdentityDraft = state.loraIdentityDraft || {};
  const card = target.closest("[data-lora-identity]");
  if (!card) return;
  state.loraIdentityDraft[id] = {
    identity_prompt: card.querySelector("[data-lora-prompt]").value,
    inject_identity: card.querySelector("[data-lora-inject]").checked,
  };
}

async function saveLoraIdentity(id) {
  const body = $("info-body");
  const card = body ? body.querySelector(`[data-lora-identity="${CSS.escape(id)}"]`) : null;
  if (!card) return;
  const prompt = card.querySelector("[data-lora-prompt]").value;
  const inject = card.querySelector("[data-lora-inject]").checked;
  const button = card.querySelector("[data-lora-save]");
  const status = card.querySelector("[data-lora-status]");
  if (button) button.disabled = true;
  if (status) { status.textContent = "Saving…"; status.classList.remove("is-error"); }
  try {
    const data = await api(`/api/loras/${encodeURIComponent(id)}/identity`, { method: "POST", body: JSON.stringify({ identity_prompt: prompt, inject_identity: inject }) });
    if (Array.isArray(data.loras)) state.loras = data.loras;
    else if (data.lora) state.loras = (state.loras || []).map((item) => (String(item.id) === id ? { ...item, ...data.lora } : item));
    if (state.loraIdentityDraft) delete state.loraIdentityDraft[id];
    state.loraIdentityStatus = { ...(state.loraIdentityStatus || {}), [id]: "Saved" };
    const fresh = $("info-body") && $("info-body").querySelector(`[data-lora-identity="${CSS.escape(id)}"]`);
    const freshStatus = fresh && fresh.querySelector("[data-lora-status]");
    if (freshStatus) { freshStatus.textContent = "Saved"; freshStatus.classList.remove("is-error"); }
    else rerenderLoras();
    const row = (state.loras || []).find((item) => String(item.id) === id);
    const badgeHost = $("info-body") && $("info-body").querySelector(`[data-lora-toggle="${CSS.escape(id)}"] strong`);
    if (badgeHost && row) {
      const old = badgeHost.querySelector(".lora-identity-badge");
      if (old) old.remove();
      if (loraIdentityOn(row) && String(row.identity_prompt || "").trim()) badgeHost.insertAdjacentHTML("beforeend", `<span class="lora-identity-badge">Identity on</span>`);
    }
  } catch (error) {
    const message = error && error.message ? error.message : "Could not save";
    state.loraIdentityStatus = { ...(state.loraIdentityStatus || {}), [id]: message };
    if (status) { status.textContent = message; status.classList.add("is-error"); }
  } finally {
    const freshButton = $("info-body") && $("info-body").querySelector(`[data-lora-save="${CSS.escape(id)}"]`);
    if (freshButton) freshButton.disabled = false;
  }
}

function officialMcpHtml() {
  const data = state.connections;
  if (!data) return `<section class="info-card"><h3>Official remote servers</h3><p class="hint">Loading servers…</p></section>`;
  const agent = state.current;
  const saved = data.connections || [];
  const mcpRows = MCP_SERVERS.filter((id) => id !== "drive" && matchesQuery(id)).map((id) => {
    const found = saved.find((row) => row.id === id || row.preset === id);
    const on = Boolean(found && (found.agents || []).includes(agent));
    const status = found && found.enabled ? (on ? "Connected" : "Available (off for this bot)") : "Not connected";
    return appAccountRow(id, id.charAt(0).toUpperCase() + id.slice(1), status, on);
  });
  const restart = data.restart_needed
    ? `<p class="hint">Restart needed. Profile tools changed. Restart the Hermes gateway before this agent can use them. This panel does not restart it. <button type="button" id="info-restart-ack">I restarted the gateway</button></p>`
    : "";
  return `<section class="info-card mcp-sub"><h4>Official remote servers</h4><p class="hint">Check a server to turn it on for this bot.</p>${mcpRows.join("") || `<p class="hint">No official servers match the search.</p>`}${restart}</section>
    <form id="mcp-official-connect" class="info-card info-form mcp-sub"><h4>Connect an official MCP server</h4><label>Server<select name="service">${MCP_SERVERS.filter((id) => id !== "drive").map((id) => `<option value="${escapeHtml(id)}">${escapeHtml(id)}</option>`).join("")}</select></label><button type="submit">Connect</button></form>`;
}

function mcpHtml(data) {
  const mcp = (data.mcp || []).filter((item) => matchesQuery(item.name)).map((item) => `
    <label class="lib-row"><input type="checkbox" data-mcp="${escapeHtml(item.name)}" checked> <span>${escapeHtml(item.name)}</span></label>`).join("");
  return `<section class="info-card mcp-group"><h3>HERDZ connects to external services</h3><p class="hint">MCP servers HERDZ uses as a client.</p>${officialMcpHtml()}<section class="info-card mcp-sub"><h4>Connected MCP servers</h4>${mcp || `<p class="hint">No MCP servers connected.</p>`}</section>
    <form id="mcp-form" class="info-card info-form mcp-sub">
      <h4>Add MCP server</h4>
      <label>Name<input name="name" required></label>
      <label>URL<input name="url" type="url" placeholder="https://" required></label>
      <button type="submit">Add server</button>
      <span class="info-save-status" role="status"></span>
    </form></section>
    <section class="info-card mcp-group"><h3>External apps connect to HERDZ</h3><p class="hint">HERDZ MCP hub. External apps use a bearer token created in Settings.</p><p class="mcp-hub-url"><code>${escapeHtml(location.origin)}/mcp</code></p></section>`;
}

function skillsHtml(data) {
  const skills = (data.skills || []).filter((item) => matchesQuery(item.name)).map((item) => {
    const status = item.status || (item.enabled ? "enabled" : item.installed ? "installed" : "error");
    const detail = [status, item.note || item.error || item.description || ""].filter(Boolean).join(" · ");
    return `
    <label class="lib-row skill-row ${item.enabled ? "" : "is-disabled"}">
      <input type="checkbox" data-skill="${escapeHtml(item.name)}" ${item.enabled ? "checked" : ""} ${status === "disabled" && !item.installed ? "disabled" : ""}>
      <span class="skill-copy">
        <span class="skill-heading"><strong>${escapeHtml(item.name)}</strong><code class="skill-status">${escapeHtml(status)}</code>${item.sha ? `<code>${escapeHtml(item.sha.slice(0, 7))}</code>` : ""}</span>
        <small>${escapeHtml(detail)}</small>
      </span>
    </label>`;
  }).join("");
  const enabled = new Set((data.toolsets && data.toolsets.enabled) || []);
  const disabled = (data.toolsets && data.toolsets.disabled) || [];
  const names = [...enabled, ...disabled].filter((name) => matchesQuery(name));
  const tools = names.map((name) => `
    <label class="lib-row"><input type="checkbox" data-tool="${escapeHtml(name)}" ${enabled.has(name) ? "checked" : ""}> <span>${escapeHtml(name)}</span></label>`).join("");
  return `<section class="info-card" id="hermes-skill-card"><p class="hint">A switch applies on the next turn.</p><div id="hermes-skill-host"><p class="hint">Loading…</p></div></section>
    <section class="info-card"><h3>Profile skills</h3>${skills || `<p class="hint">No profile skills installed.</p>`}</section>
    <section class="info-card"><h3>Tool access</h3>${tools || `<p class="hint">No toolsets available.</p>`}</section>`;
}

function skillMeta(item) {
  return [item.version, item.source, item.path].filter(Boolean).join(" · ");
}

function skillGroupsHtml(data, toggles) {
  const groups = [
    ["installed", "Custom", data.installed || []],
    ["native", "Native", data.native || []],
  ];
  return groups.map(([id, title, rows]) => {
    const visible = rows.filter((item) => matchesQuery(`${item.title} ${item.name} ${item.description} ${item.path}`));
    const body = visible.map((item) => {
      const control = toggles
        ? `<input type="checkbox" data-hermes-id="${escapeHtml(item.id)}" ${item.enabled ? "checked" : ""} ${item.locked ? "disabled" : ""}>`
        : "";
      return `<label class="lib-row skill-row ${item.enabled ? "" : "is-disabled"}">
        ${control}
        <span class="skill-copy">
          <span class="skill-heading"><strong>${escapeHtml(item.title || item.name)}</strong><code class="skill-status">${escapeHtml(item.kind)}</code>${item.version ? `<code>${escapeHtml(item.version)}</code>` : ""}</span>
          <small>${escapeHtml(item.description || "")}</small>
          <small>${escapeHtml(skillMeta(item))}</small>
          ${item.reason ? `<small>${escapeHtml(item.reason)}</small>` : ""}
        </span>
      </label>`;
    }).join("");
    return `<section class="info-card skill-group" data-skill-group="${id}"><h3>${escapeHtml(title)}</h3>${body || `<p class="hint">Nothing in this group.</p>`}</section>`;
  }).join("");
}

function changelogHtml(rows) {
  const list = (rows || []).map((row) => `<li class="skill-change">
      <span>${escapeHtml(row.ts || "")} · ${escapeHtml(row.who || "")} · ${escapeHtml(row.agent || "")} · ${escapeHtml(row.skill || "")}</span>
      <span>${row.before ? "on" : "off"} → ${row.after ? "on" : "off"}</span>
      <button type="button" data-revert="${escapeHtml(row.id || "")}">Revert</button>
    </li>`).join("");
  return list ? `<ul class="skill-log">${list}</ul>` : `<p class="hint">No skill changes yet.</p>`;
}

function compareHtml(data) {
  if (!data) return "";
  const line = (label, block) => `<p><strong>${label}</strong> ${block.turns} turns · tokens ${block.prompt_tokens}+${block.completion_tokens} · ${block.duration_ms} ms avg · retries ${block.retries} · 503s ${block.http_503}</p>`;
  return `${line("With", data.with_skill)} ${line("Without", data.without_skill)}`;
}

async function loadHermesSkills(agentId) {
  const host = $("hermes-skill-host");
  if (!host) return;
  try {
    const data = await api(`/api/hermes-skills?agent=${encodeURIComponent(agentId)}`);
    if (!$("hermes-skill-host")) return;
    $("hermes-skill-host").innerHTML = `${skillGroupsHtml(data, true)}
      <h3>Change log</h3>${changelogHtml(data.changelog)}
      <form id="agent-skill-compare" class="info-form">
        <label>Compare <select name="skill">${(data.installed || []).concat(data.native || []).map((item) => `<option value="${escapeHtml(item.id)}">${escapeHtml(item.title || item.name)}</option>`).join("")}</select></label>
        <button type="submit">Compare</button>
      </form>
      <div id="agent-skill-compare-out"></div>`;
  } catch (error) {
    if ($("hermes-skill-host")) $("hermes-skill-host").innerHTML = `<p class="hint">${escapeHtml(error.message)}</p>`;
  }
}

async function openSkills() {
  document.body.dataset.agent = state.current || "";
  showChatChrome(false);
  $("connections").hidden = true;
  $("settings").hidden = true;
  $("captains").hidden = true;
  if ($("global-cmd")) $("global-cmd").hidden = true;
  setGlobalTermActive(false);
  stopCaptains();
  leaveCaptainChrome();
  $("skills-page").hidden = false;
  $("agent-name").textContent = "Skills";
  $("agent-desc").textContent = "Skills, plugins, and programs";
  $("sidebar").classList.remove("is-open");
  try {
    const data = await api("/api/hermes-skills");
    $("skills-catalog").innerHTML = skillGroupsHtml(data, false);
    $("skills-log").innerHTML = changelogHtml(data.changelog);
    const agents = state.agents || [];
    $("skills-compare-agent").innerHTML = agents.map((agent) => `<option value="${escapeHtml(agent.id)}">${escapeHtml(agent.name)}</option>`).join("");
    const choices = (data.installed || []).concat(data.native || []);
    $("skills-compare-skill").innerHTML = choices.map((item) => `<option value="${escapeHtml(item.id)}">${escapeHtml(item.title || item.name)}</option>`).join("");
    $("skills-error").textContent = "";
  } catch (error) {
    $("skills-error").textContent = error.message;
  }
}

async function loadSwarms() {
  const data = await api(`/api/swarms?agent=${encodeURIComponent(state.current)}`);
  swarmList = data.swarms || [];
}

function swarmLogColumn(row) {
  const text = [row.log, row.output].filter(Boolean).join("\n\n");
  const skipped = row.status === "skipped" ? " is-skipped" : "";
  return `<article class="swarm-log-col${skipped}"><header><span class="swarm-dot ${swarmDotClass(row.status)}"></span><strong>${escapeHtml(row.title || "")}</strong><small>${escapeHtml(swarmMeta(row))}</small></header><pre>${escapeHtml(text || "No log yet.")}</pre></article>`;
}

function swarmLogGrid(swarm) {
  const workers = (swarm.workers || []).map((row) => swarmLogColumn(row)).join("");
  const close = [swarm.verifier, swarm.synthesis].filter(Boolean).map((row) => swarmLogColumn(row)).join("");
  return `<div class="swarm-log-grid">${workers}</div><div class="swarm-log-grid swarm-log-close">${close}</div>`;
}

function swarmFilterHtml() {
  const options = swarmList.map((swarm) => `<option value="${escapeHtml(swarm.id)}" ${infoState.swarmId === swarm.id ? "selected" : ""}>${escapeHtml((swarm.goal || swarm.id || "").slice(0, 64))}</option>`).join("");
  return `<label class="hint swarm-filter">Swarm <select id="swarm-log-filter"><option value="">All runs</option>${options}</select></label>`;
}

function runLogHtml(data) {
  const filter = swarmFilterHtml();
  if (infoState.swarmId) {
    const swarm = swarmList.find((item) => item.id === infoState.swarmId);
    if (swarm) return `<section class="info-card run-log-card"><h3>Logs</h3>${filter}${swarmLogGrid(swarm)}</section>`;
  }
  const runs = (data.run_logs || []).filter((run) => matchesQuery(`${run.status} ${run.model} ${run.id} ${run.error || ""}`));
  if (!runs.length) {
    return `<section class="info-card run-log-card"><h3>Logs</h3>${filter}<p class="hint">No runs yet. Send a message to start a timeline.</p></section>`;
  }
  return `<section class="info-card run-log-card"><h3>Logs</h3>${filter}<p class="hint">Full execution timeline with step duration, model, and token cost when recorded.</p>${runs.map((run) => {
    const steps = (run.steps || []).map((step) => {
      const tokens = step.tokens ? `tokens ${step.tokens.prompt || 0}+${step.tokens.completion || 0}` : "";
      const meta = [
        step.model ? escapeHtml(step.model) : "",
        step.ms ? `${step.ms}ms` : "",
        step.started && step.ended ? `${escapeHtml(step.started)}–${escapeHtml(step.ended)}` : "",
        step.cost ? `$${escapeHtml(step.cost)}` : "",
        tokens,
        step.detail ? escapeHtml(step.detail) : "",
      ].filter(Boolean).join(" · ");
      const err = step.error ? `<pre class="run-log-error">${escapeHtml(step.error)}</pre>` : "";
      return `<li class="run-log-step ${escapeHtml(step.status || "")}"><span class="run-log-step-name">${escapeHtml(step.name || "step")}</span><span class="run-log-step-meta">${meta}</span>${err}</li>`;
    }).join("");
    const totalMs = (run.steps || []).reduce((sum, step) => sum + (Number(step.ms) || 0), 0);
    const topError = run.error ? `<pre class="run-log-error run-log-error-top">${escapeHtml(run.error)}</pre>` : "";
    const when = escapeHtml(run.started || "");
    const dur = totalMs ? `${Math.round(totalMs)}ms total` : "";
    const title = `${when} · ${escapeHtml(run.status || "")}${run.model ? ` · ${escapeHtml(run.model)}` : ""}${dur ? ` · ${dur}` : ""}`;
    const open = infoState.runFocus ? run.id === infoState.runFocus : runs[0] === run;
    return `<details class="run-log-entry" ${open ? "open" : ""} data-run-id="${escapeHtml(run.id || "")}"><summary>${title}</summary><ul class="run-log-steps">${steps || "<li class='hint'>No steps recorded</li>"}</ul>${topError}</details>`;
  }).join("")}</section>`;
}

function modelsHtml(agent, data) {
  if (data.models) state.agentModels = data.models;
  const saved = data.models || state.agentModels;
  const rows = (saved.available || chatModelOptions());
  const optionList = (selected) => (rows.length ? rows : Object.entries(KNOWN_MODELS).map(([id, label]) => ({ id, label }))).map((item) => `<option value="${escapeHtml(item.id)}" ${item.id === selected ? "selected" : ""}>${escapeHtml(item.label || item.id)}</option>`).join("");
  const config = data.study_config || {};
  const selected = (value, fallback) => (value || fallback);
  const study = agent.id === "ui-reverse" ? `
    <label>Screen analysis<select name="vision_model"><option value="gemini-3.5-flash-lite" ${selected(config.vision_model, "gemini-3.5-flash-lite") === "gemini-3.5-flash-lite" ? "selected" : ""}>Gemini 3.5 Flash-Lite</option><option value="gemini-3.8-flash" ${config.vision_model === "gemini-3.8-flash" ? "selected" : ""}>Gemini 3.8 Flash</option></select></label>
    <label>Flow review<select name="review_model"><option value="gemini-3.8-flash" ${selected(config.review_model, "gemini-3.8-flash") === "gemini-3.8-flash" ? "selected" : ""}>Gemini 3.8 Flash</option><option value="gemini-3.5-flash-lite" ${config.review_model === "gemini-3.5-flash-lite" ? "selected" : ""}>Gemini 3.5 Flash-Lite</option></select></label>
    <label>BUILD.md writer<select name="reason_model"><option value="deepseek-v4-pro" ${selected(config.reason_model, "deepseek-v4-pro") === "deepseek-v4-pro" ? "selected" : ""}>DeepSeek V4 Pro</option><option value="deepseek-flash" ${config.reason_model === "deepseek-flash" ? "selected" : ""}>DeepSeek V4 Flash</option><option value="gemini-4-hydrogen" ${config.reason_model === "gemini-4-hydrogen" ? "selected" : ""}>Gemini 4 Hydrogen · Google</option></select></label>
    <label>Reasoning effort<select name="reasoning_effort"><option value="low" ${config.reasoning_effort === "low" ? "selected" : ""}>Low</option><option value="high" ${selected(config.reasoning_effort, "high") === "high" ? "selected" : ""}>High</option><option value="max" ${config.reasoning_effort === "max" ? "selected" : ""}>Max</option></select></label>` : "";
  return `<form id="models-form" class="info-card info-form">
    <label>Principal model<select name="principal">${optionList(saved.principal || state.model || "deepseek-flash")}</select></label>
    <label>QA Judge model<select name="qa">${optionList(saved.qa || "deepseek-flash")}</select></label>
    <label class="check"><input name="qa_enabled" type="checkbox" ${saved.qa_enabled ? "checked" : ""}> QA Judge enabled</label>
    <label>QA rounds<select name="qa_rounds"><option value="1" ${String(saved.qa_rounds || 1) === "1" ? "selected" : ""}>1</option><option value="2" ${String(saved.qa_rounds) === "2" ? "selected" : ""}>2</option></select></label>
    ${study}
    <button type="submit">Save models</button>
    <span class="info-save-status" role="status"></span>
  </form>`;
}

async function loadInfo() {
  const agent = currentAgent();
  if (!agent) return;
  const requested = agent.id;
  try {
    if (infoState.sessionAgent && infoState.sessionAgent !== requested) {
      infoState.sessionMessages = null;
      infoState.sessionAgent = "";
    }
    const data = await api(`/api/agent-panel?agent=${encodeURIComponent(requested)}`);
    if (state.current !== requested) return;
    infoState.data = data;
    if (infoState.tab === "session") await loadSessionContext();
    if (state.current !== requested) return;
    $("info-error").textContent = "";
    renderInfo();
  } catch (error) {
    if (state.current === requested) $("info-error").textContent = error.message;
  }
}

async function openInfo(tab, agentId) {
  if (agentId && agentId !== state.current) await selectAgent(agentId);
  if (tab) infoState.tab = tab;
  $("info-panel").hidden = false;
  $("app").classList.add("has-info");
  $("info-toggle").setAttribute("aria-pressed", "true");
  saveInfo();
  await loadInfo();
}

let runLogToastTimer = 0;

function showRunLogToast(button, message) {
  if (!button || !message) return;
  const footer = button.closest(".turn-meta");
  if (!footer) return;
  footer.querySelectorAll(".turn-meta-log-toast").forEach((node) => node.remove());
  clearTimeout(runLogToastTimer);
  const tip = document.createElement("span");
  tip.className = "turn-meta-log-toast";
  tip.setAttribute("role", "status");
  tip.textContent = message;
  footer.append(tip);
  runLogToastTimer = window.setTimeout(() => {
    tip.classList.add("is-out");
    window.setTimeout(() => tip.remove(), 400);
  }, 3200);
}

async function openRunLog(runId, messageId, button) {
  let id = (runId || "").trim();
  if (!id && messageId) {
    try {
      const link = await api(
        `/api/run-log?agent=${encodeURIComponent(state.current)}&message=${encodeURIComponent(messageId)}`,
      );
      id = (link.run_id || "").trim();
    } catch (error) {
      showRunLogToast(button, error.message || "Could not resolve run log");
      return;
    }
  }
  if (!id) {
    showRunLogToast(button, "No log for this turn yet. New replies record a run automatically.");
    return;
  }
  infoState.tab = "runlog";
  infoState.runFocus = id;
  $("info-panel").hidden = false;
  $("app").classList.add("has-info");
  $("info-toggle").setAttribute("aria-pressed", "true");
  saveInfo();
  try {
    const row = await api(`/api/run-log?agent=${encodeURIComponent(state.current)}&run=${encodeURIComponent(id)}`);
    if (row.run) {
      upsertRunLog(row.run);
    } else {
      showRunLogToast(button, "Run log file not found on disk for this turn.");
    }
  } catch (error) {
    showRunLogToast(button, error.message || "Could not load run log");
  }
  await loadInfo();
  renderInfo();
  let target = $("info-body").querySelector(`details[data-run-id="${CSS.escape(id)}"]`);
  if (target) {
    target.open = true;
    target.scrollIntoView({ block: "nearest", behavior: "smooth" });
  }
}

function closeInfo() {
  $("info-panel").hidden = true;
  $("app").classList.remove("has-info");
  $("info-toggle").setAttribute("aria-pressed", "false");
  saveInfo();
}

async function panelAction(payload) {
  await api("/api/agent-panel", { method: "POST", body: JSON.stringify({ agent: state.current, ...payload }) });
  await loadInfo();
}

$("open-info").addEventListener("click", () => {
  if ($("info-panel").hidden) openInfo(infoState.tab);
  else closeInfo();
});
$("info-toggle").addEventListener("click", () => {
  if (captainsViewOpen()) {
    setCaptainInspector($("info-panel").hidden);
    return;
  }
  if ($("info-panel").hidden) openInfo(infoState.tab);
  else closeInfo();
});
$("info-close").addEventListener("click", closeInfo);
$("info-avatar").addEventListener("click", () => {
  const actions = $("avatar-actions");
  actions.hidden = !actions.hidden;
  $("info-avatar").setAttribute("aria-expanded", actions.hidden ? "false" : "true");
  if (!actions.hidden) $("info-icon").focus();
});
$("info-icon").addEventListener("click", () => {
  $("agent-icon").dataset.agent = state.current;
  $("agent-icon").click();
});
$("info-search").addEventListener("click", () => {
  const wrap = $("info-query-wrap");
  wrap.hidden = !wrap.hidden;
  $("info-search").setAttribute("aria-pressed", wrap.hidden ? "false" : "true");
  if (!wrap.hidden) $("info-query").focus();
  else {
    infoState.query = "";
    $("info-query").value = "";
    renderInfo();
  }
});
$("info-query").addEventListener("input", () => {
  infoState.query = $("info-query").value;
  renderInfo();
});
$("info-tabs").addEventListener("click", async (event) => {
  const tab = event.target.closest("button");
  if (!tab) return;
  infoState.tab = normalizeInfoTab(tab.dataset.info || "");
  infoState.shown = 1;
  if (infoState.tab === "media") infoState.mediaShown = 9;
  saveInfo();
  if (infoState.tab === "session") {
    try {
      await loadSessionContext();
    } catch (error) {
      $("info-error").textContent = error.message;
    }
  }
  if (infoState.tab === "runlog") {
    try {
      await loadSwarms();
    } catch (error) {
      $("info-error").textContent = error.message;
    }
  }
  renderInfo();
});
$("info-body").addEventListener("click", async (event) => {
  const loraSave = event.target.closest("[data-lora-save]");
  if (loraSave) {
    event.preventDefault();
    saveLoraIdentity(loraSave.dataset.loraSave || "");
    return;
  }
  const loraToggle = event.target.closest("[data-lora-toggle]");
  if (loraToggle && !event.target.closest("label, input, textarea, button, select")) {
    toggleLoraIdentity(loraToggle.dataset.loraToggle || "");
    return;
  }
  if (event.target.closest(".media-dl")) {
    event.stopPropagation();
    return;
  }
  const mediaOpen = event.target.closest("[data-media-open]");
  if (mediaOpen) {
    event.preventDefault();
    openLightbox(mediaOpen.dataset.mediaOpen || "", mediaOpen.dataset.mediaName || "");
    return;
  }
  try {
  if (event.target.closest("#lane-add")) {
    const name = window.prompt("Lane name");
    if (!name) return;
    const agent = state.current === "captain-first-mate" ? "" : state.current;
    await api("/api/captain/lanes", { method: "POST", body: JSON.stringify({ name: name.trim(), project: name.trim(), agent }) });
    terminalState.active = name.trim();
    await refreshTerminal();
    return;
  }
  if (event.target.closest("#task-toggle")) {
    terminalState.taskOpen = !terminalState.taskOpen;
    renderInfo();
    return;
  }
  const modeBtn = event.target.closest("[data-captain-mode]");
  if (modeBtn) {
    terminalState.mode = modeBtn.dataset.captainMode;
    renderInfo();
    return;
  }
  const pickBtn = event.target.closest("[data-captain-pick]");
  if (pickBtn) {
    const ids = (state.agents || []).filter((agent) => agent.id !== "captain-first-mate").map((agent) => agent.id);
    terminalState.picked = pickBtn.dataset.captainPick === "all" ? ids : [];
    renderInfo();
    return;
  }
  const agentBtn = event.target.closest("[data-captain-agent]");
  if (agentBtn) {
    const id = agentBtn.dataset.captainAgent;
    terminalState.picked = terminalState.picked.includes(id) ? terminalState.picked.filter((item) => item !== id) : terminalState.picked.concat(id);
    renderInfo();
    return;
  }
  const stopAll = event.target.closest("[data-swarm-stop]");
  if (stopAll) {
    await api(`/api/captain/swarms/${encodeURIComponent(stopAll.dataset.swarmStop)}/stop`, { method: "POST", body: "{}" });
    await refreshTerminal();
    return;
  }
  const laneBtn = event.target.closest("[data-lane]");
  if (laneBtn) {
    terminalState.active = laneBtn.dataset.lane;
    await refreshTerminal();
    return;
  }
  const stopBtn = event.target.closest("[data-lane-stop]");
  if (stopBtn) {
    await api(`/api/captain/lanes/${encodeURIComponent(stopBtn.dataset.laneStop)}`, { method: "DELETE" });
    if (terminalState.active === stopBtn.dataset.laneStop) terminalState.active = "";
    await refreshTerminal();
    return;
  }
  const bucket = event.target.closest("button[data-media-bucket]");
  if (bucket) {
    infoState.mediaBucket = bucket.dataset.mediaBucket;
    infoState.mediaShown = 9;
    renderInfo();
    return;
  }
  const filter = event.target.closest("button[data-lib]");
  if (filter) {
    infoState.filter = filter.dataset.lib;
    infoState.shown = 4;
    renderInfo();
    return;
  }
  if (event.target.closest("[data-more]")) {
    if (infoState.tab === "media") infoState.mediaShown += 9;
    else infoState.shown += 4;
    renderInfo();
    return;
  }
  const cron = event.target.closest("button[data-cron]");
  if (cron) {
    const form = cron.closest("form");
    const id = form.dataset.job;
    if (cron.dataset.cron === "delete") {
      const box = form.querySelector("[data-confirm]");
      if (box.hidden) { box.hidden = false; return; }
      await panelAction({ kind: "cron-delete", id, confirm: form.confirm.value });
      return;
    }
    if (cron.dataset.cron === "pause" || cron.dataset.cron === "resume" || cron.dataset.cron === "run") {
      await panelAction({ kind: `cron-${cron.dataset.cron}`, id });
    }
    return;
  }
  if (event.target.id === "session-clear-all") {
    await clearAllSessionContext();
    return;
  }
  const revert = event.target.closest("button[data-revert]");
  if (revert) {
    await api("/api/hermes-skills", { method: "POST", body: JSON.stringify({ revert: revert.dataset.revert }) });
    await loadHermesSkills(state.current);
    return;
  }
  const sessionDelete = event.target.closest("[data-session-delete]");
  if (sessionDelete) {
    await deleteSessionContextMessage(sessionDelete.dataset.sessionDelete || "");
    return;
  }
  if (event.target.id === "info-archive") {
    await archiveAgent(state.current);
    closeInfo();
  }
  if (event.target.id === "info-delete") {
    const agent = currentAgent();
    const typed = $("info-delete-name").value.trim();
    if (!agent || typed !== agent.name) {
      $("info-error").textContent = "Type the agent name to delete";
      return;
    }
    await api(`/api/agents/${agent.id}/delete`, { method: "POST", body: JSON.stringify({ confirm: typed }) });
    state.agents = state.agents.filter((item) => item.id !== agent.id);
    closeInfo();
    if (state.agents[0]) await selectAgent(state.agents[0].id);
  }
  } catch (error) {
    $("info-error").textContent = error.message;
  }
});
$("info-body").addEventListener("input", (event) => {
  if (event.target && event.target.dataset && event.target.dataset.loraPrompt) rememberLoraDraft(event.target);
});
$("info-body").addEventListener("keydown", (event) => {
  const row = event.target && event.target.closest ? event.target.closest("[data-lora-toggle]") : null;
  if (row && event.target === row && (event.key === "Enter" || event.key === " ")) {
    event.preventDefault();
    toggleLoraIdentity(row.dataset.loraToggle || "");
  }
});
$("info-body").addEventListener("change", async (event) => {
  if (event.target && event.target.dataset && event.target.dataset.loraInject) {
    rememberLoraDraft(event.target);
    return;
  }
  try {
  const mcp = event.target.dataset.mcp;
  if (mcp && !event.target.checked) {
    await api("/api/settings", { method: "POST", body: JSON.stringify({ agent: state.current, kind: "mcp-remove", name: mcp }) });
    await loadInfo();
  }
  const tool = event.target.dataset.tool;
  if (tool) {
    await api("/api/settings", { method: "POST", body: JSON.stringify({ agent: state.current, kind: "toolset", name: tool, enabled: event.target.checked }) });
    await loadInfo();
  }
  const skill = event.target.dataset.skill;
  if (skill) {
    await api("/api/settings", { method: "POST", body: JSON.stringify({ agent: state.current, kind: "skill", name: skill, enabled: event.target.checked }) });
    await loadInfo();
  }
  const hermesSkill = event.target.dataset.hermesId;
  if (hermesSkill) {
    await api("/api/hermes-skills", { method: "POST", body: JSON.stringify({ agent: state.current, id: hermesSkill, enabled: event.target.checked }) });
    await loadHermesSkills(state.current);
  }
  } catch (error) {
    $("info-error").textContent = error.message;
  }
});
$("info-body").addEventListener("submit", async (event) => {
  const form = event.target;
  if (!(form instanceof HTMLFormElement)) return;
  event.preventDefault();
  $("info-error").textContent = "";
  try {
    if (form.dataset.job) {
      await panelAction({
        kind: "cron-save",
        id: form.dataset.job,
        name: form.name.value,
        schedule: form.schedule.value,
        prompt: form.prompt.value,
      });
      return;
    }
    if (form.id === "job-create") {
      await panelAction({ kind: "cron-create", name: form.name.value, schedule: form.schedule.value, prompt: form.prompt.value });
      return;
    }
    if (form.id === "mcp-form") {
      await api("/api/settings", {
        method: "POST",
        body: JSON.stringify({ agent: state.current, kind: "mcp-add", name: form.name.value.trim(), url: form.url.value.trim() }),
      });
      await loadInfo();
      const status = $("info-body").querySelector(".info-save-status");
      if (status) status.textContent = "Connected";
      return;
    }
    if (form.id === "agent-skill-compare") {
      const data = await api(`/api/hermes-skills/compare?agent=${encodeURIComponent(state.current)}&skill=${encodeURIComponent(form.skill.value)}`);
      const out = $("agent-skill-compare-out");
      if (out) out.innerHTML = compareHtml(data);
      return;
    }
    if (form.id === "skill-form") {
      await api("/api/settings", {
        method: "POST",
        body: JSON.stringify({ agent: state.current, kind: "skill", name: form.name.value.trim(), enabled: true }),
      });
      await loadInfo();
      const status = $("info-body").querySelector(".info-save-status");
      if (status) status.textContent = "Installed";
      return;
    }
    if (form.id === "context-form") {
      const agent = currentAgent();
      const data = await api(`/api/agents/${agent.id}`, {
        method: "PATCH",
        body: JSON.stringify({
          name: form.name.value.trim(),
          description: form.description.value.trim(),
          instructions: form.instructions.value,
        }),
      });
      const index = state.agents.findIndex((item) => item.id === agent.id);
      if (index >= 0) state.agents[index] = data.agent;
      $("agent-name").textContent = data.agent.name;
      drawAgents();
      await loadInfo();
      const status = $("info-body").querySelector(".info-save-status");
      if (status) status.textContent = "Saved";
      return;
    }
    if (form.id === "models-form") {
      const agent = currentAgent();
      const principal = form.principal.value;
      const qa = form.qa.value;
      await api("/api/settings", {
        method: "POST",
        body: JSON.stringify({
          agent: agent.id,
          kind: "models",
          principal,
          qa,
          qa_enabled: form.qa_enabled.checked,
          qa_rounds: Number(form.qa_rounds.value || 1),
        }),
      });
      await setModel(principal, providerOf(principal));
      state.agentModels = { ...state.agentModels, principal, qa, qa_enabled: form.qa_enabled.checked, qa_rounds: Number(form.qa_rounds.value || 1) };
      drawQaArm();
      if (agent.id === "ui-reverse" && form.vision_model) {
        await api("/api/ui-reverse/config", {
          method: "POST",
          body: JSON.stringify({
            vision_model: form.vision_model.value,
            review_model: form.review_model.value,
            reason_model: form.reason_model.value,
            reasoning_effort: form.reasoning_effort.value,
          }),
        });
      }
      await loadInfo();
      const status = $("info-body").querySelector(".info-save-status");
      if (status) status.textContent = "Saved";
    }
  } catch (error) {
    $("info-error").textContent = error.message;
  }
});
$("info-resizer").addEventListener("pointerdown", (event) => {
  event.preventDefault();
  const move = (ev) => {
    const width = Math.min(520, Math.max(280, window.innerWidth - ev.clientX));
    document.documentElement.style.setProperty("--info-width", `${width}px`);
    const saved = readBox(infoKey);
    saved.width = width;
    saved.open = true;
    saved.tab = infoState.tab;
    localStorage.setItem(infoKey, JSON.stringify(saved));
  };
  const stop = () => {
    window.removeEventListener("pointermove", move);
    window.removeEventListener("pointerup", stop);
  };
  window.addEventListener("pointermove", move);
  window.addEventListener("pointerup", stop);
});

async function saveAgentDisplayName(rawName) {
  const agent = currentAgent();
  const el = $("info-name");
  if (!agent || !el) return;
  const trimmed = String(rawName || "").trim();
  if (!trimmed) {
    el.textContent = agent.name;
    return;
  }
  if (trimmed === agent.name) return;
  try {
    const data = await api(`/api/agents/${agent.id}`, {
      method: "PATCH",
      body: JSON.stringify({
        name: trimmed,
        description: agent.description,
        instructions: agent.instructions,
      }),
    });
    const index = state.agents.findIndex((item) => item.id === agent.id);
    if (index >= 0) state.agents[index] = data.agent;
    $("agent-name").textContent = data.agent.name;
    el.textContent = data.agent.name;
    drawAgents();
    const ctxName = document.querySelector("#context-form input[name=name]");
    if (ctxName) ctxName.value = data.agent.name;
    $("info-error").textContent = "";
  } catch (error) {
    el.textContent = agent.name;
    $("info-error").textContent = error.message;
  }
}

function bindInfoNameEditor() {
  const el = $("info-name");
  if (!el || el.dataset.nameEditBound) return;
  el.dataset.nameEditBound = "1";
  el.addEventListener("click", () => {
    if (currentAgent()?.id === "general") return;
    el.contentEditable = "true";
    el.focus();
  });
  el.addEventListener("keydown", async (event) => {
    if (el.contentEditable !== "true") return;
    if (event.key === "Enter") {
      event.preventDefault();
      el.contentEditable = "false";
      await saveAgentDisplayName(el.textContent);
    } else if (event.key === "Escape") {
      event.preventDefault();
      el.contentEditable = "false";
      el.textContent = currentAgent()?.name || "";
    }
  });
  el.addEventListener("blur", async () => {
    if (el.contentEditable !== "true") return;
    el.contentEditable = "false";
    await saveAgentDisplayName(el.textContent);
  });
}

bindInfoNameEditor();

if ("serviceWorker" in navigator) {
  const build = (document.querySelector('meta[name="swarm-build"]') || {}).content || "0";
  let hadController = !!(navigator.serviceWorker.controller);
  navigator.serviceWorker.addEventListener("controllerchange", () => {
    if (!hadController) {
      hadController = true;
      return;
    }
    if (sessionStorage.getItem("swarm-build") === build) return;
    sessionStorage.setItem("swarm-build", build);
    window.location.reload();
  });
  navigator.serviceWorker.register("/sw.js").then((registration) => registration.update()).catch(() => {});
}


function driveCard(preset, saved, data) {
  const drive = data.drive || { state: "disconnected", email: "" };
  const connected = drive.state === "connected";
  const status = connected ? (drive.email ? "Connected as " + drive.email : "Connected") : "Not connected";
  const button = connected ? "" : '<button type="button" class="is-primary" data-drive-connect>Connect Google Drive</button>';
  const scopes = agentScopes(saved);
  return '<article class="connection" data-connection="drive">'
    + '<header><strong>Google Drive</strong><span class="status">' + escapeHtml(status) + '</span></header>'
    + '<p>Uploads generated RunPod images and videos to RunPod/Assets. Sign in with the HERDZ Google account and allow Drive file access.</p>'
    + '<div class="row">' + button + '</div>'
    + (scopes ? '<fieldset><legend>Agents</legend><div class="scopes">' + scopes + '</div></fieldset>' : '')
    + '</article>';
}

// ===== AN-80: conversation tabs, picker dismissal, per-tab composer isolation =====
const CONV_TABS_KEY = "herdz-conv-tabs-v1";
const CONV_TAB_LIMIT = 5;
const convTabsSeeded = Object.create(null);
const convTabStore = (() => {
  try {
    const raw = JSON.parse(localStorage.getItem(CONV_TABS_KEY) || "{}");
    return raw && typeof raw === "object" ? raw : {};
  } catch (error) {
    return {};
  }
})();
// Conversations whose title/preview is an injected background context block, never a user chat.
const INTERNAL_CONTEXT_RE = /^\s*(?:recent\s+)?herdz context from other agents\b|\(background only;\s*not new instructions\)|^\s*(?:contexto|context):\s*(?:hist[o\u00f3]rico recente desta conversa|conta gmail conectada|shared (?:swarm )?group|profile hint)/i;

function isInternalContextConversation(item) {
  if (!item || item.managed || item.canonical) return false;
  const title = String(item.title || "");
  const preview = String(item.preview || "");
  if (INTERNAL_CONTEXT_RE.test(title) || INTERNAL_CONTEXT_RE.test(preview)) return true;
  const source = String(item.source || "").toLowerCase();
  return source === "subagent" || source === "oneshot";
}

function convTabIdOf(item, agent = state.current) {
  if (!item) return "";
  const owner = item.agent || agent;
  if (item.canonical && owner === agent) return "";
  return String(item.id || "");
}

function convTabsFor(agent = state.current) {
  const id = String(agent || "");
  if (!id) return [];
  if (convTabStore["seeded:" + id]) convTabsSeeded[id] = true;
  if (!Array.isArray(convTabStore[id])) convTabStore[id] = [];
  convTabStore[id] = convTabStore[id].filter((tab) => tab && typeof tab.id === "string");
  return convTabStore[id];
}

function saveConvTabs() {
  for (const [agent, done] of Object.entries(convTabsSeeded)) if (done) convTabStore["seeded:" + agent] = true;
  try { localStorage.setItem(CONV_TABS_KEY, JSON.stringify(convTabStore)); } catch (error) { /* ignore */ }
}

function convTabTitle(agent, id, fallback) {
  if (!id) {
    const stored = mainConversationTitles[agent];
    return isGenericConvTitle(stored) ? "New chat" : stored;
  }
  const managed = managedConversations[id];
  if (managed && managed.title) return isGenericConvTitle(managed.title) ? "New chat" : managed.title;
  const tab = convTabsFor(agent).find((item) => item.id === id);
  if (tab && tab.title) return tab.title;
  return fallback || "Chat";
}

function addConvTab(agent, id, title, { activate = false } = {}) {
  if (!agent) return;
  const tabs = convTabsFor(agent);
  const key = String(id || "");
  let tab = tabs.find((item) => item.id === key);
  if (!tab) {
    tab = { id: key, title: title || "" };
    tabs.push(tab);
  } else if (title) {
    tab.title = title;
  }
  tab.used = Date.now();
  const currentId = String(state.conversation || "");
  while (tabs.length > CONV_TAB_LIMIT) {
    // Drop the least recently used tab that is not the active conversation and not the new one.
    let victim = -1;
    for (let i = 0; i < tabs.length; i += 1) {
      const candidate = tabs[i];
      if (candidate.id === key) continue;
      if (agent === state.current && candidate.id === currentId) continue;
      if (victim < 0 || (candidate.used || 0) < (tabs[victim].used || 0)) victim = i;
    }
    if (victim < 0) break;
    tabs.splice(victim, 1);
  }
  if (activate) tab.used = Date.now();
  saveConvTabs();
}

function seedConvTabs(agent, rows) {
  const tabs = convTabsFor(agent);
  if (convTabsSeeded[agent]) return;
  convTabsSeeded[agent] = true;
  const own = (rows || []).filter((item) => (item.agent || agent) === agent && !isInternalContextConversation(item));
  const recent = own.slice().sort((a, b) => Number(b.last_activity || 0) - Number(a.last_activity || 0)).slice(0, CONV_TAB_LIMIT);
  // Keep the list order stable: oldest of the recent ones first, like browser tabs.
  recent.reverse().forEach((item) => {
    const id = convTabIdOf(item, agent);
    if (!tabs.some((tab) => tab.id === id)) tabs.push({ id, title: previewText(item.title || ""), used: Number(item.last_activity || 0) * 1000 });
  });
  while (tabs.length > CONV_TAB_LIMIT) tabs.shift();
  const currentId = agent === state.current ? String(state.conversation || "") : "";
  if (!tabs.some((tab) => tab.id === currentId)) addConvTab(agent, currentId, "");
  saveConvTabs();
}

let convTabsSignature = "";
function renderConvTabs(force = false) {
  const strip = $("conv-tabs");
  if (!strip) return;
  const agent = state.current;
  if (!agent || state.creating) {
    if (strip.childElementCount) strip.innerHTML = "";
    convTabsSignature = "";
    return;
  }
  const tabs = convTabsFor(agent);
  const currentId = String(state.conversation || "");
  if (!tabs.some((tab) => tab.id === currentId)) addConvTab(agent, currentId, "");
  const model = tabs.map((tab) => ({ id: tab.id, title: convTabTitle(agent, tab.id, tab.title), active: tab.id === currentId }));
  const signature = agent + "|" + JSON.stringify(model) + "|" + (convLabelEditing ? "e" : "");
  if (!force && signature === convTabsSignature) return;
  convTabsSignature = signature;
  const scrollLeft = strip.scrollLeft;
  strip.innerHTML = "";
  for (const tab of model) {
    const el = document.createElement("div");
    el.className = "conv-tab" + (tab.active ? " is-active" : "");
    el.setAttribute("role", "tab");
    el.setAttribute("aria-selected", tab.active ? "true" : "false");
    el.dataset.convTab = tab.id;
    el.tabIndex = 0;
    el.title = tab.title;
    const label = document.createElement("span");
    label.className = "conv-tab-title";
    label.textContent = tab.title;
    el.appendChild(label);
    if (tab.active && activeConvRenameTarget()) {
      const pencil = document.createElement("button");
      pencil.type = "button";
      pencil.className = "conv-tab-rename";
      pencil.title = "Rename conversation";
      pencil.setAttribute("aria-label", "Rename conversation: " + tab.title);
      pencil.innerHTML = '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M4 20h4l10.5-10.5a2.1 2.1 0 0 0-3-3L5 17v3z" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linejoin="round"/></svg>';
      pencil.addEventListener("click", (event) => {
        event.stopPropagation();
        beginConvLabelRename();
      });
      el.appendChild(pencil);
    }
    const close = document.createElement("button");
    close.type = "button";
    close.className = "conv-tab-close";
    close.title = "Close tab (the chat stays in Conversations)";
    close.setAttribute("aria-label", "Close tab " + tab.title);
    close.textContent = "\u00d7";
    close.addEventListener("click", (event) => {
      event.stopPropagation();
      closeConvTab(tab.id);
    });
    el.appendChild(close);
    const open = () => {
      closeConvPanel();
      if (tab.id === String(state.conversation || "")) return;
      switchToConversation(tab.id, "").catch(() => {});
    };
    el.addEventListener("click", open);
    el.addEventListener("dblclick", () => { if (tab.active) beginConvLabelRename(); });
    el.addEventListener("keydown", (event) => {
      if (event.key === "Enter" || event.key === " ") { event.preventDefault(); open(); }
    });
    strip.appendChild(el);
  }
  strip.scrollLeft = scrollLeft;
  const activeEl = strip.querySelector(".conv-tab.is-active");
  if (activeEl && typeof activeEl.scrollIntoView === "function") {
    const left = activeEl.offsetLeft, right = left + activeEl.offsetWidth;
    if (left < strip.scrollLeft) strip.scrollLeft = left;
    else if (right > strip.scrollLeft + strip.clientWidth) strip.scrollLeft = right - strip.clientWidth;
  }
}

function closeConvTab(id) {
  const agent = state.current;
  const tabs = convTabsFor(agent);
  const index = tabs.findIndex((tab) => tab.id === String(id || ""));
  if (index < 0) return;
  // Closing a tab never deletes the conversation; it stays in the Conversations list.
  tabs.splice(index, 1);
  saveConvTabs();
  if (String(id || "") === String(state.conversation || "")) {
    const next = tabs[index] || tabs[index - 1] || null;
    if (next) {
      switchToConversation(next.id, "").catch(() => {});
    } else if (String(id || "") !== "") {
      switchToConversation("", "").catch(() => {});
    }
  }
  renderConvTabs(true);
}

function closeConvPanel() {
  const panel = $("conv-panel");
  if (panel && !panel.hidden) panel.hidden = true;
  $("conv-toggle")?.setAttribute("aria-expanded", "false");
}

document.addEventListener("pointerdown", (event) => {
  const panel = $("conv-panel");
  if (!panel || panel.hidden) return;
  const target = event.target;
  if (!(target instanceof Node)) return;
  if (panel.contains(target) || $("conv-toggle")?.contains(target)) return;
  closeConvPanel();
}, true);
document.addEventListener("keydown", (event) => {
  if (event.key !== "Escape") return;
  const panel = $("conv-panel");
  if (panel && !panel.hidden) closeConvPanel();
});

// ---- Per-tab composer state: draft text, attached files and selected saved ref ----
const composerScopes = Object.create(null);
let composerScopeOwner = "";
function composerScopeOf(agent, conversation) {
  return String(agent || "") + "::" + String(conversation || "");
}
function stashComposerScope(key) {
  if (!key) return;
  const box = $("message");
  composerScopes[key] = {
    draft: box ? box.value : "",
    files: pendingFiles.slice(),
    ref: selectedSavedRef || null,
  };
}
function applyComposerScope(saved) {
  const box = $("message");
  const next = saved || { draft: "", files: [], ref: null };
  if (box && box.value !== (next.draft || "")) box.value = next.draft || "";
  pendingFiles.splice(0, pendingFiles.length, ...(next.files || []));
  selectedSavedRef = next.ref || null;
  if (box) growMessage();
  drawPending();
}
// Called whenever the visible bot/conversation may have changed.
function syncComposerScope() {
  if (!state.current) return;
  const key = composerScopeOf(state.current, state.conversation);
  if (key === composerScopeOwner) return;
  if (composerScopeOwner) stashComposerScope(composerScopeOwner);
  composerScopeOwner = key;
  savedRefsOpen = false;
  applyComposerScope(composerScopes[key]);
}
function stashComposerScopeFor(agent, conversation, patch) {
  const key = composerScopeOf(agent, conversation);
  if (key === composerScopeOwner) return false;
  composerScopes[key] = { ...(composerScopes[key] || { draft: "", files: [], ref: null }), ...patch };
  return true;
}

// ---- Keep each open tab's rendered transcript so switching back is instant ----
const scopeDom = Object.create(null);
const SCOPE_DOM_LIMIT = 12;
function stashScopeDom(key) {
  const box = $("transcript");
  if (!box || !key || transcriptDrawScope !== key) return;
  if (box.querySelector("canvas")) return; // live synth canvas: rebuild instead
  scopeDom[key] = { html: box.innerHTML, msgHtml: box.dataset.msgHtml || "", top: box.scrollTop, rows: Array.isArray(state.transcript) ? state.transcript : null };
  const keys = Object.keys(scopeDom);
  if (keys.length > SCOPE_DOM_LIMIT) delete scopeDom[keys[0]];
}
function restoreScopeDom(key) {
  const box = $("transcript");
  const saved = scopeDom[key];
  if (!box || !saved || !saved.rows || !Array.isArray(state.transcript)) return false;
  if (saved.rows.length !== state.transcript.length || saved.rows.some((row, i) => row !== state.transcript[i])) return false;
  box.innerHTML = saved.html;
  box.dataset.msgHtml = saved.msgHtml;
  transcriptDrawScope = key;
  box.scrollTop = saved.top;
  return true;
}
function dropScopeDom(key) { delete scopeDom[key]; }

function syncConvBusy() {
  const chat = activeChats[state.current];
  setComposerBusy(Boolean(chat && chatViewIsVisible(chat)));
}

// Background refresh of one agent's conversation list, throttled so tab switches stay cheap.
const convRefreshAt = Object.create(null);
function refreshConversationsThrottled(agent, minGapMs = 15000) {
  const now = Date.now();
  const panel = $("conv-panel");
  if (panel && !panel.hidden) { loadConversations().catch(() => {}); return; }
  if (now - (convRefreshAt[agent] || 0) < minGapMs) { renderConvTabs(); return; }
  convRefreshAt[agent] = now;
  refreshManagedConversations().then(() => renderConvTabs()).catch(() => {});
}
// ===== end AN-80 helpers =====

function paidMediaOpen() {
  return state.current === "paid-media-expert";
}

function syncPaidMediaPanel() {
  const panel = $("paid-media");
  const open = paidMediaOpen();
  document.body.classList.toggle("paid-media-open", open);
  if (panel) panel.hidden = !open;
  if (open && $("info-panel") && !$("info-panel").hidden) {
    $("info-panel").hidden = true;
    $("app")?.classList.remove("has-info");
    $("info-toggle")?.setAttribute("aria-pressed", "false");
  }
}

function moneyUsd(value) {
  const num = Number(value || 0);
  return "$" + num.toFixed(2);
}

function renderPaidMedia(data) {
  const shadow = $("paid-media-shadow");
  const scope = $("paid-media-scope");
  const status = $("paid-media-status");
  if (shadow) shadow.textContent = data.shadow_mode ? "SHADOW MODE" : "LIVE MODE";
  if (scope) scope.textContent = data.scope_label || "All Accounts";
  if (status) {
    status.textContent = data.shadow_mode
      ? "Shadow Mode records recommendations and sends zero Meta writes."
      : "Live writes still keep PAUSED-only creation, budget caps, and delete lock.";
  }
  const dre = data.dre || {};
  const kpis = [
    ["Meta Spend", moneyUsd(dre.meta_spend)],
    ["GAM Gross", moneyUsd(dre.gam_gross)],
    ["Net Revenue (0.94×)", moneyUsd(dre.net_revenue)],
    ["Net Profit", moneyUsd(dre.profit)],
    ["ROI %", Number(dre.roi_pct || 0).toFixed(1) + "%"],
    ["Diogo Share (50%)", moneyUsd(dre.diogo_share)],
  ];
  $("paid-media-kpis").innerHTML = kpis.map(([label, value]) => `<div class="paid-media-kpi"><span>${escapeHtml(label)}</span><strong>${escapeHtml(value)}</strong></div>`).join("");
  const campaigns = data.campaigns || [];
  if (!campaigns.length) {
    $("paid-media-campaigns").innerHTML = "<p class='hint'>No campaigns loaded yet. Run Check Now after Meta tokens are configured, or add a campaign id to the isolated test scope.</p>";
  } else {
    $("paid-media-campaigns").innerHTML = campaigns.map((row) => `<article class="paid-media-camp"><strong>${escapeHtml(row.name || row.id)}</strong><span class="hint">${escapeHtml(row.id || "")}</span><span>${escapeHtml(row.status || "")}</span><button type="button" data-paid-scope="${escapeHtml(row.id || "")}" data-enabled="${row.in_shadow_scope ? "0" : "1"}">${row.in_shadow_scope ? "Remove from test scope" : "Add to test scope"}</button></article>`).join("");
  }
  const recs = data.recommendations || [];
  if (!recs.length) {
    $("paid-media-recs").innerHTML = "<p class='hint'>No shadow recommendations yet.</p>";
  } else {
    $("paid-media-recs").innerHTML = recs.slice().reverse().map((row) => {
      const payload = escapeHtml(JSON.stringify(row.meta_payload || {}, null, 2));
      return `<article class="paid-media-rec"><strong>${escapeHtml(row.action || "proposal")}</strong> · ${escapeHtml(row.comparison_status || "pending")}<p>${escapeHtml(row.reasoning || "")}</p><p class="hint">${escapeHtml(row.projected_impact || "")}</p><pre>${payload}</pre><div class="paid-media-rec-actions"><button type="button" data-paid-rec="${escapeHtml(row.id || "")}" data-status="matched_grokbot">Matched GrokBot</button><button type="button" data-paid-rec="${escapeHtml(row.id || "")}" data-status="diverged">Diverged</button><button type="button" data-paid-rec="${escapeHtml(row.id || "")}" data-status="approved">Approve</button><button type="button" data-paid-rec="${escapeHtml(row.id || "")}" data-status="rejected">Reject</button></div></article>`;
    }).join("");
  }
  const cfg = data.config || {};
  if ($("paid-media-budget")) $("paid-media-budget").value = cfg.max_daily_budget_usd || 50;
  if ($("paid-media-increase")) $("paid-media-increase").value = cfg.max_budget_increase_pct || 30;
  if ($("paid-media-fx")) $("paid-media-fx").value = cfg.brl_usd_rate || 0;
  $("paid-media-accounts").innerHTML = (data.accounts || []).map((row) => `<div>${escapeHtml(row.id)} · ${escapeHtml(row.bm || "")} · ${escapeHtml(row.currency || "")} · ${escapeHtml(row.status || "")}</div>`).join("");
}

async function loadPaidMedia() {
  syncPaidMediaPanel();
  if (!paidMediaOpen()) return;
  const error = $("paid-media-error");
  try {
    const data = await api("/api/paid-media");
    if (!paidMediaOpen()) return;
    if (error) error.textContent = "";
    renderPaidMedia(data);
  } catch (err) {
    if (error) error.textContent = err.message;
  }
}

if ($("paid-media-run")) $("paid-media-run").addEventListener("click", async () => {
  try {
    await api("/api/paid-media/collect", { method: "POST", body: "{}" });
    await loadPaidMedia();
  } catch (err) {
    $("paid-media-error").textContent = err.message;
  }
});
if ($("paid-media-import")) $("paid-media-import").addEventListener("click", () => {
  const form = $("paid-media-import-form");
  if (form) form.hidden = !form.hidden;
});
if ($("paid-media-config-toggle")) $("paid-media-config-toggle").addEventListener("click", () => {
  const drawer = $("paid-media-drawer");
  if (drawer) drawer.hidden = !drawer.hidden;
});
if ($("paid-media-import-form")) $("paid-media-import-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  try {
    await api("/api/paid-media/gam/import", { method: "POST", body: JSON.stringify({ csv: $("paid-media-csv").value }) });
    $("paid-media-import-form").hidden = true;
    await loadPaidMedia();
  } catch (err) {
    $("paid-media-error").textContent = err.message;
  }
});
if ($("paid-media-save-config")) $("paid-media-save-config").addEventListener("click", async () => {
  try {
    await api("/api/paid-media/config", { method: "POST", body: JSON.stringify({
      max_daily_budget_usd: Number($("paid-media-budget").value || 50),
      max_budget_increase_pct: Number($("paid-media-increase").value || 30),
      brl_usd_rate: Number($("paid-media-fx").value || 0),
    }) });
    await loadPaidMedia();
  } catch (err) {
    $("paid-media-error").textContent = err.message;
  }
});
document.addEventListener("click", async (event) => {
  const scopeBtn = event.target.closest("[data-paid-scope]");
  if (scopeBtn) {
    try {
      await api("/api/paid-media/scope", { method: "POST", body: JSON.stringify({ campaign_id: scopeBtn.dataset.paidScope, enabled: scopeBtn.dataset.enabled === "1" }) });
      await loadPaidMedia();
    } catch (err) {
      $("paid-media-error").textContent = err.message;
    }
    return;
  }
  const recBtn = event.target.closest("[data-paid-rec]");
  if (!recBtn) return;
  try {
    await api("/api/paid-media/recommendation", { method: "POST", body: JSON.stringify({ id: recBtn.dataset.paidRec, comparison_status: recBtn.dataset.status }) });
    await loadPaidMedia();
  } catch (err) {
    $("paid-media-error").textContent = err.message;
  }
});

let selectedCreativePath = "";

async function loadSecretsVault() {
  const host = $("secrets-list");
  if (!host) return;
  try {
    const data = await api("/api/secrets");
    host.innerHTML = (data.secrets || []).map((row) => `<div class="secrets-row"><strong>${escapeHtml(row.name)}</strong><span>${escapeHtml(row.group || "")} · ${row.configured ? "configured" : "missing"} · ${escapeHtml(row.source || "")} · ${escapeHtml(row.masked_tail || "")}</span><button type="button" data-secret-delete="${escapeHtml(row.name)}">Delete</button></div>`).join("");
    if ($("secrets-error")) $("secrets-error").textContent = "";
  } catch (err) {
    if ($("secrets-error")) $("secrets-error").textContent = err.message;
  }
}

async function openSecretsVault() {
  await openSettings();
  const box = $("secrets-vault");
  if (box) box.scrollIntoView({ block: "start" });
  await loadSecretsVault();
}

async function loadCreativeLibrary() {
  const host = $("paid-media-library");
  if (!host) return;
  try {
    const data = await api("/api/paid-media/creatives/library");
    const rows = data.creatives || [];
    if (!rows.length) {
      host.innerHTML = "<p class='hint'>No HERDZ media files yet. Generate an image with RunPod or Civitai first.</p>";
      return;
    }
    host.innerHTML = rows.map((row) => {
      const preview = row.type === "video"
        ? `<video src="${escapeHtml(row.preview_url)}" muted></video>`
        : `<img src="${escapeHtml(row.preview_url)}" alt="">`;
      return `<button type="button" data-creative-path="${escapeHtml(row.path)}">${preview}<span>${escapeHtml(row.filename)}</span></button>`;
    }).join("");
  } catch (err) {
    host.innerHTML = `<p class="error">${escapeHtml(err.message)}</p>`;
  }
}

if ($("secrets-form")) $("secrets-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  try {
    await api("/api/secrets", { method: "POST", body: JSON.stringify({ name: $("secrets-name").value, value: $("secrets-value").value }) });
    $("secrets-value").value = "";
    await loadSecretsVault();
  } catch (err) {
    $("secrets-error").textContent = err.message;
  }
});
if ($("secrets-refresh")) $("secrets-refresh").addEventListener("click", () => loadSecretsVault().catch(() => {}));
if ($("secrets-list")) $("secrets-list").addEventListener("click", async (event) => {
  const button = event.target.closest("[data-secret-delete]");
  if (!button) return;
  try {
    await api(`/api/secrets/${encodeURIComponent(button.dataset.secretDelete)}`, { method: "DELETE" });
    await loadSecretsVault();
  } catch (err) {
    $("secrets-error").textContent = err.message;
  }
});
if ($("paid-media-secrets")) $("paid-media-secrets").addEventListener("click", () => openSecretsVault().catch(() => {}));
if ($("paid-media-secrets-drawer")) $("paid-media-secrets-drawer").addEventListener("click", () => openSecretsVault().catch(() => {}));
if ($("connections-manage-secrets")) $("connections-manage-secrets").addEventListener("click", () => openSecretsVault().catch(() => {}));
if ($("paid-media-creative-toggle")) $("paid-media-creative-toggle").addEventListener("click", async () => {
  const card = $("paid-media-creative");
  if (!card) return;
  card.hidden = !card.hidden;
  if (!card.hidden) await loadCreativeLibrary();
});
if ($("paid-media-library")) $("paid-media-library").addEventListener("click", (event) => {
  const button = event.target.closest("[data-creative-path]");
  if (!button) return;
  selectedCreativePath = button.dataset.creativePath || "";
  for (const item of $("paid-media-library").querySelectorAll("button")) item.classList.toggle("is-active", item === button);
});
if ($("creative-stage")) $("creative-stage").addEventListener("click", async () => {
  try {
    await api("/api/paid-media/creatives/stage", { method: "POST", body: JSON.stringify({
      media_path: selectedCreativePath,
      account_id: $("creative-account").value,
      adset_id: $("creative-adset").value,
      page_id: $("creative-page").value,
      name: $("creative-name").value,
      primary_text: $("creative-text").value,
      headline: $("creative-headline").value,
      destination_url: $("creative-url").value,
      call_to_action: $("creative-cta").value,
      status: "ACTIVE",
    }) });
    await loadPaidMedia();
  } catch (err) {
    $("paid-media-error").textContent = err.message;
  }
});

let studioSelected = new Set();
let studioSource = "all";
let studioPreviewTimer = 0;
let studioLastOutput = "";

function studioParams() {
  return {
    strip_metadata: Boolean($("studio-strip") && $("studio-strip").checked),
    blur_radius: Number(($("studio-blur") && $("studio-blur").value) || 0),
    blur_mode: ($("studio-blur-mode") && $("studio-blur-mode").value) || "full",
    play_button: Boolean($("studio-play") && $("studio-play").checked),
    play_size_pct: Number(($("studio-play-size") && $("studio-play-size").value) || 22),
    play_style: ($("studio-play-style") && $("studio-play-style").value) || "glass",
    play_opacity: Number(($("studio-opacity") && $("studio-opacity").value) || 90),
    duration_badge: ($("studio-badge") && $("studio-badge").value) || "",
    output_format: "jpg",
    preset_id: ($("studio-preset") && $("studio-preset").value) || "",
  };
}

function applyStudioPreset(preset) {
  if (!preset) return;
  if ($("studio-strip")) $("studio-strip").checked = preset.strip_metadata !== false;
  if ($("studio-blur")) $("studio-blur").value = preset.blur_radius || 0;
  if ($("studio-blur-val")) $("studio-blur-val").textContent = String(preset.blur_radius || 0);
  if ($("studio-blur-mode")) $("studio-blur-mode").value = preset.blur_mode || "full";
  if ($("studio-play")) $("studio-play").checked = Boolean(preset.play_button);
  if ($("studio-play-size")) $("studio-play-size").value = preset.play_size_pct || 22;
  if ($("studio-play-size-val")) $("studio-play-size-val").textContent = String(preset.play_size_pct || 22);
  if ($("studio-play-style")) $("studio-play-style").value = preset.play_style || "glass";
  if ($("studio-opacity")) $("studio-opacity").value = preset.play_opacity || 90;
  if ($("studio-opacity-val")) $("studio-opacity-val").textContent = String(preset.play_opacity || 90);
  if ($("studio-badge")) $("studio-badge").value = preset.duration_badge || "";
}

async function loadStudioPresets() {
  const data = await api("/api/tools/creative-studio/presets");
  const select = $("studio-preset");
  if (!select) return data.presets || [];
  select.innerHTML = `<option value="">Custom</option>` + (data.presets || []).map((row) => `<option value="${escapeHtml(row.id)}">${escapeHtml(row.name || row.id)}</option>`).join("");
  return data.presets || [];
}

async function loadStudioLibrary() {
  const grid = $("studio-grid");
  if (!grid) return;
  const data = await api(`/api/tools/creative-studio/library?source=${encodeURIComponent(studioSource)}&limit=40`);
  const rows = data.images || [];
  if (!rows.length) {
    grid.innerHTML = "<p class='hint'>No images in this source yet.</p>";
    return;
  }
  grid.innerHTML = rows.map((row) => `<button type="button" data-studio-path="${escapeHtml(row.path)}" class="${studioSelected.has(row.path) ? "is-active" : ""}"><img src="${escapeHtml(row.preview_url)}" alt=""><span>${escapeHtml(row.filename)}</span></button>`).join("");
}

async function refreshStudioPreview() {
  const first = [...studioSelected][0];
  if (!first || !$("studio-preview-img")) return;
  try {
    const data = await api("/api/tools/creative-studio/preview", { method: "POST", body: JSON.stringify({ media_path: first, ...studioParams() }) });
    $("studio-preview-img").src = data.preview || "";
    if ($("studio-error")) $("studio-error").textContent = "";
  } catch (err) {
    if ($("studio-error")) $("studio-error").textContent = err.message;
  }
}

function scheduleStudioPreview() {
  window.clearTimeout(studioPreviewTimer);
  studioPreviewTimer = window.setTimeout(() => refreshStudioPreview().catch(() => {}), 180);
}

async function openCreativeStudio() {
  showChatChrome(false);
  $("connections").hidden = true;
  $("settings").hidden = true;
  $("skills-page").hidden = true;
  $("captains").hidden = true;
  if ($("paid-media")) $("paid-media").hidden = true;
  if ($("self-evolve")) $("self-evolve").hidden = true;
  if ($("global-cmd")) $("global-cmd").hidden = true;
  $("creative-studio").hidden = false;
  document.body.classList.add("creative-studio-open");
  $("agent-name").textContent = "Creative Studio";
  $("sidebar").classList.remove("is-open");
  if ($("info-panel")) $("info-panel").hidden = true;
  $("app")?.classList.remove("has-info");
  try {
    await loadStudioPresets();
    await loadStudioLibrary();
  } catch (err) {
    if ($("studio-error")) $("studio-error").textContent = err.message;
  }
}

if ($("open-tools")) $("open-tools").addEventListener("click", () => openCreativeStudio().catch(() => {}));
if ($("paid-media-studio")) $("paid-media-studio").addEventListener("click", () => openCreativeStudio().catch(() => {}));
if ($("studio-grid")) $("studio-grid").addEventListener("click", (event) => {
  const button = event.target.closest("[data-studio-path]");
  if (!button) return;
  const path = button.dataset.studioPath;
  if (studioSelected.has(path)) studioSelected.delete(path);
  else studioSelected.add(path);
  button.classList.toggle("is-active", studioSelected.has(path));
  scheduleStudioPreview();
});
document.querySelectorAll("[data-studio-source]").forEach((button) => {
  button.addEventListener("click", async () => {
    studioSource = button.dataset.studioSource || "all";
    document.querySelectorAll("[data-studio-source]").forEach((item) => item.classList.toggle("is-active", item === button));
    await loadStudioLibrary();
  });
});
["studio-strip", "studio-blur", "studio-blur-mode", "studio-play", "studio-play-size", "studio-play-style", "studio-opacity", "studio-badge"].forEach((id) => {
  const node = $(id);
  if (!node) return;
  node.addEventListener("input", () => {
    if ($("studio-blur-val") && $("studio-blur")) $("studio-blur-val").textContent = $("studio-blur").value;
    if ($("studio-play-size-val") && $("studio-play-size")) $("studio-play-size-val").textContent = $("studio-play-size").value;
    if ($("studio-opacity-val") && $("studio-opacity")) $("studio-opacity-val").textContent = $("studio-opacity").value;
    scheduleStudioPreview();
  });
});
if ($("studio-preset")) $("studio-preset").addEventListener("change", async () => {
  const presets = await loadStudioPresets();
  const chosen = presets.find((row) => row.id === $("studio-preset").value);
  applyStudioPreset(chosen);
  scheduleStudioPreview();
});
if ($("studio-save-preset")) $("studio-save-preset").addEventListener("click", async () => {
  const name = window.prompt("Preset name", "Custom preset");
  if (!name) return;
  try {
    await api("/api/tools/creative-studio/presets", { method: "POST", body: JSON.stringify({ name, ...studioParams() }) });
    await loadStudioPresets();
  } catch (err) {
    $("studio-error").textContent = err.message;
  }
});
if ($("studio-process")) $("studio-process").addEventListener("click", async () => {
  try {
    const data = await api("/api/tools/creative-studio/process", { method: "POST", body: JSON.stringify({ media_paths: [...studioSelected], ...studioParams() }) });
    studioLastOutput = ((data.outputs || [])[0] || {}).path || "";
    $("studio-outputs").innerHTML = (data.outputs || []).map((row) => `<div>${escapeHtml(row.path)}</div>`).join("");
    studioSource = "processed";
    await loadStudioLibrary();
  } catch (err) {
    $("studio-error").textContent = err.message;
  }
});
if ($("studio-send-paid")) $("studio-send-paid").addEventListener("click", async () => {
  const path = studioLastOutput || [...studioSelected][0] || "";
  await selectAgent("paid-media-expert");
  const card = $("paid-media-creative");
  if (card) card.hidden = false;
  await loadCreativeLibrary();
  selectedCreativePath = path;
});

function evolveBadge(label, value) {
  const ok = value === "passed" || value === true;
  return `<span class="evolve-badge ${ok ? "is-pass" : "is-fail"}">${escapeHtml(label)}: ${escapeHtml(String(value || "pending"))}</span>`;
}

function renderEvolve(data) {
  const safety = data.safety || {};
  if ($("evolve-runpod")) $("evolve-runpod").textContent = safety.runpod_idle ? "RunPod idle" : "RunPod busy";
  const rows = data.proposals || [];
  if (!rows.length) {
    $("evolve-queue").innerHTML = "<p class='hint'>No proposals yet.</p>";
    return;
  }
  $("evolve-queue").innerHTML = rows.slice().reverse().map((row) => {
    const summary = row.test_summary || {};
    const canApprove = row.tests_passed === true && row.status !== "deployed" && row.status !== "rejected";
    const pr = row.pr_url ? `<a href="${escapeHtml(row.pr_url)}" target="_blank" rel="noreferrer">${escapeHtml(row.pr_url)}</a>` : "No PR yet";
    return `<article class="evolve-card"><h4>${escapeHtml(row.title || row.id)}</h4><p>${escapeHtml(row.goal || "")}</p><p class="hint">${escapeHtml(row.branch || "")} · ${escapeHtml(row.status || "")}</p><p>${pr}</p><p class="hint">${escapeHtml((row.changed_files || []).join(", ") || "No changed files yet")}</p><div class="evolve-badges">${evolveBadge("pytest", summary.pytest)}${evolveBadge("node --check", summary.node_check)}${evolveBadge("invariants", summary.invariants)}</div><div class="evolve-actions"><button type="button" data-evolve-approve="${escapeHtml(row.id)}" ${canApprove ? "" : "disabled"}>Approve & Deploy</button><button type="button" data-evolve-reject="${escapeHtml(row.id)}">Reject</button></div></article>`;
  }).join("");
}

async function loadEvolve() {
  const data = await api("/api/self-evolve/proposals");
  renderEvolve(data);
  return data;
}

async function openSelfEvolve() {
  showChatChrome(false);
  $("connections").hidden = true;
  $("settings").hidden = true;
  $("skills-page").hidden = true;
  $("captains").hidden = true;
  if ($("creative-studio")) $("creative-studio").hidden = true;
  if ($("paid-media")) $("paid-media").hidden = true;
  if ($("global-cmd")) $("global-cmd").hidden = true;
  $("self-evolve").hidden = false;
  document.body.classList.add("self-evolve-open");
  $("agent-name").textContent = "Self-Evolution";
  $("sidebar").classList.remove("is-open");
  if ($("info-panel")) $("info-panel").hidden = true;
  $("app")?.classList.remove("has-info");
  try {
    await loadEvolve();
    if ($("evolve-error")) $("evolve-error").textContent = "";
  } catch (err) {
    if ($("evolve-error")) $("evolve-error").textContent = err.message;
  }
}

if ($("open-evolve")) $("open-evolve").addEventListener("click", () => openSelfEvolve().catch(() => {}));
if ($("captain-self-evolve")) $("captain-self-evolve").addEventListener("click", () => openSelfEvolve().catch(() => {}));
if ($("evolve-form")) $("evolve-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  try {
    await api("/api/self-evolve/proposals", { method: "POST", body: JSON.stringify({ title: $("evolve-title").value, goal: $("evolve-goal").value }) });
    $("evolve-form").reset();
    await loadEvolve();
  } catch (err) {
    $("evolve-error").textContent = err.message;
  }
});
if ($("evolve-queue")) $("evolve-queue").addEventListener("click", async (event) => {
  const approve = event.target.closest("[data-evolve-approve]");
  const reject = event.target.closest("[data-evolve-reject]");
  try {
    if (approve) {
      if (approve.disabled) return;
      await api(`/api/self-evolve/proposals/${encodeURIComponent(approve.dataset.evolveApprove)}/approve`, { method: "POST", body: JSON.stringify({ confirm_deploy: true }) });
      await loadEvolve();
    } else if (reject) {
      await api(`/api/self-evolve/proposals/${encodeURIComponent(reject.dataset.evolveReject)}/reject`, { method: "POST", body: JSON.stringify({ reason: "Rejected from the panel" }) });
      await loadEvolve();
    }
  } catch (err) {
    $("evolve-error").textContent = err.message;
  }
});

document.addEventListener("submit", async (event) => {
  const mosaic = event.target.closest(".mosaic-input");
  if (mosaic) {
    event.preventDefault();
    const field = mosaic.querySelector("input[name='text']");
    const text = field ? field.value : "";
    if (!text.trim()) return;
    try {
      await api("/api/captain/session/send", { method: "POST", body: JSON.stringify({ session: mosaic.dataset.mosaicSession || "captain-main", text }) });
      if (field) field.value = "";
    } catch (error) {
      if ($("captain-error")) $("captain-error").textContent = error.message;
    }
    return;
  }
  const memory = event.target.closest("#mission-memory-form");
  if (!memory) return;
  event.preventDefault();
  const field = memory.querySelector("input[name='text']");
  const text = field ? field.value : "";
  if (!text.trim()) return;
  try {
    const saved = await api("/api/captain/mission-memory", { method: "POST", body: JSON.stringify({ text, project: "mission" }) });
    cockpitState.missionBrief = saved.brief || "";
    if (field) field.value = "";
    paintCaptainLibrary();
  } catch (error) {
    if ($("captain-error")) $("captain-error").textContent = error.message;
  }
});
document.addEventListener("click", (event) => {
  const focus = event.target.closest("[data-mosaic-focus]");
  if (!focus) return;
  connectCockpitPty(focus.dataset.mosaicFocus || "captain-main");
});
