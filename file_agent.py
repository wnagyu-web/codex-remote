"""Workstation file operations, isolated from the Codex event loop."""

import hashlib
import json
import os
import stat
import threading
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path
from urllib.parse import urlencode

from transfers import CHUNK, LIMIT, filename, ident, thread_id


def file_hash(stream):
    digest = hashlib.sha256()
    for block in iter(lambda: stream.read(CHUNK), b""):
        digest.update(block)
    return digest.hexdigest()


def regular_file(path):
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    stream = os.fdopen(descriptor, "rb")
    if not stat.S_ISREG(os.fstat(descriptor).st_mode):
        stream.close()
        raise ValueError("只能分享普通文件")
    return stream


class FileAgent:
    def __init__(self, root, config, token, send, opener, read, write, api_error=RuntimeError):
        self.root = root / "file-transfers"
        self.config, self.token, self.send = config, token, send
        self.opener, self.read, self.write = opener, read, write
        self.api_error = api_error
        self.stop = threading.Event()
        self.jobs = {}
        self.lock = threading.Lock()

    def control(self, kind, **fields):
        return self.send(self.config()["url"], "/agent/files/control", {"kind": kind, **fields}, self.token)

    def chunk(self, value, offset, data=None):
        query = urlencode({"id": value, "offset": offset})
        headers = {"Authorization": "Bearer " + self.token}
        if data is not None:
            headers["Content-Type"] = "application/octet-stream"
            headers["X-Chunk-SHA256"] = hashlib.sha256(data).hexdigest()
        request = urllib.request.Request(self.config()["url"] + "/agent/files/chunk?" + query, data, headers)
        with self.opener.open(request, timeout=18) as response:
            if data is not None:
                return json.load(response)["received"]
            return response.read(CHUNK + 1)

    def register(self, thread, path):
        thread_id(thread)
        path = Path(path).resolve(strict=True)
        name = filename(path.name)
        with regular_file(path) as stream:
            size = os.fstat(stream.fileno()).st_size
            if not 0 < size <= LIMIT:
                raise ValueError("单个文件须在 300 MB 以内")
            digest = file_hash(stream)
        record = {"id": uuid.uuid4().hex, "thread": thread, "name": name, "size": size, "digest": digest}
        self.write(self.root / "out" / (record["id"] + ".json"), {**record, "path": str(path)})
        self.control("share", **record)
        return record["id"]

    def outgoing(self, job):
        value = ident(job["id"])
        record = self.read(self.root / "out" / (value + ".json"))
        if not record:
            raise ValueError("电脑上找不到原分享记录")
        with regular_file(record["path"]) as stream:
            if os.fstat(stream.fileno()).st_size != job["size"] or file_hash(stream) != record["digest"]:
                raise ValueError("原文件已修改，请明确选择要重新分享的文件")
            offset = job["received"]
            stream.seek(offset)
            while offset < job["size"] and not self.stop.is_set():
                block = stream.read(min(CHUNK, job["size"] - offset))
                if not block:
                    raise ValueError("原文件在传输期间发生变化")
                offset = self.chunk(value, offset, block)
                stream.seek(offset)

    def target_folder(self, job):
        settings = self.config()
        project = next((item["project"] for item in self.projects if item["id"] == job["thread"]), "未分类对话")
        alias = (job["destination"] or settings.get("fileProjectDirectories", {}).get(project)
                 or settings.get("fileDefaultDirectory"))
        if alias:
            configured = settings.get("fileDirectories", {}).get(alias)
            if not configured:
                raise ValueError("电脑上找不到此接收目录")
            folder = Path(configured)
        else:
            safe = "".join(ch if ch.isalnum() or ch in " ._-" else "_" for ch in project).strip(" .")
            folder = Path.home() / "Downloads" / "Codex Remote" / (safe[:80] or "未分类对话")
        folder.mkdir(parents=True, exist_ok=True)
        return folder.resolve()

    def incoming(self, job):
        value = ident(job["id"])
        receipt = self.root / "in" / (value + ".json")
        record = self.read(receipt)
        if not record:
            folder = self.target_folder(job)
            record = {"folder": str(folder)}
            self.write(receipt, record)
        if record.get("saved"):
            self.control("delivered", id=value)
            return
        folder = Path(record["folder"])
        partial = folder / (".codex-phone-" + value + ".part")
        name = filename(job["name"])
        hashes = job["hashes"]
        with os.fdopen(os.open(partial, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600), "r+b") as stream:
            offset = 0
            for expected in hashes:
                block = stream.read(min(CHUNK, job["size"] - offset))
                if not block or hashlib.sha256(block).hexdigest() != expected:
                    break
                offset += len(block)
            stream.seek(offset)
            stream.truncate()
            self.control("progress", id=value, received=offset)
            last_update = time.monotonic()
            while offset < job["size"]:
                if self.stop.is_set():
                    return
                block = self.chunk(value, offset)
                if len(block) != min(CHUNK, job["size"] - offset) or (
                        hashlib.sha256(block).hexdigest() != hashes[offset // CHUNK]):
                    raise ValueError("收到的文件分块校验失败")
                stream.write(block)
                offset += len(block)
                now = time.monotonic()
                if now - last_update >= 1 or offset == job["size"]:
                    stream.flush()
                    self.control("progress", id=value, received=offset)
                    last_update = now
            stream.flush()
            os.fsync(stream.fileno())
        original = Path(name)
        index = 1
        target = Path(record["target"]) if record.get("target") else folder / name
        while True:
            if target.exists() and target.samefile(partial):
                break
            record["target"] = str(target)
            self.write(receipt, record)
            try:
                os.link(partial, target, follow_symlinks=False)
                break
            except FileExistsError:
                index += 1
                if index > 10000:
                    raise ValueError("接收目录中同名文件过多")
                target = folder / (original.stem[:140] + f" ({index})" + original.suffix[:40])
        record["saved"] = str(target)
        self.write(receipt, record)
        partial.unlink(missing_ok=True)
        self.control("delivered", id=value)

    def run(self):
        while not self.stop.is_set():
            try:
                jobs = self.control("jobs")
                with self.lock:
                    self.jobs = {batch["id"]: batch for batch in jobs["batches"]}
                for side, transfer in (("in", self.incoming), ("out", self.outgoing)):
                    for job in jobs[side]:
                        if self.stop.is_set():
                            return
                        try:
                            transfer(job)
                        except (ValueError, FileNotFoundError, PermissionError, KeyError) as error:
                            message = str(error) if isinstance(error, ValueError) else "电脑无法读取或保存文件，请检查原文件和接收目录"
                            self.control("error", id=job["id"], error=message)
                        except urllib.error.HTTPError as error:
                            if error.code in {400, 403, 404, 409, 422, 507}:
                                try:
                                    message = json.load(error).get("error") or "传输被中转拒绝，请重试"
                                except (ValueError, AttributeError):
                                    message = "传输被中转拒绝，请重试"
                                self.control("error", id=job["id"], error=message)
                            else:
                                break
                        except OSError as error:
                            if error.errno in {28, 122}:
                                self.control("error", id=job["id"], error="电脑接收目录空间不足")
                            # A failed request leaves the same chunk available on the next poll.
                            break
            except (OSError, ValueError, KeyError, self.api_error):
                pass
            self.stop.wait(2)

    def ready(self):
        with self.lock:
            jobs, self.jobs = list(self.jobs.values()), {}
        return jobs

    def received_paths(self, job):
        paths = []
        for value in job["files"]:
            record = self.read(self.root / "in" / (ident(value) + ".json"), {})
            path = record.get("saved")
            if not path or not Path(path).is_file():
                raise ValueError("在电脑上找不到已接收的附件")
            paths.append(path)
        return paths

    projects = ()
