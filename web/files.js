const chunkSize = 1048576;
export const fileLimit = 300000000;
const storage = new Map();
const inFlight = new Map();
const speeds = new Map();

const el = (tag, text, className) => {
  const element = document.createElement(tag);
  if (text != null) element.textContent = text;
  if (className) element.className = className;
  return element;
};
const keyFor = (device, thread) => device + ":" + thread;
const unique = () => crypto.randomUUID().replaceAll("-", "");
const sha256 = async (buffer) => {
  const bytes = new Uint8Array(await crypto.subtle.digest("SHA-256", buffer));
  return Array.from(bytes, (byte) => byte.toString(16).padStart(2, "0")).join("");
};

async function control(device, fields) {
  const response = await fetch("/api/files/control", {
    method: "POST", credentials: "same-origin", cache: "no-store",
    headers: { "Content-Type": "application/json", "X-Codex-Phone": "1" },
    body: JSON.stringify({ device, ...fields })
  });
  const result = await response.json();
  if (!response.ok) {
    const error = new Error(result.error);
    error.status = response.status;
    throw error;
  }
  return result;
}

function chunk(device, id, offset) {
  return "/api/files/chunk?" + new URLSearchParams({ device, id, offset });
}

async function retryNetwork(work) {
  for (let attempt = 0; ; attempt++) {
    try { return await work(); }
    catch (error) {
      if (attempt >= 2 || (error.status && error.status < 500)) throw error;
      await new Promise((resolve) => setTimeout(resolve, (attempt + 1) * 600));
    }
  }
}

function units(value) {
  return new Intl.NumberFormat("zh-CN", { maximumFractionDigits: 1 })
    .format(value >= 1000000 ? value / 1000000 : value / 1000) + (value >= 1000000 ? " MB" : " KB");
}

function estimate(id, stage, count, size) {
  const key = id + ":" + stage;
  const now = performance.now();
  let sample = speeds.get(key);
  if (!sample || count < sample.count) {
    sample = { count, at: now, rate: 0 };
    speeds.set(key, sample);
  } else if (count > sample.count && now > sample.at) {
    const fresh = (count - sample.count) * 1000 / (now - sample.at);
    sample.rate = sample.rate ? sample.rate * 0.6 + fresh * 0.4 : fresh;
    sample.count = count;
    sample.at = now;
  }
  if (count >= size || sample.rate <= 0 || now - sample.at > 15000) return "";
  const seconds = Math.max(1, Math.ceil((size - count) / sample.rate));
  const duration = seconds >= 60 ? Math.ceil(seconds / 60) + " 分钟" : seconds + " 秒";
  return " · " + units(sample.rate) + "/秒 · 约 " + duration;
}

function metric(file, label, count) {
  const block = el("div", null, "transfer-metric");
  const percent = Math.min(100, Math.floor(count * 100 / file.size));
  block.append(el("p", label + " · " + percent + "% · " + units(count) + " / " + units(file.size)
    + estimate(file.id, label, count, file.size), "meta"));
  const bar = el("progress");
  bar.max = file.size;
  bar.value = count;
  bar.setAttribute("aria-label", label);
  block.append(bar);
  return block;
}

function button(label, action) {
  const result = el("button", label, "quiet");
  result.type = "button";
  result.onclick = action;
  return result;
}

async function upload(device, record, file, refresh, hashes = []) {
  const job = { file, stage: "upload", count: record.received };
  inFlight.set(record.id, job);
  refresh();
  try {
    if (record.name !== file.name || record.size !== file.size) throw new Error("请选择同一份原始文件");
    for (const [index, digest] of hashes.entries()) {
      const bytes = await file.slice(index * chunkSize, (index + 1) * chunkSize).arrayBuffer();
      if (await sha256(bytes) !== digest) throw new Error("所选文件与已经上传的部分不一致");
    }
    while (job.count < file.size) {
      const offset = job.count;
      const data = await file.slice(offset, offset + chunkSize).arrayBuffer();
      const hash = await sha256(data);
      const result = await retryNetwork(async () => {
        const response = await fetch(chunk(device, record.id, offset), {
          method: "POST", credentials: "same-origin", cache: "no-store", body: data,
          headers: { "X-Codex-Phone": "1", "Content-Type": "application/octet-stream", "X-Chunk-SHA256": hash }
        });
        const reply = await response.json();
        if (!response.ok) {
          const error = new Error(reply.error);
          error.status = response.status;
          throw error;
        }
        return reply;
      });
      if (result.received <= offset || result.received > file.size) throw new Error("服务器没有确认这个分块");
      job.count = result.received;
      refresh();
    }
    inFlight.delete(record.id);
  } catch (error) {
    job.error = error.message;
    job.stage = "paused";
  }
  refresh(true);
}

export async function sendFiles(device, thread, files, command, destination, onAccepted, refresh) {
  const id = unique();
  const list = files.map((file) => ({ id: unique(), name: file.name, size: file.size }));
  for (const file of list) {
    if (!file.size || file.size > fileLimit) throw new Error("单个文件须在 300 MB 以内，且不能为空");
  }
  if (!thread) throw new Error("请等这段对话与电脑同步后再发送文件");
  const { files: records } = await retryNetwork(() => control(device, {
    kind: "begin", thread, id, files: list, command, destination
  }));
  const key = keyFor(device, thread);
  storage.set(key, [...(storage.get(key) || []), ...records]);
  onAccepted();
  refresh();
  // Send one file at a time so the phone can show meaningful per-file rates.
  for (const record of records) {
    const index = list.findIndex((file) => file.id === record.id);
    await upload(device, record, files[index], refresh);
  }
}

async function resume(device, file, picked, refresh, notice) {
  try {
    const record = await control(device, { kind: "resume", id: file.id });
    await upload(device, record, picked, refresh, record.hashes);
  } catch (error) { notice(error.message); }
}

async function localDownload(file, selected) {
  if (selected === "preview") return null;
  let directory;
  try {
    if (navigator.storage?.getDirectory) {
      directory = await (await navigator.storage.getDirectory()).getDirectoryHandle("codex-remote", { create: true });
      const handle = await directory.getFileHandle(file.id, { create: true });
      const writer = await handle.createWritable();
      return { writer, handle, directory };
    }
  } catch {
    if (directory) await directory.removeEntry(file.id).catch(() => {});
  }
  return null;
}

async function download(device, file, selected, refresh, notice) {
  const job = { stage: "download", count: 0 };
  inFlight.set(file.id, job);
  refresh();
  const temporary = await localDownload(file, selected);
  const data = [];
  try {
    while (job.count < file.size) {
      const offset = job.count;
      const bytes = await retryNetwork(async () => {
        const response = await fetch(chunk(device, file.id, offset), { credentials: "same-origin", cache: "no-store" });
        if (!response.ok) {
          const error = new Error((await response.json()).error);
          error.status = response.status;
          throw error;
        }
        const buffer = await response.arrayBuffer();
        if (buffer.byteLength !== Math.min(chunkSize, file.size - offset)
            || await sha256(buffer) !== response.headers.get("X-Chunk-SHA256")) throw new Error("文件分块校验失败");
        return buffer;
      });
      if (temporary) await temporary.writer.write(bytes);
      else data.push(bytes);
      job.count += bytes.byteLength;
      refresh();
    }
    if (temporary) await temporary.writer.close();
    const name = file.name.toLowerCase();
    const media = /\.png$/.test(name) ? "image/png" : /\.jpe?g$/.test(name) ? "image/jpeg"
      : /\.gif$/.test(name) ? "image/gif" : /\.webp$/.test(name) ? "image/webp" : "application/octet-stream";
    const result = temporary ? await temporary.handle.getFile() : new Blob(data, { type: media });
    job.url = URL.createObjectURL(result);
    job.cleanup = temporary ? () => temporary.directory.removeEntry(file.id).catch(() => {}) : null;
    job.stage = selected === "preview" ? "preview" : "save";
  } catch (error) {
    if (temporary) {
      await temporary.writer.abort().catch(() => {});
      await temporary.directory.removeEntry(file.id).catch(() => {});
    }
    job.stage = "downloadFailed";
    job.error = "下载失败：" + error.message;
    notice(job.error);
  }
  refresh(true);
}

export function forgetFileDownloads() {
  for (const job of inFlight.values()) {
    if (job.url) URL.revokeObjectURL(job.url);
    job.cleanup?.();
  }
  inFlight.clear();
  storage.clear();
  speeds.clear();
}

export function conversationFiles(device, thread) {
  return storage.get(keyFor(device, thread)) || [];
}

export function fileCards(container, device, task, notice, refresh, options = {}) {
  if (!container || !task?.threadId) return;
  const key = keyFor(device.id, task.threadId);
  const resident = conversationFiles(device.id, task.threadId);
  container.dataset.count = String(resident.length);
  const image = /\.(png|jpe?g|gif|webp)$/i;
  const cards = resident.filter((file) => options.ids ? options.ids.has(file.id)
    : !options.only || file.id === options.only).map((file) => {
    const job = inFlight.get(file.id);
    const card = el("article", null, "file-card");
    card.id = (options.index ? "file-index-" : "file-") + file.id;
    card.append(el("strong", file.name), el("p", units(file.size) + " · "
      + (file.direction === "in" ? "手机发给电脑" : "电脑发给手机"), "meta"));
    const actions = el("div", null, "file-actions");
    const operation = async (kind) => {
      try { await control(device.id, { kind, id: file.id }); refresh(true); }
      catch (error) { notice(error.message); }
    };
    if (file.direction === "in") {
      card.append(metric(file, "手机 → ECS", Math.max(file.received, job?.count || 0)));
      if (file.status === "uploading" && job?.stage !== "upload") {
        card.append(el("p", "上传尚未完成，可从断点继续", "meta"));
        actions.append(button("继续上传", () => {
          if (job?.file) resume(device.id, file, job.file, refresh, notice);
          else {
            const chooser = el("input");
            chooser.type = "file";
            chooser.onchange = () => { if (chooser.files[0]) resume(device.id, file, chooser.files[0], refresh, notice); };
            chooser.click();
          }
        }));
      }
      if (file.status === "ready" || file.status === "delivered" || file.status === "error") {
        card.append(metric(file, "ECS → Ubuntu", file.delivered));
        if (file.status === "ready") card.append(el("p", device.online ? "正在传到电脑" : "等待电脑上线", "meta"));
      }
      if (file.status === "delivered") {
        const state = { waiting: "已到电脑 · 等待同批文件", starting: "已到电脑 · 正在启动 Codex",
          started: "已到电脑 · Codex 已开始处理", submitted: "已到电脑 · 指令已提交给 Codex",
          failed: "已到电脑 · 指令未启动",
          uncertain: "已到电脑 · 请核对任务状态", expired: "已到电脑 · 同批文件已过期" };
        card.append(el("p", state[file.batchStatus] || "已到电脑", "meta"));
        if (file.batchStatus === "failed") actions.append(button("重试执行", async () => {
          try { await control(device.id, { kind: "restart", id: file.batch }); refresh(true); }
          catch (error) { notice(error.message); }
        }));
      }
    } else {
      if (file.status === "uploading" || file.status === "ready") card.append(metric(file, "Ubuntu → ECS", file.received));
      if (file.status === "uploading" && !device.online) card.append(el("p", "等待电脑上线", "meta"));
      if (file.status === "ready") {
        card.append(el("p", "可下载 · " + new Date(file.expires * 1000).toLocaleString() + " 后过期", "meta"));
        if (!job || job.stage === "downloadFailed") {
          actions.append(button(job ? "重试下载" : "下载", () => download(device.id, file, "download", refresh, notice)));
          if (image.test(file.name) && file.size <= 20000000) {
            actions.append(button("预览", () => download(device.id, file, "preview", refresh, notice)));
          }
        }
      }
      if (job?.count != null) card.append(metric(file, "ECS → 手机", job.count));
      if (job?.url) {
        if (job.stage === "preview") {
          const picture = el("img");
          picture.src = job.url;
          picture.alt = file.name;
          card.append(picture);
          actions.append(button("关闭预览", () => {
            URL.revokeObjectURL(job.url);
            inFlight.delete(file.id);
            refresh();
          }));
        }
        const save = el("a", "保存到手机");
        save.href = job.url;
        save.download = file.name;
        actions.append(save);
      }
      if (file.status === "expired" && !job?.url) actions.append(button("重新获取", () => operation("retry")));
    }
    if (file.status === "expired") card.append(el("p", file.direction === "out"
      ? "ECS 副本已过期" : "上传已过期，请重新发送附件", "meta"));
    if (file.status === "error") actions.append(button("重试传输", () => operation("retry")));
    if (file.error || file.batchError || job?.error) card.append(el("p", file.error || file.batchError || job.error, "file-error"));
    if (actions.children.length) card.append(actions);
    return card;
  });
  if (options.only && !cards.length) {
    const message = options.error || (storage.has(key) ? "这份附件暂时不可用" : "正在读取附件…");
    const placeholder = el("div", null, "file-card");
    placeholder.append(el("p", message, "meta"), button("重试加载附件", () => refresh(true)));
    cards.push(placeholder);
  }
  container.replaceChildren(...cards);
}

export async function fetchFileCards(device, thread) {
  if (!thread) return;
  const { files } = await control(device, { kind: "list", thread });
  storage.set(keyFor(device, thread), files);
  return files.length;
}
