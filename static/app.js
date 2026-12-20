/* FocusMirror C 线。原生浏览器代码，无构建步骤，无外部资源请求。 */
(() => {
  "use strict";

  const $ = (id) => document.getElementById(id);
  const params = new URLSearchParams(location.search);
  // 真实模式仅显式启用。网络失败时绝不自动切换成模拟数据。
  const live = params.get("mode") === "live";
  const DEMO_KEY = "focusmirror.demo.v1";
  const LIVE_KEY = "focusmirror.live-session.v1";
  const knownEvents = new Set([null, "blink", "head_down", "away"]);
  const eventNames = { blink: "眨眼", head_down: "低头", away: "离座" };
  const state = {
    active: false, busy: false, stopping: false, sessionId: null,
    duration: 25, remaining: 1500, reading: false, away: false,
    counts: { blink: 0, head_down: 0, away: 0 }, score: null,
    series: [], events: [], history: [], report: null,
    startedAt: null, lastTick: 0, lastBlink: 0, lastReminder: 0,
    sequence: 0, calibrationPhase: "open", calibrationBusy: false,
    threshold: null, calibrated: false, connected: !live,
    source: null, openBaseline: false, audio: null, autoStopAttempted: false, recovered: false,
  };
  let toastTimeout;
  let overlayTimeout;
  let demoStore;

  function toast(message) {
    $("toast").textContent = message;
    $("toast").hidden = false;
    clearTimeout(toastTimeout);
    toastTimeout = setTimeout(() => { $("toast").hidden = true; }, 5000);
  }

  function readStorage(key) {
    try { return JSON.parse(localStorage.getItem(key)); }
    catch { return null; }
  }

  function writeStorage(key, value) {
    try { localStorage.setItem(key, JSON.stringify(value)); }
    catch { toast("浏览器未允许本地存储，本次仍可演示，但刷新后记录可能丢失。"); }
  }

  function finite(value) { return typeof value === "number" && Number.isFinite(value); }
  function scoreText(value) { return finite(value) ? String(Math.round(value * 10) / 10) : "—"; }
  function validScore(value) { return finite(value) && value >= 0 && value <= 100; }
  function timeText(seconds) {
    const safe = Math.max(0, Math.ceil(seconds));
    return `${String(Math.floor(safe / 60)).padStart(2, "0")}:${String(safe % 60).padStart(2, "0")}`;
  }
  function dateText(value) {
    const date = new Date(value);
    return Number.isNaN(date.getTime()) ? "时间未提供" : date.toLocaleString("zh-CN", {
      month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit", hour12: false,
    });
  }
  function isoNow() { return new Date().toISOString(); }
  function mean(values) { return values.length ? values.reduce((a, b) => a + b, 0) / values.length : null; }
  function setConnection(ok, message) {
    state.connected = ok;
    $("connection-status").classList.toggle("offline", !ok);
    $("connection-status").replaceChildren(Object.assign(document.createElement("i")), document.createTextNode(message));
    if (live && state.active) {
      $("timer-caption").textContent = ok ? (state.away ? "离座暂停，等你回来" : "跟随后端时间同步") : "连接中断，时间等待后端同步";
    }
  }

  async function api(path, body, method = body === undefined ? "GET" : "POST") {
    if (!["http:", "https:"].includes(location.protocol)) {
      throw new Error("真实模式需要通过 Flask 地址打开。当前是本地文件，请先使用演示模式。");
    }
    const controller = new AbortController();
    const timeout = setTimeout(() => controller.abort(), path === "/api/calibrate" ? 30000 : 12000);
    try {
      const response = await fetch(path, {
        method, signal: controller.signal,
        headers: body === undefined ? { Accept: "application/json" } : { Accept: "application/json", "Content-Type": "application/json" },
        body: body === undefined ? undefined : JSON.stringify(body),
      });
      let data;
      try { data = await response.json(); }
      catch { throw new Error(`接口 ${path} 未返回 JSON，请确认访问的是 Flask 服务。`); }
      if (!response.ok) {
        const detail = typeof data?.error === "string" ? data.error : typeof data?.message === "string" ? data.message : `请求失败（${response.status}）`;
        throw new Error(detail);
      }
      return data;
    } catch (error) {
      if (error.name === "AbortError") throw new Error("后端响应超时，请检查服务状态后再试。操作是否成功请以后端记录为准。");
      if (error instanceof TypeError) throw new Error("无法连接后端，请确认 Flask 已启动，且网页与接口使用同一地址。");
      throw error;
    } finally { clearTimeout(timeout); }
  }

  function seedDemo() {
    const reports = {};
    const sessions = [];
    [78, 86, 81, 89, 84, 92, 87].forEach((average, index) => {
      const started = new Date();
      started.setDate(started.getDate() - (7 - index));
      started.setHours(9 + index % 3, 20, 0, 0);
      const id = index + 1;
      const duration = index % 2 ? 45 : 25;
      const series = Array.from({ length: 25 }, (_, i) => ({ t: i * duration * 60 / 24, score: Math.max(0, Math.min(100, average + Math.sin(i * 1.4) * 6)) }));
      const events = Array.from({ length: 14 + index * 2 }, (_, i) => ({ type: "blink", ts: new Date(+started + i * 35000).toISOString(), value: 0.18 }));
      events.push({ type: "head_down", ts: new Date(+started + 120000).toISOString(), value: 25 });
      const measuredAverage = Math.round(mean(series.map((p) => p.score)) * 10) / 10;
      sessions.push({ id, started_at: started.toISOString(), ended_at: new Date(+started + duration * 60000).toISOString(), duration_min: duration, avg_score: measuredAverage });
      reports[id] = { session_id: id, avg_score: measuredAverage, score_series: series, events };
    });
    return { version: 1, nextId: 8, sessions, reports };
  }

  function initDemo() {
    const saved = readStorage(DEMO_KEY);
    demoStore = saved?.version === 1 && Array.isArray(saved.sessions) && saved.reports && Number.isInteger(saved.nextId) ? saved : seedDemo();
    // 示例记录只写入 demo 专用命名空间，永不发送到后端。
    writeStorage(DEMO_KEY, demoStore);
  }

  function updateTimer() {
    $("timer").textContent = timeText(state.remaining);
    const progress = state.duration > 0 ? Math.max(0, Math.min(1, state.remaining / (state.duration * 60))) : 0;
    $("ring-progress").style.strokeDashoffset = String(779.115 * (1 - progress));
  }

  function updateScore(value) {
    state.score = value;
    $("focus-score").textContent = scoreText(value);
    $("score-bar").style.width = `${validScore(value) ? value : 0}%`;
    $("focus-label").textContent = value === null ? "等待数据" : value >= 80 ? "状态不错" : value >= 60 ? "慢慢找回节奏" : "可以休息一下";
  }

  function updateCounts() {
    $("blink-count").textContent = state.counts.blink;
    $("head-count").textContent = state.counts.head_down;
    $("away-count").textContent = state.counts.away;
  }

  function setControls() {
    $("start-session").hidden = state.active;
    $("stop-session").hidden = !state.active;
    $("start-session").disabled = state.busy || state.active;
    $("stop-session").disabled = state.busy || state.stopping;
    $("custom-minutes").disabled = state.active || state.busy;
    document.querySelectorAll("[data-minutes]").forEach((button) => { button.disabled = state.active || state.busy; });
    document.querySelectorAll("[data-event], #demo-finish").forEach((button) => { button.disabled = !state.active || state.busy; });
    $("open-calibration").disabled = state.active || state.busy;
    $("reset-local-session").hidden = !state.recovered;
    $("session-status").textContent = state.active ? (state.away ? "离座暂停" : "专注进行中") : "准备就绪";
  }

  function setDuration(minutes, custom = false) {
    if (state.active) return;
    state.duration = minutes;
    state.remaining = minutes * 60;
    document.querySelectorAll("[data-minutes]").forEach((button) => {
      const selected = !custom && Number(button.dataset.minutes) === minutes;
      button.classList.toggle("selected", selected);
      button.setAttribute("aria-pressed", String(selected));
    });
    if (!custom) $("custom-minutes").value = "";
    updateTimer();
  }

  function unlockAudio() {
    if (!$("sound-enabled").checked) return;
    try {
      const AudioContext = window.AudioContext || window.webkitAudioContext;
      if (!AudioContext) return;
      if (!state.audio) state.audio = new AudioContext();
      if (state.audio.state === "suspended") void state.audio.resume().catch(() => {});
    } catch { /* 音频不可用时保留视觉提示。 */ }
  }

  function playSound() {
    if (!$("sound-enabled").checked || !state.audio || state.audio.state !== "running") return;
    try {
      const now = state.audio.currentTime;
      const oscillator = state.audio.createOscillator();
      const gain = state.audio.createGain();
      oscillator.type = "sine";
      oscillator.frequency.setValueAtTime(660, now);
      oscillator.frequency.exponentialRampToValueAtTime(520, now + 0.16);
      gain.gain.setValueAtTime(0, now);
      gain.gain.linearRampToValueAtTime(0.055, now + 0.025);
      gain.gain.exponentialRampToValueAtTime(0.001, now + 0.32);
      oscillator.connect(gain);
      gain.connect(state.audio.destination);
      oscillator.start(now);
      oscillator.stop(now + 0.35);
      oscillator.onended = () => { oscillator.disconnect(); gain.disconnect(); };
    } catch { /* 播放失败不影响会话。 */ }
  }

  function remind(type, message) {
    if (type === "head_down" && state.reading) return;
    $("gentle-message").textContent = message;
    $("state-overlay").textContent = message;
    $("state-overlay").hidden = false;
    clearTimeout(overlayTimeout);
    overlayTimeout = setTimeout(() => { $("state-overlay").hidden = true; }, 4500);
    const now = performance.now();
    // 视觉反馈即时更新，声音共用 8 秒冷却，避免重复打扰。
    if (now - state.lastReminder >= 8000) { playSound(); state.lastReminder = now; }
  }

  function applyStatus(sample) {
    if (!state.active || state.stopping) return;
    if (!sample || !validScore(sample.focus_score) || !finite(sample.remaining_sec) || sample.remaining_sec < 0 || !knownEvents.has(sample.event) || !["reading", "normal"].includes(sample.mode) || typeof sample.ts !== "string" || Number.isNaN(Date.parse(sample.ts))) {
      toast("收到不符合约定的状态数据，已忽略。请检查后端 SSE 字段。");
      return;
    }
    state.reading = sample.mode === "reading";
    $("reading-mode").checked = state.reading;
    state.remaining = sample.remaining_sec;
    updateScore(sample.focus_score);
    updateTimer();
    state.sequence += 1;
    // 最多保留最近 1 小时逐秒前端图表样本。正式报告仍读取后端完整数据。
    const elapsed = Math.max(0, state.duration * 60 - state.remaining);
    state.series.push({ t: Math.round(elapsed), score: sample.focus_score });
    if (state.series.length > 3600) state.series.shift();
    // 当前契约将 away 作为持续离座状态。任何其他合法状态视为回座。
    const wasAway = state.away;
    state.away = sample.event === "away";
    if (sample.event && !(sample.event === "head_down" && state.reading)) {
      // 眨眼、低头每条视作事件，持续 away 只统计一次。
      if (sample.event !== "away" || !wasAway) {
        state.counts[sample.event] += 1;
        state.events.push({ type: sample.event, ts: sample.ts, value: null });
      }
      if (sample.event === "blink") state.lastBlink = performance.now();
      if (sample.event === "head_down") remind("head_down", "轻轻抬头，放松一下颈肩。看纸书时可以开启阅读模式。");
      if (sample.event === "away" && !wasAway) remind("away", "你暂时离开了，计时已暂停，等你回来。");
    }
    if (wasAway && !state.away) {
      $("gentle-message").textContent = "欢迎回来，继续自己的节奏。";
      $("state-overlay").hidden = true;
      state.lastBlink = performance.now();
    }
    $("timer-caption").textContent = state.away ? "离座暂停，等你回来" : live ? "跟随后端时间同步" : "把注意力，慢慢收回来";
    if (!state.away && performance.now() - state.lastBlink > 60000) {
      remind("blink", "有一会儿没检测到眨眼了，可以眨眨眼，放松一下。");
      state.lastBlink = performance.now();
    }
    updateCounts();
    setControls();
    if (state.remaining <= 0 && !state.autoStopAttempted) {
      state.autoStopAttempted = true;
      void stopSession(true);
    }
  }

  function demoSample(event = null) {
    // 波动只用于 UI 演示，不模拟任何真实识别算法。
    const score = state.away || event === "away" ? 63 : Math.round(88 + Math.sin(state.sequence * 0.48) * 5);
    return { focus_score: score, event, remaining_sec: Math.max(0, state.remaining), mode: state.reading ? "reading" : "normal", ts: isoNow() };
  }

  async function startSession() {
    if (state.busy || state.active) return;
    const raw = $("custom-minutes").value.trim();
    const minutes = raw ? Number(raw) : state.duration;
    if ($("custom-minutes").validity.badInput || !Number.isInteger(minutes) || minutes < 1 || minutes > 180) {
      toast("请输入 1 到 180 之间的整数分钟数。");
      $("custom-minutes").focus();
      return;
    }
    unlockAudio();
    state.busy = true;
    setControls();
    try {
      if (live && !state.connected) throw new Error("实时事件流尚未连接，请等连接恢复后再开始。");
      const result = live ? await api("/api/session/start", { duration_min: minutes }) : { session_id: demoStore.nextId++, started_at: isoNow() };
      if (!Number.isInteger(result?.session_id) || result.session_id < 1 || typeof result.started_at !== "string" || Number.isNaN(Date.parse(result.started_at))) throw new Error("开始接口缺少有效 session_id 或 started_at，请先检查后端会话是否已建立。");
      state.duration = minutes;
      state.remaining = minutes * 60;
      state.sessionId = result.session_id;
      state.startedAt = result.started_at;
      state.active = true;
      state.away = false;
      state.series = [];
      state.events = [];
      state.sequence = 0;
      state.autoStopAttempted = false;
      state.counts = { blink: 0, head_down: 0, away: 0 };
      state.lastTick = performance.now();
      state.lastBlink = state.lastTick;
      state.lastReminder = -Infinity;
      $("timer-caption").textContent = live ? "等待后端推送状态" : "把注意力，慢慢收回来";
      $("gentle-message").textContent = state.reading ? "阅读模式已开启，安心翻开书页吧。" : "专注已开始，愿这一段时间属于你。";
      $("state-overlay").hidden = true;
      updateScore(null);
      updateTimer();
      updateCounts();
      if (live) writeStorage(LIVE_KEY, { sessionId: state.sessionId, startedAt: state.startedAt, duration: minutes });
      else applyStatus(demoSample());
      toast(live ? "专注已开始，等待真实检测数据。" : "演示专注已开始，所有评分与事件均为模拟。");
    } catch (error) { toast(error.message); }
    finally { state.busy = false; setControls(); }
  }

  async function stopSession(automatic = false) {
    if (!state.active || state.stopping || state.busy) return;
    state.stopping = true;
    setControls();
    const id = state.sessionId;
    try {
      const ended = live ? await api("/api/session/stop", undefined, "POST") : { ended_at: isoNow(), avg_score: mean(state.series.map((point) => point.score)) };
      if (!ended || typeof ended.ended_at !== "string" || Number.isNaN(Date.parse(ended.ended_at))) throw new Error("结束接口未返回有效 ended_at，暂时保留当前会话，请向后端确认。");
      if (!live) {
        const avg = finite(ended.avg_score) ? Math.round(ended.avg_score * 10) / 10 : null;
        demoStore.sessions.push({ id, started_at: state.startedAt, ended_at: ended.ended_at, duration_min: state.duration, avg_score: avg });
        demoStore.reports[id] = { session_id: id, avg_score: avg, score_series: [...state.series], events: [...state.events] };
        // 只保留最近 40 次模拟记录，控制浏览器存储体积。
        while (demoStore.sessions.length > 40) {
          const oldest = demoStore.sessions.shift();
          delete demoStore.reports[oldest.id];
        }
        writeStorage(DEMO_KEY, demoStore);
      } else {
        clearLiveRecovery();
      }
      state.active = false;
      state.away = false;
      state.remaining = 0;
      updateTimer();
      $("timer-caption").textContent = "辛苦了，给自己一点休息";
      $("gentle-message").textContent = "这一段投入已经记录，下一段按自己的节奏来。";
      $("state-overlay").hidden = true;
      if (automatic) { playSound(); toast("这一段专注结束了，休息一下吧。"); }
      await loadHistory();
      await showReport(id);
    } catch (error) {
      toast(error.message);
      // 自动结束失败时保留结束按钮，由用户重试，避免每秒重复发请求。
      if (automatic) $("timer-caption").textContent = "自动结束未确认，请手动重试结束";
    } finally { state.stopping = false; setControls(); }
  }

  function connectVideo() {
    if (!live || !["http:", "https:"].includes(location.protocol)) return;
    $("camera-placeholder").hidden = true;
    $("camera-error").hidden = true;
    $("camera-stream").hidden = false;
    $("camera-stream").src = `/api/stream?retry=${Date.now()}`;
  }

  function connectEvents() {
    if (!live) return;
    state.source?.close();
    if (!["http:", "https:"].includes(location.protocol)) {
      setConnection(false, "需要 Flask 地址");
      $("camera-placeholder").hidden = true;
      $("camera-error").hidden = false;
      toast("当前为本地文件，请切换演示模式。真实模式需通过 Flask 地址打开。");
      return;
    }
    setConnection(false, "正在连接后端");
    const source = new EventSource("/api/events");
    state.source = source;
    source.onopen = () => setConnection(true, "实时事件已连接");
    source.onerror = () => setConnection(false, "连接中断 · 自动重连");
    source.onmessage = (event) => {
      try {
        const sample = JSON.parse(event.data);
        // 未开始时也同步后端当前阅读模式，不累计会话数据。
        if (!state.active && ["normal", "reading"].includes(sample?.mode)) {
          state.reading = sample.mode === "reading";
          $("reading-mode").checked = state.reading;
        }
        applyStatus(sample);
      } catch { toast("实时状态不是有效 JSON，已忽略该消息。"); }
    };
    connectVideo();
  }

  async function toggleReading() {
    const desired = $("reading-mode").checked;
    if (!live) { state.reading = desired; }
    else {
      $("reading-mode").disabled = true;
      try {
        const result = await api("/api/mode", { mode: desired ? "reading" : "normal" });
        if (result?.ok !== true || !["normal", "reading"].includes(result.mode)) throw new Error("模式接口返回不完整，未确认切换。");
        state.reading = result.mode === "reading";
      } catch (error) { toast(error.message); }
      finally { $("reading-mode").disabled = false; }
    }
    $("reading-mode").checked = state.reading;
    if (state.reading) {
      $("state-overlay").hidden = true;
      $("gentle-message").textContent = "阅读模式已开启，低头提醒保持静默。";
    } else $("gentle-message").textContent = "普通模式已开启，低头时会温柔提醒。";
  }

  function openCalibration() {
    if (state.active || state.busy) { toast("请先结束本次专注，再进行个人校准。"); return; }
    state.calibrationPhase = "open";
    state.openBaseline = false;
    $("calibration-next").disabled = false;
    $("calibration-next").textContent = "开始睁眼采样";
    $("calibration-description").textContent = "先保持自然睁眼，面对摄像头。点击按钮后，后端将采集 30 帧。";
    $("calibration-feedback").textContent = live ? "请确保后端摄像头已就绪。" : "演示模式仅模拟校准流程，不测量真实阈值。";
    $("phase-open").classList.add("active");
    $("phase-close").classList.remove("active");
    $("calibration-dialog").showModal();
  }

  async function calibrate() {
    if (state.calibrationBusy) return;
    if (state.calibrationPhase === "done") { $("calibration-dialog").close(); return; }
    state.calibrationBusy = true;
    $("calibration-next").disabled = true;
    document.querySelector('[data-close="calibration-dialog"]').disabled = true;
    $("calibration-feedback").textContent = live ? "正在等待后端采样，请保持当前姿态……" : "正在模拟采样……";
    try {
      const phase = state.calibrationPhase;
      const result = live ? await api("/api/calibrate", { phase }) : await new Promise((resolve) => setTimeout(() => resolve({ threshold_ear: 0.23 }), 650));
      // open 阶段允许后端尚未生成最终阈值，close 阶段必须返回数值。
      if (phase === "close" && (!finite(result?.threshold_ear) || result.threshold_ear <= 0)) throw new Error("后端未返回有效校准阈值，请重新尝试闭眼采样。");
      if (phase === "open") {
        state.openBaseline = true;
        state.calibrationPhase = "close";
        $("phase-open").classList.remove("active");
        $("phase-close").classList.add("active");
        $("calibration-description").textContent = "接下来轻轻闭眼，保持面部朝向摄像头。点击按钮后，后端将采集 30 帧。";
        $("calibration-feedback").textContent = "睁眼采样已完成，现在可以进行闭眼采样。";
        $("calibration-next").textContent = "开始闭眼采样";
      } else {
        state.threshold = result.threshold_ear;
        state.calibrated = true;
        state.calibrationPhase = "done";
        $("calibration-description").textContent = "校准完成，接下来可以开始专注了。";
        $("calibration-feedback").textContent = `${live ? "个人 EAR 阈值" : "模拟 EAR 阈值"} ${state.threshold.toFixed(3)}${live ? "" : "，仅演示流程"}`;
        $("calibration-next").textContent = "完成，开始准备";
        $("calibration-status").textContent = live ? "本次个人校准已完成" : "演示校准已完成";
        $("calibration-dot").classList.add("done");
      }
    } catch (error) { $("calibration-feedback").textContent = error.message; }
    finally {
      state.calibrationBusy = false;
      $("calibration-next").disabled = false;
      document.querySelector('[data-close="calibration-dialog"]').disabled = false;
    }
  }

  function normalizeSession(item) {
    if (!item || typeof item !== "object") return null;
    const id = item.id ?? item.session_id;
    if (!Number.isInteger(id) || id < 1) return null;
    return { id, started_at: item.started_at, ended_at: item.ended_at,
      duration_min: finite(item.duration_min) && item.duration_min > 0 ? item.duration_min : null,
      avg_score: validScore(item.avg_score) ? item.avg_score : null };
  }

  async function loadHistory() {
    $("history-error").hidden = true;
    $("refresh-history").disabled = true;
    try {
      const data = live ? await api("/api/history") : demoStore.sessions;
      if (!Array.isArray(data)) throw new Error("历史接口应返回会话摘要数组，请与 B 线对齐。");
      state.history = data.map(normalizeSession).filter(Boolean).sort((a, b) => (Date.parse(b.started_at) || 0) - (Date.parse(a.started_at) || 0));
      const recoveredSession = state.recovered && state.history.find((item) => item.id === state.sessionId);
      if (recoveredSession?.ended_at) resetRecoveredSession("上次会话已结束，已同步本地状态。");
      renderHistory();
    } catch (error) {
      $("history-error").hidden = false;
      $("history-error").textContent = error.message;
      if (!state.history.length) renderHistory();
    } finally { $("refresh-history").disabled = false; }
  }

  function clearLiveRecovery() {
    try { localStorage.removeItem(LIVE_KEY); } catch { /* 不阻塞结束。 */ }
    state.recovered = false;
  }

  function resetRecoveredSession(message) {
    clearLiveRecovery();
    state.active = false;
    state.away = false;
    state.sessionId = null;
    state.startedAt = null;
    state.remaining = state.duration * 60;
    state.autoStopAttempted = false;
    $("timer-caption").textContent = "准备好，就开始吧";
    $("state-overlay").hidden = true;
    updateTimer();
    setControls();
    toast(message);
  }

  function appendCell(row, value) { const cell = row.insertCell(); cell.textContent = value; return cell; }

  function renderHistory() {
    $("history-source").textContent = live ? "真实模式 · 仅显示后端返回的历史记录" : "演示模式 · 包含 7 次示例会话及本浏览器内完成的模拟会话，与真实记录独立存储";
    $("history-total").textContent = state.history.length;
    $("history-average").textContent = scoreText(mean(state.history.map((item) => item.avg_score).filter(finite)));
    const durations = state.history.map((item) => item.duration_min).filter(finite);
    $("history-minutes").textContent = durations.length ? durations.reduce((a, b) => a + b, 0) : "—";
    $("history-rows").replaceChildren();
    state.history.forEach((item) => {
      const row = $("history-rows").insertRow();
      appendCell(row, dateText(item.started_at));
      appendCell(row, item.duration_min === null ? "未提供" : `${item.duration_min} 分钟`);
      appendCell(row, scoreText(item.avg_score));
      appendCell(row, item.ended_at ? "已结束" : "进行中");
      const cell = row.insertCell();
      const button = document.createElement("button");
      button.className = "text-button";
      button.textContent = "查看 ↗";
      button.setAttribute("aria-label", `查看 ${dateText(item.started_at)} 的报告`);
      button.disabled = !item.ended_at;
      button.addEventListener("click", () => { void showReport(item.id); });
      cell.append(button);
    });
    $("history-empty").hidden = state.history.length > 0;
    const points = [...state.history].reverse().filter((item) => finite(item.avg_score)).map((item, index) => ({ t: index + 1, score: item.avg_score }));
    drawChart($("history-chart"), points, "会话");
  }

  function normalizeReport(data, id) {
    if (!data || !Array.isArray(data.score_series) || !Array.isArray(data.events)) throw new Error("报告缺少 score_series 或 events 数组，请检查后端返回。");
    if (data.avg_score !== null && !validScore(data.avg_score)) throw new Error("报告缺少合法的 avg_score，请检查后端返回。");
    const series = data.score_series.filter((point) => finite(point?.t) && point.t >= 0 && validScore(point.score)).sort((a, b) => a.t - b.t);
    const events = data.events.filter((event) => event && Object.hasOwn(eventNames, event.type));
    return { session_id: id, avg_score: data.avg_score, score_series: series, events };
  }

  async function showReport(id) {
    try {
      const data = live ? await api(`/api/report/${encodeURIComponent(id)}`) : demoStore.reports[id];
      state.report = normalizeReport(data, id);
      const report = state.report;
      const session = state.history.find((item) => item.id === id);
      $("report-meta").textContent = `${live ? "真实会话" : "模拟会话"} #${id} · ${session ? dateText(session.started_at) : "时间未提供"}${session?.duration_min ? ` · 计划 ${session.duration_min} 分钟` : ""}`;
      $("report-score").textContent = scoreText(report.avg_score);
      $("report-blinks").textContent = report.events.filter((event) => event.type === "blink").length;
      $("report-head").textContent = report.events.filter((event) => event.type === "head_down").length;
      $("report-away").textContent = report.events.filter((event) => event.type === "away").length;
      const values = report.score_series.map((point) => point.score);
      $("report-chart-summary").textContent = values.length ? `共 ${values.length} 个采样点，最低 ${scoreText(Math.min(...values))} 分，最高 ${scoreText(Math.max(...values))} 分。` : "本次没有可用的评分采样。";
      if (!$("report-dialog").open) $("report-dialog").showModal();
      drawChart($("report-chart"), report.score_series, "秒");
    } catch (error) { toast(`暂时无法查看报告。${error.message}`); }
  }

  function drawChart(canvas, points, unit) {
    const width = Math.max(240, Math.floor(canvas.getBoundingClientRect().width || 620));
    const height = 230;
    const ratio = window.devicePixelRatio || 1;
    canvas.width = width * ratio;
    canvas.height = height * ratio;
    canvas.style.height = `${height}px`;
    const ctx = canvas.getContext("2d");
    if (!ctx) return;
    ctx.scale(ratio, ratio);
    paintChart(ctx, width, height, points, unit);
  }

  function paintChart(ctx, width, height, points, unit) {
    const left = 34, right = 24, top = 18, bottom = 36;
    const w = width - left - right, h = height - top - bottom;
    ctx.fillStyle = "#ffffff";
    ctx.fillRect(0, 0, width, height);
    ctx.font = '10px "Microsoft YaHei", sans-serif';
    ctx.textAlign = "right";
    for (let mark = 0; mark <= 100; mark += 25) {
      const y = top + h * (1 - mark / 100);
      ctx.strokeStyle = "#edf0e8";
      ctx.lineWidth = 1;
      ctx.beginPath(); ctx.moveTo(left, y); ctx.lineTo(left + w, y); ctx.stroke();
      ctx.fillStyle = "#9ba58f"; ctx.fillText(String(mark), left - 9, y + 3);
    }
    if (!points.length) {
      ctx.textAlign = "center"; ctx.fillStyle = "#9ba58f";
      ctx.fillText("暂无评分数据", width / 2, height / 2);
      return;
    }
    const minT = points[0].t;
    const maxT = points[points.length - 1].t;
    const range = maxT - minT || 1;
    const coords = points.map((point) => ({ x: left + (point.t - minT) / range * w, y: top + (1 - point.score / 100) * h }));
    const gradient = ctx.createLinearGradient(0, top, 0, top + h);
    gradient.addColorStop(0, "#b9cf9a65"); gradient.addColorStop(1, "#b9cf9a03");
    ctx.beginPath(); ctx.moveTo(coords[0].x, top + h);
    coords.forEach((point) => ctx.lineTo(point.x, point.y));
    ctx.lineTo(coords[coords.length - 1].x, top + h); ctx.closePath(); ctx.fillStyle = gradient; ctx.fill();
    ctx.beginPath(); ctx.strokeStyle = "#789963"; ctx.lineWidth = 2;
    coords.forEach((point, index) => index ? ctx.lineTo(point.x, point.y) : ctx.moveTo(point.x, point.y)); ctx.stroke();
    if (coords.length <= 35) coords.forEach((point) => { ctx.beginPath(); ctx.arc(point.x, point.y, 3, 0, Math.PI * 2); ctx.fillStyle = "#799a64"; ctx.fill(); });
    ctx.fillStyle = "#929f83";
    const indices = [...new Set([0, Math.floor((points.length - 1) / 2), points.length - 1])];
    indices.forEach((index, order) => {
      ctx.textAlign = indices.length === 1 ? "left" : order === 0 ? "left" : order === indices.length - 1 ? "right" : "center";
      ctx.fillText(`${Math.round(points[index].t)} ${unit}`, coords[index].x, height - 10);
    });
  }

  function exportImage() {
    if (!state.report) return;
    const report = state.report;
    const canvas = document.createElement("canvas");
    canvas.width = 1400; canvas.height = 1040;
    const ctx = canvas.getContext("2d");
    if (!ctx) { toast("当前浏览器不支持报告图片导出，请使用打印功能。"); return; }
    ctx.scale(2, 2);
    ctx.fillStyle = "#f6f7f2"; ctx.fillRect(0, 0, 700, 520);
    ctx.fillStyle = "#ffffff"; ctx.fillRect(22, 22, 656, 476);
    ctx.fillStyle = "#8a977f"; ctx.font = "10px sans-serif"; ctx.fillText("FOCUSMIRROR / YOUR FOCUS REFLECTION", 46, 55);
    ctx.fillStyle = "#293e35"; ctx.font = '24px "Microsoft YaHei", sans-serif'; ctx.fillText("这一段专注，值得被记录。", 46, 96);
    ctx.fillStyle = "#89947d"; ctx.font = '11px "Microsoft YaHei", sans-serif'; ctx.fillText($("report-meta").textContent, 46, 122);
    const labels = ["平均专注度", "眨眼事件", "低头事件", "离座事件"];
    const values = [scoreText(report.avg_score), ...["blink", "head_down", "away"].map((type) => String(report.events.filter((event) => event.type === type).length))];
    labels.forEach((label, index) => {
      const x = 46 + index * 154;
      ctx.fillStyle = "#8a977f"; ctx.font = '10px "Microsoft YaHei", sans-serif'; ctx.fillText(label, x, 161);
      ctx.fillStyle = "#45664e"; ctx.font = "28px sans-serif"; ctx.fillText(values[index], x, 197);
    });
    ctx.save(); ctx.translate(33, 219); paintChart(ctx, 630, 218, report.score_series, "秒"); ctx.restore();
    ctx.fillStyle = "#8a977f"; ctx.font = '10px "Microsoft YaHei", sans-serif';
    ctx.fillText("分数基于可见姿态，仅供参考。每一次回到当下，都是一次进步。", 46, 464);
    ctx.fillText(live ? "真实后端记录" : "演示模式 · 所有评分与事件均为模拟数据", 46, 482);
    canvas.toBlob((blob) => {
      if (!blob) { toast("图片生成失败，请使用打印功能。"); return; }
      const url = URL.createObjectURL(blob);
      const link = document.createElement("a");
      link.href = url; link.download = `FocusMirror-${live ? "report" : "demo"}-${report.session_id}.png`;
      document.body.append(link); link.click(); link.remove();
      setTimeout(() => URL.revokeObjectURL(url), 10000);
      toast("报告图片已生成，请查看浏览器下载记录。");
    }, "image/png");
  }

  function showView(name) {
    if (!["focus", "history", "guide"].includes(name)) return;
    document.querySelectorAll(".view").forEach((view) => { view.hidden = view.id !== `view-${name}`; });
    document.querySelectorAll(".nav-item").forEach((button) => {
      const active = button.dataset.view === name;
      button.classList.toggle("active", active);
      if (active) button.setAttribute("aria-current", "page"); else button.removeAttribute("aria-current");
    });
    if (name === "history") void loadHistory();
    window.scrollTo({ top: 0, behavior: "instant" });
  }

  function bindEvents() {
    $("brand-home").addEventListener("click", (event) => { event.preventDefault(); showView("focus"); });
    document.querySelectorAll("[data-view]").forEach((button) => button.addEventListener("click", () => showView(button.dataset.view)));
    $("open-guide").addEventListener("click", () => showView("guide"));
    document.querySelectorAll("[data-minutes]").forEach((button) => button.addEventListener("click", () => setDuration(Number(button.dataset.minutes))));
    $("custom-minutes").addEventListener("input", () => {
      const value = Number($("custom-minutes").value);
      if (Number.isInteger(value) && value >= 1 && value <= 180) setDuration(value, true);
    });
    $("start-session").addEventListener("click", () => { void startSession(); });
    $("stop-session").addEventListener("click", () => { void stopSession(); });
    $("reading-mode").addEventListener("change", () => { void toggleReading(); });
    $("sound-enabled").addEventListener("change", () => { if ($("sound-enabled").checked) unlockAudio(); });
    $("open-calibration").addEventListener("click", openCalibration);
    $("guide-calibrate").addEventListener("click", openCalibration);
    $("calibration-next").addEventListener("click", () => { void calibrate(); });
    $("calibration-dialog").addEventListener("cancel", (event) => { if (state.calibrationBusy) event.preventDefault(); });
    document.querySelectorAll("[data-close]").forEach((button) => button.addEventListener("click", () => $(button.dataset.close).close()));
    $("refresh-history").addEventListener("click", () => { void loadHistory(); });
    $("retry-camera").addEventListener("click", connectVideo);
    $("reset-local-session").addEventListener("click", () => {
      if (state.busy || state.stopping) return;
      if (window.confirm("这只会清除浏览器的会话恢复状态，不会结束后端会话。请确认后端已经重启或会话已经结束，再继续。")) {
        resetRecoveredSession("本地恢复状态已清除，请确认后端就绪后再开始。");
      }
    });
    $("camera-stream").addEventListener("error", () => { if (live) { $("camera-stream").hidden = true; $("camera-error").hidden = false; } });
    $("export-image").addEventListener("click", exportImage);
    $("print-report").addEventListener("click", () => window.print());
    $("switch-environment").addEventListener("click", () => {
      if (state.active) { toast("请先结束当前专注，再切换运行模式。"); return; }
      const url = new URL(location.href);
      url.searchParams.set("mode", live ? "demo" : "live");
      if (!live && location.protocol === "file:") { toast("真实模式需要先启动 Flask，再打开 http://localhost:5000/?mode=live。当前可继续独立演示。"); return; }
      location.href = url.href;
    });
    document.querySelectorAll("[data-event]").forEach((button) => button.addEventListener("click", () => {
      if (!state.active || live) return;
      const type = button.dataset.event;
      const now = performance.now();
      if (!state.away) state.remaining = Math.max(0, state.remaining - (now - state.lastTick) / 1000);
      state.lastTick = now;
      const sample = demoSample(type === "return" ? null : type);
      // 眨眼和低头不会把演示中的离座状态变为回座。
      if (state.away && type !== "return") sample.event = "away";
      applyStatus(sample);
    }));
    $("demo-finish").addEventListener("click", () => {
      if (!state.active || live) return;
      state.remaining = 0;
      applyStatus(demoSample());
    });
    window.addEventListener("resize", () => {
      if (!$("view-history").hidden) renderHistory();
      if ($("report-dialog").open && state.report) drawChart($("report-chart"), state.report.score_series, "秒");
    });
    window.addEventListener("beforeunload", (event) => {
      if (state.active) { event.preventDefault(); event.returnValue = ""; }
    });
    window.addEventListener("pagehide", () => { state.source?.close(); state.source = null; });
    window.addEventListener("pageshow", (event) => {
      if (event.persisted && live) { connectEvents(); void loadHistory(); }
    });
  }

  function init() {
    $("today").textContent = new Date().toLocaleDateString("zh-CN", { year: "numeric", month: "long", day: "numeric", weekday: "long" });
    $("mode-badge").textContent = live ? "真实后端模式" : "演示模式 · 模拟数据";
    $("mode-badge").classList.toggle("live", live);
    $("switch-environment").textContent = live ? "切换独立演示 ↗" : "连接真实后端 ↗";
    $("demo-controls").hidden = live;
    if (live) {
      $("environment-notice").lastElementChild.textContent = "真实模式使用同源 Flask 接口。摄像头由后端读取，网页不会申请摄像头权限。";
      const recovery = readStorage(LIVE_KEY);
      if (Number.isInteger(recovery?.sessionId) && Number.isInteger(recovery.duration) && recovery.duration >= 1 && recovery.duration <= 180) {
        state.active = true;
        state.recovered = true;
        state.sessionId = recovery.sessionId;
        state.startedAt = recovery.startedAt;
        state.duration = recovery.duration;
        state.remaining = recovery.duration * 60;
        state.lastBlink = performance.now();
        $("timer-caption").textContent = "发现上次会话，等待后端同步";
        toast("恢复上次会话界面，避免重复创建。实际运行状态请以后端为准。");
      }
    } else initDemo();
    bindEvents();
    setControls();
    updateTimer();
    connectEvents();
    void loadHistory();
    setInterval(() => {
      if (live || !state.active || state.busy || state.stopping) return;
      const now = performance.now();
      const elapsed = (now - state.lastTick) / 1000;
      state.lastTick = now;
      if (!state.away) state.remaining = Math.max(0, state.remaining - elapsed);
      // 每 5 个采样点模拟一次眨眼，离座期间持续发送 away。
      applyStatus(demoSample(state.away ? "away" : state.sequence % 5 === 4 ? "blink" : null));
    }, 1000);
  }

  init();
})();
