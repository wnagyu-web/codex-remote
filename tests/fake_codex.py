"""Codex App Server fixture. All events are synthetic."""

import json
import os
import sys
import time


def write(message):
    print(json.dumps(message), flush=True)


def event(method, **params):
    write({"method": method, "params": params})


def turn(status):
    return {"id": "turn-1", "status": status, "error": None}


active = "thread-0"
serial = 0
archived = True
updated_at = int(time.time())

for line in sys.stdin:
    message = json.loads(line)
    method = message.get("method")
    ident = message.get("id")
    if method == "initialize":
        write({"id": ident, "result": {}})
    elif method == "model/list":
        write({"id": ident, "result": {"data": [
            {"model": "fixture-model", "displayName": "Fixture Model", "isDefault": True,
             "supportedReasoningEfforts": [{"reasoningEffort": "high"}],
             "defaultReasoningEffort": "high", "inputModalities": ["text"]},
        ]}})
    elif method == "account/rateLimits/read":
        write({"id": ident, "result": {"rateLimits": {"limitId": "codex",
               "secondary": {"usedPercent": 21, "windowDurationMins": 10080, "resetsAt": 0}}}})
    elif method == "thread/list":
        archived_page = message["params"]["archived"]
        fixture = {"id": "saved-thread", "cwd": os.environ["FAKE_CODEX_CWD"], "preview": "从电脑发起的旧对话",
                   "updatedAt": updated_at, "source": "cli"}
        archived_fixture = {**fixture, "id": "archived-thread", "preview": "已归档的旧对话"}
        old_fixture = {**fixture, "id": "old-thread", "updatedAt": updated_at - 6 * 86400}
        result = [archived_fixture] if archived_page and archived else (
            [] if archived_page else [fixture, old_fixture] + ([] if archived else [archived_fixture]))
        write({"id": ident, "result": {"data": result}})
    elif method == "thread/turns/list":
        params = message["params"]
        assert params["threadId"] == "saved-thread"
        earlier = params.get("cursor") == "older"
        item = {"type": "agentMessage", "id": "oldest" if earlier else "old",
                "text": "更早的内容" if earlier else "原来的回复"}
        write({"id": ident, "result": {"data": [{"id": item["id"], "status": "completed",
                                                "items": [item]}],
                                      "nextCursor": None if earlier else "older"}})
    elif method in ("thread/start", "thread/resume"):
        assert message["params"]["approvalsReviewer"] == "user"
        assert message["params"]["sandbox"] == "workspace-write"
        assert message["params"]["approvalPolicy"] == "on-request"
        if method == "thread/start":
            assert message["params"]["ephemeral"] is False
        serial += 1
        active = message["params"].get("threadId", f"thread-{serial}")
        if active == "archived-thread":
            assert not archived
        write({"id": ident, "result": {"thread": {"id": active}}})
    elif method == "thread/unarchive":
        assert message["params"]["threadId"] == "archived-thread"
        archived = False
        write({"id": ident, "result": {"thread": {"id": "archived-thread"}}})
    elif method == "thread/unsubscribe":
        write({"id": ident, "result": {"status": "unsubscribed"}})
    elif method == "turn/start":
        params = message["params"]
        active = params["threadId"]
        if params["input"][0]["text"] == "测试设置":
            assert params["model"] == "fixture-model"
            assert params["effort"] == "high"
            assert params["approvalsReviewer"] == "auto_review"
            assert params["input"][1]["text"] == "附件 readme.txt"
            assert params["input"][2]["text"] == "test attachment"
        write({"id": ident, "result": {"turn": turn("inProgress")}})
        event("turn/started", threadId=active, turn=turn("inProgress"))
        event("item/agentMessage/delta", threadId=active, itemId="item-1", delta="正在检查")
        write({"id": "approval-1", "method": "item/commandExecution/requestApproval",
               "params": {"threadId": active, "turnId": "turn-1", "itemId": "command-1",
                          "command": "printf fixture", "cwd": "/fixture", "reason": "fixture check",
                          "availableDecisions": ["accept", "decline"]}})
    elif method == "turn/steer":
        assert not {"model", "effort", "approvalsReviewer"}.intersection(message["params"])
        write({"id": ident, "result": {"turnId": "turn-1"}})
    elif method == "turn/interrupt":
        write({"id": ident, "result": {}})
        event("turn/completed", threadId=active, turn=turn("interrupted"))
    elif ident == "approval-1":
        if message["result"]["decision"] == "accept":
            write({"id": "question-1", "method": "item/tool/requestUserInput",
                   "params": {"threadId": active, "questions": [
                       {"id": "choice", "question": "继续吗", "options": [{"label": "继续"}]}]}})
        else:
            event("turn/completed", threadId=active, turn=turn("failed"))
    elif ident == "question-1":
        assert message["result"]["answers"] == {"choice": {"answers": ["继续"]}}
        event("item/completed", threadId=active, item={"type": "commandExecution",
              "command": "printf fixture", "exitCode": 0, "aggregatedOutput": "fixture"})
        event("turn/diff/updated", threadId=active, diff="+ fixture")
        event("turn/completed", threadId=active, turn=turn("completed"))
