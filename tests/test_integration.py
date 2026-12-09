import json
import hashlib
import os
import queue
import secrets
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
import uuid
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import relay
from desktop_approval import ApprovalHandler, ApprovalServer, DesktopApprovals
from file_agent import FileAgent
from connector import NoRedirect, atomic_json, read_json, send
from transfers import CHUNK


class Integration(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.database = self.root / "relay.sqlite3"
        self.key = secrets.token_urlsafe(48)
        self.relay = relay.Relay(("127.0.0.1", 0), self.database, self.key, "http://placeholder")
        self.url = f"http://127.0.0.1:{self.relay.server_port}"
        self.relay.origin = self.url
        self.thread = threading.Thread(target=self.relay.serve_forever, daemon=True)
        self.thread.start()
        self.addCleanup(self.relay.server_close)
        self.addCleanup(self.relay.shutdown)
        _, headers = self.call("/api/login", {"key": self.key}, browser=True)
        self.cookie = headers["Set-Cookie"].split(";")[0]

    def call(self, path, body=None, browser=False, token=None, command=None, expect=200, origin=None):
        headers = {}
        if browser:
            headers.update({"Origin": origin or self.url, "X-Codex-Phone": "1",
                            "Cookie": getattr(self, "cookie", "")})
        if token:
            headers["Authorization"] = "Bearer " + token
        if command:
            headers["X-Command-Id"] = command
        payload = None if body is None else json.dumps(body).encode()
        request = urllib.request.Request(self.url + path, payload, headers)
        try:
            response = urllib.request.urlopen(request, timeout=3)
        except urllib.error.HTTPError as error:
            self.assertEqual(expect, error.code)
            return json.load(error), error.headers
        with response:
            self.assertEqual(expect, response.status)
            raw = response.read()
            return (json.loads(raw) if response.headers.get_content_type() == "application/json"
                    else raw), response.headers

    def pair(self, name):
        code = self.call("/api/pair", {}, browser=True)[0]["code"]
        body = {"code": code, "name": name}
        paired = self.call("/agent/pair", body)[0]
        self.call("/agent/pair", body, expect=403)
        return paired

    def start_connector(self, paired, desktop_runtime=None, file_directory=None):
        scratch = self.root / paired["id"]
        state = scratch / "codex-phone"
        state.mkdir(parents=True, exist_ok=True)
        fake = scratch / "codex"
        fake.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{ROOT / "tests/fake_codex.py"}" "$@"\n')
        fake.chmod(0o700)
        config = {"id": paired["id"], "url": self.url, "codex": str(fake), "projects": {"Demo": str(scratch)},
                  "desktopIntegration": False}
        if desktop_runtime is not None:
            config["desktopApprovals"] = True
        if file_directory is not None:
            config["fileDirectories"] = {"测试目录": str(file_directory)}
        (state / "device.json").write_text(json.dumps(config))
        env = {**os.environ, "XDG_STATE_HOME": str(scratch), "CODEX_PHONE_DEVICE_TOKEN": paired["token"],
               "FAKE_CODEX_CWD": str(scratch)}
        if desktop_runtime is not None:
            env["XDG_RUNTIME_DIR"] = str(desktop_runtime)
        proc = subprocess.Popen([sys.executable, str(ROOT / "connector.py"), "serve"], env=env)
        self.addCleanup(self.stop, proc)
        return proc, state

    @staticmethod
    def stop(proc):
        if proc.poll() is None:
            proc.terminate()
            proc.wait(timeout=5)

    @staticmethod
    def wait(predicate, timeout=9):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            result = predicate()
            if result:
                return result
            time.sleep(0.1)
        raise AssertionError("Expected state was not observed")

    def device(self, paired, command=None):
        snapshot = self.call("/api/state", browser=True, command=command)[0]
        return next((d for d in snapshot["devices"] if d["id"] == paired["id"]), {})

    def tasks(self, paired):
        return self.device(paired).get("tasks", [])

    def pending(self, paired, kind):
        return next(((task, card) for task in self.tasks(paired)
                     for card in task["pending"] if card["kind"] == kind), None)

    def action(self, paired, **body):
        return self.call("/api/action", {"device": paired["id"], **body}, browser=True)[0]["id"]

    def ack(self, ident):
        command = self.call("/api/state", browser=True, command=ident)[0]["command"]
        if command and command["status"] not in {"queued", "delivered"}:
            return command["status"]
        return None

    def test_paired_workstations_approvals_and_reconnect(self):
        self.assertIn(b"Codex Remote", self.call("/")[0])
        self.call("/api/state", expect=401)
        self.call("/api/pair", {}, browser=True, origin="http://example.invalid", expect=403)
        first, other = self.pair("工位"), self.pair("备用机")
        proc, state = self.start_connector(first)
        self.start_connector(other)
        self.wait(lambda: all(self.device(d).get("online") for d in (first, other)))

        ident = uuid.uuid4().hex
        inbox = state / "inbox"
        temp = inbox / ".task"
        temp.write_text(json.dumps({"id": ident, "kind": "start", "project": "Demo", "text": "从电脑发起"}))
        temp.rename(inbox / "task.json")
        task, card = self.wait(lambda: self.pending(first, "commandExecution"))
        self.assertEqual(ident, task["id"])
        self.assertEqual("printf fixture", card["details"]["command"])
        self.assertEqual([], self.tasks(other))
        wrong = self.action(other, kind="decision", task=ident, request=card["id"], decision="accept")
        self.assertEqual("rejected", self.wait(lambda: self.ack(wrong)))

        approve = self.action(first, kind="decision", task=ident, request=card["id"], decision="accept")
        self.assertEqual("accepted", self.wait(lambda: self.ack(approve)))
        replay = self.action(first, kind="decision", task=ident, request=card["id"], decision="accept")
        self.assertEqual("rejected", self.wait(lambda: self.ack(replay)))
        _, question = self.wait(lambda: self.pending(first, "input"))
        answer = self.action(first, kind="decision", task=ident, request=question["id"], answers={"choice": "继续"})
        self.assertEqual("accepted", self.wait(lambda: self.ack(answer)))
        task = self.wait(lambda: next((t for t in self.tasks(first) if t["status"] == "completed"), None))
        self.assertEqual("+ fixture", task["diff"])
        self.assertTrue(any("退出码 0" in item["text"] for item in task["events"]))

        remote = self.action(first, kind="start", project="Demo", text="手机新建")
        self.assertEqual("accepted", self.wait(lambda: self.ack(remote)))
        task, _ = self.wait(lambda: self.pending(first, "commandExecution"))
        stop = self.action(first, kind="interrupt", task=task["id"])
        self.assertEqual("accepted", self.wait(lambda: self.ack(stop)))
        self.wait(lambda: any(t["id"] == remote and t["status"] == "interrupted" for t in self.tasks(first)))

        resume = self.action(first, kind="message", task=remote, text="继续")
        self.assertEqual("accepted", self.wait(lambda: self.ack(resume)))
        self.wait(lambda: self.pending(first, "commandExecution"))
        self.stop(proc)
        with sqlite3.connect(self.database) as db:
            db.execute("UPDATE devices SET seen=? WHERE id=?", (time.time() - 60, first["id"]))
        self.assertFalse(self.device(first)["online"])
        self.assertTrue(self.device(other)["online"])
        self.call("/api/action", {"device": first["id"], "kind": "interrupt"}, expect=409, browser=True)
        self.start_connector(first)
        self.wait(lambda: self.device(first)["online"])
        restored = next(task for task in self.tasks(first) if task["id"] == remote)
        self.assertEqual("interrupted", restored["status"])
        self.assertEqual([], restored["pending"])

    def test_command_leases_and_revocation(self):
        device = self.pair("worker")
        self.call("/agent/sync", {}, token=device["token"])
        ident = self.action(device, kind="start", project="Demo", text="test")
        commands = self.call("/agent/sync", {}, token=device["token"])[0]["commands"]
        self.assertEqual(ident, commands[0]["id"])
        self.assertEqual([], self.call("/agent/sync", {}, token=device["token"])[0]["commands"])
        self.call("/agent/sync", {"acks": [{"id": ident, "ok": True}]}, token=device["token"])
        self.assertEqual("accepted", self.ack(ident))
        with sqlite3.connect(self.database) as db:
            expiry = self.action(device, kind="start", project="Demo", text="expire")
            db.execute("UPDATE commands SET expires=0 WHERE id=?", (expiry,))
        self.assertEqual([], self.call("/agent/sync", {}, token=device["token"])[0]["commands"])
        self.assertEqual("expired", self.ack(expiry))
        self.call("/api/revoke", {"device": device["id"]}, browser=True)
        self.call("/agent/sync", {}, token=device["token"], expect=401)

    def test_desktop_approval_is_answered_once(self):
        # Use a short runtime path because AF_UNIX addresses have a length limit.
        with tempfile.TemporaryDirectory() as runtime:
            directory = Path(runtime) / "codex-phone"
            directory.mkdir(mode=0o700)
            sent = []
            with ApprovalServer(str(directory / "ide-123.sock"), ApprovalHandler) as server:
                server.approvals = DesktopApprovals(lambda line: sent.append(json.loads(line)))
                threading.Thread(target=server.serve_forever, daemon=True).start()
                device = self.pair("desktop approval")
                proc, _ = self.start_connector(device, runtime)
                try:
                    approvals = server.approvals
                    prompt = {"id": 42, "method": "item/commandExecution/requestApproval",
                              "params": {"threadId": "saved-thread", "turnId": "turn", "command": "printf fixture"}}
                    approvals.observe(prompt)
                    task, card = self.wait(lambda: self.pending(device, "commandExecution"))
                    self.assertEqual("saved-thread", task["threadId"])
                    self.assertEqual("printf fixture", card["details"]["command"])
                    wrong = self.action(device, kind="decision", task="other", request=card["id"], decision="accept")
                    self.assertEqual("rejected", self.wait(lambda: self.ack(wrong)))
                    accept = self.action(device, kind="decision", task=task["id"], request=card["id"], decision="accept")
                    self.assertEqual("accepted", self.wait(lambda: self.ack(accept)))
                    approvals.from_desktop(b'{"id":42,"result":{"decision":"decline"}}\n')
                    self.assertEqual([{"id": 42, "result": {"decision": "accept"}}], sent)
                    approvals.observe({**prompt, "id": 43})
                    task, card = self.wait(lambda: self.pending(device, "commandExecution"))
                    approvals.from_desktop(b'{"id":43,"result":{"decision":"decline"}}\n')
                    stale = self.action(device, kind="decision", task=task["id"], request=card["id"], decision="accept")
                    self.assertEqual("rejected", self.wait(lambda: self.ack(stale)))
                    self.assertEqual({"id": 43, "result": {"decision": "decline"}}, sent[-1])
                    self.assertEqual(2, len(sent))
                finally:
                    self.stop(proc)
                    server.shutdown()

    def test_mobile_message_replaces_managed_turn(self):
        device = self.pair("replace managed turn")
        self.start_connector(device)
        self.wait(lambda: self.device(device).get("online"))
        task_id = self.action(device, kind="start", project="Demo", text="first instruction")
        _, pending = self.wait(lambda: self.pending(device, "commandExecution"))
        replacement = self.action(device, kind="message", task=task_id,
                                  replaceRunning=True, text="replacement instruction")
        self.assertEqual("accepted", self.wait(lambda: self.ack(replacement)))
        task, next_pending = self.wait(lambda: self.pending(device, "commandExecution"))
        self.assertNotEqual(pending["id"], next_pending["id"])
        self.assertEqual(task_id, task["id"])
        history = [(item["kind"], item["text"]) for item in task["events"]]
        self.assertLess(history.index(("interrupted", "")), history.index(("user", "replacement instruction")))

    def test_mobile_message_replaces_desktop_turn(self):
        with tempfile.TemporaryDirectory() as runtime:
            folder = Path(runtime) / "codex-phone"
            folder.mkdir(mode=0o700)
            sent = queue.Queue()
            with ApprovalServer(str(folder / "ide-123.sock"), ApprovalHandler) as server:
                desktop = server.approvals = DesktopApprovals(lambda line: sent.put(json.loads(line)))
                threading.Thread(target=server.serve_forever, daemon=True).start()
                device = self.pair("replace desktop turn")
                proc, _ = self.start_connector(device, runtime)
                try:
                    self.wait(lambda: self.device(device).get("conversations"))
                    thread = "saved-thread"
                    desktop.observe({"method": "turn/started",
                                     "params": {"threadId": thread, "turn": {"id": "old-turn"}}})
                    command = self.action(device, kind="message", task=thread, thread=thread,
                                          replaceRunning=True, text="new instruction")
                    interrupt = sent.get(timeout=8)
                    self.assertEqual("turn/interrupt", interrupt["method"])
                    self.assertEqual({"threadId": thread, "turnId": "old-turn"}, interrupt["params"])
                    self.assertTrue(desktop.observe_reply({"id": interrupt["id"], "result": {}}))
                    with self.assertRaises(queue.Empty):
                        sent.get(timeout=0.2)
                    desktop.observe({"method": "turn/completed", "params": {"threadId": thread,
                                     "turn": {"id": "old-turn", "status": "interrupted"}}})
                    start = sent.get(timeout=4)
                    self.assertEqual("turn/start", start["method"])
                    self.assertEqual(thread, start["params"]["threadId"])
                    self.assertEqual("new instruction", start["params"]["input"][0]["text"])
                    desktop.observe_reply({"id": start["id"], "result": {"turn": {"id": "new-turn"}}})
                    self.assertEqual("accepted", self.wait(lambda: self.ack(command)))
                    self.assertTrue(sent.empty())
                finally:
                    self.stop(proc)
                    server.shutdown()

    def test_large_bidirectional_file_with_resume_and_expiry(self):
        device = self.pair("file station")
        receive = self.root / "received"
        receive.mkdir()
        _, state = self.start_connector(device, file_directory=receive)
        thread = "saved-thread"
        self.wait(lambda: self.device(device).get("conversations"))
        value, batch = uuid.uuid4().hex, uuid.uuid4().hex
        size = 105 * CHUNK + 47
        block = bytes(range(256)) * (CHUNK // 256)
        seed = hashlib.sha256()

        def control(kind, **fields):
            return self.call("/api/files/control", {"device": device["id"], "kind": kind, **fields},
                             browser=True)[0]

        def transfer_file(file_id, offset, data=None, checksum=None, status=200):
            path = f"/api/files/chunk?device={device['id']}&id={file_id}&offset={offset}"
            if data is None:
                return self.call(path, browser=True, expect=status)[0]
            headers = {"Origin": self.url, "X-Codex-Phone": "1", "Cookie": self.cookie,
                       "X-Chunk-SHA256": checksum or hashlib.sha256(data).hexdigest()}
            request = urllib.request.Request(self.url + path, data, headers, method="POST")
            try:
                with urllib.request.urlopen(request, timeout=6) as response:
                    self.assertEqual(status, response.status)
                    return json.load(response)
            except urllib.error.HTTPError as error:
                self.assertEqual(status, error.code)

        control("begin", thread=thread, id=batch, files=[{"id": value, "name": "大型汇报.pptx", "size": size}],
                command={"text": "处理这份文件"}, destination="测试目录")
        transfer_file(value, 0, block)
        self.assertEqual([], self.tasks(device))
        partial = control("resume", id=value)
        self.assertEqual(CHUNK, partial["received"])
        self.assertEqual([hashlib.sha256(block).hexdigest()], partial["hashes"])
        self.assertEqual(CHUNK, transfer_file(value, 0, block)["received"])
        transfer_file(value, CHUNK, block, checksum="invalid", status=422)
        for offset in range(0, size, CHUNK):
            data = block[:min(CHUNK, size - offset)]
            seed.update(data)
            if offset:
                transfer_file(value, offset, data)

        def incoming_started():
            cards = control("list", thread=thread)["files"]
            return cards and cards[0]["batchStatus"] == "started"

        self.wait(incoming_started, timeout=45)
        self.assertEqual([], list(self.relay.transfers.root.iterdir()))
        with (receive / "大型汇报.pptx").open("rb") as stream:
            actual = hashlib.sha256()
            for data in iter(lambda: stream.read(CHUNK), b""):
                actual.update(data)
        self.assertEqual(seed.digest(), actual.digest())
        task = self.wait(lambda: next((item for item in self.tasks(device) if item.get("threadId") == thread), None))
        user_events = [event for event in task["events"] if event["kind"] == "user"]
        self.assertEqual(1, len(user_events))
        self.assertIn(str(receive / "大型汇报.pptx"), user_events[0]["text"])

        source = FileAgent(state, lambda: {"url": self.url}, device["token"], send,
                           urllib.request.build_opener(NoRedirect()), read_json, atomic_json)
        outgoing = source.register(thread, receive / "大型汇报.pptx")

        def outbound_ready():
            cards = {item["id"]: item for item in control("list", thread=thread)["files"]}
            return cards.get(outgoing, {}).get("status") == "ready"

        self.wait(outbound_ready, timeout=60)
        received = hashlib.sha256()
        for offset in range(0, size, CHUNK):
            received.update(transfer_file(outgoing, offset))
        self.assertEqual(seed.digest(), received.digest())
        with self.relay.db() as db:
            db.execute("UPDATE file_transfers SET expires=0 WHERE id=?", (outgoing,))
        transfer_file(outgoing, 0, status=409)
        control("retry", id=outgoing)
        self.wait(outbound_ready, timeout=60)
        self.assertEqual(block, transfer_file(outgoing, 0))

    def test_saved_conversation_pagination_and_resume_preserve_thread_id(self):
        device = self.pair("shared history")
        self.start_connector(device)
        catalog = self.wait(lambda: self.device(device).get("conversations"))
        self.assertEqual(["saved-thread", "archived-thread"], [chat["id"] for chat in catalog])
        self.assertNotIn("cwd", catalog[0])
        self.assertFalse(self.tasks(device))
        latest = self.action(device, kind="history", thread="saved-thread")
        self.assertEqual("accepted", self.wait(lambda: self.ack(latest)))
        data = self.call("/api/result", browser=True, command=latest)[0]["command"]["data"]
        self.assertEqual("原来的回复", data["events"][0]["text"])
        older = self.action(device, kind="history", thread="saved-thread", cursor=data["cursor"])
        self.assertEqual("accepted", self.wait(lambda: self.ack(older)))
        data = self.call("/api/result", browser=True, command=older)[0]["command"]["data"]
        self.assertEqual("更早的内容", data["events"][0]["text"])

        message = self.action(device, kind="message", task="saved-thread", thread="saved-thread", text="从手机接着聊")
        self.assertEqual("accepted", self.wait(lambda: self.ack(message)))
        task, _ = self.wait(lambda: self.pending(device, "commandExecution"))
        self.assertEqual("saved-thread", task["threadId"])
        new = self.action(device, kind="start", workspaceThread="saved-thread", text="从手机新建")
        self.assertEqual("accepted", self.wait(lambda: self.ack(new)))
        result = self.call("/api/result", browser=True, command=new)[0]["command"]["data"]
        self.assertNotEqual("saved-thread", result["threadId"])
        restored = self.action(device, kind="message", thread="archived-thread", task="archived-thread",
                               text="恢复这段已归档的对话")
        self.assertEqual("accepted", self.wait(lambda: self.ack(restored)))
        self.assertTrue(any(task["threadId"] == "archived-thread" for task in self.tasks(device)))

    def test_workstation_models_attachments_and_usage(self):
        device = self.pair("workstation models")
        self.start_connector(device)
        models = self.wait(lambda: self.device(device).get("models"))
        self.assertEqual(["high"], models[0]["efforts"])
        invalid = self.action(device, kind="start", project="Demo", text="不支持的深度",
                              model="fixture-model", effort="low")
        self.assertEqual("rejected", self.wait(lambda: self.ack(invalid)))
        valid = self.action(device, kind="start", project="Demo", text="测试设置", model="fixture-model",
                            effort="high", reviewer="auto_review", attachments=[
                                {"type": "text/plain", "name": "readme.txt", "data": "test attachment"}])
        self.assertEqual("accepted", self.wait(lambda: self.ack(valid)))
        task, _ = self.wait(lambda: self.pending(device, "commandExecution"))
        self.assertEqual({"model": "Fixture Model", "effort": "high"}, task["activeSettings"])
        steer = self.action(device, kind="message", task=task["id"], text="运行期间补充",
                            model="next-turn-model", effort="medium")
        self.assertEqual("accepted", self.wait(lambda: self.ack(steer)))
        usage = self.action(device, kind="usage")
        self.assertEqual("accepted", self.wait(lambda: self.ack(usage)))
        response = self.call("/api/result", browser=True, command=usage)[0]["command"]["data"]
        self.assertEqual(21, response["windows"][0]["usedPercent"])
        with sqlite3.connect(self.database) as db:
            self.assertEqual("{}", db.execute("SELECT body FROM commands WHERE id=?", (valid,)).fetchone()[0])

    def test_push_on_new_request_and_terminal_state(self):
        delivered = []
        self.relay.push_key = "test-key"
        self.relay.push = lambda *payload: delivered.append(payload)
        approval = {"tasks": [{"id": "task", "status": "running",
                               "pending": [{"id": "approval", "kind": "commandExecution"}]}]}
        done = {"tasks": [{"id": "task", "status": "completed", "finished": 1, "pending": []}]}
        self.relay.notify("device", {}, approval)
        self.relay.notify("device", approval, approval)
        self.relay.notify("device", approval, done)
        self.relay.notify("device", done, done)
        self.assertEqual([
            ("device", "task", "Codex 等待审批"),
            ("device", "task", "Codex 任务已完成"),
        ], delivered)

    def test_owner_setup_is_required_before_browser_login(self):
        self.relay.owner_file = self.root / "owner.json"
        self.call("/api/login", {"key": self.key}, browser=True, expect=503)
        salt = secrets.token_hex(32)
        protected_owner = {"salt": salt, "verifier": relay.verifier(self.key, salt)}
        self.relay.owner_file.write_text(json.dumps(protected_owner))
        self.call("/api/login", {"key": secrets.token_urlsafe(48)}, browser=True, expect=401)
        _, headers = self.call("/api/login", {"key": self.key}, browser=True)
        self.assertIn("HttpOnly", headers["Set-Cookie"])

    def test_new_pin_and_rate_limits(self):
        self.relay.owner_file = self.root / "owner.json"
        pin = "0" + f"{secrets.randbelow(100000):05d}"
        wrong = f"{(int(pin) + 1) % 1000000:06d}"
        with mock.patch.object(relay.getpass, "getpass", return_value="too short"):
            with self.assertRaises(ValueError):
                relay.init_owner(self.relay.owner_file)
        with mock.patch.object(relay.getpass, "getpass", side_effect=[pin, pin]):
            relay.init_owner(self.relay.owner_file)
        self.assertTrue(self.relay.check_owner(pin, "192.0.2.1"))
        with mock.patch.object(relay, "LOGIN_TOTAL", 6):
            for _ in range(relay.LOGIN_PER_CLIENT):
                self.assertFalse(self.relay.check_owner(wrong, "192.0.2.1"))
            with self.assertRaises(relay.APIError) as error:
                self.relay.check_owner(pin, "192.0.2.1")
            self.assertEqual(429, error.exception.status)
            self.assertFalse(self.relay.check_owner(wrong, "198.51.100.2"))
            with self.assertRaises(relay.APIError) as error:
                self.relay.check_owner(pin, "203.0.113.3")
            self.assertEqual(429, error.exception.status)
            with sqlite3.connect(self.database) as db:
                db.execute("UPDATE login_attempts SET attempted_at=0")
            self.assertTrue(self.relay.check_owner(pin, "192.0.2.1"))


if __name__ == "__main__":
    unittest.main()
