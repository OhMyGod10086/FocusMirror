(() => {
  "use strict";

  const SSE_REQUIRED_KEYS = ["focus_score", "event", "remaining_sec", "mode", "ts"];
  const VALID_EVENTS = new Set(["blink", "head_down", "away", null]);
  const RING_CIRCUMFERENCE = 2 * Math.PI * 50; // 314.16

  const state = {
    sessionId: null,
    sessionActive: false,
    autoStopping: false,
    mode: "normal",
    soundEnabled: false,
    counts: { blink: 0, head_down: 0, away: 0 },
    lastContinuousEvent: null,
    lastReport: null,
    noticeTimer: null,
    eventLogItems: [],
  };

  const el = {
    streamPill: document.getElementById("streamPill"),
    ssePill: document.getElementById("ssePill"),
    videoFeed: document.getElementById("videoFeed"),
    modeNormalBtn: document.getElementById("modeNormalBtn"),
    modeReadingBtn: document.getElementById("modeReadingBtn"),
    modeChip: document.getElementById("modeChip"),
    tsChip: document.getElementById("tsChip"),
    soundToggleBtn: document.getElementById("soundToggleBtn"),
    soundStateText: document.getElementById("soundStateText"),
    noticeBar: document.getElementById("noticeBar"),
    noticeText: document.getElementById("noticeText"),
    eventBadge: document.getElementById("eventBadge"),
    sessionStatusBadge: document.getElementById("sessionStatusBadge"),
    scoreRingProgress: document.getElementById("scoreRingProgress"),
    focusScoreValue: document.getElementById("focusScoreValue"),
    remainingTimeValue: document.getElementById("remainingTimeValue"),
    durationSelect: document.getElementById("durationSelect"),
    startBtn: document.getElementById("startBtn"),
    stopBtn: document.getElementById("stopBtn"),
    calOpenBtn: document.getElementById("calOpenBtn"),
    calCloseBtn: document.getElementById("calCloseBtn"),
    thresholdEarValue: document.getElementById("thresholdEarValue"),
    calTip: document.getElementById("calTip"),
    blinkCount: document.getElementById("blinkCount"),
    headDownCount: document.getElementById("headDownCount"),
    headDownHint: document.getElementById("headDownHint"),
    awayCount: document.getElementById("awayCount"),
    historyBody: document.getElementById("historyBody"),
    refreshHistoryBtn: document.getElementById("refreshHistoryBtn"),
    eventLog: document.getElementById("eventLog"),
    clearLogBtn: document.getElementById("clearLogBtn"),
    reportModal: document.getElementById("reportModal"),
    reportTitle: document.getElementById("reportTitle"),
    reportMeta: document.getElementById("reportMeta"),
    reportSummary: document.getElementById("reportSummary"),
    reportChart: document.getElementById("reportChart"),
    reportEventsList: document.getElementById("reportEventsList"),
    closeReportBtn: document.getElementById("closeReportBtn"),
    exportReportBtn: document.getElementById("exportReportBtn"),
  };

  function formatMMSS(totalSec) {
    const sec = Math.max(0, Math.floor(Number(totalSec) || 0));
    const m = Math.floor(sec / 60);
    const s = sec % 60;
    return `${String(m).padStart(2, "0")}:${String(s).padStart(2, "0")}`;
  }

  function showNotice(text, tone = "info", durationMs = 3600) {
    if (state.noticeTimer) {
      clearTimeout(state.noticeTimer);
      state.noticeTimer = null;
    }
    el.noticeBar.className = `notice-bar is-${tone}`;
    el.noticeText.textContent = text;
    el.noticeBar.hidden = false;
    if (durationMs > 0) {
      state.noticeTimer = setTimeout(() => {
        el.noticeBar.hidden = true;
      }, durationMs);
    }
  }

  function playGentleTone(freq = 520, durationSec = 0.14) {
    if (!state.soundEnabled) return;
    try {
      const AudioCtx = window.AudioContext || window.webkitAudioContext;
      if (!AudioCtx) return;
      const ctx = new AudioCtx();
      const osc = ctx.createOscillator();
      const gain = ctx.createGain();
      osc.type = "sine";
      osc.frequency.value = freq;
      gain.gain.setValueAtTime(0.06, ctx.currentTime);
      gain.gain.exponentialRampToValueAtTime(0.001, ctx.currentTime + durationSec);
      osc.connect(gain);
      gain.connect(ctx.destination);
      osc.start();
      osc.stop(ctx.currentTime + durationSec);
    } catch (_) {
      // 忽略浏览器自动播放策略限制
    }
  }

  function setPill(node, status) {
    node.classList.remove("is-online", "is-error");
    if (status === "online") node.classList.add("is-online");
    if (status === "error") node.classList.add("is-error");
  }

  function updateScoreRing(score) {
    const safeScore = Math.max(0, Math.min(100, Number(score) || 0));
    el.focusScoreValue.textContent = String(Math.round(safeScore));
    const offset = RING_CIRCUMFERENCE * (1 - safeScore / 100);
    el.scoreRingProgress.style.strokeDashoffset = String(offset);
    if (safeScore >= 80) {
      el.scoreRingProgress.style.stroke = "#0d9488";
    } else if (safeScore >= 60) {
      el.scoreRingProgress.style.stroke = "#d97706";
    } else {
      el.scoreRingProgress.style.stroke = "#e11d48";
    }
  }

  function updateModeUI(mode) {
    state.mode = mode;
    const isReading = mode === "reading";
    el.modeNormalBtn.classList.toggle("is-active", !isReading);
    el.modeReadingBtn.classList.toggle("is-active", isReading);
    el.modeChip.textContent = isReading ? "阅读模式（低头静默）" : "常规模式";
    el.headDownHint.textContent = isReading ? "阅读模式已静默不打扰" : "常规模式下温柔提示";
  }

  function updateSessionButtons() {
    el.startBtn.disabled = state.sessionActive;
    el.stopBtn.disabled = !state.sessionActive;
    el.durationSelect.disabled = state.sessionActive;
    el.sessionStatusBadge.textContent = state.sessionActive ? "专注中" : "待机中";
    el.sessionStatusBadge.className = state.sessionActive ? "badge badge-ok" : "badge badge-neutral";
  }

  function updateCountersUI() {
    el.blinkCount.textContent = String(state.counts.blink);
    el.headDownCount.textContent = String(state.counts.head_down);
    el.awayCount.textContent = String(state.counts.away);
  }

  function validateContract(payload) {
    const keys = Object.keys(payload);
    const hasExactKeys =
      keys.length === SSE_REQUIRED_KEYS.length &&
      SSE_REQUIRED_KEYS.every((k) => Object.prototype.hasOwnProperty.call(payload, k));
    return hasExactKeys && VALID_EVENTS.has(payload.event);
  }

  function appendEventLog(payload, valid) {
    const item = document.createElement("div");
    item.className = "log-item";
    if (!valid) item.classList.add("is-invalid");
    else if (payload.event) item.classList.add("is-event");
    item.textContent = `${valid ? "[OK]" : "[格式不对]"} ${JSON.stringify(payload)}`;

    if (el.eventLog.querySelector(".empty-cell")) {
      el.eventLog.innerHTML = "";
    }
    el.eventLog.prepend(item);
    while (el.eventLog.children.length > 15) {
      el.eventLog.removeChild(el.eventLog.lastChild);
    }
  }

  function handleSSEPayload(payload) {
    const valid = validateContract(payload);
    appendEventLog(payload, valid);

    updateScoreRing(payload.focus_score);
    el.remainingTimeValue.textContent = formatMMSS(payload.remaining_sec);
    el.tsChip.textContent = (payload.ts || "").replace("T", " ").slice(11, 19) || "--:--:--";
    updateModeUI(payload.mode);

    const evt = payload.event;
    if (evt === "blink") {
      el.eventBadge.textContent = "检测到眨眼";
      el.eventBadge.className = "badge badge-ok";
      if (state.sessionActive) {
        state.counts.blink += 1;
        updateCountersUI();
      }
      if (state.sessionActive && state.counts.blink > 0 && state.counts.blink % 20 === 0) {
        showNotice("眨眼较多，可以远眺放松 20 秒哦。", "info");
      }
      state.lastContinuousEvent = null;
    } else if (evt === "head_down") {
      el.eventBadge.textContent = payload.mode === "reading" ? "低头（阅读静默）" : "检测到低头";
      el.eventBadge.className = payload.mode === "reading" ? "badge badge-neutral" : "badge badge-warn";
      if (state.lastContinuousEvent !== "head_down") {
        if (state.sessionActive) {
          state.counts.head_down += 1;
          updateCountersUI();
        }
        // 阅读模式下收到 head_down 不弹窗、不出声
        if (payload.mode !== "reading") {
          showNotice("抬头啦，稍微调整一下坐姿会更轻松。", "warn");
          playGentleTone(440, 0.16);
        }
      }
      state.lastContinuousEvent = "head_down";
    } else if (evt === "away") {
      el.eventBadge.textContent = "已离开（暂停中）";
      el.eventBadge.className = "badge badge-danger";
      if (state.lastContinuousEvent !== "away") {
        if (state.sessionActive) {
          state.counts.away += 1;
          updateCountersUI();
        }
        showNotice("检测到离座，后端已自动暂停倒计时。", "danger", 5000);
        playGentleTone(330, 0.18);
      }
      state.lastContinuousEvent = "away";
    } else {
      el.eventBadge.textContent = "状态正常";
      el.eventBadge.className = "badge badge-neutral";
      state.lastContinuousEvent = null;
    }

    // SSE 不会单独发结束消息，remaining_sec 到 0 后前端主动调 stop 并拉报告
    if (state.sessionActive && !state.autoStopping && payload.remaining_sec === 0) {
      state.autoStopping = true;
      showNotice("本轮专注倒计时结束，正在生成报告...", "info");
      stopSession().finally(() => {
        state.autoStopping = false;
      });
    }
  }

  async function apiJson(url, options = {}) {
    const resp = await fetch(url, {
      headers: { "Content-Type": "application/json" },
      ...options,
    });
    const data = await resp.json().catch(() => ({}));
    if (!resp.ok) {
      throw new Error(data.error || `请求失败 (${resp.status})`);
    }
    return data;
  }

  async function startSession() {
    const durationMin = Number(el.durationSelect.value) || 25;
    try {
      const res = await apiJson("/api/session/start", {
        method: "POST",
        body: JSON.stringify({ duration_min: durationMin }),
      });
      state.sessionId = res.session_id;
      state.sessionActive = true;
      state.counts = { blink: 0, head_down: 0, away: 0 };
      state.lastContinuousEvent = null;
      updateCountersUI();
      updateSessionButtons();
      showNotice(`专注会话 #${res.session_id} 已开始（${durationMin} 分钟）。`, "info");
      loadHistory();
    } catch (err) {
      showNotice(`开始会话失败：${err.message}`, "danger");
    }
  }

  async function stopSession() {
    try {
      const res = await apiJson("/api/session/stop", { method: "POST" });
      const sid = (res.summary && res.summary.session_id) || state.sessionId;
      state.sessionActive = false;
      updateSessionButtons();
      showNotice(`会话已结束，平均专注分 ${res.avg_score}。`, "info");
      await loadHistory();
      if (sid != null) {
        await openReport(sid);
      }
    } catch (err) {
      showNotice(`结束会话失败：${err.message}`, "danger");
    }
  }

  async function switchMode(mode) {
    try {
      const res = await apiJson("/api/mode", {
        method: "POST",
        body: JSON.stringify({ mode }),
      });
      updateModeUI(res.mode);
      showNotice(
        res.mode === "reading"
          ? "已切换为阅读模式：低头事件将保持静默。"
          : "已切换为常规模式：恢复低头温柔提示。",
        "info"
      );
    } catch (err) {
      showNotice(`切换模式失败：${err.message}`, "danger");
    }
  }

  async function calibrate(phase) {
    const label = phase === "open" ? "睁眼" : "闭眼";
    el.calOpenBtn.disabled = true;
    el.calCloseBtn.disabled = true;
    el.calTip.textContent = `正在采集${label}帧，请保持自然状态...`;
    try {
      const res = await apiJson("/api/calibrate", {
        method: "POST",
        body: JSON.stringify({ phase }),
      });
      el.thresholdEarValue.textContent = Number(res.threshold_ear).toFixed(4);
      el.calTip.textContent = `${label}校准完成，阈值已更新`;
      showNotice(`${label}校准成功，个人 EAR 阈值更新为 ${Number(res.threshold_ear).toFixed(4)}。`, "info");
    } catch (err) {
      el.calTip.textContent = `${label}校准失败`;
      showNotice(`${label}校准失败：${err.message}`, "danger");
    } finally {
      el.calOpenBtn.disabled = false;
      el.calCloseBtn.disabled = false;
    }
  }

  async function loadHistory() {
    try {
      const list = await apiJson("/api/history?limit=12");
      if (!Array.isArray(list) || list.length === 0) {
        el.historyBody.innerHTML = '<tr><td colspan="6" class="empty-cell">暂无会话记录</td></tr>';
        return;
      }
      el.historyBody.innerHTML = list
        .map((row) => {
          const id = row.id ?? row.session_id;
          const start = (row.started_at || "").replace("T", " ").slice(0, 16);
          const avg = row.avg_score == null ? "—" : Number(row.avg_score).toFixed(1);
          const ev = `${row.blink_count ?? 0} / ${row.head_down_count ?? 0} / ${row.away_count ?? 0}`;
          return `
            <tr>
              <td>#${id}</td>
              <td>${start}</td>
              <td>${row.duration_min} 分钟</td>
              <td><strong>${avg}</strong></td>
              <td>${ev}</td>
              <td><button type="button" class="btn btn-ghost" data-report-id="${id}">报告</button></td>
            </tr>
          `;
        })
        .join("");
    } catch (err) {
      el.historyBody.innerHTML = `<tr><td colspan="6" class="empty-cell">加载失败：${err.message}</td></tr>`;
    }
  }

  function drawReportChart(series) {
    const canvas = el.reportChart;
    const ctx = canvas.getContext("2d");
    const w = canvas.width;
    const h = canvas.height;
    ctx.clearRect(0, 0, w, h);

    const pad = { top: 20, right: 20, bottom: 32, left: 42 };
    const plotW = w - pad.left - pad.right;
    const plotH = h - pad.top - pad.bottom;

    // 网格与坐标轴
    ctx.strokeStyle = "#e2e8f0";
    ctx.lineWidth = 1;
    ctx.fillStyle = "#64748b";
    ctx.font = "12px -apple-system, sans-serif";
    [0, 25, 50, 75, 100].forEach((val) => {
      const y = pad.top + plotH * (1 - val / 100);
      ctx.beginPath();
      ctx.moveTo(pad.left, y);
      ctx.lineTo(w - pad.right, y);
      ctx.stroke();
      ctx.fillText(String(val), 10, y + 4);
    });

    if (!Array.isArray(series) || series.length === 0) {
      ctx.fillStyle = "#94a3b8";
      ctx.fillText("暂无趋势采样数据", w / 2 - 52, h / 2);
      return;
    }

    const maxT = Math.max(1, ...series.map((p) => Number(p.t) || 0));
    const points = series.map((p) => ({
      x: pad.left + ((Number(p.t) || 0) / maxT) * plotW,
      y: pad.top + plotH * (1 - Math.max(0, Math.min(100, Number(p.score) || 0)) / 100),
    }));

    // 渐变填充
    const grad = ctx.createLinearGradient(0, pad.top, 0, pad.top + plotH);
    grad.addColorStop(0, "rgba(13, 148, 136, 0.24)");
    grad.addColorStop(1, "rgba(13, 148, 136, 0.01)");
    ctx.beginPath();
    ctx.moveTo(points[0].x, pad.top + plotH);
    points.forEach((pt) => ctx.lineTo(pt.x, pt.y));
    ctx.lineTo(points[points.length - 1].x, pad.top + plotH);
    ctx.closePath();
    ctx.fillStyle = grad;
    ctx.fill();

    // 折线
    ctx.beginPath();
    points.forEach((pt, idx) => {
      if (idx === 0) ctx.moveTo(pt.x, pt.y);
      else ctx.lineTo(pt.x, pt.y);
    });
    ctx.strokeStyle = "#0d9488";
    ctx.lineWidth = 2.5;
    ctx.stroke();

    // 采样点（少量时显示圆点）
    if (points.length <= 40) {
      ctx.fillStyle = "#0d9488";
      points.forEach((pt) => {
        ctx.beginPath();
        ctx.arc(pt.x, pt.y, 3.2, 0, Math.PI * 2);
        ctx.fill();
      });
    }

    ctx.fillStyle = "#64748b";
    ctx.fillText("0s", pad.left, h - 10);
    ctx.fillText(`${maxT}s`, w - pad.right - 26, h - 10);
  }

  async function openReport(sessionId) {
    try {
      const report = await apiJson(`/api/report/${sessionId}`);
      state.lastReport = report;
      el.reportTitle.textContent = `专注报告 #${report.session_id}`;
      el.reportMeta.textContent = `共 ${report.score_series.length} 个趋势点，${report.events.length} 条记录事件`;

      const counts = { blink: 0, head_down: 0, away: 0 };
      report.events.forEach((ev) => {
        if (ev.type in counts) counts[ev.type] += 1;
      });
      const avg = report.avg_score == null ? "—" : Number(report.avg_score).toFixed(1);
      el.reportSummary.innerHTML = `
        <div class="summary-tile"><div class="label">平均专注分</div><div class="val">${avg}</div></div>
        <div class="summary-tile"><div class="label">眨眼</div><div class="val">${counts.blink}</div></div>
        <div class="summary-tile"><div class="label">低头</div><div class="val">${counts.head_down}</div></div>
        <div class="summary-tile"><div class="label">离座</div><div class="val">${counts.away}</div></div>
      `;

      drawReportChart(report.score_series);

      if (report.events.length === 0) {
        el.reportEventsList.innerHTML = '<span class="card-sub">本场无异常提醒事件。</span>';
      } else {
        const labelMap = { blink: "眨眼", head_down: "低头", away: "离座" };
        el.reportEventsList.innerHTML = report.events
          .slice(0, 40)
          .map((ev) => {
            const t = (ev.ts || "").replace("T", " ").slice(11, 19);
            const v = ev.value == null ? "" : ` (${ev.value})`;
            return `<span class="event-chip">${t} · ${labelMap[ev.type] || ev.type}${v}</span>`;
          })
          .join("");
      }
      el.reportModal.hidden = false;
    } catch (err) {
      showNotice(`加载报告失败：${err.message}`, "danger");
    }
  }

  function exportReportJson() {
    if (!state.lastReport) return;
    const blob = new Blob([JSON.stringify(state.lastReport, null, 2)], { type: "application/json" });
    const url = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = url;
    a.download = `focusmirror_report_${state.lastReport.session_id}.json`;
    a.click();
    URL.revokeObjectURL(url);
  }

  function connectSSE() {
    const es = new EventSource("/api/events");
    es.onopen = () => setPill(el.ssePill, "online");
    es.onerror = () => setPill(el.ssePill, "error");
    es.onmessage = (event) => {
      setPill(el.ssePill, "online");
      try {
        const payload = JSON.parse(event.data);
        handleSSEPayload(payload);
      } catch (err) {
        const bad = document.createElement("div");
        bad.className = "log-item is-invalid";
        bad.textContent = `[JSON 解析失败] ${event.data}`;
        el.eventLog.prepend(bad);
      }
    };
  }

  function bindEvents() {
    el.videoFeed.addEventListener("load", () => setPill(el.streamPill, "online"));
    el.videoFeed.addEventListener("error", () => setPill(el.streamPill, "error"));

    el.modeNormalBtn.addEventListener("click", () => switchMode("normal"));
    el.modeReadingBtn.addEventListener("click", () => switchMode("reading"));
    el.soundToggleBtn.addEventListener("click", () => {
      state.soundEnabled = !state.soundEnabled;
      el.soundStateText.textContent = state.soundEnabled ? "开" : "关";
      if (state.soundEnabled) playGentleTone(587, 0.12);
    });

    el.startBtn.addEventListener("click", startSession);
    el.stopBtn.addEventListener("click", stopSession);
    el.calOpenBtn.addEventListener("click", () => calibrate("open"));
    el.calCloseBtn.addEventListener("click", () => calibrate("close"));
    el.refreshHistoryBtn.addEventListener("click", loadHistory);
    el.clearLogBtn.addEventListener("click", () => {
      el.eventLog.innerHTML = '<div class="empty-cell">日志已清空，等待新推送...</div>';
    });

    el.historyBody.addEventListener("click", (event) => {
      const btn = event.target.closest("[data-report-id]");
      if (btn) openReport(btn.getAttribute("data-report-id"));
    });

    el.closeReportBtn.addEventListener("click", () => {
      el.reportModal.hidden = true;
    });
    el.reportModal.addEventListener("click", (event) => {
      if (event.target === el.reportModal) el.reportModal.hidden = true;
    });
    el.exportReportBtn.addEventListener("click", exportReportJson);
  }

  bindEvents();
  updateSessionButtons();
  connectSSE();
  loadHistory();
})();
