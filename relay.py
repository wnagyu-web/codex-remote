"""Single-owner relay for paired Codex workstations."""

import argparse
import base64
import getpass
import hashlib
import hmac
import ipaddress
import json
import os
import secrets
import sqlite3
import threading
import time
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from socketserver import ThreadingMixIn
from urllib.parse import parse_qs, urlsplit

from transfers import CHUNK, SCHEMA as FILE_SCHEMA, TransferError, Transfers

WEB = Path(__file__).with_name("web")
PACKAGES = {"codex-phone_0.1.0_all.deb", "codex-phone_0.2.0_all.deb", "codex-phone_0.2.1_all.deb",
            "codex-phone_0.2.2_all.deb", "codex-phone_0.2.3_all.deb", "codex-phone_0.2.4_all.deb",
            "codex-phone_0.2.5_all.deb", "codex-phone_0.2.6_all.deb", "codex-phone_0.2.7_all.deb"}
ASSETS = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/app.js": ("app.js", "text/javascript; charset=utf-8"),
    "/files.js": ("files.js", "text/javascript; charset=utf-8"),
    "/style.css": ("style.css", "text/css; charset=utf-8"),
    "/sw.js": ("sw.js", "text/javascript; charset=utf-8"),
    "/app.webmanifest": ("app.webmanifest", "application/manifest+json"),
    "/icon.png": ("icon.png", "image/png"),
    "/icon-512.png": ("icon-512.png", "image/png"),
}
ONLINE_SECONDS = 15
COMMAND_SECONDS = 30
PAIR_SECONDS = 300
OWNER_ROUNDS = 600_000
LOGIN_WINDOW = 15 * 60
LOGIN_PER_CLIENT = 5
LOGIN_TOTAL = 20
P256_ORDER = 0xFFFFFFFF00000000FFFFFFFFFFFFFFFFBCE6FAADA7179E84F3B9CAC2FC632551
SCHEMA = """
CREATE TABLE IF NOT EXISTS devices (
    id TEXT PRIMARY KEY, name TEXT NOT NULL, token TEXT NOT NULL,
    seen REAL NOT NULL, snapshot TEXT NOT NULL DEFAULT '{}'
);
CREATE TABLE IF NOT EXISTS pairing (code TEXT PRIMARY KEY, expires REAL NOT NULL);
CREATE TABLE IF NOT EXISTS commands (
    id TEXT PRIMARY KEY, device TEXT NOT NULL REFERENCES devices(id) ON DELETE CASCADE,
    body TEXT NOT NULL, expires REAL NOT NULL, status TEXT NOT NULL, result TEXT
);
CREATE INDEX IF NOT EXISTS commands_device ON commands(device, status);
CREATE TABLE IF NOT EXISTS subscriptions (endpoint TEXT PRIMARY KEY, body TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS login_attempts (
    id INTEGER PRIMARY KEY, client TEXT NOT NULL, attempted_at REAL NOT NULL
);
"""


def digest(value):
    return hashlib.sha256(value.encode()).hexdigest()


def verifier(key, salt):
    return hashlib.pbkdf2_hmac("sha256", key.encode(), bytes.fromhex(salt), OWNER_ROUNDS).hex()


def is_pin(value):
    return len(value) == 6 and all("0" <= digit <= "9" for digit in value)


def init_owner(path):
    key = getpass.getpass("新管理 PIN（6 位数字）: ")
    if not is_pin(key):
        raise ValueError("PIN 必须是 6 位数字")
    if key != getpass.getpass("再次输入管理 PIN: "):
        raise ValueError("两次输入的 PIN 不一致")
    salt = secrets.token_hex(32)
    record = {"salt": salt, "verifier": verifier(key, salt), "kind": "pin"}
    with path.open("x", encoding="utf-8") as file:
        json.dump(record, file)


class APIError(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


class Relay(ThreadingMixIn, HTTPServer):
    daemon_threads = True
    request_queue_size = 32

    def __init__(self, listen, database, secret, origin, push_key=None, push_subject=None,
                 owner_file=None, owner_push=False):
        super().__init__(listen, Handler)
        self.database, self.secret, self.origin = database, secret or secrets.token_urlsafe(48), origin
        self.owner_file = owner_file if not secret else None
        self.push_key, self.push_subject = push_key, push_subject
        self.push_public = os.environ.get("CODEX_PHONE_VAPID_PUBLIC_KEY")
        self.owner_push = owner_push
        self.secure = origin.startswith("https://")
        self.slots = threading.BoundedSemaphore(32)
        self.login_slots = threading.BoundedSemaphore(2)
        with self.db() as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.executescript(SCHEMA)
            db.executescript(FILE_SCHEMA)
        self.transfers = Transfers(self)

    def service_actions(self):
        try:
            self.transfers.cleanup()
        except (OSError, sqlite3.Error):
            pass

    def process_request(self, request, address):
        if not self.slots.acquire(blocking=False):
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, address)
        except BaseException:
            self.slots.release()
            raise

    def process_request_thread(self, request, address):
        try:
            super().process_request_thread(request, address)
        finally:
            self.slots.release()

    @contextmanager
    def db(self):
        db = sqlite3.connect(self.database, timeout=5)
        db.row_factory = sqlite3.Row
        try:
            db.execute("PRAGMA foreign_keys=ON")
            with db:
                yield db
        finally:
            db.close()

    def session(self):
        expiry = int(time.time()) + 7 * 86400
        value = f"{expiry}.{secrets.token_hex(16)}"
        return f"{value}.{self.signature(value)}"

    def reserve_login_attempt(self, client):
        now = time.time()
        with self.db() as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("DELETE FROM login_attempts WHERE attempted_at<=?", (now - LOGIN_WINDOW,))
            counts = db.execute("SELECT COUNT(*), COUNT(CASE WHEN client=? THEN 1 END)"
                                " FROM login_attempts", (client,)).fetchone()
            if counts[1] >= LOGIN_PER_CLIENT or counts[0] >= LOGIN_TOTAL:
                raise APIError(429, "登录尝试过多，请稍后重试，最长需等待 15 分钟")
            return db.execute("INSERT INTO login_attempts (client,attempted_at) VALUES (?,?)",
                              (client, now)).lastrowid

    def check_owner(self, key, client):
        if self.owner_file is not None and not self.owner_file.exists():
            raise APIError(503, "请先在服务器终端设置管理 PIN")
        if not isinstance(key, str) or len(key) > 1024:
            return False
        if self.owner_file is None:
            return hmac.compare_digest(digest(key), digest(self.secret))
        if not self.login_slots.acquire(blocking=False):
            raise APIError(429, "登录繁忙，请稍后重试")
        try:
            owner = json.loads(self.owner_file.read_text(encoding="utf-8"))
            if owner.get("kind") == "pin" and not is_pin(key):
                return False
            attempt = self.reserve_login_attempt(client)
            correct = hmac.compare_digest(verifier(key, owner["salt"]), owner["verifier"])
            if correct:
                with self.db() as db:
                    db.execute("DELETE FROM login_attempts WHERE id=?", (attempt,))
            return correct
        finally:
            self.login_slots.release()

    def signature(self, value):
        return hmac.new(self.secret.encode(), value.encode(), hashlib.sha256).hexdigest()

    def session_valid(self, token):
        try:
            expiry, nonce, sig = token.split(".")
            return int(expiry) > time.time() and hmac.compare_digest(
                sig, self.signature(f"{expiry}.{nonce}"))
        except (ValueError, TypeError):
            return False

    def notify(self, device, old, new):
        self.configure_owner_push()
        if not self.push_key:
            return
        previous = {task["id"]: task for task in old.get("tasks", [])}
        for task in new.get("tasks", []):
            before = previous.get(task["id"], {})
            old_requests = {item["id"] for item in before.get("pending", [])}
            for pending in task.get("pending", []):
                if pending["id"] not in old_requests:
                    self.push(device, task["id"], "Codex 需要你回答" if pending["kind"] == "input"
                              else "Codex 等待审批")
            state = task["status"]
            if (state != before.get("status") or task.get("finished") != before.get("finished")
                    or task.get("completion") != before.get("completion")):
                titles = {"completed": "Codex 任务已完成", "failed": "Codex 任务失败",
                          "interrupted": "Codex 任务已中断"}
                if state in titles:
                    self.push(device, task["id"], titles[state])

    def configure_owner_push(self):
        if not self.owner_push or self.push_key or not self.owner_file.exists():
            return
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric import ec

        owner = json.loads(self.owner_file.read_text(encoding="utf-8"))
        seed = hmac.new(bytes.fromhex(owner["verifier"]), b"Codex Remote VAPID key v1",
                        hashlib.sha256).digest()
        private_key = ec.derive_private_key(int.from_bytes(seed, "big") % (P256_ORDER - 1) + 1, ec.SECP256R1())
        public = private_key.public_key().public_bytes(serialization.Encoding.X962,
                                                      serialization.PublicFormat.UncompressedPoint)
        private = private_key.private_bytes(serialization.Encoding.DER,
                                            serialization.PrivateFormat.PKCS8,
                                            serialization.NoEncryption())
        self.push_public = base64.urlsafe_b64encode(public).decode().rstrip("=")
        self.push_subject = self.origin
        self.push_key = base64.urlsafe_b64encode(private).decode()

    def push(self, device, task, title):
        from pywebpush import WebPushException, webpush

        with self.db() as db:
            subscriptions = db.execute("SELECT endpoint, body FROM subscriptions").fetchall()
        payload = json.dumps({"title": title, "device": device, "task": task})
        for sub in subscriptions:
            try:
                webpush(subscription_info=json.loads(sub["body"]), data=payload,
                        vapid_private_key=self.push_key, vapid_claims={"sub": self.push_subject},
                        ttl=120, timeout=5)
            except WebPushException as error:
                if error.response is not None and error.response.status_code in (404, 410):
                    with self.db() as db:
                        db.execute("DELETE FROM subscriptions WHERE endpoint=?", (sub["endpoint"],))
            except OSError:
                pass


class Handler(BaseHTTPRequestHandler):
    server_version = "CodexPhone"
    timeout = 10

    def log_message(self, *_):
        pass

    def reply(self, status, content, media="application/json", cookie=None):
        payload = content if isinstance(content, bytes) else json.dumps(content).encode()
        self.send_response(status)
        self.send_header("Content-Type", media)
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Security-Policy",
                         "default-src 'self'; img-src 'self' blob:; object-src 'none'; base-uri 'none'; "
                         "frame-ancestors 'none'; form-action 'self'")
        if cookie:
            self.send_header("Set-Cookie", cookie)
        self.end_headers()
        self.wfile.write(payload)

    def cookie(self, value, age):
        secure = "; Secure" if self.server.secure else ""
        return f"codex_phone={value}; Path=/; Max-Age={age}; HttpOnly; SameSite=Strict{secure}"

    def body(self):
        size = int(self.headers.get("Content-Length", "0"))
        if not 0 < size <= 2_000_000:
            raise APIError(413, "请求大小无效")
        body = json.loads(self.rfile.read(size))
        if not isinstance(body, dict):
            raise ValueError
        return body

    def browser(self):
        if self.command == "POST":
            if (self.headers.get("Origin") != self.server.origin
                    or self.headers.get("X-Codex-Phone") != "1"):
                raise APIError(403, "请求来源不匹配")
        if self.path == "/api/login":
            return
        for part in self.headers.get("Cookie", "").split(";"):
            key, _, value = part.strip().partition("=")
            if key == "codex_phone" and self.server.session_valid(value):
                return
        raise APIError(401, "请登录")

    def login_client(self):
        if self.server.secure and self.client_address[0] == "127.0.0.1":
            proxied = self.headers.get("X-Codex-Phone-Client", "")
            try:
                return str(ipaddress.ip_address(proxied))
            except ValueError:
                pass
        return self.client_address[0]

    def do_GET(self):
        self.handle_request()

    def do_POST(self):
        self.handle_request()

    def handle_request(self):
        address = urlsplit(self.path)
        self.path = address.path
        try:
            if self.command == "GET" and self.path in ASSETS:
                file, media = ASSETS[self.path]
                self.reply(200, (WEB / file).read_bytes(), media)
            elif (self.command == "GET" and self.path.startswith("/downloads/")
                  and self.path[len("/downloads/"):] in PACKAGES):
                package = WEB.parent / "dist" / self.path.rsplit("/", 1)[1]
                if not package.is_file():
                    raise APIError(404, "安装包尚未上传")
                self.reply(200, package.read_bytes(), "application/vnd.debian.binary-package")
            elif self.command == "GET" and self.path == "/health":
                self.reply(200, {"ok": True})
            elif self.path.startswith(("/api/files/", "/agent/files/")):
                self.file_request(parse_qs(address.query))
            elif self.path.startswith("/agent/") and self.command == "POST":
                body, changed = self.agent(self.body())
                self.reply(200, body)
                if changed:
                    self.server.notify(*changed)
            elif self.path.startswith("/api/"):
                self.browser()
                if self.command == "POST" and self.path == "/api/login":
                    supplied = self.body().get("key")
                    if not self.server.check_owner(supplied, self.login_client()):
                        raise APIError(401, "登录 PIN 或管理密钥不正确")
                    self.reply(200, {"ok": True}, cookie=self.cookie(self.server.session(), 7 * 86400))
                elif self.command == "POST" and self.path == "/api/logout":
                    self.reply(200, {"ok": True}, cookie=self.cookie("", 0))
                else:
                    self.reply(200, self.dashboard(self.body() if self.command == "POST" else {}))
            else:
                raise APIError(404, "页面不存在")
        except (APIError, TransferError) as error:
            self.reply(error.status, {"error": str(error)})
        except (ValueError, TypeError, KeyError):
            self.reply(400, {"error": "请求内容无效"})
        except (BrokenPipeError, ConnectionResetError, TimeoutError):
            pass
        except OSError:
            self.reply(507, {"error": "中转暂时无法读写文件"})

    def file_request(self, query):
        browser = self.path.startswith("/api/")
        if browser:
            self.browser()
        actor = "browser" if browser else "agent"
        operation = self.path.rsplit("/", 1)[1]
        control = operation == "control" and self.command == "POST"
        if not control and operation != "chunk":
            raise APIError(404, "文件接口不存在")
        if control:
            body = self.body()
        write = self.command == "POST" and not control
        if write:
            size = int(self.headers.get("Content-Length", "0"))
            if not 0 < size <= CHUNK:
                raise APIError(413, "分块大小无效")
        with self.server.db() as db:
            if not browser:
                authorization = self.headers.get("Authorization", "")
                token = authorization[7:] if authorization.startswith("Bearer ") else ""
                row = db.execute("SELECT id FROM devices WHERE token=?", (digest(token),)).fetchone()
                if not row:
                    raise APIError(401, "设备未配对或已撤销")
                device = row["id"]
            elif control:
                device = body.get("device")
            else:
                device = query["device"][0]
            store = self.server.transfers
            if control:
                if body.get("kind") not in {"list", "jobs", "resume"}:
                    db.execute("BEGIN IMMEDIATE")
                result = store.control(db, device, body, actor, time.time())
            else:
                offset = int(query["offset"][0])
                file_id = query["id"][0]
                if write:
                    data = self.rfile.read(size)
                    if len(data) != size:
                        raise APIError(400, "分块未收齐")
                    db.execute("BEGIN IMMEDIATE")
                row = store.find(db, device, file_id)
                if write:
                    result = store.put(db, row, offset, data, self.headers.get("X-Chunk-SHA256"), actor, time.time())
                else:
                    data, sha = store.get(db, row, offset, actor, time.time())
        if control or write:
            if control and not browser and body.get("kind") == "delivered":
                store.remove_blob(body["id"])
            self.reply(200, result)
        else:
            self.send_response(200)
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("X-Chunk-SHA256", sha)
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            self.wfile.write(data)

    def dashboard(self, body):
        now = time.time()
        with self.server.db() as db:
            if self.command == "GET" and self.path == "/api/result":
                return {"command": self.command_result(db, now)}
            if self.command == "GET" and self.path == "/api/state":
                self.server.configure_owner_push()
                devices = []
                for device in db.execute("SELECT id,name,seen,snapshot FROM devices ORDER BY name,id"):
                    devices.append({"id": device["id"], "name": device["name"], "seen": device["seen"],
                                    "online": device["seen"] > now - ONLINE_SECONDS,
                                    **json.loads(device["snapshot"])})
                return {"devices": devices, "command": self.command_result(db, now),
                        "pushKey": self.server.push_public if self.server.push_key else None}
            if self.command != "POST":
                raise APIError(404, "接口不存在")
            if self.path == "/api/pair":
                code = secrets.token_hex(8)
                db.execute("DELETE FROM pairing WHERE expires<?", (now,))
                db.execute("INSERT INTO pairing VALUES (?,?)", (digest(code), now + PAIR_SECONDS))
                return {"code": code, "expires": now + PAIR_SECONDS}
            if self.path == "/api/revoke":
                db.execute("DELETE FROM devices WHERE id=?", (body["device"],))
                return {"ok": True}
            if self.path == "/api/subscribe" and self.server.push_key:
                endpoint = body["endpoint"]
                host = urlsplit(endpoint)
                allowed = host.hostname in {"fcm.googleapis.com", "updates.push.services.mozilla.com"} or (
                    host.hostname and host.hostname.endswith(".push.apple.com"))
                if (not allowed or host.scheme != "https" or host.username or host.password
                        or host.port not in (None, 443) or not isinstance(body["keys"], dict)
                        or not all(isinstance(body["keys"].get(k), str) for k in ("auth", "p256dh"))):
                    raise ValueError
                db.execute("INSERT OR REPLACE INTO subscriptions VALUES (?,?)", (endpoint, json.dumps(body)))
                return {"ok": True}
            if self.path != "/api/action":
                raise APIError(404, "接口不存在")
            device = body["device"]
            if body["kind"] not in {"start", "message", "interrupt", "decision", "history", "usage"}:
                raise ValueError
            row = db.execute("SELECT seen FROM devices WHERE id=?", (device,)).fetchone()
            if not row or row["seen"] <= now - ONLINE_SECONDS:
                raise APIError(409, "电脑离线")
            encoded = json.dumps(body, ensure_ascii=False)
            limit = 850_000 if body["kind"] in ("start", "message") else 32_000
            if len(encoded.encode()) > limit:
                raise APIError(413, "消息或附件大小超出限制")
            command = secrets.token_hex(16)
            db.execute("DELETE FROM commands WHERE expires<?", (now - 86400,))
            db.execute("UPDATE commands SET body='{}' WHERE status='queued' AND expires<=? AND body!='{}'",
                       (now,))
            db.execute("INSERT INTO commands VALUES (?,?,?,?,?,NULL)",
                       (command, device, encoded, now + COMMAND_SECONDS, "queued"))
            return {"id": command}

    def command_result(self, db, now):
        row = db.execute("SELECT id,status,expires,result FROM commands WHERE id=?",
                         (self.headers.get("X-Command-Id"),)).fetchone()
        if not row:
            return None
        result = dict(row)
        if ((result["status"] == "queued" and result["expires"] <= now)
                or (result["status"] == "delivered" and result["expires"] + 35 <= now)):
            result["status"] = "expired"
        if result["status"] == "accepted" and result.get("result"):
            result["data"] = json.loads(result.pop("result"))
        return result

    def agent(self, body):
        now = time.time()
        with self.server.db() as db:
            db.execute("BEGIN IMMEDIATE")
            if self.path == "/agent/pair":
                code, name = body["code"].strip().lower(), body["name"].strip()
                if not name or len(name) > 80:
                    raise ValueError
                used = db.execute("DELETE FROM pairing WHERE code=? AND expires>?", (digest(code), now))
                if used.rowcount != 1:
                    raise APIError(403, "配对码无效或已过期")
                device, token = secrets.token_hex(16), secrets.token_urlsafe(32)
                db.execute("INSERT INTO devices (id,name,token,seen) VALUES (?,?,?,0)",
                           (device, name, digest(token)))
                return {"id": device, "token": token}, None
            if self.path != "/agent/sync":
                raise APIError(404, "接口不存在")
            authorization = self.headers.get("Authorization", "")
            token = authorization[7:] if authorization.startswith("Bearer ") else ""
            device = db.execute("SELECT id,snapshot FROM devices WHERE token=?", (digest(token),)).fetchone()
            if not device:
                raise APIError(401, "设备未配对或已撤销")
            device_id = device["id"]
            snapshot = body.get("snapshot")
            if snapshot is not None:
                if (not isinstance(snapshot, dict)
                        or set(snapshot) - {"tasks", "projects", "conversations", "workspaces", "models", "usage",
                                            "fileDirectories"}
                        or not isinstance(snapshot.get("fileDirectories", []), list)
                        or not isinstance(snapshot.get("projects"), list)
                        or not isinstance(snapshot.get("tasks"), list)
                        or not isinstance(snapshot.get("conversations", []), list)
                        or not isinstance(snapshot.get("workspaces", []), list)
                        or not isinstance(snapshot.get("models", []), list)
                        or not isinstance(snapshot.get("usage", []), list)
                        or any(not isinstance(task, dict) or "id" not in task or "status" not in task
                               for task in snapshot["tasks"])):
                    raise ValueError
                db.execute("UPDATE devices SET seen=?,snapshot=? WHERE id=?",
                           (now, json.dumps(snapshot), device_id))
            else:
                db.execute("UPDATE devices SET seen=? WHERE id=?", (now, device_id))
            for ack in body.get("acks", []):
                answer = json.dumps(ack["data"], ensure_ascii=False) if "data" in ack else None
                db.execute("UPDATE commands SET status=?,result=? WHERE id=? AND device=? AND status='delivered'",
                           ("accepted" if ack["ok"] else "rejected",
                            answer if ack["ok"] else ack.get("message", "")[:300],
                            ack["id"], device_id))
            rows = db.execute("SELECT id,body,expires FROM commands WHERE device=? AND status='queued' AND expires>?"
                              " ORDER BY rowid LIMIT 1", (device_id, now)).fetchall()
            db.executemany("UPDATE commands SET status='delivered',body='{}' WHERE id=?",
                           [(row["id"],) for row in rows])
            return {"commands": [{**json.loads(row["body"]), "id": row["id"], "expires": row["expires"]}
                                 for row in rows]}, (
                (device_id, json.loads(device["snapshot"]), snapshot) if snapshot is not None else None)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--bind", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8877)
    parser.add_argument("--db", default="relay.sqlite3")
    parser.add_argument("--origin", default="http://127.0.0.1:8877")
    parser.add_argument("--owner-file", type=Path)
    parser.add_argument("--init-owner", action="store_true")
    parser.add_argument("--owner-push", action="store_true")
    options = parser.parse_args()
    os.umask(0o077)
    if options.init_owner:
        if not options.owner_file:
            parser.error("--init-owner requires --owner-file")
        try:
            init_owner(options.owner_file)
        except (OSError, ValueError) as error:
            parser.exit(1, "{0}\n".format(error))
        print("管理 PIN 已初始化。")
        return
    parsed = urlsplit(options.origin)
    if (options.bind != "127.0.0.1" or parsed.path or parsed.query or parsed.fragment or parsed.username or not parsed.netloc
            or (parsed.scheme != "https" and not (
                parsed.scheme == "http" and parsed.hostname in ("127.0.0.1", "localhost", "::1")
                and options.bind in ("127.0.0.1", "::1")))):
        parser.error("Bind to 127.0.0.1 and use a public HTTPS origin or a loopback HTTP origin")
    secret = os.environ.get("CODEX_PHONE_ADMIN_KEY", "")
    if secret and (len(secret) < 32 or any(ord(ch) > 127 for ch in secret)):
        parser.error("Set CODEX_PHONE_ADMIN_KEY to a randomly generated ASCII key (32+ characters)")
    if not secret and options.owner_file is None:
        parser.error("Set CODEX_PHONE_ADMIN_KEY or --owner-file")
    push_key = os.environ.get("CODEX_PHONE_VAPID_PRIVATE_KEY")
    push_subject = os.environ.get("CODEX_PHONE_VAPID_SUBJECT")
    if options.owner_push and (not options.owner_file or secret or not parsed.scheme == "https"):
        parser.error("--owner-push requires --owner-file and public HTTPS")
    if push_key or options.owner_push:
        import pywebpush  # noqa: F401
    if push_key:
        if not push_subject or not os.environ.get("CODEX_PHONE_VAPID_PUBLIC_KEY"):
            parser.error("Set the VAPID public key and subject as well")
    with Relay((options.bind, options.port), options.db, secret, options.origin, push_key, push_subject,
               owner_file=options.owner_file, owner_push=options.owner_push) as app:
        app.serve_forever()


if __name__ == "__main__":
    main()
