const tools = ["web", "memory", "todo", "clarify", "file", "terminal", "vision"];
const state = { agents: [], current: "general", model: "deepseek-flash", creating: false, transcript: [], catalog: { models: [], favorites: [] } };
let studyFiles = [];
const KNOWN_MODELS = {
  "deepseek-flash": "DeepSeek V4 Flash",
  "deepseek-v4-pro": "DeepSeek V4 Pro",
  "gemini-2.5-flash": "Gemini 2.5 Flash",
  "gemini-2.5-flash-lite": "Gemini 2.5 Flash-Lite",
  "gemini-3.5-flash-lite": "Gemini 3.5 Flash-Lite",
  "gemini-3.8-flash": "Gemini 3.8 Flash",
};

const $ = (id) => document.getElementById(id);

function escapeHtml(text) {
  return text.replace(/[&<>"']/g, (ch) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[ch]));
}

function renderMarkdown(text) {
  const escaped = escapeHtml(text);
  const blocks = escaped.split(/```/);
  return blocks.map((block, index) => {
    if (index % 2 === 1) return `<pre><code>${block.replace(/^\w+\n/, "")}</code></pre>`;
    return block
      .replace(/`([^`]+)`/g, "<code>$1</code>")
      .replace(/\*\*([^*]+)\*\*/g, "<strong>$1</strong>");
  }).join("");
}

async function api(path, options = {}) {
  const response = await fetch(path, {
    credentials: "same-origin",
    headers: { "Content-Type": "application/json", ...(options.headers || {}) },
    ...options,
  });
  const data = await response.json().catch(() => ({}));
  if (!response.ok) throw new Error(data.error || "request failed");
  return data;
}

function currentAgent() {
  return state.agents.find((agent) => agent.id === state.current) || state.agents[0];
}

function sessionKey() {
  return `panel:${state.current}`;
}

function history() {
  return state.transcript;
}

async function loadTranscript() {
  const data = await api(`/api/transcript?agent=${encodeURIComponent(state.current)}`);
  state.transcript = data.messages || [];
  state.hermesSession = data.session || "";
}

function seenMap() {
  return readBox("cadu-seen");
}

function orderedAgents() {
  const query = ($("agent-filter") && $("agent-filter").value || "").trim().toLowerCase();
  return [...state.agents]
    .sort((a, b) => (a.id === "general" ? -1 : b.id === "general" ? 1 : 0))
    .filter((agent) => !query || `${agent.name} ${agent.preview || ""}`.toLowerCase().includes(query));
}

function drawAgents() {
  const seen = seenMap();
  $("agents").innerHTML = orderedAgents().map((agent) => {
    const preview = agent.preview || "";
    const unread = agent.id !== state.current && Object.prototype.hasOwnProperty.call(seen, agent.id) && seen[agent.id] !== preview;
    return `
    <li class="agent-row" data-id="${agent.id}">
      <button class="agent agent-card ${agent.id === "general" ? "is-orchestrator" : ""} ${agent.id === state.current ? "is-active" : ""} ${agent.archived ? "is-archived" : ""}" data-id="${agent.id}" type="button">
        <span class="avatar">${agent.avatar}</span>
        <span class="agent-copy"><strong>${escapeHtml(agent.name)}</strong>${preview ? `<span class="preview">${escapeHtml(preview)}</span>` : ""}</span>
        ${unread ? '<span class="unread-dot" aria-label="não lida"></span>' : ""}
      </button>
      <button class="agent-more" type="button" aria-label="Painel de ${escapeHtml(agent.name)}">⋯</button>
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
      selectAgent(button.dataset.id);
    });
  }
  for (const row of document.querySelectorAll(".agent-row")) {
    const more = row.querySelector(".agent-more");
    more.addEventListener("click", (event) => {
      event.stopPropagation();
      openInfo("settings", row.dataset.id);
    });
  }
}

function bubbleHtml(item) {
  const text = item.text || "";
  const mark = text.match(/\n\n(lido por Gemini [^\n]+)\s*$/);
  const body = mark ? text.slice(0, mark.index) : text;
  const rendered = item.role === "assistant" ? renderMarkdown(body) : escapeHtml(body);
  const seal = mark ? `<p class="vision-seal">${escapeHtml(mark[1])}</p>` : "";
  return rendered + seal;
}

function drawTranscript() {
  const items = history();
  $("transcript").innerHTML = items.map((item) => `
    <article class="bubble ${item.role}">${bubbleHtml(item)}</article>
  `).join("") || `<p class="empty-chat">Sem mensagens ainda.</p>`;
  $("transcript").scrollTop = $("transcript").scrollHeight;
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
  $("model-pane").textContent = state.creating ? "" : `Modelo deste agente: ${state.model}. A escolha do topo vale só aqui.`;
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

function showChat() {
  $("connections").hidden = true;
  $("settings").hidden = true;
  $("transcript").hidden = false;
  $("composer").hidden = false;
  const reverse = $("ui-reverse");
  if (reverse) reverse.hidden = state.current !== "ui-reverse";
}

async function drawConnections() {
  const data = await api("/api/connections");
  state.connections = data;
  const rows = data.presets.map((preset) => {
    const saved = (data.connections || []).find((item) => item.id === preset.id);
    const status = preset.blocked ? "blocked" : (saved ? (saved.status === "saved" ? "saved, not started" : saved.status) : "available");
    const missing = saved && saved.missing && saved.missing.length ? `Needs ${saved.missing.join(", ")}` : "";
    const scopes = saved ? state.agents.map((agent) => {
      const checked = (saved.agents || []).includes(agent.id) ? "checked" : "";
      return `<label><input type="checkbox" data-scope="${saved.id}" value="${agent.id}" ${checked}> ${escapeHtml(agent.name)}</label>`;
    }).join("") : "";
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
    </article>`).join("");
  $("connection-list").innerHTML = rows + custom;
  $("google-client-status").textContent = data.google_client || "";
  $("telegram-secret-status").textContent = data.telegram_secrets === "configured" ? "Guardado. Clique Connect e depois digite só o código." : "";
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
          $("connection-error").textContent = "Cliente OAuth do tipo Computador. O Google abre 127.0.0.1 nesta máquina. Cole o endereço completo da barra. O código não fica guardado na página.";
          window.open(data.authorize_url, "_blank", "noopener");
          return;
        }
        if (data.authorize_url || data.connect_url) {
          window.location.href = data.authorize_url || data.connect_url;
          return;
        }
        if (data.login) {
          $("telegram-login").hidden = false;
          $("connection-error").textContent = "Envie só o código. A sessão não aparece aqui.";
          return;
        }
        $("connection-error").textContent = data.ready ? "GitHub usa o secret GITHUB_PAT." : data.bearer ? "Este servidor pede um bearer. O valor não entra no catálogo." : "Conexão sem fluxo.";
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

function labelOf(model) {
  const rows = (state.catalog.models || []).concat(state.catalog.favorites || []);
  const row = rows.find((item) => item.id === model);
  return (row && row.label) || KNOWN_MODELS[model] || model;
}

function providerOf(model) {
  const row = (state.catalog.models || []).find((item) => item.id === model);
  return row ? row.provider : "";
}

function showModel(model) {
  state.model = model;
  const label = labelOf(model);
  const pill = $("model-pill");
  if (pill) {
    pill.textContent = label;
    pill.title = `${label} (${model}). /flash = DeepSeek V4 Flash, /v4 = DeepSeek V4 Pro, /modelo <id>.`;
  }
  const box = $("favorites");
  if (!box) return;
  for (const button of box.querySelectorAll("button")) {
    button.classList.toggle("is-active", button.dataset.model === model);
    button.classList.toggle("model-v4", button.dataset.model === "deepseek-v4-pro");
  }
}

function drawModelResults(query) {
  const list = $("model-results");
  const needle = query.trim().toLowerCase();
  const rows = (state.catalog.models || []).filter((item) => {
    if (!needle) return true;
    return `${item.label} ${item.id} ${item.provider || ""}`.toLowerCase().includes(needle);
  }).slice(0, 30);
  list.innerHTML = "";
  if (!needle) {
    list.hidden = true;
    return;
  }
  for (const item of rows) {
    const entry = document.createElement("li");
    const button = document.createElement("button");
    button.type = "button";
    button.className = "model-choice";
    button.textContent = `${item.label} (${item.id})`;
    button.addEventListener("click", () => {
      $("model-query").value = "";
      list.hidden = true;
      $("model-menu").hidden = true;
      $("model-pill").setAttribute("aria-expanded", "false");
      setModel(item.id, item.provider || "");
    });
    entry.appendChild(button);
    list.appendChild(entry);
  }
  list.hidden = rows.length === 0;
}

async function loadCatalog() {
  try {
    const data = await api("/api/models");
    state.catalog = data;
    const box = $("favorites");
    box.innerHTML = "";
    for (const item of (data.favorites || []).slice(0, 6)) {
      const button = document.createElement("button");
      button.type = "button";
      button.className = "model-choice";
      button.dataset.model = item.id;
      button.textContent = item.label;
      button.addEventListener("click", () => {
        $("model-menu").hidden = true;
        $("model-pill").setAttribute("aria-expanded", "false");
        setModel(item.id, providerOf(item.id));
      });
      box.appendChild(button);
    }
    const lines = (data.providers || []).map((item) => `${item.label}: ${item.status}`);
    const status = $("provider-status");
    if (status && !status.dataset.saved) status.textContent = lines.join(" · ");
    showModel(state.model);
  } catch (error) {
    $("model-pill").title = error.message;
  }
}

async function selectAgent(id) {
  state.current = id;
  state.creating = false;
  document.body.dataset.agent = id;
  const reverse = $("ui-reverse");
  if (reverse) reverse.hidden = id !== "ui-reverse";
  showChat();
  const agent = currentAgent();
  $("agent-name").textContent = agent ? agent.name : id;
  $("agent-desc").textContent = agent ? agent.description : "";
  const seen = seenMap();
  seen[id] = agent ? agent.preview || "" : "";
  localStorage.setItem("cadu-seen", JSON.stringify(seen));
  drawAgents();
  fillEditor();
  await loadTranscript();
  drawTranscript();
  if (id === "ui-reverse") await loadStudyConfig();
  const data = await api(`/api/model?session=${encodeURIComponent(sessionKey())}`);
  showModel(data.model);
  document.body.dataset.agent = id;
  if (reverse) reverse.hidden = id !== "ui-reverse";
  $("sidebar").classList.remove("is-open");
  if (!$("info-panel").hidden) await loadInfo();
}

async function setModel(model, provider) {
  const data = await api("/api/model", {
    method: "POST",
    body: JSON.stringify({ session: sessionKey(), model, provider: provider || providerOf(model) }),
  });
  showModel(data.model);
}

function selectedTools() {
  return [...document.querySelectorAll("#tools input:checked")].map((input) => input.value);
}

async function boot() {
  const data = await api("/api/agents");
  state.agents = data.agents;
  if (!state.agents.length) return;
  await selectAgent(state.agents[0].id);
  await loadCatalog();
  const tasks = await api("/api/tasks");
  const pending = [...(tasks.approvals || []), ...(tasks.tasks || [])];
  $("tasks").innerHTML = pending.length
    ? pending.map((item) => `<li>${escapeHtml(item.title || item.name || "task")}</li>`).join("")
    : "<li>No pending approvals</li>";
  $("login").hidden = true;
  $("app").hidden = false;
}

$("login-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const form = new FormData(event.target);
  try {
    await api("/api/login", { method: "POST", body: JSON.stringify({ username: form.get("username"), password: form.get("password") }) });
    await boot();
  } catch (error) {
    $("login-error").textContent = "Sign in failed";
  }
});

const pendingFiles = [];

function fileKey(file) {
  return `${file.name}:${file.size}:${file.lastModified}`;
}

function acceptFile(file) {
  return Boolean(file && file.name && file.size);
}

function drawPending() {
  $("attach-list").innerHTML = pendingFiles
    .map((file, index) => {
      const thumb = file.type && file.type.startsWith("image/") ? `<img alt="" data-thumb="${index}">` : "";
      return `<li>${thumb}<span>${escapeHtml(file.name)}</span> <button type="button" data-remove="${index}" aria-label="Remover ${escapeHtml(file.name)}">×</button></li>`;
    })
    .join("");
  for (const image of $("attach-list").querySelectorAll("img[data-thumb]")) {
    const file = pendingFiles[Number(image.dataset.thumb)];
    if (!file) continue;
    const reader = new FileReader();
    reader.onload = () => { image.src = reader.result; };
    reader.readAsDataURL(file);
  }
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

function takePending() {
  const files = pendingFiles.splice(0, pendingFiles.length);
  drawPending();
  return files;
}

async function postChat(text, files) {
  if (!files.length) {
    return api("/api/chat", {
      method: "POST",
      body: JSON.stringify({ agent: state.current, message: text, session: sessionKey() }),
    });
  }
  const body = new FormData();
  body.append("agent", state.current);
  body.append("session", sessionKey());
  body.append("message", text);
  for (const file of files) body.append("file", file, file.name);
  const response = await fetch("/api/chat", { method: "POST", body, credentials: "same-origin" });
  const data = await response.json().catch(() => ({}));
  if (!response.ok) throw new Error(data.error || "request failed");
  return data;
}

function growMessage() {
  const box = $("message");
  box.style.height = "auto";
  const max = 22 * 10;
  const next = Math.min(box.scrollHeight, max);
  box.style.height = `${Math.max(next, 36)}px`;
  box.style.overflowY = box.scrollHeight > max ? "auto" : "hidden";
}

$("message").addEventListener("input", growMessage);
$("message").addEventListener("keydown", (event) => {
  if (event.key === "Enter" && !event.shiftKey) {
    event.preventDefault();
    $("composer").requestSubmit();
  }
});

$("composer").addEventListener("submit", async (event) => {
  event.preventDefault();
  const text = $("message").value.trim();
  const files = takePending();
  if (!text && !files.length) return;
  const shown = [text, files.length ? `Anexo: ${files.map((file) => file.name).join(", ")}` : ""].filter(Boolean).join("\n");
  const pending = history().concat([{ role: "user", text: shown }]);
  state.transcript = pending;
  $("message").value = "";
  growMessage();
  drawTranscript();
  try {
    const data = await postChat(text, files);
    showModel(data.model || state.model);
    await loadTranscript();
    const saved = history();
    const stored = saved.some((item) => item.role === "assistant" && item.text === (data.reply || ""));
    if (!stored) state.transcript = pending.concat([{ role: "assistant", text: data.reply || "" }]);
  } catch (error) {
    state.transcript = pending.concat([{ role: "assistant", text: error.message }]);
  }
  drawTranscript();
});

function studyOptions() {
  return {
    vision_model: $("ui-vision").value,
    review_model: $("ui-review").value,
    reason_model: $("ui-writer").value,
    reasoning_effort: $("ui-effort").value,
  };
}

function applyStudyConfig(config) {
  const fields = [
    ["ui-vision", "vision_model"],
    ["ui-review", "review_model"],
    ["ui-writer", "reason_model"],
    ["ui-effort", "reasoning_effort"],
  ];
  for (const [id, key] of fields) {
    const select = $(id);
    if (!select || !config[key]) continue;
    if ([...select.options].some((option) => option.value === config[key])) select.value = config[key];
  }
}

async function loadStudyConfig() {
  try {
    const data = await api("/api/ui-reverse");
    applyStudyConfig(data.config || {});
  } catch (_error) {
    return;
  }
}

async function saveStudyConfig() {
  try {
    await api("/api/ui-reverse/config", { method: "POST", body: JSON.stringify(studyOptions()) });
  } catch (_error) {
    return;
  }
}

function addStudyFiles(list) {
  const accepted = [];
  for (const file of list) {
    if (/\.(zip|png|jpe?g|webp)$/i.test(file.name)) accepted.push(file);
  }
  studyFiles = studyFiles.concat(accepted);
  $("ui-files").textContent = studyFiles.length ? studyFiles.map((file) => file.name).join(", ") : "";
}

async function startStudy(files) {
  if (!files.length) return;
  const body = new FormData();
  for (const file of files) body.append("file", file, file.name);
  const options = studyOptions();
  await saveStudyConfig();
  $("ui-reverse-status").textContent = `A ler ${files.length} imagem(ns). Descrição: ${labelOf(options.vision_model)}. Revisão: ${labelOf(options.review_model)}. Texto: ${labelOf(options.reason_model)}, raciocínio ${options.reasoning_effort}.`;
  $("ui-reverse-download").hidden = true;
  const params = new URLSearchParams(options);
  params.set("model", options.reason_model);
  const response = await fetch(`/api/ui-reverse?${params}`, { method: "POST", body, credentials: "same-origin" });
  const started = await response.json().catch(() => ({}));
  if (!response.ok && response.status !== 202) {
    $("ui-reverse-status").textContent = started.error || "falhou";
    return;
  }
  for (let attempt = 0; attempt < 120; attempt += 1) {
    await new Promise((resolve) => setTimeout(resolve, 2000));
    const status = await api("/api/ui-reverse");
    if (status.state === "ready") {
      const summary = status.summary || `Pronto. ${status.screens} telas. Texto: ${labelOf(status.reason_model)}. Visão: ${labelOf(status.vision_model)}. Revisão: ${labelOf(status.review_model)}. Raciocínio: ${status.reasoning_effort}.`;
      $("ui-reverse-status").textContent = summary;
      state.transcript = state.transcript.concat([
        { role: "user", text: "Gerar BUILD.md" },
        { role: "assistant", text: summary },
      ]);
      drawTranscript();
      studyFiles = [];
      $("ui-files").textContent = "";
      const link = $("ui-reverse-download");
      link.href = status.download;
      link.hidden = false;
      return;
    }
    if (status.state === "error") {
      $("ui-reverse-status").textContent = status.error || "falhou";
      return;
    }
  }
  $("ui-reverse-status").textContent = "Ainda gerando. Abra o agente de novo daqui a pouco e baixe o BUILD.md.";
}

$("ui-reverse").addEventListener("submit", async (event) => {
  event.preventDefault();
  const picked = studyFiles.length ? studyFiles : [...$("ui-reverse-files").files];
  await startStudy(picked);
});
$("ui-reverse-files").addEventListener("change", () => {
  addStudyFiles([...$("ui-reverse-files").files]);
  $("ui-reverse-files").value = "";
});
for (const id of ["ui-vision", "ui-review", "ui-writer", "ui-effort"]) {
  $(id).addEventListener("change", () => saveStudyConfig());
}
const zone = $("ui-drop");
zone.addEventListener("dragover", (event) => {
  event.preventDefault();
  event.stopPropagation();
  zone.classList.add("is-dropping");
});
zone.addEventListener("dragleave", () => zone.classList.remove("is-dropping"));
zone.addEventListener("drop", (event) => {
  event.preventDefault();
  event.stopPropagation();
  zone.classList.remove("is-dropping");
  addStudyFiles([...(event.dataTransfer ? event.dataTransfer.files : [])]);
});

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
    $("provider-status").textContent = data.status || "chave guardada";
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
function renderConfig(data) {
  const skills = (data.skills || []).map((item) => `<li>${escapeHtml(item.name)} <button type="button" data-skill="${escapeHtml(item.name)}" data-enabled="${item.enabled ? "0" : "1"}">${item.enabled ? "desativar" : "ativar"}</button></li>`).join("") || "<li>nenhuma skill neste perfil</li>";
  const mcp = (data.mcp || []).map((item) => `<li>${escapeHtml(item.name)} ${escapeHtml(item.url)} <button type="button" data-mcp="${escapeHtml(item.name)}">remover</button></li>`).join("") || "<li>nenhum MCP no mcp.json</li>";
  const enabled = ((data.toolsets && data.toolsets.enabled) || []).map((name) => `<li>${escapeHtml(name)} <button type="button" data-tool="${escapeHtml(name)}" data-enabled="0">desligar</button></li>`).join("");
  const disabled = ((data.toolsets && data.toolsets.disabled) || []).map((name) => `<li>${escapeHtml(name)} <button type="button" data-tool="${escapeHtml(name)}" data-enabled="1">ligar</button></li>`).join("");
  $("cfg-agent").textContent = data.agent || state.current;
  $("cfg-skills").innerHTML = skills;
  $("cfg-mcp").innerHTML = mcp;
  $("cfg-tools").innerHTML = enabled + disabled || "<li>nenhum toolset neste perfil</li>";
  $("cfg-memory").checked = Boolean(data.memory_enabled);
  $("cfg-cron").textContent = data.cron === "ligado" ? "Cron ligado neste perfil." : "Cron desligado neste perfil.";
  $("cfg-cron").dataset.enabled = data.cron === "ligado" ? "1" : "0";
}

async function openSettings() {
  document.body.dataset.agent = state.current;
  $("transcript").hidden = true;
  $("composer").hidden = true;
  $("ui-reverse").hidden = true;
  $("connections").hidden = true;
  $("settings").hidden = false;
  $("editor-drawer").hidden = true;
  $("agent-name").textContent = "Configurações";
  $("agent-desc").textContent = "Skills, MCP, modelos, toolsets, memória, cron e aprovações";
  $("sidebar").classList.remove("is-open");
  try {
    const [native, models, tasks] = await Promise.all([
      api(`/api/settings?agent=${encodeURIComponent(state.current)}`),
      api("/api/models"),
      api("/api/tasks"),
    ]);
    renderConfig(native);
    const providers = models.providers || [];
    $("cfg-models").innerHTML = providers.map((item) => `<li>${escapeHtml(item.label || item.id)}: ${escapeHtml(item.status || (item.connected ? "ligado" : "não conectado"))}</li>`).join("") || "<li>nenhum provedor</li>";
    const pending = [...(tasks.approvals || []), ...(tasks.tasks || [])];
    $("tasks").innerHTML = pending.length
      ? pending.map((item) => `<li>${escapeHtml(item.title || item.name || "task")}</li>`).join("")
      : "<li>No pending approvals</li>";
    $("cfg-error").textContent = "";
  } catch (error) {
    $("cfg-error").textContent = error.message;
  }
}

function drawSettings(data) {
  const skills = (data.skills || []).map((item) => `<li>${escapeHtml(item.name)} <button type="button" data-skill="${escapeHtml(item.name)}" data-enabled="${item.enabled ? "0" : "1"}">${item.enabled ? "desativar" : "ativar"}</button></li>`).join("") || "<li>nenhuma skill neste perfil</li>";
  const mcp = (data.mcp || []).map((item) => `<li>${escapeHtml(item.name)} ${escapeHtml(item.url)} <button type="button" data-mcp="${escapeHtml(item.name)}">remover</button></li>`).join("") || "<li>nenhum MCP no mcp.json</li>";
  const enabled = (data.toolsets && data.toolsets.enabled || []).map((name) => `<li>${escapeHtml(name)} <button type="button" data-tool="${escapeHtml(name)}" data-enabled="0">desligar</button></li>`).join("");
  const disabled = (data.toolsets && data.toolsets.disabled || []).map((name) => `<li>${escapeHtml(name)} <button type="button" data-tool="${escapeHtml(name)}" data-enabled="1">ligar</button></li>`).join("");
  $("settings-body").innerHTML = `
    <section class="connection"><h3>Skills</h3><ul>${skills}</ul></section>
    <section class="connection"><h3>MCP</h3><ul>${mcp}</ul><p class="hint">Cron: ${escapeHtml(data.cron || "")}.</p></section>`;
  $("tools").innerHTML = `<ul>${enabled}${disabled}</ul>` || "<p>nenhum toolset neste perfil</p>";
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
$("cfg-skill").addEventListener("submit", async (event) => {
  event.preventDefault();
  try {
    renderConfig(await api("/api/settings", { method: "POST", body: JSON.stringify({ agent: state.current, kind: "skill", name: $("cfg-skill-name").value.trim(), enabled: true }) }));
    event.target.reset();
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
$("settings-skill").addEventListener("submit", async (event) => {
  event.preventDefault();
  try {
    drawSettings(await api("/api/settings", { method: "POST", body: JSON.stringify({ agent: state.current, kind: "skill", name: $("settings-skill-name").value.trim(), enabled: true }) }));
    event.target.reset();
  } catch (error) {
    $("settings-error").textContent = error.message;
  }
});
$("open-connections").addEventListener("click", async () => {
  document.body.dataset.agent = "";
  $("transcript").hidden = true;
  $("composer").hidden = true;
  $("ui-reverse").hidden = true;
  $("settings").hidden = true;
  $("connections").hidden = false;
  $("agent-name").textContent = "Conexões";
  $("agent-desc").textContent = "MCP, presets, and REST tokens";
  try {
    await drawConnections();
    $("connection-error").textContent = "";
  } catch (error) {
    $("connection-error").textContent = error.message;
  }
  $("sidebar").classList.remove("is-open");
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
$("google-paste").addEventListener("submit", async (event) => {
  event.preventDefault();
  const redirect = $("google-redirect").value.trim();
  if (!redirect || !state.googleConnection) return;
  try {
    await api(`/api/connections/${state.googleConnection}/google`, { method: "POST", body: JSON.stringify({ redirect }) });
    $("google-redirect").value = "";
    $("connection-error").textContent = "Google ligado. O código não foi mostrado.";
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
    $("connection-error").textContent = "Login guardado. A sessão não foi mostrada.";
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
function applySidebar() {
  const saved = readBox(sidebarKey);
  const width = Math.min(420, Math.max(220, Number(saved.width) || 300));
  document.documentElement.style.setProperty("--sidebar-width", `${width}px`);
  $("app").classList.toggle("is-rail", Boolean(saved.rail));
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
$("model-pill").addEventListener("click", (event) => {
  event.stopPropagation();
  const menu = $("model-menu");
  menu.hidden = !menu.hidden;
  $("model-pill").setAttribute("aria-expanded", menu.hidden ? "false" : "true");
  if (!menu.hidden) $("model-query").focus();
});
document.addEventListener("click", (event) => {
  const inside = $("add-menu").contains(event.target) || event.target === $("sidebar-add") || event.target === $("sidebar-add-top") || event.target.closest("#sidebar-add, #sidebar-add-top");
  if (!inside) $("add-menu").hidden = true;
  if (!$("model-menu").contains(event.target) && event.target !== $("model-pill")) {
    $("model-menu").hidden = true;
    $("model-pill").setAttribute("aria-expanded", "false");
  }
});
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
  try {
    const response = await fetch(`/api/agents/${encodeURIComponent(agent)}/avatar-file`, { method: "POST", body, credentials: "same-origin" });
    const data = await response.json();
    if (!response.ok) throw new Error(data.error || "não deu para guardar o ícone");
    const known = state.agents.find((item) => item.id === agent);
    if (known) known.avatar = data.avatar;
    drawAgents();
    if (!$("info-panel").hidden) renderInfo();
  } catch (error) {
    $("agent-desc").textContent = error.message;
  }
});

const infoKey = "cadu-info";
const infoState = { tab: "activity", filter: "all", query: "", shown: 1, data: null };

function saveInfo() {
  const saved = readBox(infoKey);
  saved.open = !$("info-panel").hidden;
  saved.tab = infoState.tab;
  saved.width = Number(String(getComputedStyle(document.documentElement).getPropertyValue("--info-width")).replace("px", "")) || saved.width || 340;
  localStorage.setItem(infoKey, JSON.stringify(saved));
}

function applyInfo() {
  const saved = readBox(infoKey);
  const width = Math.min(520, Math.max(280, Number(saved.width) || 340));
  document.documentElement.style.setProperty("--info-width", `${width}px`);
  infoState.tab = saved.tab || "activity";
  const open = Boolean(saved.open);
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
  $("info-avatar").innerHTML = agent.avatar || "";
  $("info-name").textContent = data.name || agent.name;
  for (const tab of $("info-tabs").querySelectorAll("button")) {
    tab.classList.toggle("is-active", tab.dataset.info === infoState.tab);
  }
  const body = $("info-body");
  if (infoState.tab === "activity") body.innerHTML = activityHtml(data);
  else if (infoState.tab === "library") body.innerHTML = libraryHtml(data);
  else if (infoState.tab === "automations") body.innerHTML = jobsHtml(data);
  else if (infoState.tab === "memory") body.innerHTML = memoryHtml(data);
  else if (infoState.tab === "connections") body.innerHTML = connectionsHtml(data);
  else body.innerHTML = settingsHtml(agent);
}

function activityHtml(data) {
  const rows = (data.activity || []).filter((item) => matchesQuery(`${item.role} ${item.text}`)).slice().reverse();
  if (!rows.length) return `<p class="hint">Sem mensagens ainda.</p>`;
  return `<div class="lib-card">${rows.map((item) => `<div class="activity-row"><strong>${escapeHtml(item.role)}</strong><span>${escapeHtml(item.text)}</span></div>`).join("")}</div>`;
}

function libraryHtml(data) {
  const start = new Date();
  start.setHours(0, 0, 0, 0);
  const items = (data.library || []).filter((item) => {
    if (infoState.filter === "media" && item.kind !== "media") return false;
    if (infoState.filter === "file" && item.kind === "media") return false;
    return matchesQuery(item.name);
  });
  const groups = [
    ["Today", items.filter((item) => item.mtime * 1000 >= start.getTime())],
    ["Older", items.filter((item) => item.mtime * 1000 < start.getTime())],
  ];
  const filters = ["all", "media", "file"].map((name) => {
    const label = name === "all" ? "All" : name === "media" ? "Media" : "Files";
    return `<button type="button" data-lib="${name}" class="${infoState.filter === name ? "is-active" : ""}">${label}</button>`;
  }).join("");
  const cards = groups.filter(([, rows]) => rows.length).map(([label, rows]) => {
    const visible = rows.slice(0, infoState.shown);
    const more = rows.length > visible.length ? `<button type="button" class="show-more" data-more="1">Show more</button>` : "";
    return `<p class="lib-label">${label}</p><div class="lib-card">${visible.map((item) => `<div class="lib-row"><i class="lib-thumb ${item.kind}"></i><span>${escapeHtml(item.name)}</span></div>`).join("")}${more}</div>`;
  }).join("");
  return `<div class="lib-filters">${filters}</div>${cards || `<p class="hint">Nenhum arquivo neste perfil.</p>`}`;
}

function jobsHtml(data) {
  const jobs = (data.jobs || []).filter((job) => matchesQuery(`${job.name} ${job.prompt} ${job.schedule}`));
  const cards = jobs.map((job) => `
    <form class="job-card" data-job="${escapeHtml(job.id)}">
      <label>Nome<input name="name" value="${escapeHtml(job.name)}"></label>
      <label>Agenda<input name="schedule" value="${escapeHtml(job.schedule)}" placeholder="0 9 * * *"></label>
      <label>Prompt<textarea name="prompt" rows="3">${escapeHtml(job.prompt)}</textarea></label>
      <p class="hint">${job.enabled ? "ligada" : "pausada"}${job.last_status ? ` · ${escapeHtml(job.last_status)}` : ""}</p>
      <div class="job-actions">
        <button type="submit">Salvar</button>
        <button type="button" data-cron="pause">Pausar</button>
        <button type="button" data-cron="resume">Retomar</button>
        <button type="button" data-cron="run">Rodar agora</button>
        <button type="button" data-cron="delete">Apagar</button>
      </div>
      <label data-confirm hidden>Digite o nome para apagar<input name="confirm" autocomplete="off"></label>
    </form>`).join("");
  return `${cards || `<p class="hint">Nenhuma rotina neste perfil.</p>`}
    <form id="job-create" class="info-card">
      <label>Nova rotina<input name="name" placeholder="Nome"></label>
      <label>Cron<input name="schedule" placeholder="0 9 * * *"></label>
      <label>Prompt<textarea name="prompt" rows="3"></textarea></label>
      <button type="submit">Criar</button>
    </form>`;
}

function memoryHtml(data) {
  return `<form id="memory-form" class="info-card">
    <label>Missão e contexto<textarea name="instructions" rows="8">${escapeHtml(data.instructions || "")}</textarea></label>
    <label>Memória<textarea name="memory" rows="8">${escapeHtml(data.memory || "")}</textarea></label>
    <label class="check"><input name="enabled" type="checkbox" ${data.memory_enabled ? "checked" : ""}> Memória ligada neste perfil</label>
    <button type="submit">Salvar</button>
  </form>`;
}

function connectionsHtml(data) {
  const mcp = (data.mcp || []).filter((item) => matchesQuery(item.name)).map((item) => `
    <label class="lib-row"><input type="checkbox" data-mcp="${escapeHtml(item.name)}" checked> <span>${escapeHtml(item.name)}</span></label>`).join("");
  const enabled = new Set((data.toolsets && data.toolsets.enabled) || []);
  const disabled = (data.toolsets && data.toolsets.disabled) || [];
  const names = [...enabled, ...disabled].filter((name) => matchesQuery(name));
  const tools = names.map((name) => `
    <label class="lib-row"><input type="checkbox" data-tool="${escapeHtml(name)}" ${enabled.has(name) ? "checked" : ""}> <span>${escapeHtml(name)}</span></label>`).join("");
  return `<section class="info-card"><h3>MCP</h3>${mcp || `<p class="hint">Nenhum MCP neste perfil.</p>`}</section>
    <section class="info-card"><h3>Toolsets</h3>${tools || `<p class="hint">Nenhum toolset listado.</p>`}</section>`;
}

function settingsHtml(agent) {
  const options = Object.entries(KNOWN_MODELS).map(([id, label]) => `<option value="${id}" ${id === state.model ? "selected" : ""}>${escapeHtml(label)}</option>`).join("");
  const danger = agent.id === "general" ? "" : `
    <div class="info-danger">
      <button type="button" id="info-archive">Arquivar</button>
      <label>Digite ${escapeHtml(agent.name)} para deletar<input id="info-delete-name" autocomplete="off"></label>
      <button type="button" id="info-delete">Deletar</button>
    </div>`;
  return `<form id="info-settings" class="info-card">
    <label>Nome<input name="name" value="${escapeHtml(agent.name)}"></label>
    <label>Modelo desta conversa<select name="model">${options}</select></label>
    <button type="button" id="info-icon">Enviar ícone</button>
    <button type="submit">Salvar</button>
  </form>${danger}`;
}

async function loadInfo() {
  const agent = currentAgent();
  if (!agent) return;
  try {
    infoState.data = await api(`/api/agent-panel?agent=${encodeURIComponent(agent.id)}`);
    $("info-error").textContent = "";
    renderInfo();
  } catch (error) {
    $("info-error").textContent = error.message;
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
$("info-tabs").addEventListener("click", (event) => {
  const tab = event.target.closest("button");
  if (!tab) return;
  infoState.tab = tab.dataset.info;
  infoState.shown = 1;
  saveInfo();
  renderInfo();
});
$("info-body").addEventListener("click", async (event) => {
  try {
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
  if (event.target.id === "info-icon") {
    $("agent-icon").dataset.agent = state.current;
    $("agent-icon").click();
  }
  if (event.target.id === "info-archive") {
    await archiveAgent(state.current);
    closeInfo();
  }
  if (event.target.id === "info-delete") {
    const agent = currentAgent();
    const typed = $("info-delete-name").value.trim();
    if (!agent || typed !== agent.name) {
      $("info-error").textContent = "digite o nome do agente para deletar";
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
    if (form.id === "memory-form") {
      const agent = currentAgent();
      const data = await api(`/api/agents/${agent.id}`, {
        method: "PATCH",
        body: JSON.stringify({ name: agent.name, description: agent.description, instructions: form.instructions.value }),
      });
      const index = state.agents.findIndex((item) => item.id === agent.id);
      if (index >= 0) state.agents[index] = data.agent;
      await api("/api/settings", { method: "POST", body: JSON.stringify({ agent: agent.id, kind: "memory", enabled: form.enabled.checked }) });
      await panelAction({ kind: "memory", text: form.memory.value });
      return;
    }
    if (form.id === "info-settings") {
      const agent = currentAgent();
      const data = await api(`/api/agents/${agent.id}`, {
        method: "PATCH",
        body: JSON.stringify({ name: form.name.value.trim(), description: agent.description, instructions: agent.instructions }),
      });
      const index = state.agents.findIndex((item) => item.id === agent.id);
      if (index >= 0) state.agents[index] = data.agent;
      $("agent-name").textContent = data.agent.name;
      drawAgents();
      const model = form.model.value;
      if (model && model !== state.model) await setModel(model, providerOf(model));
      await loadInfo();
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
