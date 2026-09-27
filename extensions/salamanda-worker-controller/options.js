const $ = (selector) => document.querySelector(selector);
let chatTabs = [];

function esc(value) {
  return String(value ?? "")
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;")
    .replaceAll("'", "&#039;");
}

function fmt(iso) {
  if (!iso) return "—";
  const date = new Date(iso);
  return Number.isNaN(date.getTime()) ? esc(iso) : date.toLocaleString();
}

async function call(message) {
  return chrome.runtime.sendMessage(message);
}

function flash(text, type = "") {
  const node = $("#flash");
  node.className = type;
  node.textContent = text;
}

async function loadChatTabs() {
  const all = await chrome.tabs.query({});
  chatTabs = all.filter((tab) =>
    (tab.url || "").startsWith("https://chatgpt.com/") ||
    (tab.url || "").startsWith("https://chat.openai.com/")
  );
}

function tabOptions(boundTabId) {
  const options = ['<option value="">— chọn ChatGPT tab —</option>'];
  for (const tab of chatTabs) {
    const selected = tab.id === boundTabId ? " selected" : "";
    const label = `${tab.id} · ${tab.title || tab.url || "ChatGPT"}`;
    options.push(`<option value="${tab.id}"${selected}>${esc(label)}</option>`);
  }
  return options.join("");
}

async function render() {
  await loadChatTabs();
  const response = await call({ type: "SALAMANDA_GET_CONTROLLER_STATE" });
  if (!response?.ok) {
    flash(response?.detail || response?.reason || "Không đọc được trạng thái guard controller", "error");
    return;
  }

  const state = response.state;
  const tzOk = state.detected_timezone === state.expected_timezone;
  $("#timezone").innerHTML = `Timezone: <span class="mono">${esc(state.detected_timezone)}</span> · expected <span class="mono">${esc(state.expected_timezone)}</span>${tzOk ? "" : " · ⚠ lệch timezone"}`;

  $("#workers").innerHTML = state.workers.map((guard) => `
    <tr data-worker="${esc(guard.worker_id)}">
      <td>
        <strong>${esc(guard.worker_id)}</strong>
        <div class="small">→ ${esc(guard.factory_worker_id)} · ${esc(guard.guard_role)}</div>
      </td>
      <td><input class="enabled" type="checkbox" ${guard.enabled ? "checked" : ""}></td>
      <td><input class="anchor" type="time" value="${esc(guard.anchor_time)}"></td>
      <td><input class="interval" type="number" min="1" step="1" value="${esc(guard.interval_minutes)}" style="width:88px"></td>
      <td><input class="rollover" type="checkbox" ${guard.auto_rollover ? "checked" : ""}></td>
      <td>
        <select class="tab-picker" style="max-width:260px">${tabOptions(guard.tab_id)}</select>
        ${guard.conversation_url ? `<div><a href="${esc(guard.conversation_url)}" target="_blank" rel="noreferrer">mở guard chat đang bind</a></div>` : `<div class="muted">chưa bind</div>`}
      </td>
      <td>
        <span class="status">${esc(guard.runtime_state)}</span>
        ${guard.last_error ? `<div class="small error">${esc(guard.last_error)}</div>` : ""}
      </td>
      <td>${fmt(guard.next_run_at)}</td>
      <td>
        <div class="toolbar">
          <button data-action="save">Lưu</button>
          <button data-action="bind">Bind</button>
          <button data-action="run">Wake now</button>
          <button data-action="replace">Chat mới</button>
        </div>
      </td>
    </tr>
  `).join("");
}

$("#workers").addEventListener("click", async (event) => {
  const button = event.target.closest("button[data-action]");
  if (!button) return;
  const row = button.closest("tr[data-worker]");
  const workerId = row.dataset.worker;
  const action = button.dataset.action;
  button.disabled = true;
  try {
    if (action === "save") {
      const patch = {
        enabled: row.querySelector(".enabled").checked,
        anchor_time: row.querySelector(".anchor").value,
        interval_minutes: Number(row.querySelector(".interval").value),
        auto_rollover: row.querySelector(".rollover").checked
      };
      const result = await call({ type: "SALAMANDA_UPDATE_WORKER", workerId, patch });
      flash(result?.ok ? `${workerId}: đã lưu lịch guard.` : `${workerId}: ${result?.reason || "lỗi lưu"}`, result?.ok ? "success" : "error");
    } else if (action === "bind") {
      const tabId = Number(row.querySelector(".tab-picker").value);
      if (!Number.isInteger(tabId) || tabId <= 0) {
        flash(`${workerId}: hãy chọn một ChatGPT tab.`, "error");
      } else {
        const result = await call({ type: "SALAMANDA_BIND_TAB", workerId, tabId });
        flash(result?.ok ? `${workerId}: bind tab ${tabId} thành công.` : `${workerId}: ${result?.reason || "bind lỗi"}`, result?.ok ? "success" : "error");
      }
    } else if (action === "run") {
      const result = await call({ type: "SALAMANDA_RUN_NOW", workerId });
      flash(result?.ok ? `${workerId}: đã gửi wake trigger.` : `${workerId}: ${result?.reason || "wake lỗi"}`, result?.ok ? "success" : "error");
    } else if (action === "replace") {
      const result = await call({ type: "SALAMANDA_REPLACE_TAB", workerId });
      flash(result?.ok ? `${workerId}: đã tạo guard chat mới.` : `${workerId}: ${result?.reason || "không tạo được tab"}`, result?.ok ? "success" : "error");
    }
    await render();
  } catch (error) {
    flash(String(error), "error");
  } finally {
    button.disabled = false;
  }
});

$("#open-all").addEventListener("click", async () => {
  const button = $("#open-all");
  button.disabled = true;
  try {
    const result = await call({ type: "SALAMANDA_OPEN_ALL_UNBOUND" });
    flash(result?.ok ? `Đã mở ${result.opened.length} guard tab còn thiếu.` : result?.reason || "Không mở được tab", result?.ok ? "success" : "error");
    await render();
  } finally {
    button.disabled = false;
  }
});

$("#refresh").addEventListener("click", () => void render());
void render();
