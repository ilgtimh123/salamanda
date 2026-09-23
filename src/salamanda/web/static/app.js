(() => {
  const dot = document.getElementById('live-dot');
  const liveText = document.getElementById('live-text');
  const source = new EventSource('/api/events');
  let lastTaskRefresh = 0;

  function fmt(value, suffix='%') {
    return value === null || value === undefined ? '—' : `${Number(value).toFixed(1)}${suffix}`;
  }

  source.onopen = () => { if (dot) dot.classList.remove('offline'); if (liveText) liveText.textContent = 'Live'; };
  source.onerror = () => { if (dot) dot.classList.add('offline'); if (liveText) liveText.textContent = 'Reconnecting…'; };
  source.onmessage = (event) => {
    try {
      const payload = JSON.parse(event.data);
      Object.entries(payload.counts || {}).forEach(([key, value]) => {
        document.querySelectorAll(`[data-count="${key}"]`).forEach(el => el.textContent = value);
      });
      const server = payload.server || {};
      const cpu = document.getElementById('metric-cpu'); if (cpu) cpu.textContent = fmt(server.cpu_percent);
      const ram = document.getElementById('metric-ram'); if (ram) ram.textContent = fmt(server.memory_percent);
      const disk = document.getElementById('metric-disk'); if (disk) disk.textContent = fmt(server.disk_percent);
      const load = document.getElementById('metric-load'); if (load) load.textContent = server.load_1 == null ? '—' : Number(server.load_1).toFixed(2);
      const now = Date.now();
      if (document.body.dataset.taskId && now - lastTaskRefresh > 2500) {
        lastTaskRefresh = now;
        refreshTask();
      }
    } catch (_) {}
  };

  window.refreshTask = async function refreshTask() {
    const repo = document.body.dataset.taskRepo;
    const task = document.body.dataset.taskId;
    if (!repo || !task) return;
    try {
      const [detailResp, logResp] = await Promise.all([
        fetch(`/api/tasks/${encodeURIComponent(repo)}/${encodeURIComponent(task)}`),
        fetch(`/api/tasks/${encodeURIComponent(repo)}/${encodeURIComponent(task)}/logs?tail=300`),
      ]);
      if (!detailResp.ok) return;
      const detail = await detailResp.json();
      const status = document.getElementById('task-status'); if (status) status.textContent = detail.status;
      const health = document.getElementById('task-health'); if (health) health.textContent = detail.health_status || '—';
      const progress = document.getElementById('task-progress'); if (progress) progress.textContent = detail.percent == null ? '—' : `${Number(detail.percent).toFixed(1)}%`;
      if (logResp.ok) { const log = await logResp.json(); const pre = document.getElementById('task-log'); if (pre) { pre.textContent = log.tail || 'No log output yet.'; pre.scrollTop = pre.scrollHeight; } }
    } catch (_) {}
  };
})();
