import { conversationFiles, fileCards, fetchFileCards, fileLimit, forgetFileDownloads, sendFiles } from "./files.js?v=file-cards-4";

const $ = (id) => document.getElementById(id);
const now = (time) => time ? new Date(time * 1000).toLocaleString() : "从未连接";
const dayFormat = new Intl.DateTimeFormat("zh-CN", { month: "numeric", day: "numeric" });
const clockFormat = new Intl.DateTimeFormat("zh-CN", { hour: "2-digit", minute: "2-digit", hourCycle: "h23" });
function shortTime(time) {
  const date = new Date(time * 1000);
  const short = clockFormat.format(date);
  return date.toDateString() === new Date().toDateString() ? short : dayFormat.format(date) + " " + short;
}
const q = new URLSearchParams(location.search);
let focusFile = /^[a-f0-9]{32}$/.test(q.get("attachment") || "") ? q.get("attachment") : null;
let devices = [], selected = q.get("task"), selectedDevice = q.get("device"), filter = "", fingerprint = "", pushKey = null;
let online = false, command = null, polling = false, noticeTimer;
let reading = Boolean(selected), initial = true, activeView = null, desktopRail = true;
let activeSpeech = null;
let useKeyboardDictation = false;
const histories = new Map();
const drafts = new Map();
const effortNames = { none: "关闭", minimal: "极轻", low: "轻度", medium: "中", high: "高", xhigh: "极高", ultra: "超高" };
const recentDays = 5;
const labels = { idle: "可续聊", starting: "启动中", queued: "电脑端排队中", running: "运行中", externalRunning: "电脑端执行中", completed: "已完成", failed: "失败", interrupted: "已中断" };
const entryLabels = { assistant: "Codex", user: "你的指令", progress: "进展", command: "命令结果", files: "变更文件", error: "错误", ...labels };
const fields = { reason: "理由", command: "完整命令", cwd: "工作目录", networkApprovalContext: "网络目标", additionalPermissions: "附加权限", grantRoot: "写入范围", permissions: "请求的权限", actionKind: "操作类型", changes: "涉及文件" };

function node(tag, text, css) {
  const element = document.createElement(tag);
  if (text != null) element.textContent = text;
  if (css) element.className = css;
  return element;
}

function button(text, handler, css) {
  const el = node("button", text, css);
  el.type = "button";
  el.onclick = handler;
  return el;
}

function toast(text, persist = false) {
  $("notice").textContent = text;
  $("notice").hidden = false;
  clearTimeout(noticeTimer);
  if (!persist) noticeTimer = setTimeout(() => { $("notice").hidden = true; }, 6500);
}

async function api(path, body, headers = {}) {
  const options = { headers, cache: "no-store" };
  if (body !== undefined) {
    options.method = "POST";
    options.headers = { ...headers, "Content-Type": "application/json", "X-Codex-Phone": "1" };
    options.body = JSON.stringify(body);
  }
  const response = await fetch("/api/" + path, options);
  const result = await response.json();
  if (!response.ok) {
    if (response.status === 401) {
      $("console").hidden = true;
      $("initial-status").hidden = true;
      $("login").hidden = false;
      fingerprint = "";
    }
    throw new Error(result.error);
  }
  return result;
}

function action(device, body, onAccepted) {
  if (command) {
    toast("上一条操作仍在等待电脑确认");
    return false;
  }
  command = { id: "", started: Date.now(), body, onAccepted };
  toast("正在提交给电脑…", true);
  api("action", { device: device.id, ...body }).then(({ id }) => {
    if (!command) return;
    command.id = id;
    if (body.kind === "start") {
      selected = id;
      selectedDevice = device.id;
      reading = true;
      initial = false;
      filter = filter === device.id ? filter : "";
    }
    refresh();
  }).catch((error) => { command = null; toast(error.message); });
  return true;
}

function showModal(...elements) {
  $("modal").replaceChildren(...elements);
  if (!$("dialog").open) $("dialog").showModal();
}

function status(task) {
  if (task.pending?.some((p) => p.kind !== "input")) return node("span", "待审批", "tag attention");
  if (task.pending?.length) return node("span", "等你回答", "tag attention");
  return node("span", labels[task.status] || task.status, "tag " + task.status);
}

function options(list, value) {
  list.replaceChildren(...value.map(([id, label]) => {
    const option = node("option", label);
    option.value = id;
    return option;
  }));
}

const pause = (ms) => new Promise((resolve) => setTimeout(resolve, ms));
const historyKey = (device, thread) => device.id + ":" + thread;
const versionOf = (task) => Math.max(task.savedUpdated || 0, task.revision || 0);

function turnStart(turn) {
  // A UUIDv7 turn ID records the start even if the first item has no timestamp.
  if (turn && /^[0-9a-f]{8}-[0-9a-f]{4}-7[0-9a-f]{3}-/i.test(turn)) {
    return Math.floor(parseInt(turn.slice(0, 13).replace("-", ""), 16) / 1000);
  }
  return 0;
}

function latestTurnStart(events) {
  const turn = events.at(-1)?.turn;
  if (!turn) return 0;
  const start = turnStart(turn);
  if (start) return start;
  const times = events.filter((event) => event.turn === turn && event.at > 0).map((event) => event.at);
  return times.length ? Math.floor(Math.min(...times)) : 0;
}

function supersededStatus(task, saved) {
  if (!["failed", "interrupted", "completed"].includes(task.status)) return false;
  const latest = saved?.latestTurn;
  if (task.completion && latest?.id === task.completion) return latest.status !== task.status;
  const completedTurnStart = turnStart(task.completion);
  if (completedTurnStart && latest) return completedTurnStart < (turnStart(latest.id) || saved.latestTurnStart || 0);
  return task.finished > 0 && Math.floor(task.finished) < (saved?.latestTurnStart || 0);
}

async function queryDevice(device, body) {
  const { id } = await api("action", { device: device.id, ...body });
  const deadline = Date.now() + 36000;
  while (Date.now() < deadline) {
    await pause(900);
    const { command: result } = await api("result", undefined, { "X-Command-Id": id });
    if (result?.status === "rejected" || result?.status === "expired") throw new Error(result.result || "等待电脑响应超时");
    if (result?.status === "accepted") return result.data;
  }
  throw new Error("等待电脑响应超时");
}

async function loadHistory(device, task, older = false) {
  if (!online || !device.online || !task.threadId) return;
  const key = historyKey(device, task.threadId);
  const previous = histories.get(key) || {};
  if (previous.loading || (older && !previous.cursor)) return;
  histories.set(key, { ...previous, loading: true, error: "" });
  if (!isComposing()) render();
  try {
    const data = await queryDevice(device, { kind: "history", thread: task.threadId,
      cursor: older ? previous.cursor : null });
    if (!data) throw new Error("等待电脑读取历史超时");
    const olderEvents = older ? [...data.events, ...(previous.olderEvents || [])] : previous.olderEvents || [];
    const latest = older ? previous.latest : data.events;
    const oldestCursor = older ? (data.cursor || null) : previous.paged ? previous.cursor : data.cursor;
    const olderTurns = older ? [...data.turns, ...(previous.olderTurns || [])] : previous.olderTurns || [];
    const turns = new Set([...(older ? previous.latestTurns : data.turns), ...olderTurns]);
    if (histories.size > 20) histories.delete(histories.keys().next().value);
    histories.set(key, { loaded: true, cursor: oldestCursor, olderEvents, latest, olderTurns, turns,
      latestTurn: older ? previous.latestTurn : data.latestTurn,
      latestTurnStart: older ? previous.latestTurnStart : latestTurnStart(latest),
      latestTurns: older ? previous.latestTurns : data.turns,
      updated: older ? previous.updated : versionOf(task), paged: older || previous.paged });
  } catch (error) {
    histories.set(key, { ...previous, loading: false, error: error.message });
  }
  if (selected === task.id && selectedDevice === device.id && !isComposing()) render(older);
}

function selectChat(device, task) {
  activeSpeech?.cancel();
  selected = task.id;
  selectedDevice = device.id;
  reading = true;
  const url = new URL(location.href);
  url.searchParams.set("task", selected);
  url.searchParams.set("device", selectedDevice);
  url.searchParams.delete("attachment");
  focusFile = null;
  history.replaceState(null, "", url);
  render();
  refreshFileCards(true);
  if (device.online && task.threadId) {
    const cache = histories.get(historyKey(device, task.threadId));
    if (!cache?.loaded || (cache.updated || 0) < versionOf(task)) {
      loadHistory(device, task);
    }
  }
  if (matchMedia("(max-width: 700px)").matches) window.scrollTo(0, 0);
}

function isComposing() {
  const focus = document.activeElement;
  return Boolean(activeSpeech || $("detail").querySelector(".composer-panel:not([hidden])")
    || ($("detail").contains(focus) && focus?.matches("input,select,textarea")));
}

function render(keepDistance = false) {
  const tasks = devices.flatMap((device) => {
    const activeByThread = new Map((device.tasks || []).filter((task) => task.threadId)
      .map((task) => [task.threadId, task]));
    const savedIds = new Set();
    const saved = (device.conversations || []).map((thread) => {
      savedIds.add(thread.id);
      const active = activeByThread.get(thread.id);
      return { device, task: { status: "idle", events: [], pending: [], ...thread, ...active,
        threadId: thread.id, savedUpdated: thread.updated, title: thread.title,
        updated: Math.max(thread.updated, active?.updated || 0) } };
    });
    return [...saved, ...(device.tasks || []).filter((task) => !savedIds.has(task.threadId))
      .map((task) => ({ device, task }))];
  });
  tasks.sort((a, b) => Number(Boolean(b.task.pending?.length)) - Number(Boolean(a.task.pending?.length))
    || b.task.updated - a.task.updated);
  const cutoff = Date.now() / 1000 - recentDays * 86400;
  const recent = tasks.filter(({task}) => Math.max(task.updated || 0, task.revision || 0) >= cutoff);
  $("headline").textContent = devices.length
    ? `最近 ${recentDays} 天 · ${recent.filter(({task}) => !task.archived).length} 段对话`
    : "添加一台 Ubuntu 电脑，开始同步 Codex 任务。";
  $("new-task").disabled = !devices.some((d) => d.online);
  options($("filter"), [["", "所有设备"], ...devices.map((d) => [d.id, d.name])]);
  $("filter").value = filter;
  const search = $("search").value.trim().toLocaleLowerCase();
  const archived = $("archived").checked;
  const visible = recent.filter(({device, task}) => (!filter || device.id === filter)
    && Boolean(task.archived) === archived
    && (!search || `${task.title} ${task.project}`.toLocaleLowerCase().includes(search)));
  const scroll = $("tasks").scrollTop;
  $("tasks").replaceChildren(...visible.map(({ device, task }) => {
    const current = task.id === selected && (!selectedDevice || device.id === selectedDevice);
    const row = button(null, () => selectChat(device, task), "task" + (current ? " selected" : ""));
    if (current) row.setAttribute("aria-current", "true");
    const project = devices.length > 1 ? `${device.name} / ${task.project}` : task.project;
    const meta = node("span", null, "task-meta meta");
    const projectLabel = node("span", project, "task-project");
    projectLabel.title = project;
    meta.append(projectLabel);
    if (Number.isFinite(task.updated) && task.updated > 0) {
      const timestamp = node("time", shortTime(task.updated), "task-time");
      timestamp.dateTime = new Date(task.updated * 1000).toISOString();
      timestamp.title = now(task.updated);
      meta.append(timestamp);
    }
    row.append(node("strong", task.title), meta);
    const saved = task.threadId && histories.get(historyKey(device, task.threadId));
    if (task.pending?.length || task.status !== "idle" && !supersededStatus(task, saved)) {
      const line = node("span", null, "task-status");
      line.append(status(task));
      row.append(line);
    }
    return row;
  }));
  $("tasks").scrollTop = scroll;
  if (!visible.length) $("tasks").append(node("p", search ? "没有匹配的对话" : "暂无对话", "empty"));
  $("devices").replaceChildren(...devices.map((device) => {
    const row = node("div", null, "device-row");
    const info = node("div");
    info.append(node("strong", device.name), node("div", device.online ? "在线" : `离线 · ${now(device.seen)}`, "meta"));
    row.append(info, button("移除", () => {
      if (!confirm(`移除「${device.name}」并撤销设备访问？`)) return;
      api("revoke", { device: device.id }).then(() => {
        if (filter === device.id) filter = "";
        refresh();
      }).catch((error) => toast(error.message));
    }, "quiet danger"));
    return row;
  }));
  let current = tasks.find(({device, task}) => (task.id === selected || task.threadId === selected)
    && (!selectedDevice || device.id === selectedDevice));
  if (initial && !current && recent.length) {
    current = recent.find(({task}) => !task.archived);
    reading = Boolean(current);
  }
  if (current || devices.some((d) => d.conversations !== undefined)) initial = false;
  if (current) {
    selected = current.task.id;
    selectedDevice = current.device.id;
  }
  $("console").classList.toggle("reading", reading && Boolean(current));
  $("console").classList.toggle("rail-closed", !desktopRail && Boolean(current));
  $("menu").setAttribute("aria-expanded", String(matchMedia("(max-width: 700px)").matches ? !reading : desktopRail));
  $("chat-title").textContent = reading && current ? current.task.title : "Codex 对话";
  $("chat-source").textContent = reading && current
    ? `${current.device.name} · ${current.task.project}${current.device.online ? "" : " · 离线"}` : "";
  activeView = current;
  const usageDevice = current?.device || devices.find((device) => device.online);
  renderQuota(usageDevice);
  const before = $("detail").dataset.identity;
  const identity = current ? current.device.id + ":" + current.task.id : "";
  const opened = before === identity ? new Set([...$("detail").querySelectorAll("details[open]")].map((d) => d.dataset.key)) : new Set();
  const oldScroll = $("detail").querySelector(".chat-scroll");
  const scrollTop = oldScroll?.scrollTop || 0;
  const distance = oldScroll ? oldScroll.scrollHeight - oldScroll.clientHeight - oldScroll.scrollTop : 0;
  $("detail").dataset.identity = identity;
  $("detail").replaceChildren();
  if (current) {
    renderDetail(current.device, current.task, opened);
    const scrollArea = $("detail").querySelector(".chat-scroll");
    scrollArea.scrollTop = before !== identity || distance < 70 && !keepDistance
      ? scrollArea.scrollHeight : keepDistance
        ? scrollArea.scrollHeight - scrollArea.clientHeight - distance : scrollTop;
  }
  else $("detail").append(node("p", "选择一段对话，查看记录并继续。", "empty"));
  return current;
}

function disclosure(title, content, key, opened) {
  const section = node("details", null, "entry");
  section.dataset.key = key;
  section.open = opened.has(key);
  section.append(node("summary", title), node("pre", content));
  return section;
}

const activityLabels = { command: "条命令结果", files: "项文件改动", progress: "项进展" };

function activityGroup(events, opened) {
  const first = events[0];
  const group = node("details", null, "history-activity");
  group.dataset.key = "activity:" + (first.item || first.at);
  group.open = opened.has(group.dataset.key);
  const counts = new Map();
  const items = node("div", null, "history-activity-items");
  for (const event of events) {
    counts.set(event.kind, (counts.get(event.kind) || 0) + 1);
    const title = entryLabels[event.kind] + " · " + event.text.split("\n", 1)[0].slice(0, 90);
    const item = disclosure(title, event.text, "operation:" + (event.item || event.at), opened);
    item.classList.add("history-tool");
    items.append(item);
  }
  const breakdown = [...counts].map(([kind, count]) => count + " " + activityLabels[kind]);
  group.append(node("summary", "操作记录 · " + breakdown.join(" · ")), items);
  return group;
}

function renderQuota(device) {
  const usage = (device?.usage || []).find((item) => item.windowDurationMins === 300);
  const remaining = Number.isFinite(usage?.usedPercent)
    ? Math.round(Math.max(0, Math.min(100, 100 - usage.usedPercent))) + "%" : null;
  const circle = node("span", "5h", "quota-ring");
  circle.setAttribute("aria-hidden", "true");
  $("quota").replaceChildren(circle, node("span", remaining || "用量"));
  $("quota").setAttribute("aria-label", remaining
    ? `5 小时剩余 ${remaining}，查看 Codex 用量` : "查看 Codex 用量");
  $("quota").disabled = !device?.online;
}

function settingsControls(device, draft, task, box, controls) {
  const available = device.models || [];
  const selectedModel = () => available.find((model) => model.id === draft.model);
  const followModel = available.find((model) => model.id === task?.model) || available.find((model) => model.default);
  const chooser = button("", () => toggle("model"), "chooser");
  const reviewer = button("", () => toggle("reviewer"), "approval-pref");
  const context = button(null, () => toggle("context"), "icon");
  const contextMark = node("span", null, "context-mark");
  context.setAttribute("aria-label", "上下文用量");
  context.append(contextMark);
  const panel = node("section", null, "composer-panel");
  panel.hidden = true;
  let open = null;

  function option(label, active, handler) {
    const item = button(active ? label + " ✓" : label, handler);
    item.setAttribute("aria-pressed", String(active));
    return item;
  }

  function renderControls() {
    const model = selectedModel();
    const label = model?.name || followModel?.name || "跟随电脑";
    chooser.textContent = label;
    chooser.setAttribute("aria-label", `模型与思考深度 · ${label}${draft.effort ? " · " + (effortNames[draft.effort] || draft.effort) : ""}`);
    chooser.setAttribute("aria-expanded", String(open === "model"));
    const shield = node("span", null, "shield-mark");
    shield.setAttribute("aria-hidden", "true");
    reviewer.replaceChildren(shield, node("span", draft.reviewer === "auto_review" ? "帮我批准" : "逐次确认"));
    reviewer.setAttribute("aria-label", "审批方式");
    reviewer.setAttribute("aria-expanded", String(open === "reviewer"));
    context.setAttribute("aria-expanded", String(open === "context"));
    panel.hidden = !open;
    if (!open) return;
    if (open === "model") {
      const modelList = node("div", null, "model-group");
      modelList.append(option("跟随电脑", !model, () => {
        draft.model = "";
        draft.effort = "";
        renderControls();
      }), ...available.map((item) => option(item.name, item.id === draft.model, () => {
        if (draft.model !== item.id) {
          draft.model = item.id;
          draft.effort = item.defaultEffort || "";
        }
        renderControls();
      })));
      const efforts = node("div", null, "model-group");
      if (model?.efforts?.length) efforts.append(...model.efforts.map((effort) =>
        option(effortNames[effort] || effort, draft.effort === effort, () => {
          draft.effort = effort;
          renderControls();
        })));
      else efforts.append(node("p", available.length ? "由这段对话的 Codex 配置决定" : "正在等待电脑提供模型列表", "meta"));
      panel.replaceChildren(node("h3", "模型"), modelList, node("h3", "思考深度"), efforts,
        node("p", "选项用于下一轮消息。", "meta"));
    } else if (open === "reviewer") {
      const approvals = node("div", null, "model-group");
      for (const [id, label] of [["user", "逐次确认"], ["auto_review", "帮我批准"]]) {
        approvals.append(option(label, draft.reviewer === id, () => {
          draft.reviewer = id;
          toggle("reviewer");
        }));
      }
      panel.replaceChildren(node("h3", "审批方式"), approvals,
        node("p", "帮我批准使用电脑端 Codex 的自动审查。设置用于下一轮。", "meta"));
    } else {
      const usage = task?.context;
      const status = Number.isFinite(usage?.used) && usage.limit
        ? `本轮使用 ${Math.round(100 * usage.used / usage.limit)}%（${usage.used.toLocaleString()} / ${usage.limit.toLocaleString()} token）`
        : "等待 Codex 报告当前对话用量。";
      panel.replaceChildren(node("h3", "上下文用量"), node("p", status, "meta"));
    }
  }

  function toggle(key) {
    open = open === key ? null : key;
    renderControls();
  }

  box.addEventListener("focusout", (event) => {
    if (event.relatedTarget && !box.contains(event.relatedTarget) && open) toggle(open);
  });
  box.addEventListener("dismiss-picker", () => { if (open) toggle(open); });
  box.addEventListener("keydown", (event) => {
    if (event.key === "Escape" && open) {
      event.stopPropagation();
      const control = open === "model" ? chooser : open === "reviewer" ? reviewer : context;
      toggle(open);
      control.focus();
    }
  });
  controls.left.append(reviewer);
  if (task) controls.right.append(context);
  controls.right.append(chooser);
  box.append(panel);
  renderControls();
}

function newDraft() {
  return { text: "", model: "", effort: "", reviewer: "user", attachments: [], fileDestination: "" };
}

function voiceInput(input, report) {
  const mic = button(null, () => {
    if (activeSpeech?.input === input) {
      activeSpeech.stop();
      return;
    }
    const Recognition = window.SpeechRecognition || window.webkitSpeechRecognition;
    if (!Recognition || useKeyboardDictation) {
      input.focus();
      report.textContent = "点手机键盘上的麦克风开始听写。";
      return;
    }
    if (activeSpeech) activeSpeech.cancel();
    let recognition;
    try {
      recognition = new Recognition();
    } catch {
      useKeyboardDictation = true;
      input.focus();
      report.textContent = "点手机键盘上的麦克风开始听写。";
      return;
    }
    const original = input.value;
    const from = input.selectionStart ?? original.length;
    const to = input.selectionEnd ?? from;
    const segments = [];
    let captured = "";
    let deadline;
    let reconnect;
    let listening = true;
    let stopping = false;
    const session = { input, stop, cancel };
    activeSpeech = session;
    recognition.lang = document.documentElement.lang || "zh-CN";
    recognition.continuous = true;
    recognition.interimResults = true;
    mic.setAttribute("aria-pressed", "true");
    mic.setAttribute("aria-label", "结束听写");
    report.textContent = "正在准备麦克风…";
    input.dispatchEvent(new Event("input", { bubbles: true }));

    function transcript() {
      const current = segments.join("").trim();
      const space = /[A-Za-z0-9]$/.test(captured) && /^[A-Za-z0-9]/.test(current) ? " " : "";
      return captured + space + current;
    }

    function finish(message, keep = true, savedMessage = "已转成文字，可编辑后发送。") {
      if (!listening) return;
      listening = false;
      clearTimeout(deadline);
      clearTimeout(reconnect);
      if (activeSpeech === session) activeSpeech = null;
      mic.setAttribute("aria-pressed", "false");
      mic.setAttribute("aria-label", "语音输入");
      if (!input.isConnected) return;
      const phrase = keep ? transcript() : "";
      if (phrase) {
        const unchanged = input.value === original;
        const before = unchanged ? original.slice(0, from) : input.value;
        const after = unchanged ? original.slice(to) : "";
        const separate = /[A-Za-z0-9]$/.test(before) && /^[A-Za-z0-9]/.test(phrase) ? " " : "";
        const room = input.maxLength >= 0 ? Math.max(0, input.maxLength - before.length - after.length) : phrase.length;
        const inserted = (separate + phrase).slice(0, room);
        input.value = before + inserted + after;
        input.setSelectionRange(before.length + inserted.length, before.length + inserted.length);
        report.textContent = room ? savedMessage : "输入已达字数上限。";
      } else report.textContent = message;
      input.dispatchEvent(new Event("input", { bubbles: true }));
    }

    function cancel() {
      finish("", false);
      try { recognition.abort(); } catch {}
    }

    function stop() {
      if (stopping || !listening) return;
      stopping = true;
      if (reconnect !== undefined) {
        finish("已结束听写。");
        return;
      }
      report.textContent = "正在结束听写…";
      clearTimeout(deadline);
      deadline = setTimeout(() => {
        finish("未收到识别结果，可以使用手机键盘听写。");
        try { recognition.abort(); } catch {}
      }, 2500);
      try { recognition.stop(); } catch { finish("已结束听写。"); }
    }

    function switchToKeyboard() {
      useKeyboardDictation = true;
      finish("网页听写不可用。点输入框后，使用手机键盘上的麦克风。", true,
        "已保留文字。可用手机键盘上的麦克风继续听写。");
      try { recognition.abort(); } catch {}
    }

    function watchInactivity() {
      clearTimeout(deadline);
      deadline = setTimeout(stop, 45000);
    }

    function start() {
      deadline = setTimeout(switchToKeyboard, 8500);
      try { recognition.start(); }
      catch { switchToKeyboard(); }
    }

    recognition.onstart = () => {
      if (!listening || stopping) return;
      report.textContent = "正在听，再点麦克风结束。";
      watchInactivity();
    };
    recognition.onspeechstart = () => { if (listening && !stopping) watchInactivity(); };
    recognition.onresult = (event) => {
      if (!listening) return;
      if (!input.isConnected) { cancel(); return; }
      segments.length = event.results.length;
      for (let i = event.resultIndex; i < event.results.length; i++) {
        segments[i] = event.results[i][0].transcript;
      }
      if (!stopping) {
        watchInactivity();
        const preview = transcript();
        if (preview) report.textContent = preview.length > 120 ? "…" + preview.slice(-120) : preview;
      }
    };
    recognition.onerror = (event) => {
      if (!listening) return;
      if (["not-allowed", "service-not-allowed", "audio-capture", "network", "language-not-supported"].includes(event.error)) {
        switchToKeyboard();
      } else if (event.error !== "no-speech") {
        finish("没听清，请再试一次，或用手机键盘听写。");
      }
    };
    recognition.onend = () => {
      if (!listening) return;
      clearTimeout(deadline);
      if (stopping) finish("没听清，请再试一次，或用手机键盘听写。");
      else if (segments.join("").trim() && !document.hidden && input.isConnected) {
        // Resume after a cut-off with speech, but stop after an empty session.
        captured = transcript();
        segments.length = 0;
        report.textContent = "正在继续听写…";
        reconnect = setTimeout(() => {
          reconnect = undefined;
          if (!document.hidden && input.isConnected) start();
          else finish("听写已暂停。", true, "听写已暂停，文字已保留。");
        }, 200);
      } else finish("没听清，请再试一次，或用手机键盘听写。", true,
        "听写已暂停，文字已保留。再点麦克风可继续。");
    };
    start();
  }, "icon voice");
  mic.setAttribute("aria-label", "语音输入");
  mic.setAttribute("aria-pressed", "false");
  const symbol = node("span", null, "mic-icon");
  symbol.setAttribute("aria-hidden", "true");
  mic.append(symbol);
  return mic;
}

function outgoingDraft(draft) {
  const { text, model, effort, reviewer, attachments } = draft;
  return { text, model, effort, reviewer, attachments: [...attachments] };
}

function buildComposer(device, task) {
  const key = historyKey(device, task.id);
  if (!drafts.has(key)) drafts.set(key, newDraft());
  const draft = drafts.get(key);
  const wrap = node("div", null, "composer-area");
  const form = node("form", null, "composer");
  const input = node("textarea");
  input.id = "followup-text";
  input.rows = 2;
  input.maxLength = 8000;
  input.placeholder = "描述任务，或继续当前对话…";
  input.setAttribute("aria-label", "继续对话");
  input.value = draft.text;
  const fileInput = node("input");
  fileInput.type = "file";
  fileInput.multiple = true;
  fileInput.hidden = true;
  const files = node("div", null, "attachments");
  const destination = node("select", null, "file-destination");
  destination.setAttribute("aria-label", "电脑接收目录");
  options(destination, [["", "保存到电脑默认收件目录"],
    ...(device.fileDirectories || []).map((name) => [name, name])]);
  destination.value = draft.fileDestination;
  destination.onchange = () => { draft.fileDestination = destination.value; };
  const voiceStatus = node("p", null, "voice-status");
  voiceStatus.setAttribute("role", "status");
  const row = node("div", null, "composer-row");
  const left = node("div", null, "composer-tools"), right = node("div", null, "composer-tools");
  const add = button("＋", () => fileInput.click(), "icon");
  add.setAttribute("aria-label", "添加附件");
  left.append(add, voiceInput(input, voiceStatus));
  row.append(left, right);
  form.append(input, fileInput, files, destination, voiceStatus, row);
  if (task.threadId) {
    const openFiles = button("附件", () => {
      openFileIndex(device, task);
      refreshFileCards(true);
    }, "quiet open-files");
    wrap.append(openFiles);
  }
  wrap.append(form);
  settingsControls(device, draft, task, wrap, { left, right });
  const submit = node("button", "↑", "send");
  submit.type = "submit";
  submit.setAttribute("aria-label", ["running", "externalRunning"].includes(task.status) ? "中断并发送" : "发送");
  if (task.status === "running") {
    const stop = button("■", () => {
      if (confirm("中断当前执行？")) action(device, { kind: "interrupt", task: task.id });
    }, "icon");
    stop.setAttribute("aria-label", "中断当前执行");
    stop.disabled = !device.online;
    right.append(stop);
  }
  right.append(submit);
  function refreshInput() {
    submit.disabled = (!device.online && !draft.attachments.length) || task.status === "starting"
      || draft.submittingFiles || activeSpeech?.input === input
      || (!draft.text.trim() && !draft.attachments.length);
    destination.hidden = !draft.attachments.length;
    files.replaceChildren(...draft.attachments.map((file, index) => {
      const remove = button(file.name + " ×", () => {
        draft.attachments.splice(index, 1);
        refreshInput();
      });
      remove.setAttribute("aria-label", "移除 " + file.name);
      return remove;
    }));
  }
  input.oninput = () => { draft.text = input.value; refreshInput(); };
  fileInput.onchange = () => {
    try {
      const items = [...fileInput.files];
      if (items.length + draft.attachments.length > 4) throw new Error("每条消息最多添加 4 个附件");
      if (items.some((file) => !file.size || file.size > fileLimit)) throw new Error("单个文件须在 300 MB 以内，且不能为空");
      draft.attachments = [...draft.attachments, ...items];
      refreshInput();
    } catch (error) { toast(error.message); }
    finally { fileInput.value = ""; }
  };
  form.onsubmit = (event) => {
    event.preventDefault();
    if (activeSpeech?.input === input) return toast("请先结束听写");
    if (draft.submittingFiles) return;
    const { attachments, ...outgoing } = outgoingDraft(draft);
    const accepted = () => {
      if (draft.text === outgoing.text) draft.text = "";
      draft.attachments = draft.attachments.filter((file) => !attachments.includes(file));
      if ($("detail").dataset.identity === key) {
        const editor = $("followup-text");
        if (editor) editor.value = draft.text;
      }
      refreshInput();
    };
    if (attachments.length) {
      draft.submittingFiles = true;
      refreshInput();
      sendFiles(device.id, task.threadId, attachments, outgoing, draft.fileDestination, accepted, refreshFileCards)
        .catch((error) => toast(error.message))
        .finally(() => { draft.submittingFiles = false; refreshInput(); });
      return;
    }
    action(device, { kind: "message", task: task.id, thread: task.threadId, replaceRunning: true, ...outgoing }, accepted);
  };
  refreshInput();
  return wrap;
}

function incomingMessage(text) {
  const marker = "\n手机随这条指令发来的本地文件路径：\n";
  const index = text.lastIndexOf(marker);
  if (index < 0) return null;
  try {
    const paths = JSON.parse(text.slice(index + marker.length));
    if (!Array.isArray(paths) || !paths.length || !paths.every((path) => typeof path === "string")) return null;
    const content = text.slice(0, index).trimEnd();
    const id = content.match(/\n手机附件批次：([a-f0-9]{32})$/);
    return { text: id ? content.slice(0, id.index).trimEnd() : content,
      names: paths.map((path) => path.split("/").at(-1)), id: id?.[1] };
  } catch { return null; }
}

function appendMessage(entry, event, device, task, attached) {
  entry.dataset.sentAt = event.at || 0;
  if (event.kind === "user" && task.threadId) {
    const incoming = incomingMessage(event.text);
    if (incoming) {
      const id = incoming.id || event.clientId?.replaceAll("-", "") || "";
      entry.dataset.batch = id;
      entry.dataset.receivedNames = JSON.stringify(incoming.names);
      entry.append(node("p", incoming.text));
      return;
    }
  }
  if (event.kind !== "assistant" || !task.threadId) {
    entry.append(node("p", event.text));
    return;
  }
  const links = /\[([^\]\n]+)\]\((https?:\/\/[^\s)]+)\)|\[\[附件:([a-f0-9]{32})\]\]/g;
  let cursor = 0;
  for (const match of event.text.matchAll(links)) {
    let url = null;
    try {
      if (match[2]) url = new URL(match[2], location.origin);
    } catch { continue; }
    if (url && (url.origin !== location.origin || url.pathname !== "/"
        || url.searchParams.get("device") !== device.id
        || ![task.id, task.threadId].includes(url.searchParams.get("task")))) continue;
    const id = match[3] || url?.searchParams.get("attachment");
    if (!/^[a-f0-9]{32}$/.test(id || "")) continue;
    const text = event.text.slice(cursor, match.index).replace(/^。\s*/, "").trim();
    if (text) entry.append(node("p", text));
    if (!attached.has(id)) {
      attached.add(id);
      const panel = node("div", null, "inline-attachment");
      panel.dataset.attachmentId = id;
      entry.append(panel);
    }
    cursor = match.index + match[0].length;
  }
  const rest = cursor ? event.text.slice(cursor).replace(/^。\s*/, "").trim() : event.text;
  if (rest) entry.append(node("p", rest));
}

function renderDetail(device, task, opened) {
  const detail = $("detail");
  const scroll = node("section", null, "chat-scroll");
  if (!device.online) scroll.append(node("p", `电脑离线 · 最后连接 ${now(device.seen)}`, "meta"));
  const saved = task.threadId && histories.get(historyKey(device, task.threadId));
  if (task.threadId) {
    if (saved?.cursor) scroll.append(button("加载更早的消息", () => loadHistory(device, task, true), "quiet"));
    if (saved?.loading) scroll.append(node("p", "正在从电脑读取对话记录…", "meta"));
    if (saved?.error) {
      scroll.append(node("p", saved.error, "meta"),
        button("重试读取记录", () => loadHistory(device, task), "quiet"));
    }
  }
  const transcript = node("div", null, "transcript");
  const persistedClients = new Set([...(saved?.olderEvents || []), ...(saved?.latest || [])]
    .map((event) => event.clientId).filter(Boolean));
  // Older cached events can outlive the history page that covered them.
  const live = (task.events || []).filter((event) => !saved?.turns?.has(event.turn)
    && (!event.clientId || !persistedClients.has(event.clientId))
    && (!event.at || Math.floor(event.at) >= (saved?.latestTurnStart || 0)));
  const settingsByTurn = new Map((task.events || []).filter((event) => event.turn && event.settings)
    .map((event) => [event.turn, event.settings]));
  const recent = [...(saved?.latest || []), ...live];
  const itemKey = (event) => event.item || `${event.turn}:${event.kind}:${event.text.slice(0, 120)}`;
  const seen = new Set(recent.map(itemKey));
  const items = [...(saved?.olderEvents || []).filter((event) => !seen.has(itemKey(event))), ...recent];
  const activity = [];
  const attached = new Set();
  const flushActivity = () => {
    if (activity.length) transcript.append(activityGroup(activity.splice(0), opened));
  };
  for (const event of items) {
    if (!event.text) continue;
    if (Object.hasOwn(activityLabels, event.kind)) {
      activity.push(event);
      continue;
    }
    flushActivity();
    const label = entryLabels[event.kind] || event.kind;
    if (event.kind === "summary") {
      transcript.append(node("p", event.text, "entry round-summary"));
    } else {
      const entry = node("section", null, "entry bubble " + event.kind);
      if (event.kind !== "user") {
        const meta = node("div", null, "message-meta");
        const settings = event.settings || settingsByTurn.get(event.turn);
        const model = settings?.model;
        const effort = settings?.effort;
        meta.append(node("span", null, "gem"), node("span", model
          ? `${model}${effort ? " · " + (effortNames[effort] || effort) : ""}` : label));
        if (event.kind === "assistant") meta.append(button("复制", async () => {
          try { await navigator.clipboard.writeText(event.text); toast("已复制"); }
          catch { showModal(node("h2", "回复内容"), node("pre", event.text)); }
        }, "reply-copy"));
        entry.append(meta);
      }
      appendMessage(entry, event, device, task, attached);
      transcript.append(entry);
    }
  }
  flushActivity();
  scroll.append(transcript);
  const transfers = node("section", null, "conversation-files");
  transfers.setAttribute("aria-label", "对话附件");
  renderFilePanels(scroll, transfers, device, task);
  scroll.append(transfers);
  const pending = node("div", null, "pending-requests");
  renderPending(pending, device, task);
  scroll.append(pending);
  if (task.diff) scroll.append(disclosure("查看代码改动", task.diff, "diff", opened));
  if (["queued", "externalRunning", "failed", "interrupted"].includes(task.status)
      && !supersededStatus(task, saved)) scroll.append(status(task));
  detail.append(scroll, buildComposer(device, task));
}

let fileCardPoll = false;
let fileReadError = "";
function openFileIndex(device, task) {
  const panel = node("div", null, "file-index");
  panel.dataset.thread = task.threadId;
  panel.dataset.device = device.id;
  showModal(node("h2", "对话附件"), panel);
}

function renderFilePanels(scroll, container, device, task) {
  const records = conversationFiles(device.id, task.threadId);
  const transcript = scroll.querySelector(".transcript");
  for (const previous of transcript.querySelectorAll("[data-positioned-files]")) previous.remove();
  const panels = [...scroll.querySelectorAll(".inline-attachment")];
  const used = new Set(panels.map((panel) => panel.dataset.attachmentId));
  const render = (target, options) => fileCards(target, device, task, toast, refreshFileCards, options);
  for (const panel of panels) {
    render(panel, { only: panel.dataset.attachmentId, error: fileReadError });
  }
  const batches = new Map();
  for (const file of records) {
    if (file.direction !== "in" || !file.batch) continue;
    if (!batches.has(file.batch)) batches.set(file.batch, []);
    batches.get(file.batch).push(file);
  }
  function positioned(files) {
    const panel = node("div", null, "positioned-files");
    panel.dataset.positionedFiles = "";
    const ids = new Set(files.map((file) => file.id));
    for (const id of ids) used.add(id);
    render(panel, { ids });
    return panel;
  }
  const boundaries = [...transcript.querySelectorAll(".bubble.user")];
  for (const message of boundaries) {
    if (!message.dataset.receivedNames) continue;
    let files = batches.get(message.dataset.batch);
    if (!files && !message.dataset.batch) {
      const names = JSON.parse(message.dataset.receivedNames);
      const time = Number(message.dataset.sentAt);
      const matches = [...batches.values()].filter((batch) => batch.length === names.length
        && batch.every((file, index) => !used.has(file.id) && file.status === "delivered"
          && file.created <= time + 1 && (names[index] === file.name
            || names[index].replace(/ \(\d+\)(?=\.[^./]+$|$)/, "") === file.name)));
      files = matches.at(-1);
    }
    if (files && files.every((file) => !used.has(file.id))) message.append(positioned(files));
  }
  const first = Number(transcript.querySelector("[data-sent-at]")?.dataset.sentAt || 0);
  const pending = new Set();
  for (const file of records) {
    if (used.has(file.id)) continue;
    if (!first) {
      pending.add(file.id);
      continue;
    }
    if (file.created < first - 1) continue;
    const next = boundaries.find((message) => Number(message.dataset.sentAt) > file.created);
    transcript.insertBefore(positioned([file]), next || null);
  }
  render(container, { ids: pending });
  const index = $("modal").querySelector(".file-index");
  if (index?.dataset.thread === task.threadId && index.dataset.device === device.id) {
    render(index, { index: true });
    if (!records.length) index.append(node("p", fileReadError || "这段对话没有附件。", "meta"));
  }
}

function refreshFileCards(fetchLatest = false) {
  if (!reading || !activeView?.task.threadId) return;
  const { device, task } = activeView;
  const container = $("detail").querySelector(".conversation-files");
  const scroll = container?.parentElement;
  if (!scroll) return;
  const atBottom = scroll && scroll.scrollHeight - scroll.scrollTop - scroll.clientHeight < 70;
  renderFilePanels(scroll, container, devices.find((item) => item.id === device.id) || device, task);
  const shortcut = $("detail").querySelector(".open-files");
  const count = Number(container?.dataset.count || 0);
  if (shortcut) shortcut.textContent = count ? "附件 · " + count : "附件";
  let target = focusFile && $("file-" + focusFile);
  if (focusFile && !target && conversationFiles(device.id, task.threadId).some((file) => file.id === focusFile)) {
    openFileIndex(device, task);
    renderFilePanels(scroll, container, device, task);
    target = $("file-index-" + focusFile);
  }
  if (target) {
    focusFile = null;
    target.scrollIntoView({ block: "center" });
  } else if (atBottom) scroll.scrollTop = scroll.scrollHeight;
  if (!fetchLatest || fileCardPoll) return;
  fileCardPoll = true;
  fetchFileCards(device.id, task.threadId).then(() => {
    fileReadError = "";
    refreshFileCards();
  }).catch((error) => {
    fileReadError = "附件加载失败 · " + error.message;
    refreshFileCards();
    if (shortcut?.isConnected) shortcut.textContent = "附件 · 重试";
  })
    .finally(() => { fileCardPoll = false; });
}

function renderPending(container, device, task) {
  const requests = task.pending || [];
  const state = JSON.stringify([device.online, requests]);
  if (container.dataset.state === state) return;
  container.dataset.state = state;
  container.replaceChildren(...requests.map((request) => requestCard(device, task, request)));
}

function requestCard(device, task, request) {
  const data = request.details;
  const card = node("section", null, "card");
  const kind = { commandExecution: "命令审批", fileChange: "文件审批", permissions: "权限审批", input: "Codex 的提问" };
  card.append(node("h3", kind[request.kind] || "待处理"), node("p", now(request.at), "meta"));
  const answer = node("form");
  if (request.kind === "input") {
    for (const [index, question] of (data.questions || []).entries()) {
      const label = node("label", question.question);
      label.htmlFor = "q-" + request.id + "-" + index;
      const input = node(question.options?.length ? "select" : "input");
      if (question.options?.length) options(input, [["", "选择答案"], ...question.options.map((o) => [o.label, o.label])]);
      input.id = label.htmlFor;
      input.name = question.id;
      input.required = true;
      input.maxLength = 2000;
      answer.append(label, input);
    }
    const submit = node("button", "提交回答", "primary");
    submit.disabled = !device.online;
    answer.append(submit);
    answer.onsubmit = (event) => {
      event.preventDefault();
      action(device, { kind: "decision", task: task.id, request: request.id,
        answers: Object.fromEntries(new FormData(answer)) });
    };
    card.append(answer);
    return card;
  }
  for (const [key, label] of Object.entries(fields)) {
    if (data[key] != null) card.append(node("h3", label), node("pre", typeof data[key] === "string" ? data[key] : JSON.stringify(data[key], null, 2)));
  }
  const toolbar = node("div", null, "toolbar");
  for (const [decision, label, css] of [["accept", "仅批准这次", "primary"], ["decline", "拒绝", "danger"]]) {
    const control = button(label, () => action(device, { kind: "decision", task: task.id, request: request.id, decision }), css);
    control.disabled = !device.online || (decision === "accept" ? !request.canAccept : request.canDecline === false);
    toolbar.append(control);
  }
  card.append(toolbar);
  return card;
}

async function refresh() {
  if (polling) return;
  polling = true;
  try {
    const headers = command?.id ? { "X-Command-Id": command.id } : {};
    const state = await api("state", undefined, headers);
    online = true;
    $("initial-status").hidden = true;
    $("login").hidden = true;
    $("console").hidden = false;
    $("network").textContent = "已连接中转";
    devices = state.devices;
    pushKey = state.pushKey;
    if (command?.id && (state.command?.status === "accepted" || state.command?.status === "rejected"
        || state.command?.status === "expired" || Date.now() - command.started > 67000)) {
      const accepted = state.command?.data?.replaced ? "上一轮已结束，已开始处理新消息"
        : state.command?.data?.queued ? "消息已进入电脑上这段对话的队列" : "电脑已接收";
      const stateText = { accepted, rejected: state.command?.result || "电脑拒绝了操作", expired: "操作已过期，请查看任务最新状态" };
      toast(stateText[state.command?.status] || "暂未收到确认，请查看任务状态");
      if (state.command?.status === "accepted") command.onAccepted?.(state.command.data);
      command = null;
    }
    // Keep the focused editor mounted while new events arrive.
    const next = Math.floor(Date.now() / 60000) + JSON.stringify(
      state.devices.map(({seen, online: available, ...rest}) => [available, available ? null : seen, rest]));
    if (next !== fingerprint && isComposing() && activeView) {
      const device = devices.find((item) => item.id === activeView.device.id);
      const pending = $("detail").querySelector(".pending-requests");
      if (device && pending) {
        const task = device.tasks?.find((item) => item.id === selected) || { id: selected };
        renderPending(pending, device, task);
      }
    }
    if (next !== fingerprint && !isComposing()) {
      fingerprint = next;
      const active = render();
      if (reading && active?.device.online && active.task.threadId) {
        const cached = histories.get(historyKey(active.device, active.task.threadId));
        if (!cached?.loading && !cached?.error && (!cached?.loaded
            || cached.updated < versionOf(active.task))) {
          loadHistory(active.device, active.task);
        }
      }
    }
    refreshFileCards(true);
  } catch (error) {
    online = false;
    $("initial-status").textContent = "暂时无法连接中转，正在重试…";
    $("network").textContent = $("login").hidden ? "中转连接已断开" : "";
  } finally {
    polling = false;
  }
}

$("login-form").onsubmit = async (event) => {
  event.preventDefault();
  try {
    await api("login", { key: $("key").value });
    $("key").value = "";
    await refresh();
  } catch (error) { toast(error.message); }
};
$("logout").onclick = async () => {
  activeSpeech?.cancel();
  try {
    await api("logout", {});
    devices = [];
    selected = null;
    selectedDevice = null;
    reading = false;
    initial = true;
    filter = "";
    command = null;
    histories.clear();
    forgetFileDownloads();
    drafts.clear();
    render();
    refresh();
  } catch (error) { toast(error.message); }
};
$("filter").onchange = () => { filter = $("filter").value; render(); };
$("search").oninput = () => render();
$("archived").onchange = () => render();
$("menu").onclick = () => {
  activeSpeech?.cancel();
  if (matchMedia("(max-width: 700px)").matches) reading = !reading && Boolean(activeView);
  else if (activeView) desktopRail = !desktopRail;
  render();
};
document.addEventListener("pointerdown", (event) => {
  for (const panel of document.querySelectorAll(".composer-panel:not([hidden])")) {
    if (!panel.parentElement.contains(event.target)) panel.parentElement.dispatchEvent(new Event("dismiss-picker"));
  }
});
$("quota").onclick = async () => {
  const device = activeView?.device || devices.find((item) => item.online);
  if (!device?.online) return;
  showModal(node("h2", "Codex 用量"), node("p", "正在读取电脑上的账号用量…"));
  try {
    const reply = await queryDevice(device, { kind: "usage" });
    const values = reply?.windows || [];
    if (!$("dialog").open) return;
    showModal(node("h2", "Codex 用量"), ...(values.length ? values.map((window) => {
      const minutes = window.windowDurationMins;
      const name = minutes === 10080 ? "本周用量" : minutes ? `${minutes / 60} 小时窗口` : "当前窗口";
      const text = `${name} · 已用 ${Math.round(window.usedPercent)}%${window.resetsAt ? " · 重置于 " + now(window.resetsAt) : ""}`;
      return node("p", text);
    }) : [node("p", "电脑端当前没有返回用量数据。")]));
  } catch (error) {
    if ($("dialog").open) showModal(node("h2", "Codex 用量"), node("p", error.message));
  }
};
$("close").onclick = () => $("dialog").close();
window.addEventListener("pagehide", () => activeSpeech?.cancel());
$("dialog").addEventListener("close", () => {
  if (activeSpeech && $("dialog").contains(activeSpeech.input)) activeSpeech.cancel();
});
$("pair").onclick = async () => {
  try {
    const reply = await api("pair", {});
    const code = node("pre", reply.code, "pair-code");
    const installer = node("a", "下载 Ubuntu 安装包");
    installer.href = "/downloads/codex-phone_0.2.7_all.deb";
    installer.download = "";
    showModal(node("h2", "添加 Ubuntu 电脑"),
      node("p", "在 Ubuntu 终端运行以下命令，再输入配对码。配对码 5 分钟有效。"),
      installer, node("pre", `codex-phone pair ${location.origin}`), code,
      button("复制配对码", async () => {
        try { await navigator.clipboard.writeText(reply.code); toast("已复制"); }
        catch { toast("请手动选中并复制配对码"); }
      }));
  } catch (error) { toast(error.message); }
};
$("new-task").onclick = () => {
  if (!online) return toast("中转离线");
  const eligible = devices.filter((d) => d.online && (d.projects?.length || d.workspaces?.length));
  if (!eligible.length) return showModal(node("h2", "还没有可用的工作目录"),
    node("p", "可以先在电脑的 Codex 里打开一个项目，或在终端登记一个目录。"),
    node("pre", "codex-phone project 项目名 /项目目录"));
  const form = node("form");
  const target = node("select"), project = node("select"), text = node("textarea");
  const modelBox = node("div", null, "model-inline");
  const draft = newDraft();
  const voiceStatus = node("p", null, "voice-status");
  voiceStatus.setAttribute("role", "status");
  text.required = true;
  text.maxLength = 8000;
  for (const [id, label, input] of [["target", "电脑", target], ["project", "项目", project], ["prompt", "任务指令", text]]) {
    const title = node("label", label);
    title.htmlFor = input.id = id;
    form.append(title, input);
  }
  options(target, eligible.map((d) => [d.id, d.name]));
  if (eligible.some((d) => d.id === filter)) target.value = filter;
  target.onchange = () => {
    const device = eligible.find((d) => d.id === target.value);
    options(project, [...(device.projects || []).map((p) => ["project:" + p, p]),
      ...(device.workspaces || []).map((w) => ["thread:" + w.thread, w.label])]);
    draft.model = "";
    draft.effort = "";
    const row = node("div", null, "composer-row");
    const left = node("div", null, "composer-tools"), right = node("div", null, "composer-tools");
    left.append(voiceInput(text, voiceStatus));
    row.append(left, right);
    modelBox.replaceChildren(voiceStatus, row);
    settingsControls(device, draft, null, modelBox, {left, right});
  };
  target.onchange();
  form.append(modelBox, node("button", "创建并发送", "primary"));
  form.onsubmit = (event) => {
    event.preventDefault();
    if (activeSpeech?.input === text) return toast("请先结束听写");
    const field = project.value.startsWith("thread:") ? "workspaceThread" : "project";
    draft.text = text.value;
    action(eligible.find((d) => d.id === target.value),
      { kind: "start", [field]: project.value.slice(project.value.indexOf(":") + 1), ...outgoingDraft(draft) },
      () => { if ($("modal").contains(form)) $("dialog").close(); });
  };
  showModal(node("h2", "新建 Codex 对话"), form);
};

$("notifications").onclick = async () => {
  if (!pushKey) return toast("中转服务尚未配置 Web Push");
  if (!("serviceWorker" in navigator) || !("PushManager" in window)) return toast("iPhone 请先把网页添加到主屏幕，再从主屏幕打开");
  try {
    await navigator.serviceWorker.register("/sw.js");
    const worker = await navigator.serviceWorker.ready;
    const key = Uint8Array.from(atob(pushKey.replace(/-/g, "+").replace(/_/g, "/")), (ch) => ch.charCodeAt(0));
    const subscription = await worker.pushManager.getSubscription() ||
      await worker.pushManager.subscribe({ userVisibleOnly: true, applicationServerKey: key });
    await api("subscribe", subscription.toJSON());
    toast("通知已启用");
  } catch (error) { toast("启用通知失败 · " + error.message); }
};
refresh();
setInterval(refresh, 2100);
