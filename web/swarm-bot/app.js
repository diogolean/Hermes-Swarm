const tools = ["web", "memory", "todo", "clarify", "file", "terminal", "vision"];
const state = { agents: [], current: "general", model: "deepseek-flash", creating: false };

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
  const raw = sessionStorage.getItem(`hsb:${state.current}`);
  return raw ? JSON.parse(raw) : [];
}

function saveHistory(items) {
  sessionStorage.setItem(`hsb:${state.current}`, JSON.stringify(items));
}

function drawAgents() {
  $("agents").innerHTML = state.agents.map((agent) => `
    <li><button class="agent ${agent.id === state.current ? "is-active" : ""} ${agent.archived ? "is-archived" : ""}" data-id="${agent.id}" type="button">
      <span class="avatar">${agent.avatar}</span>
      <span><strong>${escapeHtml(agent.name)}</strong><br><small>${escapeHtml(agent.description || "")}</small></span>
    </button></li>`).join("");
  for (const button of document.querySelectorAll(".agent")) {
    button.addEventListener("click", () => selectAgent(button.dataset.id));
  }
}

function drawTranscript() {
  const items = history();
  $("transcript").innerHTML = items.map((item) => `
    <article class="bubble ${item.role}">${item.role === "assistant" ? renderMarkdown(item.text) : escapeHtml(item.text)}</article>
  `).join("") || `<article class="bubble">This chat stays on ${escapeHtml(state.current)}. Flash is the default.</article>`;
  $("transcript").scrollTop = $("transcript").scrollHeight;
}

function fillEditor() {
  const agent = currentAgent();
  if (!agent) return;
  $("field-name").value = state.creating ? "" : agent.name;
  $("field-desc").value = state.creating ? "" : agent.description;
  $("field-soul").value = state.creating ? "" : agent.instructions;
  $("avatar").innerHTML = state.creating ? "" : agent.avatar;
  $("tools").innerHTML = tools.map((name) => {
    const checked = !state.creating && (agent.tools || []).includes(name) ? "checked" : "";
    return `<label><input type="checkbox" value="${name}" ${checked}> ${name}</label>`;
  }).join("");
  $("archive").hidden = state.creating || agent.id === "general";
}

function showModel(model) {
  state.model = model;
  $("model-line").textContent = `Active model: ${model}`;
  $("use-flash").classList.toggle("is-active", model === "deepseek-flash");
  $("use-v4").classList.toggle("is-active", model === "deepseek-v4-pro");
}

async function selectAgent(id) {
  state.current = id;
  state.creating = false;
  const agent = currentAgent();
  $("agent-name").textContent = agent ? agent.name : id;
  $("agent-desc").textContent = agent ? agent.description : "";
  drawAgents();
  fillEditor();
  drawTranscript();
  const data = await api(`/api/model?session=${encodeURIComponent(sessionKey())}`);
  showModel(data.model);
  $("sidebar").classList.remove("is-open");
}

async function setModel(model) {
  const data = await api("/api/model", { method: "POST", body: JSON.stringify({ session: sessionKey(), model }) });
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

$("composer").addEventListener("submit", async (event) => {
  event.preventDefault();
  const text = $("message").value.trim();
  if (!text) return;
  const items = history();
  items.push({ role: "user", text });
  saveHistory(items);
  $("message").value = "";
  drawTranscript();
  try {
    const data = await api("/api/chat", {
      method: "POST",
      body: JSON.stringify({ agent: state.current, message: text, session: sessionKey() }),
    });
    items.push({ role: "assistant", text: data.reply || "" });
    showModel(data.model || state.model);
  } catch (error) {
    items.push({ role: "assistant", text: error.message });
  }
  saveHistory(items);
  drawTranscript();
});

$("use-flash").addEventListener("click", () => setModel("deepseek-flash"));
$("use-v4").addEventListener("click", () => setModel("deepseek-v4-pro"));
$("new-agent").addEventListener("click", () => {
  state.creating = true;
  fillEditor();
  $("panel").classList.add("is-open");
});
$("editor").addEventListener("submit", async (event) => {
  event.preventDefault();
  const payload = {
    name: $("field-name").value,
    description: $("field-desc").value,
    instructions: $("field-soul").value,
    tools: selectedTools(),
  };
  try {
    const data = state.creating
      ? await api("/api/agents", { method: "POST", body: JSON.stringify(payload) })
      : await api(`/api/agents/${state.current}`, { method: "PATCH", body: JSON.stringify(payload) });
    const index = state.agents.findIndex((agent) => agent.id === data.agent.id);
    if (index >= 0) state.agents[index] = data.agent;
    else state.agents.push(data.agent);
    state.creating = false;
    await selectAgent(data.agent.id);
    $("form-error").textContent = "";
  } catch (error) {
    $("form-error").textContent = error.message;
  }
});
$("archive").addEventListener("click", async () => {
  const data = await api(`/api/agents/${state.current}/archive`, { method: "POST", body: "{}" });
  const index = state.agents.findIndex((agent) => agent.id === data.agent.id);
  if (index >= 0) state.agents[index] = data.agent;
  drawAgents();
  fillEditor();
});
$("regen").addEventListener("click", async () => {
  if (state.creating) return;
  const data = await api(`/api/agents/${state.current}/avatar`, { method: "POST", body: "{}" });
  const index = state.agents.findIndex((agent) => agent.id === data.agent.id);
  if (index >= 0) state.agents[index] = data.agent;
  drawAgents();
  fillEditor();
});
$("open-sidebar").addEventListener("click", () => $("sidebar").classList.add("is-open"));
$("close-sidebar").addEventListener("click", () => $("sidebar").classList.remove("is-open"));
$("open-panel").addEventListener("click", () => $("panel").classList.add("is-open"));
$("close-panel").addEventListener("click", () => $("panel").classList.remove("is-open"));

if ("serviceWorker" in navigator) navigator.serviceWorker.register("/sw.js").catch(() => {});
