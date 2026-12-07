const tools = ["web", "memory", "todo", "clarify", "file", "terminal", "vision"];
const state = { agents: [], current: "general", model: "deepseek-flash", creating: false, transcript: [] };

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
  `).join("") || `<article class="bubble">This chat is the Hermes session for ${escapeHtml(state.current)}. Flash is the default.</article>`;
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

function showChat() {
  $("connections").hidden = true;
  $("transcript").hidden = false;
  $("composer").hidden = false;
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

function showModel(model) {
  state.model = model;
  $("model-line").textContent = `Active model: ${model}`;
  $("use-flash").classList.toggle("is-active", model === "deepseek-flash");
  $("use-v4").classList.toggle("is-active", model === "deepseek-v4-pro");
}

async function selectAgent(id) {
  showChat();
  state.current = id;
  state.creating = false;
  const agent = currentAgent();
  $("agent-name").textContent = agent ? agent.name : id;
  $("agent-desc").textContent = agent ? agent.description : "";
  drawAgents();
  fillEditor();
  await loadTranscript();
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
  const pending = history().concat([{ role: "user", text }]);
  state.transcript = pending;
  $("message").value = "";
  drawTranscript();
  try {
    const data = await api("/api/chat", {
      method: "POST",
      body: JSON.stringify({ agent: state.current, message: text, session: sessionKey() }),
    });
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
$("open-connections").addEventListener("click", async () => {
  $("transcript").hidden = true;
  $("composer").hidden = true;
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
$("open-panel").addEventListener("click", () => $("panel").classList.add("is-open"));
$("close-panel").addEventListener("click", () => $("panel").classList.remove("is-open"));

if ("serviceWorker" in navigator) navigator.serviceWorker.register("/sw.js").catch(() => {});
