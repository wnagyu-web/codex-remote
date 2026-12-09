#!/usr/bin/python3
"""Mirror supported VS Code App Server approvals without changing its policy."""

import json
import os
import signal
import socket
import socketserver
import stat
import subprocess
import sys
import threading
import time
import uuid
from collections import deque
from pathlib import Path


METHODS = {
    "item/commandExecution/requestApproval": "commandExecution",
    "item/fileChange/requestApproval": "fileChange",
    "item/permissions/requestApproval": "permissions",
}
MAX_BYTES = 128_000


def socket_dir():
    runtime = Path(os.getenv("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}")
    directory = runtime / "codex-phone"
    directory.mkdir(mode=0o700, exist_ok=True)
    info = directory.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise OSError("Codex Phone approval directory must be private to the current user")
    return directory


def exchange(path, message, timeout=0.35):
    with socket.socket(socket.AF_UNIX) as client:
        client.settimeout(timeout)
        client.connect(str(path))
        client.sendall(encode(message))
        with client.makefile("rb") as stream:
            data = stream.readline(MAX_BYTES + 1)
        if not data.endswith(b"\n") or len(data) > MAX_BYTES:
            raise OSError("Incomplete desktop approval response")
        return json.loads(data)


def encode(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode() + b"\n"


class DesktopApprovals:
    def __init__(self, send):
        self.send = send
        self.lock = threading.Lock()
        self.changed = threading.Condition(self.lock)
        self.turns = {}
        self.replies = {}
        self.replacing = set()
        self.pending = {}
        self.by_rpc_id = {}
        self.changes = {}
        self.answered_on_phone = deque(maxlen=256)

    def observe(self, message):
        with self.lock:
            method = message.get("method")
            params = message.get("params") or {}
            thread = params.get("threadId")
            turn = params.get("turnId")
            item = params.get("item") or {}
            if method == "turn/started" and thread:
                self.turns[thread] = params["turn"]["id"]
                self.changed.notify_all()
            if method == "item/started" and item.get("type") == "fileChange":
                self.changes[(thread, turn, item["id"])] = item.get("changes")
            elif method == "item/completed" and item.get("type") == "fileChange":
                self.changes.pop((thread, turn, item["id"]), None)
            elif method in METHODS and "id" in message and isinstance(thread, str) and thread:
                self.add(message["id"], method, params)
            elif method == "serverRequest/resolved":
                self.remove(params.get("requestId"))
            elif method in {"turn/completed", "thread/closed"}:
                done = (params.get("turn") or {}).get("id")
                if not done or self.turns.get(thread) == done:
                    self.turns.pop(thread, None)
                    self.changed.notify_all()
                for key in list(self.changes):
                    if key[0] == thread and (not done or key[1] == done):
                        del self.changes[key]
                for card, rpc_id, _ in list(self.pending.values()):
                    if card["thread"] == thread and (not done or card["turn"] == done):
                        self.remove(rpc_id)

    def add(self, rpc_id, method, params):
        if rpc_id in self.by_rpc_id:
            return
        if rpc_id in self.answered_on_phone:
            self.answered_on_phone.remove(rpc_id)
        kind = METHODS[method]
        details = {name: params[name] for name in (
            "reason", "command", "cwd", "networkApprovalContext", "additionalPermissions",
            "grantRoot", "permissions", "kind", "availableDecisions",
        ) if params.get(name) is not None}
        thread, turn = params["threadId"], params.get("turnId")
        changes = self.changes.get((thread, turn, params.get("itemId")))
        if kind == "fileChange" and changes:
            details["changes"] = changes
        allowed = params.get("availableDecisions")
        complete = {
            "commandExecution": bool(details.get("command") or details.get("networkApprovalContext"))
            and params.get("kind") in (None, "command"),
            "fileChange": bool(changes or details.get("grantRoot")),
            "permissions": isinstance(details.get("permissions"), dict),
        }[kind]
        key = uuid.uuid4().hex
        card = {"id": key, "thread": thread, "turn": turn, "kind": kind, "details": details,
                "at": time.time(), "canAccept": complete and (allowed is None or "accept" in allowed),
                "canDecline": allowed is None or "decline" in allowed}
        if len(encode(card)) > MAX_BYTES // 3:
            card.update(details={"reason": "审批内容较长，请在电脑上查看。"}, canAccept=False)
        self.pending[key] = card, rpc_id, params
        self.by_rpc_id[rpc_id] = key

    def remove(self, rpc_id):
        key = self.by_rpc_id.pop(rpc_id, None)
        if key:
            self.pending.pop(key, None)

    def from_desktop(self, line):
        with self.lock:
            try:
                message = json.loads(line)
                if isinstance(message, dict) and "method" not in message and "id" in message:
                    if message["id"] in self.answered_on_phone:
                        return
                    self.remove(message["id"])
            except (ValueError, TypeError):
                pass
            self.send(line)

    def observe_reply(self, message):
        ident = message.get("id")
        if not isinstance(ident, str) or not ident.startswith("codex-phone:"):
            return False
        with self.changed:
            if ident in self.replies:
                self.replies[ident] = message
                self.changed.notify_all()
        return True

    def call(self, method, params, timeout):
        ident = "codex-phone:" + uuid.uuid4().hex
        self.replies[ident] = None
        try:
            self.send(encode({"id": ident, "method": method, "params": params}))
            if not self.changed.wait_for(lambda: self.replies[ident] is not None, timeout):
                return {"ok": False, "error": "等待电脑端确认超时，请先查看对话状态"}
            reply = self.replies[ident]
            if "error" in reply:
                return {"ok": False, "error": "电脑端未接受操作，请先查看对话状态"}
            return {"ok": True, "result": reply.get("result")}
        finally:
            del self.replies[ident]

    def replace_turn(self, request):
        thread, turn, inputs = request.get("thread"), request.get("turn"), request.get("input")
        if not isinstance(thread, str) or not isinstance(turn, str) or not isinstance(inputs, list) or not inputs:
            return {"ok": False}
        if self.turns.get(thread) != turn or thread in self.replacing:
            return {"ok": False, "error": "当前执行已变化，请确认后重发"}
        self.replacing.add(thread)
        try:
            interrupted = self.call("turn/interrupt", {"threadId": thread, "turnId": turn}, 4)
            if not interrupted["ok"]:
                return interrupted
            if not self.changed.wait_for(lambda: self.turns.get(thread) != turn, 7):
                return {"ok": False, "error": "上一轮正在停止，新消息暂未提交"}
            if thread in self.turns:
                return {"ok": False, "error": "电脑已开始另一轮执行，新消息暂未提交"}
            started = self.call("turn/start", {"threadId": thread, "input": inputs}, 12)
            started.pop("result", None)
            return started
        finally:
            self.replacing.remove(thread)

    def handle(self, request):
        with self.lock:
            if request.get("kind") == "active":
                return {"turn": self.turns.get(request.get("thread"))}
            if request.get("kind") == "replace":
                return self.replace_turn(request)
            if request.get("kind") == "list":
                cards = []
                size = 32
                for card, _, _ in self.pending.values():
                    size += len(encode(card))
                    if size >= MAX_BYTES:
                        break
                    cards.append(card)
                return {"cards": cards}
            if request.get("kind") != "decision":
                return {"ok": False}
            entry = self.pending.get(request.get("id"))
            decision = request.get("decision")
            if not entry or decision not in ("accept", "decline"):
                return {"ok": False}
            card, rpc_id, params = entry
            if request.get("thread") != card["thread"] or not card[
                "canAccept" if decision == "accept" else "canDecline"
            ]:
                return {"ok": False}
            if card["kind"] == "permissions":
                result = {"permissions": params["permissions"] if decision == "accept" else {}, "scope": "turn"}
            else:
                result = {"decision": decision}
            self.send(encode({"id": rpc_id, "result": result}))
            self.answered_on_phone.append(rpc_id)
            self.remove(rpc_id)
            return {"ok": True}


class ApprovalHandler(socketserver.StreamRequestHandler):
    def handle(self):
        self.request.settimeout(0.5)
        try:
            data = self.rfile.readline(850_001)
            if len(data) > 850_000 or not data.endswith(b"\n"):
                return
            message = json.loads(data)
            self.wfile.write(encode(self.server.approvals.handle(message)))
        except (OSError, ValueError, TypeError, AttributeError):
            pass


class ApprovalServer(socketserver.ThreadingUnixStreamServer):
    daemon_threads = True


def run_desktop(executable, arguments):
    """Proxy only the IDE's stdio transport, leaving its server responses intact."""
    argv = [executable, *arguments]
    if "app-server" not in arguments or "--listen" in arguments:
        os.execv(executable, argv)
    try:
        path = socket_dir() / f"ide-{os.getpid()}.sock"
        server = ApprovalServer(str(path), ApprovalHandler)
        path.chmod(0o600)
    except OSError as error:
        print(f"Codex Phone approval mirror unavailable: {error}", file=sys.stderr)
        os.execv(executable, argv)
    try:
        with server, subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE) as child:
            def send(line):
                if child.stdin.closed:
                    raise BrokenPipeError("Desktop App Server input is closed")
                child.stdin.write(line)
                child.stdin.flush()

            server.approvals = DesktopApprovals(send)
            worker = threading.Thread(target=server.serve_forever, daemon=True)
            worker.start()

            def desktop_input():
                try:
                    with os.fdopen(os.dup(0), "rb") as stream:
                        for line in stream:
                            server.approvals.from_desktop(line)
                except OSError:
                    pass
                finally:
                    with server.approvals.lock:
                        child.stdin.close()

            for sig in (signal.SIGTERM, signal.SIGINT):
                signal.signal(sig, lambda signum, _frame: child.send_signal(signum))
            threading.Thread(target=desktop_input, daemon=True).start()
            try:
                for line in child.stdout:
                    try:
                        message = json.loads(line)
                        if isinstance(message, dict):
                            if "method" in message:
                                server.approvals.observe(message)
                            elif server.approvals.observe_reply(message):
                                continue
                    except (ValueError, TypeError, KeyError):
                        pass
                    sys.stdout.buffer.write(line)
                    sys.stdout.buffer.flush()
            except BrokenPipeError:
                child.terminate()
            finally:
                server.shutdown()
            return child.wait()
    finally:
        path.unlink(missing_ok=True)


def main():
    executable = os.getenv("CODEX_PHONE_DESKTOP_CODEX")
    if not executable:
        extensions = Path.home() / ".vscode/extensions"
        binaries = list(extensions.glob("openai.chatgpt-*/bin/linux-*/codex"))
        if not binaries:
            sys.exit("Codex Phone could not find the VS Code extension's Codex executable")
        executable = str(max(binaries, key=lambda path: path.stat().st_mtime_ns))
    return run_desktop(executable, sys.argv[1:])


if __name__ == "__main__":
    sys.exit(main())
