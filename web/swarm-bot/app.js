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

async function stopActiveChat() {
  const chat = currentChat();
  if (!chat) return;
  if (chat.stopping) return;
  chat.stopping = true;
  chat.endWatch?.();
  chat.abort.abort();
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
  setComposerBusy(false);
  delete activeChats[chat.agent];
}

applyTheme(localStorage.getItem("swarm-theme") || "dark");
$("theme-toggle")?.addEventListener("click", () => {
  applyTheme(document.documentElement.dataset.theme === "light" ? "dark" : "light");
});
$("chat-stop")?.addEventListener("click", () => stopActiveChat());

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
    box.innerHTML = '<button type="button" class="lightbox-close">Close</button><img alt="">';
    box.addEventListener("click", (event) => {
      if (event.target === box || event.target.closest(".lightbox-close")) box.hidden = true;
    });
    document.body.appendChild(box);
    document.addEventListener("keydown", (event) => {
      if (event.key === "Escape" && box && !box.hidden) box.hidden = true;
    });
  }
  const image = box.querySelector("img");
  image.src = src;
  image.alt = alt || "Image";
  box.hidden = false;
}

function hideInternal(text) {
  return String(text || "")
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

function modelFooterLabel(meta, item) {
  const merged = turnMetaFields(item || {}, meta);
  let model = normalizeFooterModel(merged.modelLine);
  if (!model && merged.vision) {
    model = merged.vision.replace(/^lido por Gemini\s*/i, "").trim();
  }
  const cost = merged.costUsd ? `Est. cost: $${merged.costUsd}` : "";
  if (!model && !cost) return "Model for this turn: (metadata pending)";
  if (model && cost) return `Model for this turn: ${model} · ${cost}`;
  if (model) return `Model for this turn: ${model}`;
  return cost;
}

function syncTranscriptCache() {
  const chat = currentChat();
  if (!chat?.agent) return;
  state.transcriptCache[chat.agent] = chatHistory().slice();
}

function applyTranscriptCache(agentId) {
  const cached = state.transcriptCache?.[agentId];
  if (!cached?.length) return;
  state.transcript = mergeTranscriptRows(state.transcript, cached);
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
      if (!exists) ordered.push(row);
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
  return ordered;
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
  window.setTimeout(async () => {
    await loadTranscript({ preserveLocal: true });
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

function updateConvLabel(canonical = !state.conversation) {
  const label = $("conv-label");
  if (!label) return;
  label.textContent = canonical || !state.conversation
    ? "Main conversation"
    : "History — a new message goes to the main conversation";
}

async function loadTranscript({ preserveLocal } = {}) {
  const local = preserveLocal && !state.conversation ? chatHistory().slice() : [];
  const data = await api(transcriptUrl({ limit: 120 }));
  state.transcript = preserveLocal && !state.conversation ? mergeTranscriptRows(data.messages || [], local) : data.messages || [];
  if (!state.conversation) applyTranscriptCache(state.current);
  state.transcriptPaging.hasMore = Boolean(data.has_more);
  state.transcriptPaging.loadingOlder = false;
  state.hermesSession = data.session || "";
  updateConvLabel(Boolean(data.canonical) || !state.conversation);
}

async function loadOlderTranscript() {
  const box = $("transcript");
  if (!box || state.transcriptPaging.loadingOlder || !state.transcriptPaging.hasMore) return;
  const oldest = state.transcript[0];
  if (!oldest || !oldest.id) return;
  state.transcriptPaging.loadingOlder = true;
  const prevHeight = box.scrollHeight;
  const prevTop = box.scrollTop;
  try {
    const data = await api(transcriptUrl({ limit: 40, before: oldest.id }));
    const older = data.messages || [];
    if (!older.length) {
      state.transcriptPaging.hasMore = false;
      return;
    }
    state.transcript = older.concat(state.transcript);
    state.transcriptPaging.hasMore = Boolean(data.has_more);
    drawTranscript({ preserveScroll: true, prevHeight, prevTop: prevTop });
  } finally {
    state.transcriptPaging.loadingOlder = false;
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

function agentDot(agent) {
  const live = (state.agentLive || {})[agent.id] || {};
  if (live.approval || live.error) return "red";
  const seen = seenMap();
  const preview = previewText(agent.preview || "");
  const unread = agent.id !== state.current && Object.prototype.hasOwnProperty.call(seen, agent.id) && seen[agent.id] !== preview;
  if (unread) return "yellow";
  if (agent.id !== state.current && laterThan(live.completed_at, (openedMap()[agent.id] || ""))) return "green";
  return "";
}

function railTopId() {
  const top = sortedAgents()[0];
  return top ? top.id : "";
}

function agentRunning(agent) {
  const live = (state.agentLive || {})[agent.id] || {};
  return Boolean(live.running || activeChats[agent.id]);
}

function captainAvatar() {
  return `<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M12 3.4c-3.3 0-5.8 2.4-5.8 5.5 0 1.8.8 3.2 2 4.1v1.7c0 .6.5 1.1 1.1 1.1h5.4c.6 0 1.1-.5 1.1-1.1V13c1.2-.9 2-2.3 2-4.1 0-3.1-2.5-5.5-5.8-5.5Z" fill="none" stroke="currentColor" stroke-width="1.7"/><path d="M9.4 8.6h.01M14.6 8.6h.01" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round"/></svg>`;
}

function drawAgents(liftId) {
  const query = ($("agent-filter") && $("agent-filter").value || "").trim().toLowerCase();
  const captainRow = !query || "captain cockpit".includes(query) ? `
    <li class="agent-row" data-id="captain">
      <button class="agent agent-card" data-id="captain" type="button">
        <span class="avatar">${captainAvatar()}</span>
        <span class="agent-copy"><strong>Captain</strong><span class="preview">Cockpit</span></span>
      </button>
    </li>` : "";
  $("agents").innerHTML = captainRow + orderedAgents().filter((agent) => agent.id !== "captain-first-mate" && agent.id !== "captain").map((agent) => {
    const preview = previewText(agent.preview || "");
    const dot = agentDot(agent);
    const dotLabel = dot === "red" ? "Error or approval" : dot === "yellow" ? "Unseen reply" : dot === "green" ? "Completed" : "";
    const bars = agentRunning(agent)
      ? '<span class="think-bars" aria-label="Running"><i></i><i></i><i></i></span>'
      : "";
    const openedBelow = agent.id === state.current && agent.id !== railTopId();
    return `
    <li class="agent-row${agent.id === liftId ? " is-lift" : ""}" data-id="${agent.id}">
      <button class="agent agent-card ${openedBelow ? "is-open" : ""} ${agent.archived ? "is-archived" : ""}" data-id="${agent.id}" type="button">
        <span class="avatar">${agent.avatar}${dot ? `<span class="status-dot is-${dot}" aria-label="${dotLabel}"></span>` : ""}</span>
        <span class="agent-copy"><strong>${escapeHtml(agent.name)}${bars}</strong>${preview ? `<span class="preview">${escapeHtml(preview)}</span>` : ""}</span>
      </button>
      <button class="agent-more" type="button" aria-label="Panel for ${escapeHtml(agent.name)}">⋯</button>
    </li>`;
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

async function tryRecoverCompletedReply(shown, prior) {
  try {
    const snapshot = chatHistory().slice();
    await loadTranscript({ preserveLocal: false });
    const items = chatHistory();
    for (let i = items.length - 1; i >= 0; i--) {
      if (items[i].role !== "user" || items[i].text !== shown) continue;
      const next = items[i + 1];
      if (next?.role === "assistant" && (next.text || "").trim()) {
        state.transcript = items;
        drawTranscript();
        scrollTranscriptToEnd();
        return true;
      }
    }
    state.transcript = snapshot;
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
  await api("/api/transcript/delete", {
    method: "POST",
    body: JSON.stringify({ agent: state.current, message_id: String(messageId) }),
  });
  state.transcript = chatHistory().filter((row) => String(row.id) !== String(messageId));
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

function userBubbleHtml(item, index) {
  let text = stripDsml(item.text || "");
  if (text.startsWith("DeepSeek returned a tool call")) text = "Tool call";
  const key = userMessageKey(item, index);
  const body = text.length <= USER_PREVIEW_CHARS || state.expandedUser.has(key)
    ? escapeHtml(text)
    : `${escapeHtml(text.slice(0, USER_PREVIEW_CHARS))}… <button type="button" class="see-more" data-expand-user="${escapeHtml(key)}">See more</button>`;
  const tag = item.tag || (item.intake === "steer" ? "Added to current task" : item.intake === "next" ? "Next turn" : "");
  const copy = `<span class="bubble-user-copy">${body}</span>`;
  return tag ? `${copy}<span class="intake-tag">${escapeHtml(tag)}</span>` : copy;
}

const DSML_BLOCK = /<\s*(?:｜|\|)\s*(?:｜|\|)?\s*DSML\s*(?:｜|\|)\s*(?:｜|\|)?\s*(?:tool_)?calls\s*>[\s\S]*?<\s*\/\s*(?:｜|\|)\s*(?:｜|\|)?\s*DSML\s*(?:｜|\|)\s*(?:｜|\|)?\s*(?:tool_)?calls\s*>/gi;
const CONNECT_MARK = /\[\[herdz-connect:([a-z][a-z0-9-]{0,40})\]\]/gi;

function previewText(text) {
  const cleaned = stripDsml(String(text || "")).replace(/\s+/g, " ").trim();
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
    return `<p class="chat-error">${escapeHtml(text)}</p>${suggest}<div class="chat-error-actions"><button type="button" class="chat-retry" data-retry="1">Retry</button><button type="button" class="chat-fix" data-fix-now="1">Fix Now</button></div>`;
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
    return rendered + replyChoicesHtml(item, index) + cards + swarmHtml + councilHtml + qa + turnMetaHtml(item, split.meta, userItem, copyKey);
  }
  if (item.role === "user") {
    const inner = userBubbleHtml(item, index);
    if (!item.id) return inner;
    return `<div class="bubble-body-wrap bubble-body-wrap--user">${bubbleTopActions(item, index)}<div class="bubble-user-text">${inner}</div></div>`;
  }
  return escapeHtml(text);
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

function drawTranscript({ preserveScroll, prevHeight, prevTop } = {}) {
  const items = chatHistory();
  const head = state.transcriptPaging.loadingOlder
    ? `<p class="transcript-older">Loading earlier messages…</p>`
    : state.transcriptPaging.hasMore
      ? `<p class="transcript-older">Scroll up for earlier messages</p>`
      : "";
  const body = items.length
    ? groupTranscriptTurns(items).map((turn) => turnToHtml(turn)).join("")
    : `<p class="empty-chat">No messages yet.</p>`;
  $("transcript").innerHTML = head + body;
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
  for (const event of (data && data.events) || []) applyLiveEvent(event);
}

async function streamMediaLive() {
  const agent = state.current;
  if (!agent) return;
  const since = mediaSince[agent];
  const response = await fetch(`/api/media/live?agent=${encodeURIComponent(agent)}${since ? `&since=${since}` : ""}`, {
    credentials: "same-origin",
    headers: { Accept: "text/event-stream" },
  });
  if (!response.ok || !response.body) {
    await pullMediaLive();
    return;
  }
  const reader = response.body.getReader();
  const decoder = new TextDecoder();
  let buffer = "";
  while (true) {
    const chunk = await reader.read();
    if (chunk.done) break;
    buffer += decoder.decode(chunk.value, { stream: true });
    let split = buffer.indexOf("\n\n");
    while (split >= 0) {
      applyLiveBlock(buffer.slice(0, split));
      buffer = buffer.slice(split + 2);
      split = buffer.indexOf("\n\n");
    }
  }
}

function applyLiveBlock(raw) {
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
    if (payload.since && state.current) mediaSince[state.current] = payload.since;
    return;
  }
  payload.kind = payload.kind || name;
  if (payload.seq && state.current) mediaSince[state.current] = payload.seq;
  applyLiveEvent(payload);
}

function applyLiveEvent(event) {
  if (!event || (event.agent && event.agent !== state.current)) return;
  if (event.batch) {
    const status = document.querySelector(`.gen-batch[data-batch="${event.batch}"] .gen-batch-status`);
    if (status) status.textContent = `${event.done || 0}/${event.total || 0} · ${event.buzz || "0"} Buzz`;
  }
  if (event.label && (!event.agent || event.agent === state.current)) {
    state.liveStep = acceptLiveStep(state.liveStep, {
      phase: "notice",
      label: event.label,
      event_at: Date.now() / 1000,
      batch: event.batch,
      done: event.done,
      total: event.total,
      buzz: event.buzz,
    });
    paintLiveStatus();
  }
  const text = String(event.text || "").trim();
  if (!text) return;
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

function patchPendingText(text) {
  const items = chatHistory();
  for (let i = items.length - 1; i >= 0; i -= 1) {
    if (items[i].role === "assistant" && items[i].pending) {
      const merged = mergeStreamText(items[i].text, text);
      if (merged === (items[i].text || "")) return;
      items[i] = { ...items[i], text: merged, statusHint: "" };
      syncTranscriptCache();
      drawTranscript({ preserveScroll: true });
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
  $("captains").hidden = true;
  if ($("global-cmd")) $("global-cmd").hidden = true;
  stopCaptains();
  showChatChrome(true);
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
  if (infoState.tab === "apps" && !$("info-panel").hidden) renderInfo();
}

function renderSidebarConnections() {
  if (infoState.tab === "apps" && !$("info-panel").hidden) renderInfo();
}

const MCP_SERVERS = ["notion", "linear", "cloudflare", "vercel", "figma", "supabase", "stripe"];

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
  if (infoState.tab === "apps") renderInfo();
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

async function startAgentConnect(id) {
  const back = { agent: state.current, session: state.hermesSession || "" };
  if (id !== "gmail" && !MCP_SERVERS.includes(id)) {
    await startNousConnect(id, true);
    return;
  }
  if (id === "gmail") {
    const started = await api("/api/connections/gmail/connect", {
      method: "POST",
      body: JSON.stringify({ agent: state.current, only: true, return_to: back }),
    });
    if (started.authorize_url) {
      window.location.href = started.authorize_url;
      return;
    }
    throw new Error("Could not connect Gmail.");
  }
  const known = ((state.connections && state.connections.connections) || []).some((item) => item.id === id);
  if (!known) {
    await api("/api/connections", { method: "POST", body: JSON.stringify({ preset: id }) });
  }
  await api(`/api/connections/${id}/agents`, { method: "POST", body: JSON.stringify({ agents: [state.current] }) });
  try {
    const data = await api(`/api/connections/${id}/connect`, {
      method: "POST",
      body: JSON.stringify({ agent: state.current, only: true, return_to: back }),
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
    const before = (state.transcript || []).map((item) => `${item.id || ""}:${item.role || ""}:${item.text || ""}`).join("|");
    try {
      await loadTranscript({ preserveLocal: true });
    } catch (error) {
      return;
    }
    const after = (state.transcript || []).map((item) => `${item.id || ""}:${item.role || ""}:${item.text || ""}`).join("|");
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
  const rows = data.presets.filter((preset) => preset.id === "gmail" || MCP_SERVERS.includes(preset.id)).map((preset) => {
    const saved = (data.connections || []).find((item) => item.id === preset.id);
    if (preset.id === "gmail") return gmailCard(preset, saved, data);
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
  }).join("");
  const custom = (data.connections || []).filter((item) => !item.preset).map((item) => `
    <article class="connection">
      <header><strong>${escapeHtml(item.title)}</strong><span class="status">${escapeHtml(item.status === "saved" ? "saved, not started" : item.status)}</span></header>
      <p>${escapeHtml(item.target)}</p>
      ${agentScopes(item) ? `<fieldset><legend>Agents</legend><div class="scopes">${agentScopes(item)}</div></fieldset>` : ""}
    </article>`).join("");
  $("connection-list").innerHTML = rows + custom;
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

function labelOf(model) {
  const row = catalogRows().find((item) => item.id === model);
  return (row && row.label) || KNOWN_MODELS[model] || model;
}

function shortLabelOf(model) {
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
  const pill = $("model-pill");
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
  configured: false,
  active: "",
  previous: "",
  models: { obliterated: { configured: false, id: "" }, advanced: { configured: false, id: "" } },
  reason: "",
};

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
    runpodMode.models = {
      obliterated: models.obliterated || { configured: false, id: "" },
      advanced: models.advanced || { configured: false, id: "" },
    };
    runpodMode.configured = Boolean(runpodMode.models.obliterated.configured || runpodMode.models.advanced.configured);
    runpodMode.reason = data.reason || "";
    runpodMode.cost = data.cost_per_hr || "0.24";
  } catch (error) {
    runpodMode.running = false;
    runpodMode.configured = false;
    runpodMode.models = { obliterated: { configured: false, id: "" }, advanced: { configured: false, id: "" } };
  }
  paintRunpodModes();
}

function askRunpodStart() {
  const box = $("runpod-confirm");
  if (!box) return;
  box.hidden = false;
}

async function chooseRunpodMode(mode) {
  await refreshRunpodModes();
  if (runpodMode.active === mode && runpodModeReady(mode)) {
    runpodMode.active = "";
    if (runpodMode.previous) setModel(runpodMode.previous, providerOf(runpodMode.previous));
    paintRunpodModes();
    return;
  }
  if (!runpodMode.running) {
    askRunpodStart();
    return;
  }
  if (!runpodModeReady(mode)) {
    window.alert(runpodMode.reason || "This RunPod model is not connected.");
    return;
  }
  runpodMode.previous = state.model;
  runpodMode.active = mode;
  paintRunpodModes();
  const picked = runpodMode.models[mode] || {};
  if (picked.id) await setModel(picked.id, "runpod");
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
  state.current = id;
  state.conversation = "";
  state.creating = false;
  document.body.dataset.agent = id;
  showChat();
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
  const data = await api(`/api/model?session=${encodeURIComponent(sessionKey())}`);
  if (epoch !== switchEpoch) return;
  showModel(data.model);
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
  const data = await api(convQuery());
  const rows = data.conversations || [];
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
    const title = previewText(item.title || item.id || "");
    const preview = previewText(item.preview || "");
    button.innerHTML = `<span class="conv-badge">${escapeHtml(badge)}</span><span class="conv-copy"><strong>${escapeHtml(who + title)}</strong><span>${escapeHtml(preview)}</span></span>`;
    button.addEventListener("click", () => openConversation(item));
    entry.appendChild(button);
    list.appendChild(entry);
  }
}

async function openConversation(item) {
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
  } else {
    showTranscriptLoading();
  }
  try {
    await loadTranscript();
    drawTranscript();
    if (switched) {
      const model = await api(`/api/model?session=${encodeURIComponent(sessionKey())}`);
      showModel(model.model);
      await loadAgentModels();
    }
  } finally {
    setSwitching(false);
  }
  scrollTranscriptToEnd();
  await loadConversations();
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

function drawPending(ratio) {
  const pct = typeof ratio === "number" ? Math.max(0, Math.min(100, Math.round(ratio * 100))) : null;
  $("attach-list").innerHTML = pendingFiles
    .map((file, index) => {
      const bar = pct === null ? "" : `<span class="bar" style="width:${pct}%"></span>`;
      return `<li>${bar}<span>${escapeHtml(file.name)}</span><span class="meta">${formatSize(file.size)}</span><button type="button" data-remove="${index}" aria-label="Remove ${escapeHtml(file.name)}">×</button></li>`;
    })
    .join("");
}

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

let statusHold = "";

function holdStatus(text) {
  statusHold = text;
  state.liveStep = null;
  state.liveApproval = null;
  stopLiveStatus();
  setStatus(text, true, "end");
}

function releaseStatus() {
  statusHold = "";
}

function setStatus(text, failed, tone) {
  if (statusHold && tone !== "end") return;
  const box = $("send-status");
  if (!box) return;
  box.hidden = !text;
  box.classList.toggle("is-error", Boolean(failed) && tone !== "end");
  box.classList.toggle("is-end", tone === "end");
  box.classList.toggle("is-stall", tone === "stall");
  const label = $("send-status-text");
  if (label) label.textContent = text || "";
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
  if (incoming.label === previous.label && incoming.phase === previous.phase) {
    return { ...previous, ...incoming, shown_at: previous.shown_at };
  }
  return { ...previous, ...incoming, shown_at: Date.now() / 1000 };
}

function paintLiveStatus() {
  if (statusHold || !state.liveStep) return;
  const quiet = state.liveStep.event_at ? Date.now() / 1000 - Number(state.liveStep.event_at) : 0;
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
    const started = Number(data.event_at) || 0;
    const waited = started ? Math.max(0, Math.round(Date.now() / 1000 - started)) : 0;
    return waited ? `${data.label} · ${waited}s` : data.label;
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

function uploadPending(files, onProgress, runId) {
  const body = new FormData();
  body.append("session", sessionKey());
  if (state.model) body.append("model", state.model);
  for (const file of files) body.append("file", file, file.name);
  const query = new URLSearchParams({ agent: state.current });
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

async function sendComposerMessage(text, files, options = {}) {
  let trimmed = (text || "").trim();
  const armed = $("swarm-arm")?.getAttribute("aria-pressed") === "true";
  const councilOn = $("council-arm")?.getAttribute("aria-pressed") === "true";
  if (armed && trimmed && !trimmed.toLowerCase().startsWith("/swarm")) trimmed = `/swarm ${trimmed}`;
  if (councilOn && trimmed && !trimmed.toLowerCase().startsWith("/council")) trimmed = `/council ${trimmed}`;
  const attachments = (files || []).slice();
  if ((!trimmed && !attachments.length) || $("send").disabled) return;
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
  const decision = HerdzIntake.classifyIntake({
    active: Boolean(live && !live.stopping),
    text: trimmed,
    files: attachments,
    swarm: Boolean(swarmPick) || Boolean(live && live.kind === "swarm"),
    council: Boolean(councilPick) || Boolean(live && live.kind === "council"),
    runKind: live ? live.kind : "chat",
  });
  if (decision.action === "steer" || decision.action === "queue") {
    await foldIntoLiveRun(live, trimmed, attachments, decision);
    return;
  }
  releaseStatus();
  if (state.conversation) {
    state.conversation = "";
    const cached = state.transcriptCache[state.current];
    state.transcript = Array.isArray(cached) ? cached.slice() : [];
    updateConvLabel(true);
  }
  const shown = [trimmed, attachments.length ? attachments.map((file) => file.name).join(", ") : ""].filter(Boolean).join("\n");
  const prior = chatHistory();
  const savedMessage = text;
  const savedFiles = attachments.slice();
  lastRetry = { message: savedMessage, files: savedFiles };
  const progress = (crypto.randomUUID ? crypto.randomUUID() : `${Date.now()}`).replace(/-/g, "").slice(0, 32);
  const continuation = Boolean(options && options.continuation);
  state.transcript = prior.concat(
    continuation
      ? [{ role: "assistant", text: "", pending: true, run_id: progress }]
      : [
          { role: "user", text: shown, local: true },
          { role: "assistant", text: "", pending: true, run_id: progress },
        ],
  );
  resetComposerField();
  drawTranscript();
  scrollTranscriptToEnd();
  setComposerBusy(true);
  state.liveApproval = null;
  state.liveStep = { phase: "thinking", event_at: Date.now() / 1000, model: state.model };
  armLiveStatus();
  setStatus(attachments.length ? `Uploading ${attachments.length} ${attachments.length === 1 ? "file" : "files"}…` : "Thinking…");
  const abort = new AbortController();
  const startedAt = Date.now();
  const stop = { done: false };
  const chat = {
    agent: state.current,
    progress,
    abort,
    startedAt,
    stopping: false,
    kind: swarmPick ? "swarm" : councilPick ? "council" : "chat",
    continuation: [],
    pendingSteer: [],
    steerChain: Promise.resolve(),
    endWatch: () => {
      stop.done = true;
    },
  };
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
          const previous = Number((state.liveStep && state.liveStep.event_at) || 0);
          const incoming = Number(data.event_at) || previous;
          state.liveStep = acceptLiveStep(state.liveStep, { ...data, event_at: incoming || Date.now() / 1000, model: chatModel });
          if (data.approval && data.approval.run_id) {
            state.liveApproval = state.liveApproval && state.liveApproval.run_id === data.approval.run_id
              ? state.liveApproval
              : { ...data.approval, expires: Date.now() + (Number(data.approval.timeout) || 300) * 1000 };
          }
          paintLiveStatus();
          if (data.partial) patchPendingText(mergeStreamText("", String(data.partial)));
          if (Array.isArray(data.pending_steer) && data.pending_steer.length) chat.pendingSteer = data.pending_steer.slice();
        }
      } catch (error) {
        if (stop.done) return;
        progressErrors += 1;
        if (statusHold) continue;
        if (progressErrors < 6) continue;
        setStatus("Still working…");
      }
    }
  })();
  try {
    let staged = "";
    if (attachments.length) {
      const uploaded = await uploadPending(attachments, (ratio) => drawPending(ratio), progress);
      staged = uploaded.id;
      const images = Number(uploaded.images) || 0;
      setStatus(images ? `Preparing ${images} ${images === 1 ? "image" : "images"}…` : "Reading files…");
    }
    const chatModel = state.model;
    const data = await postChat(
      {
        agent: state.current,
        message: trimmed,
        session: sessionKey(),
        model: chatModel,
        staged,
        progress,
        qa: Boolean(state.agentModels.qa_enabled),
        council: councilPick,
        swarm: swarmPick,
        stream: true,
      },
      {
        signal: abort.signal,
        onDelta: (text) => {
          patchPendingText(text);
          if (!state.liveApproval) {
            state.liveStep = acceptLiveStep(state.liveStep, { phase: "typing", label: "Typing", event_at: Date.now() / 1000, model: chatModel });
            paintLiveStatus();
          }
        },
        onStatus: (payload) => {
          state.liveStep = acceptLiveStep(state.liveStep, { ...payload, model: chatModel, event_at: payload.event_at || Date.now() / 1000 });
          paintLiveStatus();
        },
        onApproval: (payload) => {
          state.liveApproval = { ...payload, expires: Date.now() + (Number(payload.timeout) || 300) * 1000 };
          state.liveStep = { phase: "approval", tool: payload.tool || "", event_at: Date.now() / 1000, model: chatModel };
          drawTranscript({ preserveScroll: true });
          paintLiveStatus();
        },
        onSteer: (payload) => {
          const pending = payload && payload.pending_steer;
          if (Array.isArray(pending) && pending.length) chat.pendingSteer = pending.slice();
        },
      },
    );
    if (Array.isArray(data.pending_steer) && data.pending_steer.length) chat.pendingSteer = data.pending_steer.slice();
    stop.done = true;
    state.liveApproval = null;
    state.liveStep = null;
    releaseStatus();
    setStatus("");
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
    state.transcript = ensureTranscriptTurn(chatHistory(), turnPatch);
    syncTranscriptCache();
    drawTranscript();
    scrollTranscriptToEnd();
    drawQaArm();
    pendingFiles.splice(0, pendingFiles.length);
    $("message").value = "";
    growMessage();
    drawPending();
    showModel(data.model || chatModel || state.model);
    async function refreshTranscriptFromServer() {
      await loadTranscript({ preserveLocal: true });
      if (runId) {
        const row = chatHistory().find((item) => item.role === "assistant" && item.run_id === runId);
        if (row?.id && (row.text || "").trim()) {
          state.transcript = chatHistory();
          drawTranscript();
          scrollTranscriptToEnd();
          return;
        }
      }
      state.transcript = ensureTranscriptTurn(chatHistory(), turnPatch);
      drawTranscript();
      scrollTranscriptToEnd();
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
    bumpAgent(state.current);
    refreshUsageToday().catch(() => {});
    lastRetry = null;
    lastFix = null;
    if (chat.agent) delete state.transcriptCache[chat.agent];
    refreshRunLogIfOpen();
  } catch (error) {
    if (error && error.name === "AbortError") {
      if (chat.timedOut) {
        const reason = HerdzIntake.finalRunStatus("", "timeout");
        holdStatus(reason);
        state.transcript = prior.concat([{ role: "user", text: shown }, { role: "error", text: reason }]);
        drawTranscript();
        return;
      }
      const recovered = await tryRecoverCompletedReply(shown, prior);
      if (recovered) {
        releaseStatus();
        setStatus("");
      } else {
        holdStatus(chat.stopping ? "Stopped" : "Interrupted");
        state.transcript = prior.concat([{ role: "user", text: shown }]);
        drawTranscript();
      }
      return;
    }
    const recovered = await tryRecoverCompletedReply(shown, prior);
    if (recovered) {
      releaseStatus();
      setStatus("");
      lastRetry = null;
      lastFix = null;
      return;
    }
    state.transcript = prior;
    $("message").value = savedMessage;
    pendingFiles.splice(0, pendingFiles.length, ...savedFiles);
    growMessage();
    drawPending();
    const reason = HerdzIntake.finalRunStatus(error.message || "the run failed", "failed");
    const suggestions =
      error.data && error.data.code === "model_unavailable" && Array.isArray(error.data.suggestions)
        ? error.data.suggestions
        : [];
    lastFix = { error: reason, hint: errorFixHint(reason), task: savedMessage, files: savedFiles };
    holdStatus(reason);
    state.transcript = prior.concat([{ role: "error", text: reason, modelSuggestions: suggestions }]);
    refreshRunLogIfOpen();
  } finally {
    stop.done = true;
    stopLiveStatus();
    stopRunLogPolling();
    await watch;
    const follow = HerdzIntake.continuationText(chat.continuation.map((text) => ({ text, continuation: true })), [
      ...(dataPending(chat)),
    ]);
    delete activeChats[chat.agent];
    drawAgents();
    if (!currentChat()) setComposerBusy(false);
    const statusBox = $("send-status");
    if (!statusHold && statusBox && !statusBox.classList.contains("is-error") && !statusBox.classList.contains("is-end")) setStatus("");
    drawTranscript();
    const queuedFiles = chat.continuationFiles || [];
    if ((follow || queuedFiles.length) && !chat.stopping) {
      await sendComposerMessage(follow, queuedFiles, { continuation: true });
    }
  }
}

function dataPending(chat) {
  const fromEvent = Array.isArray(chat.pendingSteer) ? chat.pendingSteer : [];
  return fromEvent;
}

async function foldIntoLiveRun(chat, text, files, decision) {
  const row = {
    role: "user",
    text: files.length ? `${text}\n${files.map((file) => file.name).join(", ")}`.trim() : text,
    local: true,
    intake: decision.action === "steer" ? "steer" : "next",
    tag: decision.tag,
  };
  if (state.current === chat.agent) {
    state.transcript = chatHistory().concat([row]);
    resetComposerField();
    drawTranscript();
    scrollTranscriptToEnd();
  }
  if (decision.action === "queue") {
    chat.continuation.push(text);
    if (files.length) chat.continuationFiles = (chat.continuationFiles || []).concat(files);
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
    if (noted.continuation) chat.continuation.push(text);
    if (state.current === chat.agent) drawTranscript();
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
  placeQaMenu();
  drawQaTierPairs();
  drawQaArm();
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
  const button = event.target.closest("button[data-remove]");
  if (!button) return;
  pendingFiles.splice(Number(button.dataset.remove), 1);
  drawPending();
});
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
  pill.innerHTML = `<span class="usage-label">Tokens</span> <span class="usage-nums">${formatUsd(data.usd)} · ${formatTokens(data.tokens)}</span>`;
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
  await loadSessionContext();
  if (infoState.tab === "session") renderInfo();
  await loadTranscript({ preserveLocal: false });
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
  $("skills-page").hidden = true;
  stopCaptains();
  $("settings").hidden = false;
  $("editor-drawer").hidden = true;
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
let cockpitState = {
  view: "cockpit",
  split: true,
  picker: "",
  prompt: "",
  command: "",
  chat: [],
  mainOutput: "",
  spaces: [],
  captainRunning: false,
};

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

function captainLanesHtml(lanes) {
  return (lanes || []).map((lane) => {
    const tone = lane.stalled ? "stalled" : (lane.status || "idle");
    return `<div class="lane-row"><button type="button" class="term-pill${lane.name === terminalState.active ? " is-active" : ""}" data-lane="${escapeHtml(lane.name)}"><span class="term-dot is-${escapeHtml(tone)}"></span> ${escapeHtml(lane.name)}</button><span class="hint">${lane.turn || 0}/${lane.max_turns || 0}</span>${openAppHtml(lane.preview_url)}<button type="button" class="term-pill" data-lane-stop="${escapeHtml(lane.name)}">Stop</button></div>`;
  }).join("") || `<p class="hint">No lanes.</p>`;
}

function cockpitPickerHtml() {
  if (!cockpitState.picker) return "";
  const chips = captainAgentChoices().map((agent) => `<button type="button" class="term-pill${terminalState.picked.includes(agent.id) ? " is-active" : ""}" data-captain-agent="${escapeHtml(agent.id)}">${escapeHtml(agent.name || agent.id)}</button>`).join("");
  const label = cockpitState.picker === "council" ? "Launch Council" : "Launch Swarm";
  return `<form id="cockpit-launch" class="info-card info-form"><div class="term-lanes"><button type="button" class="term-pill" data-captain-pick="all">Select All</button><button type="button" class="term-pill" data-captain-pick="clear">Clear</button>${chips}</div><label>${cockpitState.picker === "council" ? "Question" : "Mission"}<textarea name="prompt" rows="3" required>${escapeHtml(cockpitState.prompt)}</textarea></label><button type="submit">${label}</button></form>`;
}

function cockpitMainHtml() {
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
  if (!cockpitState.captainRunning && !terminalState.active) {
    return `<div class="cockpit-standby"><p>Captain · Stopped</p><button type="button" class="term-pill" data-captain-start>Start Captain</button><p class="hint">Existing lanes and previews stay available.</p></div>`;
  }
  const output = terminalState.active ? (terminalState.output || "") : (cockpitState.mainOutput || "");
  return `<pre id="cockpit-term" class="term-view">${escapeHtml(output)}</pre>`;
}

function drawCaptains(data) {
  captainsSnapshot = data || captainsSnapshot;
  const host = $("captain-cockpit");
  if (!host) return;
  const keep = document.activeElement && host.contains(document.activeElement) ? document.activeElement : null;
  const draft = keep && (keep.tagName === "INPUT" || keep.tagName === "TEXTAREA") ? keep.value : "";
  const keepName = keep ? (keep.name || keep.id) : "";
  const running = Boolean(cockpitState.captainRunning);
  const spaces = (cockpitState.spaces || []).map((space) => `<div class="lane-row"><span class="term-dot${space.online ? " is-on" : ""}"></span><strong>${escapeHtml(space.kind === "local" ? "local" : "cloud")}</strong><span class="hint">${escapeHtml(space.name || "")}</span></div>`).join("");
  host.innerHTML = `<div class="cockpit">
    <div class="cockpit-bar">
      <span class="term-dot${running ? " is-on" : ""}"></span>
      <strong>${running ? "Captain · Running" : "Captain · Stopped"}</strong>
      <button type="button" class="term-pill" data-captain-${running ? "stop" : "start"}>${running ? "Stop Captain" : "Start Captain"}</button>
      <button type="button" class="term-pill${cockpitState.view === "cockpit" ? " is-active" : ""}" data-cockpit-view="cockpit">Cockpit</button>
      <button type="button" class="term-pill${cockpitState.view === "chat" ? " is-active" : ""}" data-cockpit-view="chat">Chat</button>
      <button type="button" class="term-pill" data-cockpit-picker="swarm">Swarm</button>
      <button type="button" class="term-pill" data-cockpit-picker="council">Council</button>
    </div>
    <div class="cockpit-body">
      <aside class="cockpit-spaces"><div class="term-head"><strong>Spaces & Lanes</strong><button type="button" class="term-pill" id="lane-add">+ Lane</button></div>${spaces}${captainLanesHtml(terminalState.lanes)}</aside>
      <div class="cockpit-main">${cockpitPickerHtml()}${cockpitMainHtml()}<form id="cockpit-send" class="term-input"><input name="text" value="${escapeHtml(cockpitState.command)}" placeholder="$ Type command, /swarm <mission>, or /council <question>..." autocomplete="off"><button type="submit">Send</button></form></div>
    </div>
  </div>`;
  if (keepName) {
    const field = host.querySelector(`[name="${keepName}"], #${keepName}`);
    if (field && draft) field.value = draft;
  }
}

async function refreshCaptainState() {
  try {
    const cloud = await api("/api/captain/status");
    terminalState.online = Boolean(cloud.container_running);
    terminalState.lanes = cloud.lanes || [];
    cockpitState.captainRunning = Boolean(cloud.captain_running);
    cockpitState.spaces = cloud.spaces || [];
  } catch (error) {
    const lanes = await api("/api/captain/lanes");
    terminalState.online = Boolean(lanes.container_running);
    terminalState.lanes = lanes.lanes || [];
    cockpitState.captainRunning = Boolean(lanes.captain_running);
    cockpitState.spaces = lanes.spaces || [];
  }
  try {
    const groups = await api("/api/captain/swarms");
    terminalState.swarms = groups.swarms || [];
  } catch (error) {
    terminalState.swarms = terminalState.swarms || [];
  }
  if (cockpitState.captainRunning && terminalState.online) {
    try {
      const main = await api("/api/captain/main");
      cockpitState.mainOutput = main.output || "";
    } catch (error) {
      cockpitState.mainOutput = "";
    }
  } else {
    cockpitState.mainOutput = "";
  }
  if (terminalState.active) {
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
  $("captains").hidden = false;
  $("agent-name").textContent = "Captain";
  $("agent-desc").textContent = "Cockpit";
  $("sidebar").classList.remove("is-open");
  if ($("info-panel")) $("info-panel").hidden = true;
  stopCaptains();
  try {
    await refreshCaptains();
    $("captain-error").textContent = "";
    captainTimer = window.setInterval(() => {
      refreshCaptains().catch((error) => {
        $("captain-error").textContent = error.message;
      });
    }, 2500);
  } catch (error) {
    $("captain-error").textContent = error.message;
  }
}

async function openGlobalCmd() {
  document.body.dataset.agent = "";
  showChatChrome(false);
  $("settings").hidden = true;
  $("connections").hidden = true;
  $("skills-page").hidden = true;
  $("captains").hidden = true;
  $("global-cmd").hidden = false;
  $("agent-name").textContent = "Global Terminal";
  $("agent-desc").textContent = "Sandbox shell";
  $("sidebar").classList.remove("is-open");
  if ($("info-panel")) $("info-panel").hidden = true;
  stopCaptains();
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
    if (document.activeElement && (document.activeElement.id === "global-term-view" || document.activeElement.id === "global-term-keys")) {
      document.activeElement.focus();
    }
    return;
  }
  host.innerHTML = `<div class="global-term term-shell"><pre id="global-term-view" class="term-view is-live" tabindex="0" aria-label="Global Terminal">${escapeHtml(data.output || "")}</pre><input id="global-term-keys" class="term-keys" autocomplete="off" autocapitalize="off" spellcheck="false" aria-label="Terminal input"></div>`;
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
  const agents = terminalState.picked.filter((id) => id !== "captain-first-mate");
  if (!agents.length) throw new Error("Choose at least one agent");
  const started = await api("/api/captain/swarm", { method: "POST", body: JSON.stringify({ mode, prompt, agents }) });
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
  if (terminalState.active) {
    await api(`/api/captain/lanes/${encodeURIComponent(terminalState.active)}/input`, { method: "POST", body: JSON.stringify({ text: raw, enter: true }) });
  } else {
    const sent = await api("/api/captain/main/send", { method: "POST", body: JSON.stringify({ text: raw }) });
    if (sent.output) cockpitState.mainOutput = sent.output;
  }
  cockpitState.chat = (cockpitState.chat || []).concat(raw);
}

$("captains").addEventListener("click", async (event) => {
  try {
    if (event.target.closest("[data-captain-start]")) {
      await api("/api/captain/start", { method: "POST", body: "{}" });
      await refreshCaptains();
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
    const laneBtn = event.target.closest("[data-lane]");
    if (laneBtn) {
      terminalState.active = laneBtn.dataset.lane;
      cockpitState.split = false;
      await refreshCaptains();
    }
  } catch (error) {
    $("captain-error").textContent = error.message;
  }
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
  if (scope === "global") {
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
      await sendTerminalKeys(scope, { key: mapped });
      if (scope === "global") await refreshGlobalCmd();
      else await refreshTerminal();
    }
    return;
  }
  const special = { Enter: "Enter", Backspace: "BSpace", Tab: "Tab", Escape: "Escape", ArrowUp: "Up", ArrowDown: "Down", ArrowLeft: "Left", ArrowRight: "Right", Home: "Home", End: "End", PageUp: "PPage", PageDown: "NPage", Delete: "DC" };
  if (special[key]) {
    event.preventDefault();
    if (scope === "global" && key === "Enter") {
      const command = globalTermLine.trim();
      globalTermLine = "";
      if (["captain start", "captain stop", "captain status", "captain lanes"].includes(command)) {
        await sendTerminalKeys(scope, { key: "C-u" });
        await api("/api/captain/global-terminal/send", { method: "POST", body: JSON.stringify({ text: command }) });
      } else {
        await sendTerminalKeys(scope, { key: "Enter" });
      }
      await refreshGlobalCmd();
      return;
    }
    if (scope === "global" && key === "Backspace") globalTermLine = globalTermLine.slice(0, -1);
    await sendTerminalKeys(scope, { key: special[key] });
    if (scope === "global") await refreshGlobalCmd();
    else await refreshTerminal();
    return;
  }
  if (key.length === 1 && !event.metaKey && !event.altKey) {
    event.preventDefault();
    if (scope === "global") globalTermLine += key;
    await sendTerminalKeys(scope, { text: key });
    if (scope === "global") await refreshGlobalCmd();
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
});

document.addEventListener("click", (event) => {
  if (event.target.closest("#term-view") && $("term-keys")) $("term-keys").focus();
  if (event.target.closest("#global-term-view") && $("global-term-keys")) $("global-term-keys").focus();
});

async function showConnections() {
  document.body.dataset.agent = "";
  showChatChrome(false);
  $("settings").hidden = true;
  $("captains").hidden = true;
  if ($("global-cmd")) $("global-cmd").hidden = true;
  $("skills-page").hidden = true;
  stopCaptains();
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
  const form = event.target.closest("#apps-connect");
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
      await startAgentConnect(connect.dataset.sidebarConnect || "");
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
  if (header && header.scrollWidth > header.clientWidth + 1) return false;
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
$("mode-obliterated")?.addEventListener("click", () => { chooseRunpodMode("obliterated").catch(() => {}); });
$("mode-advanced")?.addEventListener("click", () => { chooseRunpodMode("advanced").catch(() => {}); });
$("runpod-confirm")?.addEventListener("click", async (event) => {
  const box = $("runpod-confirm");
  if (event.target.closest("[data-runpod-no]")) {
    if (box) box.hidden = true;
    return;
  }
  if (!event.target.closest("[data-runpod-yes]")) return;
  try {
    await api("/api/runpod/start", { method: "POST", body: JSON.stringify({ confirm: true }) });
    if (box) box.hidden = true;
    await refreshRunpodModes();
  } catch (error) {
    if (box) box.hidden = true;
    window.alert(error.message);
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
  const inModel = $("model-menu")?.contains(event.target) || event.target === $("model-pill");
  if (!inModel) closeModelMenu();
  const inQa = $("qa-menu")?.contains(event.target) || event.target === $("qa-arm") || event.target.closest?.(".qa-arm-wrap");
  if (!inQa) closeQaMenu();
  const inAccess = $("access-menu")?.contains(event.target) || event.target === $("access-arm");
  if (!inAccess) closeAccessMenu();
});
document.addEventListener("keydown", (event) => {
  if (event.key !== "Escape") return;
  if ($("access-menu") && !$("access-menu").hidden) closeAccessMenu();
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
  mediaBucket: "inbound",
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
  else if (infoState.tab === "apps") body.innerHTML = appsHtml();
  else if (infoState.tab === "terminal") body.innerHTML = terminalHtml();
  else if (infoState.tab === "apis") body.innerHTML = apisHtml();
  else if (infoState.tab === "loras") body.innerHTML = lorasHtml();
  else if (infoState.tab === "skills") body.innerHTML = skillsHtml(data);
  else if (infoState.tab === "media") body.innerHTML = mediaHtml(data, agent);
  else body.innerHTML = dashHtml(data, agent);
  if (infoState.tab === "skills") loadHermesSkills(agent.id);
  if (infoState.tab === "apps" && !state.connections) loadConnectionGrants().catch((error) => { $("info-error").textContent = error.message; });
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

function isImageItem(item) {
  const name = String(item.name || "").toLowerCase();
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
  const shownImages = images.slice(0, infoState.shown);
  const grid = shownImages.length
    ? `<div class="media-grid">${shownImages.map((item) => `<a class="media-tile" href="${escapeHtml(item.url || "#")}" target="_blank" rel="noopener" title="${escapeHtml(item.name)}"><img src="${escapeHtml(item.url || "")}" alt="${escapeHtml(item.name)}" loading="lazy"></a>`).join("")}</div>${images.length > shownImages.length ? `<button type="button" class="show-more" data-more="1">Show more images</button>` : ""}`
    : `<p class="hint">No images in ${bucket === "output" ? "Output" : "Inbox"} yet.</p>`;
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
  return `<div class="lib-filters media-buckets">${buckets}</div>
    ${zip}
    <p class="lib-label">${bucket === "output" ? "Generated images" : "Uploaded images"}</p>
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
  await api("/api/transcript/delete", {
    method: "POST",
    body: JSON.stringify({ agent: state.current, message_id: String(messageId) }),
  });
  state.transcript = chatHistory().filter((row) => String(row.id) !== String(messageId));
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

function appsHtml() {
  const data = state.connections;
  if (!data) return `<section class="info-card"><h3>Accounts</h3><p class="hint">Loading accounts…</p></section>`;
  const agent = state.current;
  const saved = data.connections || [];
  const gmail = data.gmail || { state: "disconnected" };
  const gmailSaved = saved.find((item) => item.id === "gmail");
  const gmailOn = Boolean(gmailSaved && (gmailSaved.agents || []).includes(agent));
  const gmailRows = [];
  if (matchesQuery(`gmail ${gmail.email || ""}`)) {
    if (gmail.state === "connected") {
      const gmailLabel = gmail.tools === "not_loading" ? "Connected, but agent tools not loading" : gmail.email || "Connected";
      gmailRows.push(appAccountRow("gmail", "HERDZ Gmail", gmailLabel, gmailOn));
    }
    else gmailRows.push(`<div class="lib-row"><span class="skill-copy"><strong>HERDZ Gmail</strong><small>Not connected</small></span><button type="button" data-sidebar-connect="gmail">Connect</button></div>`);
  }
  const nous = (state.nous && state.nous.apps) || [];
  const nousRows = nous.filter((item) => matchesQuery(`${item.title || ""} ${item.id}`)).map((item) => {
    const link = state.nousLink && state.nousLink.app === item.id ? state.nousLink : null;
    const extra = link && link.url ? ` <a href="${escapeHtml(link.url)}" target="_blank" rel="noopener">Open the Nous link</a>` : "";
    const expired = link && link.expired ? " Link expired. Try again." : "";
    const status = item.status === "connected" ? "Connected" : "Not connected";
    const action = item.status === "connected" ? "Disconnect" : "Connect";
    return `<div class="lib-row"><input type="checkbox" data-nous-grant="${escapeHtml(item.id)}" ${item.enabled ? "checked" : ""}><span class="skill-copy"><strong>${escapeHtml(item.title || item.id)}</strong><small>${escapeHtml(status)}${extra}${escapeHtml(expired)}</small></span><button type="button" data-nous-connect="${escapeHtml(item.id)}" data-nous-on="${item.status === "connected" ? "1" : "0"}">${action}</button></div>`;
  });
  const mcpRows = MCP_SERVERS.filter((id) => matchesQuery(id)).map((id) => {
    const found = saved.find((row) => row.id === id || row.preset === id);
    const on = Boolean(found && (found.agents || []).includes(agent));
    const status = found && found.enabled ? "Connected" : "Not connected";
    return appAccountRow(id, id.charAt(0).toUpperCase() + id.slice(1), status, on);
  });
  const note = (state.nous && state.nous.limitation) || "Hermes shares one Nous account across profiles. The switch turns the connections toolset on or off for this agent.";
  const nousError = state.nous && state.nous.error ? `<p class="hint">${escapeHtml(state.nous.error)}</p>` : "";
  const restart = data.restart_needed
    ? `<p class="hint">Restart needed. Profile tools changed. Restart the Hermes gateway before this agent can use them. This panel does not restart it. <button type="button" id="info-restart-ack">I restarted the gateway</button></p>`
    : "";
  return `<section class="info-card"><h3>Gmail</h3><p class="hint">HERDZ Google account.</p>${gmailRows.join("") || `<p class="hint">Hidden by search.</p>`}</section>
    <section class="info-card"><h3>Nous apps</h3><p class="hint">${escapeHtml(note)}</p>${nousError}${nousRows.join("") || `<p class="hint">No Nous apps in the cache yet.</p>`}</section>
    <section class="info-card"><h3>MCP</h3><p class="hint">Official remote servers. Tokens stay in the encrypted store. Restart the gateway after a grant.</p>${mcpRows.join("")}${restart}</section>
    <form id="apps-connect" class="info-card info-form"><h3>Connect an MCP server</h3><label>Server<select name="service">${MCP_SERVERS.map((id) => `<option value="${escapeHtml(id)}">${escapeHtml(id)}</option>`).join("")}</select></label><button type="submit">Connect</button></form>`;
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
    <input id="term-keys" class="term-keys" autocomplete="off" autocapitalize="off" spellcheck="false" aria-label="Terminal input"></div>`;
}

function captainsViewOpen() {
  return Boolean($("captains") && !$("captains").hidden);
}

function terminalViewOpen() {
  return infoState.tab === "terminal" && $("info-panel") && !$("info-panel").hidden;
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
  }, 2500);
}

function startTerminalPoll() {
  refreshTerminal().catch(() => {});
  if (terminalPoll) return;
  terminalPoll = window.setInterval(() => {
    if (infoState.tab !== "terminal" || $("info-panel").hidden || document.hidden) return;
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

function lorasHtml() {
  const rows = (state.loras || []).map((item) => `<div class="lib-row"><span class="skill-copy"><strong>${escapeHtml(item.name || item.id)}</strong><small>${escapeHtml(item.trigger || "")} · ${escapeHtml(item.base || "")} · ${escapeHtml(item.filename || "")} · ${escapeHtml(item.status || "pending")}</small></span><label><input type="checkbox" data-lora-active="${escapeHtml(item.id)}" ${item.active ? "checked" : ""}> Active</label></div>`).join("");
  return `<section class="info-card"><h3>LoRAs</h3>${rows || `<p class="hint">No LoRAs yet.</p>`}</section>
    <form id="lora-add" class="info-card info-form"><h3>Add LoRA</h3><label>Name<input name="name" required></label><label>Trigger<input name="trigger"></label><label>Base<input name="base" placeholder="sdxl or z-image-turbo"></label><label>Civitai URN<input name="urn"></label><label>File<input name="file" type="file" accept=".safetensors"></label><button type="submit">Save</button></form>`;
}

function mcpHtml(data) {
  const mcp = (data.mcp || []).filter((item) => matchesQuery(item.name)).map((item) => `
    <label class="lib-row"><input type="checkbox" data-mcp="${escapeHtml(item.name)}" checked> <span>${escapeHtml(item.name)}</span></label>`).join("");
  return `<section class="info-card"><h3>Connected MCP servers</h3>${mcp || `<p class="hint">No MCP servers connected.</p>`}</section>
    <form id="mcp-form" class="info-card info-form">
      <h3>Add MCP server</h3>
      <label>Name<input name="name" required></label>
      <label>URL<input name="url" type="url" placeholder="https://" required></label>
      <button type="submit">Add server</button>
      <span class="info-save-status" role="status"></span>
    </form>`;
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
  stopCaptains();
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
    infoState.shown += 4;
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
$("info-body").addEventListener("change", async (event) => {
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
