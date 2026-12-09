"""Ubuntu connector and local command line for managed Codex threads."""

import argparse
import base64
import binascii
import getpass
import json
import os
import queue
import re
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path
from urllib.parse import urlsplit

from desktop_approval import exchange, socket_dir
from file_agent import FileAgent

ROOT = Path(os.getenv("XDG_STATE_HOME", Path.home() / ".local/state")) / "codex-phone"
CONFIG = ROOT / "device.json"
TASKS = ROOT / "tasks.json"
INBOX = ROOT / "inbox"
POLICY = {"sandbox": "workspace-write", "approvalPolicy": "on-request", "approvalsReviewer": "user"}
APPROVALS = {
    "item/commandExecution/requestApproval", "item/fileChange/requestApproval",
    "item/permissions/requestApproval",
}
END_STATES = {"completed", "interrupted", "failed"}
SAVED_SOURCES = ["cli", "vscode", "exec", "appServer", "unknown"]
HISTORY_LIMIT = 8
RECENT_SECONDS = 5 * 86400
IMAGE_MIME = {"image/png", "image/jpeg", "image/gif", "image/webp"}
TEXT_LIMIT = 48_000
ATTACHMENT_LIMIT = 780_000


class ConnectorError(Exception):
    pass


class RelayError(ConnectorError):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


def atomic_json(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    temp.write_text(json.dumps(data, ensure_ascii=True), encoding="utf-8")
    os.replace(temp, path)


def read_json(path, default=None):
    if not path.exists():
        return default
    return json.loads(path.read_text(encoding="utf-8"))


def url_for(value):
    value = value.strip().rstrip("/")
    parts = urlsplit(value)
    if (parts.path or parts.query or parts.fragment or parts.username or not parts.hostname
            or (parts.scheme != "https" and not (
                parts.scheme == "http" and parts.hostname in ("127.0.0.1", "localhost", "::1")))):
        raise ConnectorError("需要 HTTPS 地址，本机测试可用 loopback HTTP")
    return value


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def send(url, path, body, token=None):
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    request = urllib.request.Request(url + path, json.dumps(body, ensure_ascii=False).encode(), headers)
    try:
        with urllib.request.build_opener(NoRedirect()).open(request, timeout=8) as response:
            return json.load(response)
    except urllib.error.HTTPError as error:
        try:
            message = json.load(error)["error"]
        except (ValueError, KeyError):
            message = f"HTTP {error.code}"
        raise RelayError(error.code, message) from None


def login_token(device, new_token=None):
    if new_token is None and os.environ.get("CODEX_PHONE_DEVICE_TOKEN"):
        return os.environ["CODEX_PHONE_DEVICE_TOKEN"]
    action = ["lookup"] if new_token is None else ["store", "--label=Codex Phone device"]
    try:
        proc = subprocess.run(["secret-tool", *action, "application", "codex-phone", "device", device],
                              input=new_token, text=True, capture_output=True, timeout=120)
    except (FileNotFoundError, subprocess.TimeoutExpired):
        raise ConnectorError("请解锁 Ubuntu 密钥环并确认已安装 secret-tool") from None
    if proc.returncode:
        raise ConnectorError("无法访问 Ubuntu 密钥环，请解锁后重试")
    return proc.stdout.strip()


def clip(value, limit=3000):
    if not isinstance(value, str):
        value = json.dumps(value, ensure_ascii=False) if value is not None else ""
    return value[:limit] + ("\n…（已截断）" if len(value) > limit else "")

def describe_failure(message):
    if "workspace routing discovery timed out" in message.lower():
        return "Codex 在准备工作区或整理长对话上下文时超时。这一轮已失败，可以重新发送。"
    return message


def text_input(value):
    if not isinstance(value, str) or not value.strip() or len(value) > 8000:
        raise ConnectorError("请输入 1–8000 字的指令")
    return [{"type": "text", "text": value.strip(), "text_elements": []}]

def command_input(command):
    value = command["text"]
    files = command.get("attachments") or []
    if not isinstance(value, str) or len(value) > 8000 or not isinstance(files, list) or len(files) > 4:
        raise ConnectorError("指令或附件数量超出限制")
    value = value.strip()
    inputs = []
    names = []
    total = 0
    for file in files:
        name = file["name"]
        mime = file["type"]
        raw = file["data"]
        if not isinstance(name, str) or not name.strip() or len(name) > 180 or not isinstance(raw, str):
            raise ConnectorError("无效附件")
        name = Path(name).name.replace("\n", " ").replace("\r", " ")
        total += len(raw.encode())
        if total > ATTACHMENT_LIMIT:
            raise ConnectorError("附件总大小超出限制")
        if mime in IMAGE_MIME:
            try:
                decoded = base64.b64decode(raw, validate=True)
            except (ValueError, binascii.Error) as error:
                raise ConnectorError("图片附件无法读取") from error
            if not decoded or len(decoded) > 540_000:
                raise ConnectorError("图片大小超出限制")
            inputs.append({"type": "image", "url": f"data:{mime};base64,{raw}"})
        elif mime == "text/plain" and 0 < len(raw.encode()) <= TEXT_LIMIT and "\x00" not in raw:
            inputs.extend(text_input(f"附件 {name}"))
            inputs.append({"type": "text", "text": raw, "text_elements": []})
        else:
            raise ConnectorError("仅支持 PNG、JPEG、GIF、WebP 图片和 UTF-8 文本")
        names.append(name)
    if not value and not names:
        raise ConnectorError("请输入指令或添加附件")
    summary = "\n".join(([value] if value else []) + ["附件：" + name for name in names])
    return text_input(value or "请查看所附内容。") + inputs, summary


def rollout_has_writer(path, own_pid):
    if not path:
        return False
    target = os.path.realpath(path)
    processes = {}
    for process in Path("/proc").iterdir():
        try:
            if not process.name.isdigit() or process.stat().st_uid != os.getuid():
                continue
            status = (process / "stat").read_text().rpartition(")")[2].split()
            processes[int(process.name)] = (process, int(status[1]))
        except (OSError, ValueError, IndexError):
            continue
    owned = {own_pid}
    while True:
        children = {pid for pid, (_, parent) in processes.items() if parent in owned} - owned
        if not children:
            break
        owned.update(children)
    for pid, (process, _) in processes.items():
        if pid in owned:
            continue
        try:
            for fd in (process / "fd").iterdir():
                try:
                    if os.readlink(fd) != target:
                        continue
                    info = (process / "fdinfo" / fd.name).read_text()
                    for line in info.splitlines():
                        if line.startswith("flags:") and int(line.partition(":")[2].strip(), 8) & os.O_ACCMODE:
                            return True
                except (OSError, ValueError):
                    continue
        except OSError:
            continue
    return False


def rollout_turn_states(path, turn_ids):
    """Read recent durable lifecycle evidence without loading the full rollout."""
    if not path or not turn_ids:
        return {}
    try:
        with open(path, "rb") as stream:
            size = stream.seek(0, os.SEEK_END)
            stream.seek(max(0, size - 2_000_000))
            if size > 2_000_000:
                stream.readline()
            lines = stream.read().splitlines()
    except OSError:
        return {}
    states_by_event = {"task_started": "inProgress", "task_complete": "completed",
                       "turn_aborted": "interrupted"}
    markers = tuple(f'"{event}"'.encode() for event in states_by_event)
    states = {}
    for line in reversed(lines):
        if not any(marker in line for marker in markers):
            continue
        try:
            row = json.loads(line)
            event = row.get("payload", {})
            turn = event.get("turn_id")
            state = states_by_event.get(event.get("type"))
            if row.get("type") == "event_msg" and turn in turn_ids and state:
                states.setdefault(turn, state)
                if len(states) == len(turn_ids):
                    break
        except (ValueError, AttributeError, TypeError):
            continue
    return states


def history_events(turn):
    summary = None
    if turn.get("durationMs"):
        seconds = max(1, round(turn["durationMs"] / 1000))
        summary = {"kind": "summary", "text": f"用时 {seconds} 秒", "turn": turn["id"],
                   "at": turn.get("completedAt") or 0}
    for item in turn.get("items", []):
        kind = item.get("type")
        if kind == "userMessage":
            value = "\n".join(part.get("text", "") if part.get("type") == "text" else "[附件]"
                              for part in item.get("content", []))
            label = "user"
        elif kind in ("agentMessage", "plan"):
            if summary:
                yield summary
                summary = None
            label, value = "assistant", item.get("text")
        elif kind == "commandExecution":
            label = "command"
            value = f"退出码 {item.get('exitCode', '未知')} · {item.get('command', '')}\n"
            value += item.get("aggregatedOutput") or ""
        elif kind == "fileChange":
            label, value = "files", "\n".join(change["path"] for change in item.get("changes", []))
        else:
            continue
        if value:
            # History is fetched one selected conversation and one page at a time.
            yield {"kind": label, "text": clip(value, 8000), "item": item.get("id"),
                   "clientId": item.get("clientId"), "turn": turn["id"],
                   "at": (item.get("startedAtMs") or item.get("completedAtMs") or 0) / 1000
                   or turn.get("startedAt") or turn.get("completedAt") or 0}
    error = (turn.get("error") or {}).get("message")
    if turn.get("status") == "failed" and error:
        yield {"kind": "error", "text": clip(describe_failure(error)), "turn": turn["id"],
               "at": turn.get("completedAt") or 0}


PROXY_VARS = {"HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY"}


def vscode_runtime():
    """Use the active same-user OpenAI VS Code extension's local connection profile."""
    candidates = sorted((p for p in Path("/proc").iterdir() if p.name.isdigit()),
                        key=lambda p: int(p.name), reverse=True)
    for process in candidates:
        try:
            if process.stat().st_uid != os.getuid():
                continue
            executable = Path(os.readlink(process / "exe"))
            extension = next((p for p in executable.parents if p.name.startswith("openai.chatgpt-")), None)
            if not extension or b"app-server" not in (process / "cmdline").read_bytes().split(b"\0"):
                continue
            manifest = read_json(extension / "package.json", {})
            if (manifest.get("publisher"), manifest.get("name")) != ("openai", "chatgpt"):
                continue
            profile = {}
            for entry in (process / "environ").read_bytes().split(b"\0"):
                key, _, value = entry.partition(b"=")
                name = os.fsdecode(key)
                if name.upper() in PROXY_VARS or name in {"CODEX_HOME", "CODEX_INTERNAL_ORIGINATOR_OVERRIDE"}:
                    profile[name] = os.fsdecode(value)
            return str(executable), profile
        except (OSError, ValueError):
            continue
    return None


class AppServer:
    def __init__(self, executable, callback, desktop_env=None):
        self.callback = callback
        resolved = shutil.which(executable, path=os.environ["PATH"])
        if not resolved:
            raise ConnectorError("找不到 Codex CLI，请先安装并登录 Codex")
        env = {key: value for key, value in os.environ.items() if not key.startswith("CODEX_PHONE_")}
        if desktop_env is not None:
            env = {key: value for key, value in env.items() if key.upper() not in PROXY_VARS}
            env.update(desktop_env)
        env["PATH"] = os.pathsep.join((str(Path(resolved).parent), env["PATH"]))
        self.process = subprocess.Popen([resolved, "app-server", "-c", "thread_unload_delay_secs=1",
                                         "--listen", "stdio://"],
                                        stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                        stderr=subprocess.DEVNULL, text=True, encoding="utf-8", env=env)
        self.messages = queue.Queue()
        self.serial = 0
        threading.Thread(target=self.read, daemon=True).start()

    def initialize(self):
        self.call("initialize", {"clientInfo": {"name": "codex_phone", "version": "0.2.7"},
                                 "capabilities": {"experimentalApi": True}})
        self.write({"method": "initialized"})

    def read(self):
        try:
            for line in self.process.stdout:
                try:
                    self.messages.put(json.loads(line))
                except ValueError:
                    continue
        finally:
            self.messages.put(None)

    def write(self, message):
        if self.process.poll() is not None:
            raise ConnectorError("Codex 进程已退出")
        try:
            self.process.stdin.write(json.dumps(message) + "\n")
            self.process.stdin.flush()
        except BrokenPipeError:
            raise ConnectorError("Codex 进程已断开") from None

    def call(self, method, params, timeout=12):
        self.serial += 1
        request = self.serial
        self.write({"id": request, "method": method, "params": params})
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                msg = self.messages.get(timeout=max(0, deadline - time.monotonic()))
            except queue.Empty:
                break
            if msg is None:
                raise ConnectorError("Codex 进程已退出")
            if "method" in msg:
                self.callback(msg)
            elif msg.get("id") == request:
                if "error" in msg:
                    raise ConnectorError(clip(msg["error"].get("message"), 300))
                return msg["result"]
        raise ConnectorError("Codex 响应超时，请查看任务状态")

    def drain(self):
        while True:
            try:
                msg = self.messages.get_nowait()
            except queue.Empty:
                return
            if msg is None:
                raise ConnectorError("Codex 进程已退出")
            if "method" in msg:
                self.callback(msg)

    def close(self):
        if self.process.poll() is None:
            self.process.terminate()
            try:
                self.process.wait(timeout=3)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait()


class Connector:
    def __init__(self, config):
        self.config = config
        self.tasks = {item["id"]: item for item in read_json(TASKS, [])}
        self.pending = {}
        self.desktop_cards = {}
        self.loaded = set()
        self.release = set()
        self.acks = []
        self.app = None
        self.dirty = True
        self.last_sync = 0
        self.last_catalog = -float("inf")
        self.last_models = -float("inf")
        self.last_usage = -float("inf")
        self.desktop = None
        self.last_queue = -float("inf")
        self.catalog = {}
        self.models = {}
        self.usage = []
        self.mark_interrupted()

    def mark_interrupted(self):
        for task in self.tasks.values():
            if task["status"] in ("running", "starting"):
                task.update(status="interrupted", finished=time.time())
                self.event(task, "error", "Codex 进程已停止，可继续这个会话。")
            task["pending"] = []
        self.pending.clear()
        self.loaded.clear()
        self.release.clear()
        self.dirty = True

    def event(self, task, kind, value, item_id=None, turn_id=None):
        events = task["events"]
        if item_id is not None and events and events[-1].get("item") == item_id:
            events[-1]["text"] = clip(value, 6000)
        else:
            events.append({"kind": kind, "text": clip(value, 6000), "at": time.time(),
                           "item": item_id, "turn": turn_id or task.get("turn")})
            if kind == "assistant" and task.get("activeSettings"):
                events[-1]["settings"] = task["activeSettings"]
            del events[:-80]
        task["updated"] = time.time()
        self.dirty = True
        return events[-1]

    def task_for(self, thread):
        return next((task for task in self.tasks.values() if task.get("thread") == thread), None)

    def remove_pending(self, key):
        if key in self.pending:
            task, _msg = self.pending.pop(key)
            task["pending"] = [item for item in task["pending"] if item["id"] != key]
            self.dirty = True

    def callback(self, msg):
        method = msg["method"]
        params = msg.get("params") or {}
        task = self.task_for(params.get("threadId")) if params.get("threadId") else None
        if "id" in msg:
            self.request(task, msg)
            return
        if method == "account/rateLimits/updated":
            self.update_usage(list((params.get("rateLimitsByLimitId") or {}).values()) or [params.get("rateLimits")])
        elif task and method == "thread/tokenUsage/updated":
            usage = params.get("tokenUsage") or {}
            task["context"] = {"used": (usage.get("last") or {}).get("totalTokens"),
                               "limit": usage.get("modelContextWindow")}
            self.dirty = True
        elif method == "thread/closed":
            self.loaded.discard(params.get("threadId"))
        elif method == "serverRequest/resolved":
            for key, (owner, request) in list(self.pending.items()):
                if owner is task and request["id"] == params.get("requestId"):
                    self.remove_pending(key)
        elif task and method == "turn/started":
            task.update(turn=params["turn"]["id"], status="running", finished=None)
            self.dirty = True
        elif task and method == "turn/completed":
            turn = params["turn"]
            status = turn["status"]
            if status not in END_STATES:
                status = "failed"
            if task.get("turn") in (None, turn["id"]):
                task.update(turn=turn["id"], status=status, finished=turn.get("completedAt") or time.time(),
                            completion=turn["id"])
                if turn.get("durationMs"):
                    elapsed = max(1, round(turn["durationMs"] / 1000))
                    self.event(task, "summary", f"用时 {elapsed} 秒", turn_id=turn["id"])
                for key, (owner, _) in list(self.pending.items()):
                    if owner is task:
                        self.remove_pending(key)
                self.event(task, status, describe_failure((turn.get("error") or {}).get("message") or ""))
                self.release.add(task["thread"])
        elif task and method == "item/agentMessage/delta":
            item_id = params["itemId"]
            old = next((event["text"] for event in reversed(task["events"]) if event["item"] == item_id), "")
            if len(old) < 6000:
                self.event(task, "assistant", old + params["delta"], item_id, params.get("turnId"))
        elif task and method in ("item/started", "item/completed"):
            self.item(task, params["item"], method == "item/completed")
        elif task and method == "item/fileChange/patchUpdated":
            self.files_changed(task, params["itemId"], params["changes"])
        elif task and method == "turn/diff/updated":
            task["diff"] = clip(params.get("diff"), 12000)
            self.dirty = True

    def item(self, task, item, complete):
        kind = item["type"]
        if kind == "agentMessage" and complete:
            item_id = item["id"]
            if not any(event["item"] == item_id and event["text"] == item["text"]
                       for event in task["events"]):
                self.event(task, "assistant", item["text"], item_id)
        elif kind == "commandExecution":
            if complete:
                label = f"退出码 {item.get('exitCode', '未知')} · {item.get('command', '')}"
                self.event(task, "command", f"{label}\n{item.get('aggregatedOutput') or ''}")
            else:
                self.event(task, "progress", item.get("command"))
        elif kind == "fileChange" and item.get("changes"):
            self.files_changed(task, item["id"], item["changes"])

    def files_changed(self, task, item_id, changes):
        files = "\n".join(entry["path"] for entry in changes)
        if not files:
            return
        self.event(task, "files", files, item_id)
        for card in task["pending"]:
            msg = self.pending[card["id"]][1]
            if card["kind"] == "fileChange" and msg["params"]["itemId"] == item_id:
                card["details"]["changes"] = clip(files, 6000)
                card["canAccept"] = len(files) <= 6000

    def request(self, task, msg):
        method = msg["method"]
        params = msg.get("params") or {}
        secret_input = method == "item/tool/requestUserInput" and any(
            question.get("isSecret") for question in params.get("questions", []))
        if not task or secret_input or method not in APPROVALS | {"item/tool/requestUserInput"}:
            self.app.write({"id": msg["id"], "error": {"code": -32601,
                            "message": "Request is outside the supported managed task flow"}})
            if task:
                message = "此会话要求输入密钥，请使用本机流程。" if secret_input else (
                    "当前连接器不支持的 Codex 请求 · " + method)
                self.event(task, "error", message)
            return
        key = uuid.uuid4().hex
        detail = {field: params[field] for field in (
            "reason", "command", "cwd", "networkApprovalContext", "additionalPermissions",
            "grantRoot", "permissions", "questions", "availableDecisions") if params.get(field) is not None}
        if method == "item/commandExecution/requestApproval" and params.get("kind") not in (None, "command"):
            detail["actionKind"] = params["kind"]
        if method == "item/fileChange/requestApproval":
            changes = next((event["text"] for event in reversed(task["events"])
                            if event["item"] == params["itemId"]), None)
            if changes:
                detail["changes"] = changes
        detail = {k: clip(v, 16000) if k == "command" else v for k, v in detail.items()}
        can_accept = ("…（已截断）" not in detail.get("command", "")
                      and "accept" in (detail.get("availableDecisions") or ["accept"])
                      and (method != "item/commandExecution/requestApproval"
                           or bool(detail.get("command") or detail.get("networkApprovalContext"))
                           and params.get("kind") in (None, "command"))
                      and (method != "item/fileChange/requestApproval"
                           or ("…（已截断）" not in detail.get("changes", "")
                               and bool(detail.get("changes") or detail.get("grantRoot")))))
        task["pending"].append({"id": key, "kind": "input" if method.endswith("requestUserInput")
                                else method.split("/")[1], "details": detail,
                                "canAccept": can_accept, "at": time.time()})
        self.pending[key] = task, msg
        self.dirty = True

    def decision(self, task, command):
        key = command["request"]
        entry = self.pending.get(key)
        if not entry or entry[0] is not task:
            raise ConnectorError("审批或提问已失效")
        _, msg = entry
        params = msg["params"]
        if msg["method"] == "item/tool/requestUserInput":
            answers = command.get("answers", {})
            result = {"answers": {q["id"]: {"answers": [answers[q["id"]][:2000]]}
                                  for q in params["questions"] if isinstance(answers.get(q["id"]), str)}}
            if len(result["answers"]) != len(params["questions"]):
                raise ConnectorError("请回答全部问题")
        else:
            decision = command["decision"]
            if decision not in ("accept", "decline"):
                raise ConnectorError("无效审批决定")
            card = next(item for item in task["pending"] if item["id"] == key)
            if decision == "accept" and not card["canAccept"]:
                raise ConnectorError("此请求无法从手机完整确认")
            if msg["method"] == "item/permissions/requestApproval":
                result = {"permissions": params["permissions"] if decision == "accept" else {}, "scope": "turn"}
            else:
                result = {"decision": decision}
        self.app.write({"id": msg["id"], "result": result})
        self.remove_pending(key)
        self.event(task, "progress", "已提交回答" if "answers" in result else
                   "已批准" if command.get("decision") == "accept" else "已拒绝")

    def ensure_app(self):
        if self.app and self.app.process.poll() is None:
            return
        self.desktop = self.discover_desktop() or self.desktop
        executable, profile = self.desktop or (self.config.get("codex", "codex"), None)
        self.app = AppServer(executable, self.callback, profile)
        try:
            self.app.initialize()
        except ConnectorError:
            self.app.close()
            self.app = None
            raise

    def refresh_catalog(self):
        self.ensure_app()
        catalog = {}
        for archived in (False, True):
            params = {"archived": archived, "limit": 80, "sortKey": "updated_at",
                      "modelProviders": [], "sourceKinds": SAVED_SOURCES}
            seen_cursors = set()
            while True:
                page = self.app.call("thread/list", params)
                for thread in page.get("data", []):
                    if thread.get("ephemeral") or thread.get("parentThreadId"):
                        continue
                    cwd = thread.get("cwd")
                    if not isinstance(cwd, str):
                        continue
                    title = thread.get("name") or thread.get("preview") or "未命名对话"
                    rollout = thread.get("path")
                    try:
                        revision = int(Path(rollout).stat().st_mtime) if rollout else 0
                    except OSError:
                        revision = 0
                    catalog[thread["id"]] = {
                        "id": thread["id"], "title": clip(title.splitlines()[0], 128),
                        "project": Path(cwd).name or cwd, "cwd": cwd, "path": rollout,
                        "archived": archived, "updated": thread.get("recencyAt") or thread["updatedAt"],
                        "provider": thread.get("modelProvider"), "revision": revision,
                        "model": thread.get("model"), "effort": thread.get("reasoningEffort"),
                    }
                cursor = page.get("nextCursor")
                if not cursor or cursor in seen_cursors:
                    break
                params["cursor"] = cursor
                seen_cursors.add(cursor)
        if self.catalog != catalog:
            self.catalog = catalog
            self.dirty = True

    def discover_desktop(self):
        return vscode_runtime() if self.config.get("desktopIntegration", True) else None

    def refresh_models(self):
        desktop = self.discover_desktop()
        if (desktop is not None and desktop != self.desktop and self.app and not self.pending
                and not any(t["status"] in ("running", "starting") for t in self.tasks.values())):
            self.app.close()
            self.app = None
            self.loaded.clear()
            self.release.clear()
            self.desktop = desktop
            self.last_usage = -float("inf")
        self.ensure_app()
        models = {}
        params = {"includeHidden": False, "limit": 80}
        while True:
            page = self.app.call("model/list", params, timeout=6)
            for model in page.get("data", []):
                if model.get("hidden") or not model.get("model"):
                    continue
                name = model.get("displayName") or model["model"]
                efforts = [option["reasoningEffort"] for option in model.get("supportedReasoningEfforts", [])]
                models[model["model"]] = {
                    "id": model["model"], "name": name, "efforts": efforts,
                    "defaultEffort": model.get("defaultReasoningEffort"),
                    "image": "image" in model.get("inputModalities", []), "default": bool(model.get("isDefault")),
                }
            cursor = page.get("nextCursor")
            if not cursor or cursor == params.get("cursor"):
                break
            params["cursor"] = cursor
        if models != self.models:
            self.models = models
            self.dirty = True

    def turn_settings(self, command):
        model_id, effort = command.get("model"), command.get("effort")
        reviewer = command.get("reviewer", "user")
        if reviewer not in ("user", "auto_review"):
            raise ConnectorError("无效的审批方式")
        settings = {"approvalsReviewer": reviewer}
        if model_id:
            if not self.models:
                self.refresh_models()
            model = self.models.get(model_id)
            if model is None:
                raise ConnectorError("所选模型当前不在电脑的 Codex 模型列表中")
            if effort and effort not in model["efforts"]:
                raise ConnectorError("所选模型不支持这个思考深度")
            if not model["image"] and any(file["type"] in IMAGE_MIME for file in command.get("attachments", [])):
                raise ConnectorError("所选模型不支持图片附件")
            settings["model"] = model_id
            if effort:
                settings["effort"] = effort
        elif effort:
            raise ConnectorError("请先选择模型，再选择思考深度")
        return settings

    def update_usage(self, buckets):
        candidates = [bucket for bucket in buckets if isinstance(bucket, dict)]
        bucket = next((item for item in candidates if item.get("limitId") == "codex"),
                      candidates[0] if candidates else {})
        windows = []
        for name in ("primary", "secondary"):
            window = bucket.get(name) or {}
            if isinstance(window.get("usedPercent"), (int, float)):
                windows.append({field: window.get(field) for field in
                                ("usedPercent", "windowDurationMins", "resetsAt")})
        if windows != self.usage:
            self.usage = windows
            self.dirty = True

    def refresh_usage(self):
        self.ensure_app()
        self.last_usage = time.monotonic()
        result = self.app.call("account/rateLimits/read", {}, timeout=9)
        self.update_usage(list((result.get("rateLimitsByLimitId") or {}).values()) or [result.get("rateLimits")])
        return {"windows": self.usage}

    def history(self, command):
        thread = command.get("thread")
        if thread not in self.catalog and self.task_for(thread) is None:
            raise ConnectorError("本机未找到这段 Codex 对话")
        self.ensure_app()
        params = {"threadId": thread, "limit": HISTORY_LIMIT, "itemsView": "full"}
        if command.get("cursor"):
            params["cursor"] = command["cursor"]
        page = self.app.call("thread/turns/list", params)
        data = self.reconcile_desktop_turns(thread, page.get("data", []))
        managed = self.task_for(thread)
        turns = [turn for turn in reversed(data)
                 if turn.get("status") != "inProgress" or not managed or managed["status"] != "running"]
        messages = [event for turn in turns for event in history_events(turn)]
        while len(json.dumps(messages, ensure_ascii=False).encode()) > 720_000:
            # Keep user and assistant messages before tool output on unusually large pages.
            index = next((i for i, event in enumerate(messages)
                          if event["kind"] not in {"user", "assistant"}), 0)
            messages.pop(index)
        latest = next(iter(data), None)
        return {"events": messages, "cursor": page.get("nextCursor"),
                "latestTurn": {"id": latest["id"], "status": latest["status"]} if latest else None,
                "turns": [turn["id"] for turn in turns if turn.get("status") != "inProgress"]}

    def reconcile_desktop_turns(self, thread, turns):
        if thread in self.loaded:
            return turns
        suspect = {turn["id"] for turn in turns if turn.get("status") == "interrupted"}
        path = self.catalog.get(thread, {}).get("path")
        states = rollout_turn_states(path, suspect)
        if "inProgress" in states.values() and not rollout_has_writer(path, self.app.process.pid):
            states = {key: state for key, state in states.items() if state != "inProgress"}
        return [{**turn, "status": states[turn["id"]]} if turn["id"] in states else turn for turn in turns]

    def import_task(self, thread_id):
        thread = self.catalog.get(thread_id)
        if not thread:
            raise ConnectorError("本机未找到这段 Codex 对话")
        task = self.task_for(thread_id)
        if task:
            return task
        self.make_room()
        task = {"id": thread_id, "thread": thread_id, "title": thread["title"], "project": thread["project"],
                "cwd": thread["cwd"], "updated": thread["updated"], "events": [], "pending": [],
                "status": "idle", "imported": True}
        self.tasks[thread_id] = task
        return task

    def check_desktop_settings(self, task, command):
        saved = self.catalog.get(task["thread"], {})
        if ((command.get("model") and command["model"] != saved.get("model"))
                or (command.get("effort") and command["effort"] != saved.get("effort"))
                or command.get("reviewer") == "auto_review"):
            raise ConnectorError("电脑端正在打开此对话。请先选择「跟随电脑」并使用逐次确认，再发送")

    def queue_desktop_message(self, task, command, inputs, summary):
        self.check_desktop_settings(task, command)
        client_id = str(uuid.UUID(command["id"]))
        submitted = self.app.call("thread/queue/add", {"threadId": task["thread"],
                                  "input": inputs, "clientUserMessageId": client_id})["queuedSubmission"]
        task.setdefault("desktopQueue", []).append({"clientId": client_id, "id": submitted["id"]})
        task.update(status="queued", finished=None)
        entry = self.event(task, "user", summary)
        entry["clientId"] = client_id
        entry["turn"] = None
        return {"queued": True}

    def desktop_turn(self, thread):
        if not self.config.get("desktopApprovals", self.config.get("desktopIntegration", True)):
            return None
        try:
            paths = sorted(socket_dir().glob("ide-*.sock"))
        except OSError:
            return None
        for path in paths:
            try:
                turn = exchange(path, {"kind": "active", "thread": thread}).get("turn")
            except (OSError, ValueError):
                continue
            if turn:
                return path, turn
        return None

    def replace_desktop_turn(self, task, command, inputs, owner):
        self.check_desktop_settings(task, command)
        path, turn = owner
        try:
            result = exchange(path, {"kind": "replace", "thread": task["thread"],
                                     "turn": turn, "input": inputs}, timeout=25)
        except (OSError, ValueError):
            raise ConnectorError("电脑未确认这次中断，请先查看对话状态") from None
        if not result.get("ok"):
            raise ConnectorError(result.get("error") or "当前执行已变化，请确认后重发")
        return {"replaced": True}

    def replace_managed_turn(self, task, command, inputs, summary):
        settings = self.turn_settings(command)
        turn = task.get("turn")
        if not turn:
            raise ConnectorError("当前任务刚开始，请稍后重发")
        self.app.call("turn/interrupt", {"threadId": task["thread"], "turnId": turn}, timeout=5)
        deadline = time.monotonic() + 8
        while task["status"] == "running" and task.get("turn") == turn and time.monotonic() < deadline:
            self.app.drain()
            if task["status"] == "running" and task.get("turn") == turn:
                time.sleep(0.05)
        if task.get("turn") != turn or task["status"] not in END_STATES:
            raise ConnectorError("上一轮尚未停止，新消息暂未提交")
        self.release.discard(task["thread"])
        self.start_turn(task, inputs, summary, settings)
        return {"replaced": True}

    def check_unbridged_turn(self, thread):
        page = self.app.call("thread/turns/list", {"threadId": thread, "limit": 1, "itemsView": "summary"})
        if any(turn.get("status") == "inProgress" for turn in page.get("data", [])):
            raise ConnectorError("电脑端正在执行，当前客户端未连接中断通道。新消息未提交")

    def monitor_desktop_queue(self):
        for task in self.tasks.values():
            queue = task.get("desktopQueue")
            if not queue:
                continue
            thread = task["thread"]
            turns = self.app.call("thread/turns/list", {"threadId": thread, "limit": 8,
                                  "itemsView": "full"}, timeout=4)["data"]
            turns = self.reconcile_desktop_turns(thread, turns)
            found = {item.get("clientId"): turn for turn in turns for item in turn.get("items", [])
                     if item.get("clientId")}
            for entry in queue:
                turn = found.get(entry["clientId"])
                if not turn:
                    continue
                state = turn["status"]
                if state in END_STATES:
                    entry["done"] = True
                    if state == "failed":
                        reason = (turn.get("error") or {}).get("message") or ""
                        self.event(task, "error", describe_failure(reason), turn_id=turn["id"])
                    task.update(finished=turn.get("completedAt") or time.time(), completion=turn["id"])
                status = ("running" if thread in self.loaded else "externalRunning") if state == "inProgress" else state
                if task["status"] != status:
                    task.update(status=status, updated=time.time())
                    self.dirty = True
            remaining = [entry for entry in queue if not entry.get("done")]
            task["desktopQueue"] = remaining
            if remaining and not any(entry["clientId"] in found for entry in remaining):
                task["status"] = "queued"
                saved = self.catalog.get(thread, {})
                if not rollout_has_writer(saved.get("path"), self.app.process.pid):
                    queued = self.app.call("thread/queue/list", {"threadId": thread, "limit": 30}, timeout=4)["data"]
                    if any(item["id"] == remaining[0]["id"] for item in queued) and thread not in self.loaded:
                        self.resume_task(task, saved)
            if remaining != queue:
                self.dirty = True

    def action(self, command):
        kind = command["kind"]
        if kind == "start":
            return self.start(command)
        if kind == "history":
            return self.history(command)
        if kind == "usage":
            return self.refresh_usage()
        if kind == "decision" and command.get("request") in self.desktop_cards:
            path, card = self.desktop_cards[command["request"]]
            task = self.task_for(card["thread"])
            if command.get("task") != (task["id"] if task else card["thread"]):
                raise ConnectorError("审批与当前对话不匹配")
            try:
                result = exchange(path, {"kind": "decision", "id": card["id"],
                                         "thread": card["thread"], "decision": command.get("decision")})
            except (OSError, ValueError):
                raise ConnectorError("电脑端审批通道已断开，请在电脑上确认当前状态") from None
            if not result.get("ok"):
                raise ConnectorError("此审批已处理或无法从手机确认")
            self.desktop_cards.pop(card["id"], None)
            return
        task = self.tasks.get(command.get("task"))
        if not task and kind == "message" and command.get("thread"):
            task = self.import_task(command["thread"])
        if not task:
            raise ConnectorError("任务不存在")
        if kind == "decision":
            self.decision(task, command)
        elif kind == "interrupt":
            if task["status"] != "running" or not task.get("turn"):
                raise ConnectorError("任务当前未运行")
            self.app.call("turn/interrupt", {"threadId": task["thread"], "turnId": task["turn"]})
        elif kind == "message":
            inputs, summary = command_input(command)
            self.ensure_app()
            saved = self.catalog.get(task["thread"], {})
            replace_running = command.get("replaceRunning") is True
            if replace_running:
                owner = self.desktop_turn(task["thread"])
                if owner:
                    return self.replace_desktop_turn(task, command, inputs, owner)
            if task["status"] in {"queued", "externalRunning"} or (
                    task["status"] != "running" and rollout_has_writer(saved.get("path"), self.app.process.pid)):
                if replace_running:
                    self.check_unbridged_turn(task["thread"])
                return self.queue_desktop_message(task, command, inputs, summary)
            if task["status"] == "running":
                if replace_running:
                    return self.replace_managed_turn(task, command, inputs, summary)
                self.app.call("turn/steer", {"threadId": task["thread"],
                              "expectedTurnId": task["turn"], "input": inputs})
                self.event(task, "user", summary)
            elif task["status"] in END_STATES | {"idle"}:
                self.start_turn(task, inputs, summary, self.turn_settings(command))
            else:
                raise ConnectorError("任务正在启动，请稍后再发送")
        else:
            raise ConnectorError("不支持该操作")

    def make_room(self):
        if len(self.tasks) >= 40:
            ended = [task for task in self.tasks.values() if task["status"] in END_STATES | {"idle"}]
            if not ended:
                raise ConnectorError("当前任务已达上限")
            del self.tasks[min(ended, key=lambda task: task["updated"])["id"]]

    def resume_task(self, task, saved):
        thread = task["thread"]
        path = task["cwd"] if task.get("imported") else self.config["projects"].get(task["project"])
        if path != task["cwd"] or not Path(path).is_dir():
            raise ConnectorError("这段对话原来的工作目录无法访问")
        if saved.get("archived"):
            reopened = self.app.call("thread/unarchive", {"threadId": thread})["thread"]
            saved.update(archived=False, path=reopened.get("path"))
            self.dirty = True
        params = {"threadId": thread, "cwd": path, "excludeTurns": True, **POLICY}
        if saved.get("provider"):
            params["modelProvider"] = saved["provider"]
        self.app.call("thread/resume", params)
        self.loaded.add(thread)

    def start(self, command):
        inputs, summary = command_input(command)
        settings = self.turn_settings(command)
        projects = self.config["projects"]
        saved = self.catalog.get(command.get("workspaceThread"))
        project = saved["project"] if saved else command.get("project")
        cwd = saved["cwd"] if saved else projects.get(project)
        if not cwd:
            raise ConnectorError("项目未在这台电脑上注册")
        path = Path(cwd).resolve(strict=True)
        if not path.is_dir() or (not saved and str(path) != cwd):
            raise ConnectorError("项目目录已变更，请重新注册")
        self.make_room()
        task_id = command["id"]
        if task_id in self.tasks:
            return
        task = {"id": task_id, "project": project, "title": clip(summary.splitlines()[0], 90),
                "status": "starting", "updated": time.time(), "events": [], "pending": [], "cwd": str(path)}
        if saved:
            task["imported"] = True
        self.tasks[task_id] = task
        try:
            self.ensure_app()
            response = self.app.call("thread/start", {"cwd": str(path), "ephemeral": False, **POLICY})
            task["thread"] = response["thread"]["id"]
            self.loaded.add(task["thread"])
            self.start_turn(task, inputs, summary, settings)
            return {"threadId": task["thread"]}
        except (ConnectorError, OSError) as error:
            if task["status"] == "starting":
                task.update(status="failed", finished=time.time())
                self.event(task, "error", str(error))
            raise

    def start_turn(self, task, inputs, summary, settings):
        thread = task.get("thread")
        if not thread:
            raise ConnectorError("这个任务未创建 Codex 会话，请重新发起")
        saved = self.catalog.get(thread, {})
        if rollout_has_writer(saved.get("path"), self.app.process.pid):
            raise ConnectorError("这段对话仍在另一个 Codex 客户端打开，请先在该客户端关掉这个会话")
        if thread not in self.loaded:
            self.resume_task(task, saved)
        model = settings.get("model") or saved.get("model")
        effort = settings.get("effort") or saved.get("effort")
        active = {"model": self.models.get(model, {}).get("name", model), "effort": effort}
        task.update(turn=None, finished=None, status="running", activeSettings=active)
        user_event = self.event(task, "user", summary)
        try:
            turn = self.app.call("turn/start", {"threadId": thread, "input": inputs, **settings}, timeout=22)["turn"]
            task["turn"] = turn["id"]
            user_event["turn"] = turn["id"]
        except ConnectorError as error:
            if task["status"] == "running" and not task.get("turn"):
                task.update(status="failed", finished=time.time())
                self.event(task, "error", str(error))
            raise

    def process(self, command, remote):
        try:
            if remote and command["expires"] <= time.time():
                raise ConnectorError("操作已过期")
            data = self.action(command)
            ack = {"id": command["id"], "ok": True}
            if data is not None:
                ack["data"] = data
        except (ConnectorError, OSError, KeyError, ValueError, TypeError) as error:
            ack = {"id": command["id"], "ok": False, "message": clip(str(error), 300)}
        if remote:
            self.acks.append(ack)
        elif not ack["ok"]:
            print(ack["message"], file=sys.stderr, flush=True)
        self.dirty = True

    def poll_desktop_approvals(self):
        cards = {}
        try:
            enabled = self.config.get("desktopApprovals", self.config.get("desktopIntegration", True))
            paths = sorted(socket_dir().glob("ide-*.sock")) if enabled else []
        except OSError:
            paths = []
        for path in paths:
            try:
                response = exchange(path, {"kind": "list"})
                for card in response["cards"]:
                    cards[card["id"]] = (path, card)
            except (OSError, ValueError, KeyError, TypeError):
                continue
        if self.desktop_cards != cards:
            self.desktop_cards = cards
            self.dirty = True

    def snapshot(self):
        tasks = sorted(self.tasks.values(), key=lambda task: task["updated"], reverse=True)
        output = []
        budget = 780_000
        cutoff = time.time() - RECENT_SECONDS
        for task in tasks:
            if task["updated"] < cutoff:
                continue
            summary = {k: v for k, v in task.items() if k not in ("cwd", "thread", "turn", "events", "desktopQueue")}
            summary["threadId"] = task.get("thread")
            summary["pending"] = [dict(card) for card in task["pending"]]
            summary["events"] = []
            for event in reversed(task["events"][-32:]):
                size = len(json.dumps(event))
                if size > budget or len(summary["events"]) >= 32:
                    break
                if event["kind"] in {"error", "failed"}:
                    event = {**event, "text": describe_failure(event["text"])}
                summary["events"].insert(0, event)
                budget -= size
            output.append(summary)
        by_thread = {task["threadId"]: task for task in output}
        for _, card in self.desktop_cards.values():
            thread = card["thread"]
            if thread not in by_thread:
                saved = self.catalog.get(thread, {})
                managed = self.task_for(thread)
                task = {"id": managed["id"] if managed else thread, "threadId": thread,
                        "title": saved.get("title", "电脑端 Codex 对话"),
                        "project": saved.get("project", Path(card["details"].get("cwd") or "").name),
                        "updated": card["at"], "status": "idle", "pending": [], "events": []}
                by_thread[thread] = task
                output.append(task)
            task = by_thread[thread]
            task["pending"].append({key: value for key, value in card.items() if key not in {"thread", "turn"}})
            task["updated"] = max(task["updated"], card["at"])
        conversations = [{key: thread[key] for key in
                          ("id", "title", "project", "updated", "archived", "revision", "model", "effort")}
                         for thread in self.catalog.values() if max(thread["updated"], thread["revision"]) >= cutoff]
        workspaces = {}
        for thread in self.catalog.values():
            directory = thread["cwd"]
            if directory not in workspaces and directory not in self.config["projects"].values() and Path(directory).is_dir():
                label = "/".join(Path(directory).parts[-2:]).lstrip("/") or "/"
                workspaces[directory] = {"thread": thread["id"], "label": label}
        result = {"projects": sorted(self.config["projects"]), "tasks": output,
                  "conversations": conversations, "workspaces": sorted(workspaces.values(), key=lambda w: w["label"]),
                  "models": list(self.models.values()), "usage": self.usage}
        result["fileDirectories"] = sorted(self.config.get("fileDirectories", {}))
        if len(json.dumps(result, ensure_ascii=False).encode()) > 1_900_000:
            for task in reversed(output):
                task.pop("diff", None)
                task["events"] = task["events"][-2:]
                for pending in task["pending"]:
                    if pending["kind"] != "input":
                        pending["details"] = {"reason": "请求内容超出同步上限，请在本机核对后处理。"}
                        pending["canAccept"] = False
                if len(json.dumps(result, ensure_ascii=False).encode()) <= 1_900_000:
                    break
        return result

    def file_agent(self, token, read_config):
        return FileAgent(ROOT, read_config, token, send, urllib.request.build_opener(NoRedirect()),
                         read_json, atomic_json, api_error=ConnectorError)

    def start_file_batch(self, worker, job):
        if not worker.control("claim", id=job["id"])["ok"]:
            return
        error = None
        submitted = False
        try:
            paths = worker.received_paths(job)
            text = job["command"]["text"].strip() or "请接收手机发来的附件。"
            text += ("\n\n手机附件批次：" + job["id"] + "\n手机随这条指令发来的本地文件路径：\n"
                     + json.dumps(paths, ensure_ascii=False))
            task = self.task_for(job["thread"])
            result = self.action({**job["command"], "id": job["id"], "kind": "message", "replaceRunning": True,
                                  "task": task["id"] if task else job["thread"], "thread": job["thread"], "text": text})
            submitted = bool(result and result.get("queued"))
        except (ConnectorError, OSError, ValueError, KeyError, TypeError) as exc:
            error = str(exc)[:240]
        self.dirty = True
        worker.control("finished", id=job["id"], error=error, submitted=submitted)

    def run(self, token):
        INBOX.mkdir(parents=True, exist_ok=True)
        worker = self.file_agent(token, lambda: self.config)
        threading.Thread(target=worker.run, daemon=True).start()
        try:
            while True:
                config = read_json(CONFIG)
                if config != self.config:
                    self.config = config
                    self.dirty = True
                if self.app:
                    try:
                        self.app.drain()
                        for thread in list(self.release):
                            self.release.remove(thread)
                            try:
                                self.app.call("thread/unsubscribe", {"threadId": thread})
                                self.loaded.discard(thread)
                            except ConnectorError:
                                pass
                    except ConnectorError:
                        self.app.close()
                        self.app = None
                        self.mark_interrupted()
                for path in sorted(INBOX.glob("*.json")):
                    command = read_json(path)
                    path.unlink()
                    if command:
                        self.process(command, remote=False)
                now = time.monotonic()
                if self.catalog:
                    for job in worker.ready():
                        try:
                            self.start_file_batch(worker, job)
                        except (OSError, ConnectorError):
                            pass
                if now - self.last_sync >= 2:
                    self.last_sync = now
                    self.poll_desktop_approvals()
                    body = {"acks": self.acks}
                    if self.dirty:
                        atomic_json(TASKS, list(self.tasks.values()))
                        body["snapshot"] = self.snapshot()
                        if len(json.dumps(body, ensure_ascii=False).encode()) > 1_950_000 and self.acks:
                            del body["snapshot"]
                    try:
                        reply = send(self.config["url"], "/agent/sync", body, token)
                    except (OSError, ConnectorError) as error:
                        if isinstance(error, RelayError) and error.status == 401:
                            raise ConnectorError("设备已撤销，需要重新配对") from None
                    else:
                        self.acks.clear()
                        if "snapshot" in body:
                            self.dirty = False
                        for command in reply["commands"]:
                            self.process(command, remote=True)
                if now - self.last_catalog >= 15:
                    self.last_catalog = now
                    try:
                        self.refresh_catalog()
                        worker.projects = list(self.catalog.values())
                    except (ConnectorError, OSError) as error:
                        print("同步 Codex 对话列表失败 · " + clip(str(error), 300), file=sys.stderr, flush=True)
                if now - self.last_models >= 120:
                    self.last_models = now
                    try:
                        self.refresh_models()
                    except (ConnectorError, OSError) as error:
                        print("读取 Codex 模型列表失败 · " + clip(str(error), 300), file=sys.stderr, flush=True)
                elif now - self.last_usage >= 120:
                    try:
                        self.refresh_usage()
                    except (ConnectorError, OSError):
                        self.last_usage = time.monotonic()
                if self.app and now - self.last_queue >= 5:
                    self.last_queue = now
                    try:
                        self.monitor_desktop_queue()
                    except ConnectorError as error:
                        print("读取电脑端队列失败 · " + clip(str(error), 300), file=sys.stderr, flush=True)
                time.sleep(0.2)
        finally:
            worker.stop.set()
            if self.app:
                self.app.close()


def main():
    os.umask(0o077)
    os.environ["PATH"] = f"{Path.home() / '.local/bin'}:{Path.home() / '.npm-global/bin'}:{os.environ.get('PATH', '')}"
    cli = argparse.ArgumentParser(prog="codex-phone")
    sub = cli.add_subparsers(dest="command", required=True)
    pair = sub.add_parser("pair")
    pair.add_argument("url")
    pair.add_argument("--name", default=socket.gethostname())
    pair.add_argument("--codex", default="codex", help="Codex CLI executable")
    project = sub.add_parser("project")
    project.add_argument("name")
    project.add_argument("path")
    task = sub.add_parser("task")
    task.add_argument("project")
    task.add_argument("text", nargs="?")
    files = sub.add_parser("file-dir")
    files.add_argument("name")
    files.add_argument("path")
    defaults = files.add_mutually_exclusive_group()
    defaults.add_argument("--default", action="store_true")
    defaults.add_argument("--project")
    share = sub.add_parser("share")
    share.add_argument("--thread", default=os.getenv("CODEX_THREAD_ID"))
    share.add_argument("files", nargs="+")
    sub.add_parser("status")
    sub.add_parser("serve")
    args = cli.parse_args()
    try:
        config = read_json(CONFIG, {})
        if args.command == "pair":
            if config:
                raise ConnectorError("这台电脑已配对。重新配对前请在网页撤销旧设备，再移除本机 device.json")
            url = url_for(args.url)
            codex = shutil.which(args.codex)
            if not codex:
                raise ConnectorError("找不到 Codex CLI，请先安装并登录 Codex")
            code = getpass.getpass("一次性配对码: ")
            reply = send(url, "/agent/pair", {"code": code, "name": args.name})
            login_token(reply["id"], reply["token"])
            atomic_json(CONFIG, {"id": reply["id"], "url": url, "codex": os.path.abspath(codex),
                                 "projects": {}})
            print("配对成功。启动 codex-phone 用户服务后，在网页查看连接状态。")
        elif not config:
            raise ConnectorError("这台电脑尚未配对")
        elif args.command == "project":
            path = Path(args.path).resolve(strict=True)
            if not path.is_dir() or not re.fullmatch(r"[\w .-]{1,60}", args.name):
                raise ConnectorError("项目名或目录无效")
            if args.name not in config["projects"] and len(config["projects"]) >= 50:
                raise ConnectorError("已经注册 50 个项目")
            config["projects"][args.name] = str(path)
            atomic_json(CONFIG, config)
            print("项目已注册")
        elif args.command == "file-dir":
            path = Path(args.path).expanduser().resolve(strict=True)
            if not path.is_dir() or not re.fullmatch(r"[\w .-]{1,60}", args.name) or len(str(path)) > 450:
                raise ConnectorError("接收目录或名称无效")
            folders = config.setdefault("fileDirectories", {})
            if args.name not in folders and len(folders) >= 30:
                raise ConnectorError("已登记 30 个接收目录")
            folders[args.name] = str(path)
            if args.default:
                config["fileDefaultDirectory"] = args.name
            elif args.project:
                if len(args.project) > 128 or not args.project.strip():
                    raise ConnectorError("项目名称无效")
                config.setdefault("fileProjectDirectories", {})[args.project] = args.name
            atomic_json(CONFIG, config)
            print("文件接收目录已登记")
        elif args.command == "share":
            if not args.thread:
                raise ConnectorError("请使用 --thread 指定发回文件的 Codex 对话")
            agent = FileAgent(ROOT, lambda: config, login_token(config["id"]), send,
                              urllib.request.build_opener(NoRedirect()), read_json, atomic_json)
            for path in args.files:
                value = agent.register(args.thread, path)
                print(f"已在当前对话分享 · {Path(path).name} · {value}")
        elif args.command == "task":
            if args.project not in config["projects"]:
                raise ConnectorError("请先注册项目目录")
            prompt = args.text or sys.stdin.read(8001)
            text_input(prompt)
            task_id = uuid.uuid4().hex
            atomic_json(INBOX / (task_id + ".json"), {"kind": "start", "project": args.project,
                                                    "text": prompt, "id": task_id})
            print(f"已提交到本机连接器 · {task_id}")
        elif args.command == "status":
            for task in read_json(TASKS, [])[-15:]:
                print(task["status"], task["project"], task["title"])
        elif args.command == "serve":
            import fcntl

            def stop(_signum, _frame):
                raise SystemExit(0)

            signal.signal(signal.SIGTERM, stop)
            ROOT.mkdir(parents=True, exist_ok=True)
            with (ROOT / "connector.lock").open("w") as lock:
                try:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    raise ConnectorError("连接器已在运行") from None
                Connector(config).run(login_token(config["id"]))
    except (ConnectorError, OSError, ValueError) as error:
        cli.exit(1, f"{error}\n")


if __name__ == "__main__":
    main()
