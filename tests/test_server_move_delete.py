"""
The move, delete and re-check tools as an agent calls them (server.py),
against the fake databases and the FakeMail stand-in from test_mail_actions.
"""

import sqlite3

import pytest

import mail_actions
from conftest import EXCH, GMAIL, ICLOUD, add_mailbox
from test_mail_actions import EX_ARCHIVE, EX_INBOX, EX_TRASH, GM_TRASH, IC_ARCHIVE, IC_TRASH, FakeMail


@pytest.fixture
def tools(server, mail_db, monkeypatch, tmp_path):
    add_mailbox(mail_db.db_path, EX_TRASH, f"ews://{EXCH}/Deleted%20Items")
    add_mailbox(mail_db.db_path, GM_TRASH, f"imap://{GMAIL}/%5BGmail%5D/Trash")
    add_mailbox(mail_db.db_path, IC_TRASH, f"imap://{ICLOUD}/Deleted%20Messages")
    fake = FakeMail(mail_db.db_path)
    monkeypatch.setattr(mail_actions, "act_on_messages", fake)
    monkeypatch.setattr(mail_actions, "POLL_INTERVAL", 0.01)
    monkeypatch.setattr(mail_actions, "CONFIRM_WAIT_ONE", 0.15)
    monkeypatch.setattr(mail_actions, "CONFIRM_WAIT_PER_MESSAGE", 0.05)
    monkeypatch.setattr(mail_actions, "RECHECK_DELAY", 0.02)
    monkeypatch.setenv("ERROL_LOG_DIR", str(tmp_path / "logs"))
    server.fake = fake
    return server


def test_move_tool_reports_old_and_new_ids(tools):
    out = tools.move_emails([101], EX_ARCHIVE)
    assert out.startswith("# Moved 1 of 1 message")
    assert "| 101 | 9001 | Inbox | Archive | moved |" in out
    assert "check_recent_changes" in out


def test_move_tool_refusal_changes_nothing(tools):
    out = tools.move_emails([101], IC_ARCHIVE)
    assert out.startswith("Not moved.") and "allow_other_account" in out
    assert tools.fake.calls == []
    assert tools.move_emails([201], EX_ARCHIVE, allow_other_account=True).startswith("Not moved.")


def test_move_tool_shows_what_did_not_move(tools):
    tools.fake.mode = "nothing"
    out = tools.move_emails([101, 102], EX_ARCHIVE)
    assert out.startswith("# Moved 0 of 2 messages")
    assert out.count("| not moved |") == 2 and "still in 'Inbox'" in out


def test_delete_tool_reports_trash(tools):
    out = tools.delete_emails([101, 102])
    assert out.startswith("# Deleted 2 of 2 messages (moved to Trash)")
    assert out.count("| Deleted Items | deleted |") == 2
    assert tools.delete_emails([999999]).startswith("Not deleted.")


def test_account_and_folder_text_is_escaped_in_results(tools, mail_db):
    add_mailbox(mail_db.db_path, 30, f"ews://{EXCH}/Odd%20%7C%20%5Bname%5D")
    out = tools.move_emails([101], 30)
    assert "Odd \\| \\[name\\]" in out and "Odd | [name]" not in out


def test_recheck_tool(tools, mail_db):
    assert tools.check_recent_changes().startswith("No moves or deletes logged")
    tools.move_emails([101], EX_ARCHIVE)
    tools.delete_emails([102])
    out = tools.check_recent_changes()
    assert out.startswith("# Changes in the last 24 hours (2): all still in place")
    conn = sqlite3.connect(mail_db.db_path)
    conn.execute("UPDATE messages SET mailbox = ? WHERE ROWID = 9001", (EX_INBOX,))
    conn.commit()
    conn.close()
    out = tools.check_recent_changes()
    assert "1 of 2 no longer where it was put" in out and "| NOT there |" in out and "Inbox" in out


def test_tools_take_a_single_id_as_well_as_a_list(tools):
    assert "| 101 |" in tools.move_emails(101, EX_ARCHIVE)
    assert "| 102 |" in tools.delete_emails(102)


def test_nothing_moved_does_not_claim_confirmation(tools):
    tools.fake.mode = "nothing"
    out = tools.move_emails([101], EX_ARCHIVE)
    assert "Confirmed in Mail's database" not in out and "not moved" in out
    tools.fake.mode = "normal"
    assert "Confirmed in Mail's database" in tools.move_emails([102], EX_ARCHIVE)


def test_recheck_tool_does_not_cry_wolf_over_errols_own_later_changes(tools):
    out = tools.move_emails([101], EX_ARCHIVE)
    tools.delete_emails([9001])
    out = tools.check_recent_changes()
    assert out.startswith("# Changes in the last 24 hours (2): none came undone (1 changed again later by Errol)")
    assert "| changed again later by Errol |" in out and "NOT there" not in out
