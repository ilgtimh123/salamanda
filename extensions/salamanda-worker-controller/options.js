const $ = (selector) => document.querySelector(selector);
const EXTENSION_VERSION = chrome.runtime.getManifest().version;
let chatTabs = [];

const TIMEZONE_ALIASES = new Map([
  ["Asia/Saigon", "Asia/Ho_Chi_Minh"]
]);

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

function canonicalTimezone(value) {
  return TIMEZONE_ALIASES.get(value) || value;
}

function timezonesEquivalent(detected, expected) {
  return canonicalTimezone(detected) === canonicalTimezone(expected);
}

async function call(message) {
  return chrome.runtime.sendMessage(message);
}

function flash(text, type = "") {
  const node = $("#flash");
  node.className = type;
  node.textContent = text;
}

function staleRuntimeMessage() {
  return `UI extension v${EXTENSION_VERSION} đang nói chuyện với service worker cũ. Đây là runtime mismatch, không phải lỗi worker. Bấm “Khởi động lại runtime”, sau đó mở lại controller nếu trang tự đóng.`;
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
    flash(response?.detail || response?.reason || "Không đọc được trạng thái controller", "error");
    return null;
  }

  const state = response.state;
  $("#runtime-version").textContent = `Extension package: v${EXTENSION_VERSION}`;

  const tzOk = timezonesEquivalent(state.detected_timezone, state.expected_timezone);
  const aliasNote = tzOk && state.detected_timezone !== state.expected_timezone
    ? " · alias tương đương"
    : "";
  $("#timezone").innerHTML = `Timezone: <span class="mono">${esc(state.detected_timezone)}</span> · expected <span class="mono">${esc(state.expected_timezone)}</span>${aliasNote}${tzOk ? "" : " · ⚠ lệch timezone"}`;

  $("#workers").innerHTML = state.workers.map((worker) => `
    <tr data-worker="${esc(worker.worker_id)}">
      <td><strong>${esc(worker.worker_id)}</strong></td>
      <td><input class="enabled" type="checkbox" ${worker.enabled ? "checked" : ""}></td>
      <td><input class="anchor" type="time" value="${esc(worker.anchor_time)}"></td>
      <td><input class="interval" type="number" min="1" step="1" value="${esc(worker.interval_minutes)}" style="width:88px"></td>
      <td><input class="rollover" type="checkbox" ${worker.auto_rollover ? "checked" : ""}></td>
      <td>
        <select class="tab-picker" style="max-width:260px">${tabOptions(worker.tab_id)}</select>
        ${worker.conversation_url ? `<div><a href="${esc(worker.conversation_url)}" target="_blank" rel="noreferrer">mở chat đang bind</a></div>` : `<div class="muted">chưa bind</div>`}
      </td>
      <td>
        <span class="status">${esc(worker.runtime_state)}</span>
        ${worker.last_error ? `<div class="small error">${esc(worker.last_error)}</div>` : ""}
      </td>
      <td>${fmt(worker.next_run_at)}</td>
      <td>
        <div class="toolbar">
          <button data-action="save">Lưu</button>
          <button data-action="bind">Bind</button>
          <button data-action="run">Run now</button>
          <button data-action="replace">Chat mới</button>
        </div>
      </td>
    </tr>
  `).join("");
  return state;
}

async function reconcilePending({ silent = false } = {}) {
  const result = await call({ type: "SALAMANDA_RECONCILE_NOW" });
  if (!result?.ok) {
    if (result?.reason === "unknown_message") {
      flash(staleRuntimeMessage(), "error");
    } else {
      flash(result?.detail || result?.reason || "Không reconcile được trạng thái", "error");
    }
    return result;
  }

  if (!silent || result.recovered > 0) {
    if (result.probed > 0) {
      flash(`Đã probe ${result.probed} worker pending; ${result.recovered} worker đã xác nhận hoàn tất.`, "success");
    } else if (!silent) {
      flash("Không có worker SUBMITTED/RUNNING/VERIFY cần reconcile.");
    }
  }
  await render();
  return result;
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
      flash(result?.ok ? `${workerId}: đã lưu lịch.` : `${workerId}: ${result?.reason || "lỗi lưu"}`, result?.ok ? "success" : "error");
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
      flash(result?.ok ? `${workerId}: đã dispatch thủ công.` : `${workerId}: ${result?.reason || "dispatch lỗi"}`, result?.ok ? "success" : "error");
    } else if (action === "replace") {
      const result = await call({ type: "SALAMANDA_REPLACE_TAB", workerId });
      flash(result?.ok ? `${workerId}: đã tạo ChatGPT tab mới.` : `${workerId}: ${result?.reason || "không tạo được tab"}`, result?.ok ? "success" : "error");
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
    flash(result?.ok ? `Đã mở ${result.opened.length} tab worker còn thiếu.` : result?.reason || "Không mở được tab", result?.ok ? "success" : "error");
    await render();
  } finally {
    button.disabled = false;
  }
});

$("#refresh").addEventListener("click", async () => {
  const button = $("#refresh");
  button.disabled = true;
  try {
    await reconcilePending();
  } catch (error) {
    flash(String(error), "error");
  } finally {
    button.disabled = false;
  }
});

$("#reload-runtime").addEventListener("click", () => {
  flash(`Đang khởi động lại Salamanda Worker Controller v${EXTENSION_VERSION}. Các tab ChatGPT và binding trong storage được giữ nguyên.`, "success");
  setTimeout(() => chrome.runtime.reload(), 100);
});

void (async () => {
  await render();
  try {
    await reconcilePending({ silent: true });
  } catch (error) {
    flash(String(error), "error");
  }
})();
