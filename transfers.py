"""Authenticated file transfer state. Only chunks are stored outside SQLite."""

import hashlib
import json
import os
import re
import shutil
import time
from pathlib import Path

CHUNK = 1_048_576
LIMIT = 300_000_000
TTL = 86_400
DIGEST = re.compile(r"[a-f0-9]{64}\Z")
IDENT = re.compile(r"[a-f0-9]{32}\Z")
THREAD = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,159}\Z")

SCHEMA = """
CREATE TABLE IF NOT EXISTS file_batches (
 id TEXT PRIMARY KEY, device TEXT NOT NULL REFERENCES devices(id) ON DELETE CASCADE,
 thread TEXT NOT NULL, command TEXT NOT NULL, destination TEXT NOT NULL,
 status TEXT NOT NULL, created REAL NOT NULL, touched REAL NOT NULL, error TEXT
);
CREATE TABLE IF NOT EXISTS file_transfers (
 id TEXT PRIMARY KEY, device TEXT NOT NULL REFERENCES devices(id) ON DELETE CASCADE,
 thread TEXT NOT NULL, batch TEXT REFERENCES file_batches(id) ON DELETE CASCADE,
 direction TEXT NOT NULL, name TEXT NOT NULL, size INTEGER NOT NULL, digest TEXT,
 hashes TEXT NOT NULL DEFAULT '[]', received INTEGER NOT NULL DEFAULT 0,
 delivered INTEGER NOT NULL DEFAULT 0, status TEXT NOT NULL,
 created REAL NOT NULL, touched REAL NOT NULL, expires REAL NOT NULL, error TEXT
);
CREATE INDEX IF NOT EXISTS file_thread ON file_transfers(device, thread, created);
"""


class TransferError(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


def require(condition, message, status=400):
    if not condition:
        raise TransferError(status, message)


def filename(value):
    require(isinstance(value, str) and 0 < len(value.encode()) <= 240 and value.strip()
            and value not in {".", ".."} and not any(ch in value for ch in "/\\")
            and not any(ord(ch) < 32 or ord(ch) == 127 for ch in value), "文件名无效")
    return value


def ident(value):
    require(isinstance(value, str) and IDENT.fullmatch(value), "文件编号无效")
    return value


def thread_id(value):
    require(isinstance(value, str) and THREAD.fullmatch(value), "对话编号无效")
    return value


def metadata(row):
    return {key: row[key] for key in ("id", "thread", "batch", "direction", "name", "size",
                                     "received", "delivered", "status", "created", "touched", "expires", "error")}


class Transfers:
    def __init__(self, relay):
        self.relay = relay
        self.root = Path(relay.database).resolve().with_suffix(".files")
        self.root.mkdir(mode=0o700, exist_ok=True)
        self.limit = int(os.getenv("CODEX_PHONE_FILE_BUDGET", "2000000000"))
        self.reserve = int(os.getenv("CODEX_PHONE_FILE_RESERVE", "536870912"))
        self.last_cleanup = 0

    def blob(self, value):
        return self.root / ident(value)

    def remove_blob(self, value):
        try:
            self.blob(value).unlink()
        except FileNotFoundError:
            pass

    def cleanup(self):
        now = time.time()
        if now - self.last_cleanup < 30:
            return
        self.last_cleanup = now
        with self.relay.db() as db:
            db.execute("BEGIN IMMEDIATE")
            rows = db.execute("SELECT id,batch FROM file_transfers WHERE expires<=? AND status IN "
                              "('uploading','ready','error')", (now,)).fetchall()
            for row in rows:
                self.remove_blob(row["id"])
                db.execute("UPDATE file_transfers SET status='expired' WHERE id=?", (row["id"],))
                if row["batch"]:
                    db.execute("UPDATE file_batches SET status='expired',touched=? WHERE id=? AND status='waiting'",
                               (now, row["batch"]))
            db.execute("UPDATE file_batches SET status='uncertain',error=? WHERE status='starting' AND touched<?",
                       ("电脑确认超时，请先检查对话是否已开始执行", now - 120))
            for path in self.root.iterdir():
                if IDENT.fullmatch(path.name) and not db.execute(
                        "SELECT 1 FROM file_transfers WHERE id=? AND status!='delivered'", (path.name,)).fetchone():
                    self.remove_blob(path.name)

    def capacity(self, db, amount):
        used, outstanding = db.execute(
            "SELECT COALESCE(SUM(size),0),COALESCE(SUM(size-received),0) FROM file_transfers "
            "WHERE status IN ('uploading','ready','error') AND expires>?", (time.time(),)).fetchone()
        require(used + amount <= self.limit and shutil.disk_usage(self.root).free >=
                self.reserve + outstanding + amount, "中转磁盘空间不足，请稍后重试", 507)

    def find(self, db, device, value):
        row = db.execute("SELECT * FROM file_transfers WHERE device=? AND id=?", (device, ident(value))).fetchone()
        require(row, "找不到这份附件", 404)
        return row

    def add(self, db, device, thread, batch, direction, entry, now):
        value = ident(entry["id"])
        name = filename(entry["name"])
        size = entry["size"]
        sha = entry.get("digest")
        require(type(size) is int and 0 < size <= LIMIT, "单个文件须在 300 MB 以内")
        require(direction == "in" or (isinstance(sha, str) and DIGEST.fullmatch(sha)), "文件校验值无效")
        self.capacity(db, size)
        db.execute("INSERT INTO file_transfers (id,device,thread,batch,direction,name,size,digest,status,"
                   "created,touched,expires) VALUES (?,?,?,?,?,?,?,?,'uploading',?,?,?)",
                   (value, device, thread, batch, direction, name, size, sha, now, now, now + TTL))

    def begin(self, db, body, now):
        device, thread, batch = body["device"], thread_id(body["thread"]), ident(body["id"])
        exists = db.execute("SELECT device,thread FROM file_batches WHERE id=?", (batch,)).fetchone()
        if exists:
            require((exists["device"], exists["thread"]) == (device, thread), "批次已存在", 409)
            rows = db.execute("SELECT * FROM file_transfers WHERE batch=? ORDER BY rowid", (batch,))
            return {"files": [metadata(row) for row in rows]}
        found = db.execute("SELECT snapshot FROM devices WHERE id=?", (device,)).fetchone()
        require(found, "设备不存在", 404)
        snapshot = json.loads(found["snapshot"])
        require(any(row.get("id") == thread for row in snapshot.get("conversations", []))
                or any(row.get("threadId") == thread for row in snapshot.get("tasks", [])),
                "这段对话尚未在电脑上同步", 409)
        files, command, destination = body["files"], body["command"], body.get("destination", "")
        require(isinstance(files, list) and 0 < len(files) <= 4, "每条消息最多四份文件")
        require(isinstance(command, dict) and set(command) <= {"text", "model", "effort", "reviewer"}
                and isinstance(command.get("text"), str) and len(command["text"]) <= 7000
                and all(isinstance(value, str) for value in command.values()), "指令格式无效")
        require(isinstance(destination, str) and len(destination) <= 80, "目录名称无效")
        db.execute("INSERT INTO file_batches VALUES (?,?,?,?,?,'waiting',?,?,NULL)",
                   (batch, device, thread, json.dumps(command), destination, now, now))
        for entry in files:
            self.add(db, device, thread, batch, "in", entry, now)
        return {"files": [metadata(row) for row in db.execute(
            "SELECT * FROM file_transfers WHERE batch=? ORDER BY rowid", (batch,))]}

    def put(self, db, row, offset, data, sha, actor, now):
        require(row["direction"] == ("in" if actor == "browser" else "out"), "文件方向不匹配", 403)
        require(row["expires"] > now and row["status"] in {"uploading", "ready"}, "传输已过期或结束", 409)
        require(0 <= offset < row["size"] and offset % CHUNK == 0
                and len(data) == min(CHUNK, row["size"] - offset), "分块长度无效")
        require(hashlib.sha256(data).hexdigest() == sha, "分块校验失败", 422)
        hashes = json.loads(row["hashes"])
        if offset < row["received"]:
            require(hashes[offset // CHUNK] == sha, "已上传部分与所选文件不一致", 409)
            return {"received": row["received"]}
        require(offset == row["received"], "分块顺序不匹配", 409)
        path = self.blob(row["id"])
        with path.open("r+b" if path.exists() else "w+b") as stream:
            stream.seek(offset)
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        hashes.append(sha)
        count = offset + len(data)
        status = "ready" if count == row["size"] else "uploading"
        if status == "ready" and row["digest"]:
            check = hashlib.sha256()
            with path.open("rb") as stream:
                for block in iter(lambda: stream.read(CHUNK), b""):
                    check.update(block)
            require(check.hexdigest() == row["digest"], "原文件已改变，无法完成分享", 422)
        expires = now + TTL
        db.execute("UPDATE file_transfers SET hashes=?,received=?,status=?,touched=?,expires=? WHERE id=?",
                   (json.dumps(hashes), count, status, now, expires, row["id"]))
        return {"received": count}

    def get(self, db, row, offset, actor, now):
        require(row["direction"] == ("out" if actor == "browser" else "in"), "文件方向不匹配", 403)
        require(row["status"] == "ready" and row["expires"] > now, "文件尚未就绪或已过期", 409)
        require(0 <= offset < row["size"] and offset % CHUNK == 0, "分块位置无效")
        with self.blob(row["id"]).open("rb") as stream:
            stream.seek(offset)
            data = stream.read(min(CHUNK, row["size"] - offset))
        sha = json.loads(row["hashes"])[offset // CHUNK]
        require(hashlib.sha256(data).hexdigest() == sha, "中转文件校验失败", 422)
        return data, sha

    def list(self, db, device, thread):
        rows = db.execute("SELECT f.*, b.status AS batch_status, b.error AS batch_error "
                          "FROM file_transfers f LEFT JOIN file_batches b ON f.batch=b.id "
                          "WHERE f.device=? AND f.thread=? ORDER BY f.created DESC LIMIT 100", (device, thread))
        now = time.time()
        files = []
        for row in rows:
            card = metadata(row)
            if card["status"] in {"ready", "uploading", "error"} and card["expires"] <= now:
                card["status"] = "expired"
            card.update(batchStatus=row["batch_status"], batchError=row["batch_error"])
            files.append(card)
        return {"files": files[::-1]}

    def jobs(self, db, device, now):
        outgoing = db.execute("SELECT * FROM file_transfers WHERE device=? AND direction='out' "
                              "AND status='uploading' AND expires>? ORDER BY created LIMIT 8", (device, now))
        incoming = db.execute("SELECT * FROM file_transfers WHERE device=? AND direction='in' "
                              "AND status='ready' AND expires>? ORDER BY created LIMIT 8", (device, now))
        batches = db.execute("SELECT b.* FROM file_batches b WHERE device=? AND status='waiting' "
                             "AND NOT EXISTS (SELECT 1 FROM file_transfers f WHERE f.batch=b.id "
                             "AND f.status!='delivered') ORDER BY created LIMIT 4", (device,))
        return {"out": [metadata(row) for row in outgoing],
                "in": [{**metadata(row), "hashes": json.loads(row["hashes"]),
                        "destination": db.execute("SELECT destination FROM file_batches WHERE id=?",
                                                  (row["batch"],)).fetchone()[0]} for row in incoming],
                "batches": [{"id": row["id"], "thread": row["thread"], "command": json.loads(row["command"]),
                             "files": [f[0] for f in db.execute(
                                 "SELECT id FROM file_transfers WHERE batch=? ORDER BY rowid", (row["id"],))]}
                            for row in batches]}

    def control(self, db, device, body, actor, now):
        kind = body["kind"]
        if actor == "browser" and kind == "begin":
            return self.begin(db, body, now)
        if kind == "list" and actor == "browser":
            return self.list(db, device, thread_id(body["thread"]))
        if kind == "jobs" and actor == "agent":
            return self.jobs(db, device, now)
        if kind == "restart" and actor == "browser":
            changed = db.execute("UPDATE file_batches SET status='waiting',error=NULL,touched=? "
                                 "WHERE id=? AND device=? AND status='failed'",
                                 (now, ident(body["id"]), device)).rowcount
            require(changed, "这条指令当前不能重试", 409)
            return {"ok": True}
        if kind == "share" and actor == "agent":
            existing = db.execute("SELECT device,thread,digest FROM file_transfers WHERE id=?",
                                  (ident(body["id"]),)).fetchone()
            thread = thread_id(body["thread"])
            if existing:
                require((existing["device"], existing["thread"], existing["digest"]) ==
                        (device, thread, body["digest"]), "分享记录冲突", 409)
            else:
                self.add(db, device, thread, None, "out", body, now)
            return {"ok": True}
        if kind in {"claim", "finished"} and actor == "agent":
            batch = ident(body["id"])
            old = "waiting" if kind == "claim" else "starting"
            state = "starting" if kind == "claim" else (
                "failed" if body.get("error") else "submitted" if body.get("submitted") else "started")
            if kind == "claim":
                require(not db.execute("SELECT 1 FROM file_transfers WHERE batch=? AND status!='delivered'",
                                       (batch,)).fetchone(), "文件还未送达", 409)
            changed = db.execute("UPDATE file_batches SET status=?,touched=?,error=? WHERE id=? AND device=? AND status=?",
                                 (state, now, body.get("error"), batch, device, old)).rowcount
            return {"ok": bool(changed)}
        row = self.find(db, device, body["id"])
        if actor == "browser" and kind == "resume":
            require(row["direction"] == "in" and row["status"] == "uploading" and row["expires"] > now,
                    "上传已结束或过期", 409)
            return {**metadata(row), "hashes": json.loads(row["hashes"])}
        if actor == "browser" and kind == "retry":
            expired = row["expires"] <= now or row["status"] == "expired"
            require((expired and row["direction"] == "out") or (not expired and row["status"] == "error"),
                    "这份文件当前无法重取", 409)
            if expired:
                self.capacity(db, row["size"])
                self.remove_blob(row["id"])
                db.execute("UPDATE file_transfers SET received=0,hashes='[]',delivered=0 WHERE id=?", (row["id"],))
            status = "ready" if row["direction"] == "in" else "uploading"
            db.execute("UPDATE file_transfers SET status=?,error=NULL,touched=?,expires=? WHERE id=?",
                       (status, now, now + TTL, row["id"]))
            return {"ok": True}
        if actor == "agent" and kind == "progress":
            count = body["received"]
            require(row["direction"] == "in" and row["status"] == "ready"
                    and type(count) is int and 0 <= count <= row["size"], "接收进度无效")
            db.execute("UPDATE file_transfers SET delivered=?,touched=? WHERE id=?", (count, now, row["id"]))
            return {"ok": True}
        if actor == "agent" and kind == "delivered":
            require(row["direction"] == "in" and row["status"] in {"ready", "delivered"}, "接收状态无效")
            db.execute("UPDATE file_transfers SET status='delivered',delivered=size,touched=? WHERE id=?",
                       (now, row["id"]))
            return {"ok": True}
        if actor == "agent" and kind == "error":
            require(row["status"] in {"ready", "uploading"}, "文件状态已变化", 409)
            message = str(body["error"])[:180]
            db.execute("UPDATE file_transfers SET status='error',error=?,touched=? WHERE id=?",
                       (message, now, row["id"]))
            return {"ok": True}
        raise TransferError(404, "文件操作不存在")
