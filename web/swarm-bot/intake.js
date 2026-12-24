/* Live intake while an agent run is open. Plain messages steer; the rest wait. */
const HerdzIntake = {
  classifyIntake(input) {
    const text = String((input && input.text) || "").trim();
    const files = (input && input.files) || [];
    const lowered = text.toLowerCase();
    const runKind = (input && input.runKind) || "chat";
    const blocked =
      files.length > 0 ||
      Boolean(input && input.swarm) ||
      Boolean(input && input.council) ||
      runKind === "swarm" ||
      runKind === "council" ||
      lowered.startsWith("/swarm") ||
      lowered.startsWith("/council");
    if (!input || !input.active) return { action: "start", tag: "" };
    if (blocked) return { action: "queue", tag: "Next turn" };
    return { action: "steer", tag: "Added to current task" };
  },

  noteSteerResult(row, response) {
    const accepted = Boolean(response && response.accepted);
    if (accepted) {
      return { ...row, intake: "steer", tag: "Added to current task", continuation: false };
    }
    return { ...row, intake: "next", tag: "Next turn", continuation: true };
  },

  continuationText(rows, pending) {
    const texts = [];
    const seen = new Set();
    const add = (value) => {
      const clean = String(value || "").trim();
      if (!clean || seen.has(clean)) return;
      seen.add(clean);
      texts.push(clean);
    };
    for (const row of rows || []) {
      if (row && row.continuation) add(row.text);
    }
    const extra = Array.isArray(pending) ? pending : pending ? [pending] : [];
    for (const item of extra) add(typeof item === "string" ? item : item && item.text);
    return texts.join("\n");
  },

  applyBurst(messages, responses) {
    const rows = [];
    for (let index = 0; index < (messages || []).length; index += 1) {
      const message = messages[index];
      const decision = HerdzIntake.classifyIntake({ ...message, active: true });
      let row = {
        text: String(message.text || ""),
        action: decision.action,
        tag: decision.tag,
        continuation: decision.action === "queue",
      };
      if (decision.action === "steer") {
        row = HerdzIntake.noteSteerResult(row, (responses || [])[index] || { accepted: true });
      }
      rows.push(row);
    }
    return { rows, continuation: HerdzIntake.continuationText(rows, []) };
  },

  ingestBurst(messages) {
    const rows = [];
    for (const message of messages || []) {
      const decision = HerdzIntake.classifyIntake({ ...message, active: true });
      rows.push({
        text: String(message.text || ""),
        action: decision.action,
        tag: decision.tag,
        continuation: decision.action === "queue",
      });
    }
    return rows;
  },

  finalRunStatus(reason, kind) {
    const text = String(reason || "").trim();
    if (
      text === "Stopped" ||
      text === "Interrupted" ||
      text.startsWith("Stopped —") ||
      text.startsWith("Failed:")
    ) {
      return text;
    }
    if (kind === "timeout") return "Stopped — no progress for 10 min";
    if (kind === "stopped") return "Stopped";
    if (kind === "interrupted") return "Interrupted";
    return `Failed: ${text || "the run failed"}`;
  },

  decorateArtifacts(html) {
    return String(html || "").replace(/\/api\/artifacts\/file\?[^\s<"']+/g, (raw) => {
      const url = raw.replace(/&amp;/g, "&");
      const name = decodeURIComponent((url.match(/[?&]name=([^&]+)/) || ["", "file"])[1]);
      const image = /\.(png|jpe?g|gif|webp)$/i.test(name);
      if (image) {
        return `<a class="artifact-shot" href="${raw}" target="_blank" rel="noopener"><img src="${raw}" alt="${name}"></a>`;
      }
      return `<a class="artifact-file" href="${raw}" download>${name}</a>`;
    });
  },

  userAlreadyShown(ordered, row) {
    const text = String((row && row.text) || "").trim();
    if (!text) return false;
    return (ordered || []).some((item) => item && item.role === "user" && String(item.text || "").trim() === text);
  },
};

if (typeof module !== "undefined" && module.exports) module.exports = HerdzIntake;
if (typeof window !== "undefined") window.HerdzIntake = HerdzIntake;
