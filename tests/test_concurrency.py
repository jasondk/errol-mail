"""
A slow tool must not hold up the others.

One Errol process serves several conversations. The MCP library runs a plain
(non-async) tool on its event loop, so a move that takes a minute used to
stop every other call until it finished. Tools now run in worker threads,
and the ones that drive the Mail app take turns.

These tests talk to the server through a real client session.
"""

import inspect
import re
import threading
import time
from pathlib import Path

import anyio
import pytest
from mcp.shared.exceptions import McpError
from mcp.shared.memory import create_connected_server_and_client_session

SERVER = Path(__file__).resolve().parent.parent / "server.py"
WAIT = 5  # seconds; only reached when something is wrong

MAIL_APP_HELPERS = (
    "trigger_download", "trigger_download_silent", "open_in_mail", "set_message_flag", "clear_message_flag",
    "set_message_read_status", "minimize_mail", "close_all_message_windows", "move_messages", "delete_messages",
)


def text(result):
    assert not result.isError, result.content
    return result.content[0].text


def run(server, scenario):
    async def main():
        async with create_connected_server_and_client_session(server.mcp._mcp_server) as session:
            with anyio.fail_after(4 * WAIT):
                await scenario(session)
    anyio.run(main)


class SlowMail:
    """Stands in for a Mail operation that takes until `release` is set."""

    def __init__(self):
        self.started, self.release = threading.Event(), threading.Event()
        self.running = self.most_at_once = self.calls = 0
        self.guard = threading.Lock()

    def __call__(self, *args, **kwargs):
        with self.guard:
            self.calls += 1
            self.running += 1
            self.most_at_once = max(self.most_at_once, self.running)
        self.started.set()
        released = self.release.wait(WAIT)
        with self.guard:
            self.running -= 1
        assert released, "the slow operation was never released: something else was blocked"
        from mail_actions import ActionResult
        return ActionResult(refused="stand-in")


async def wait_for(event):
    assert await anyio.to_thread.run_sync(event.wait, WAIT)


def test_reading_works_while_a_move_is_running(server, monkeypatch):
    slow = SlowMail()
    monkeypatch.setattr(server, "move_messages", slow)

    async def scenario(session):
        async with anyio.create_task_group() as tasks:
            tasks.start_soon(session.call_tool, "move_emails", {"message_ids": [101], "destination_mailbox_id": 2})
            await wait_for(slow.started)
            assert "# Mailboxes" in text(await session.call_tool("list_mailboxes", {}))
            assert "| 103 |" in text(await session.call_tool("get_folder_messages", {"folder_name": "Archive"}))
            assert slow.running == 1       # the move was still going on throughout
            slow.release.set()

    run(server, scenario)


def test_changes_to_mail_take_turns(server, monkeypatch):
    slow = SlowMail()
    monkeypatch.setattr(server, "move_messages", slow)
    monkeypatch.setattr(server, "delete_messages", slow)

    async def scenario(session):
        async with anyio.create_task_group() as tasks:
            tasks.start_soon(session.call_tool, "move_emails", {"message_ids": [101], "destination_mailbox_id": 2})
            await wait_for(slow.started)
            tasks.start_soon(session.call_tool, "delete_emails", {"message_ids": [102]})
            await anyio.sleep(0.3)
            assert slow.calls == 1         # the delete is waiting for its turn
            slow.release.set()

    run(server, scenario)
    assert (slow.calls, slow.most_at_once) == (2, 1)


def test_a_failed_change_does_not_block_the_next_one(server, monkeypatch):
    outcomes = [RuntimeError("boom"), None]

    def fails_once(*args, **kwargs):
        outcome = outcomes.pop(0)
        if outcome:
            raise outcome
        from mail_actions import ActionResult
        return ActionResult(refused="second call got its turn")

    monkeypatch.setattr(server, "move_messages", fails_once)

    async def scenario(session):
        arguments = {"message_ids": [101], "destination_mailbox_id": 2}
        assert (await session.call_tool("move_emails", arguments)).isError
        assert "second call got its turn" in text(await session.call_tool("move_emails", arguments))

    run(server, scenario)


def test_every_tool_that_drives_the_mail_app_takes_turns():
    source = SERVER.read_text(encoding="utf-8")
    blocks = re.findall(r"@mcp\.tool\(\)\n((?:@\w+\n)+)def (\w+)\((.*?)(?=\n@mcp\.tool\(\)|\n# =====|\Z)", source, re.S)
    assert len(blocks) == 30
    drives_mail = {name for _, name, body in blocks if any(re.search(rf"\b{h}\(", body) for h in MAIL_APP_HELPERS)}
    takes_turns = {name for decorators, name, _ in blocks if "@one_mail_change_at_a_time" in decorators}
    assert {"move_emails", "delete_emails", "set_email_flag", "mark_email_read"} <= drives_mail
    assert takes_turns == drives_mail


def test_tools_look_the_same_to_clients_and_stay_plain_functions(server):
    listed = {}

    async def scenario(session):
        for tool in (await session.list_tools()).tools:
            listed[tool.name] = tool

    run(server, scenario)
    assert len(listed) == 30
    move = listed["move_emails"]
    assert move.inputSchema["required"] == ["message_ids", "destination_mailbox_id"]
    assert move.inputSchema["properties"]["message_ids"]["items"] == {"type": "integer"}
    assert "Changes the user's mail" in move.description
    assert "Changes the user's mail" in listed["delete_emails"].description
    for name in listed:                    # `server.py --test` and the other tests call them directly
        assert not inspect.iscoroutinefunction(getattr(server, name)), name


def test_a_cancelled_change_still_runs_to_its_end(server, monkeypatch):
    slow, finished = SlowMail(), threading.Event()

    def move(*args, **kwargs):
        result = slow(*args, **kwargs)
        finished.set()                     # confirming and logging happen in here in the real thing
        return result

    monkeypatch.setattr(server, "move_messages", move)

    async def scenario(session):
        import mcp.types as types
        async with anyio.create_task_group() as tasks:
            request_id = session._request_id
            replies = []

            async def cancelled_move():
                try:
                    await session.call_tool("move_emails", {"message_ids": [101], "destination_mailbox_id": 2})
                except McpError as error:
                    replies.append(str(error))

            tasks.start_soon(cancelled_move)
            await wait_for(slow.started)
            await session.send_notification(types.ClientNotification(types.CancelledNotification(
                method="notifications/cancelled", params=types.CancelledNotificationParams(requestId=request_id))))
            assert "# Mailboxes" in text(await session.call_tool("list_mailboxes", {}))
            assert not finished.is_set()
            slow.release.set()
            await wait_for(finished)
            await anyio.sleep(0.2)
            # the server is still up: answering a cancelled request would bring it down
            assert "# Mailboxes" in text(await session.call_tool("list_mailboxes", {}))
            assert replies == ["Request cancelled"]

    run(server, scenario)


def test_a_change_cancelled_while_waiting_its_turn_never_happens(server, monkeypatch):
    slow, deleted = SlowMail(), []
    monkeypatch.setattr(server, "move_messages", slow)
    monkeypatch.setattr(server, "delete_messages", lambda *args, **kwargs: deleted.append(args))

    async def scenario(session):
        import mcp.types as types

        async def cancelled_delete():
            with pytest.raises(McpError):
                await session.call_tool("delete_emails", {"message_ids": [102]})

        async with anyio.create_task_group() as tasks:
            tasks.start_soon(session.call_tool, "move_emails", {"message_ids": [101], "destination_mailbox_id": 2})
            await wait_for(slow.started)
            request_id = session._request_id
            tasks.start_soon(cancelled_delete)
            await anyio.sleep(0.2)
            await session.send_notification(types.ClientNotification(types.CancelledNotification(
                method="notifications/cancelled", params=types.CancelledNotificationParams(requestId=request_id))))
            await anyio.sleep(0.2)
            slow.release.set()
        await anyio.sleep(0.3)
        assert "# Mailboxes" in text(await session.call_tool("list_mailboxes", {}))

    run(server, scenario)
    assert deleted == []
