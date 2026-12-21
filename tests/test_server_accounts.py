"""
The MCP tools show which account a mailbox belongs to and accept an
account filter. These tests call the tool functions in server.py against
the fake databases from conftest.py.
"""

import logging
import os

import pytest

import accounts
import database


@pytest.fixture
def server(mail_db, accounts_db, monkeypatch):
    monkeypatch.setattr(database, "MAIL_DB_PATH", mail_db.db_path)
    monkeypatch.setattr(accounts, "ACCOUNTS_DB_PATH", accounts_db)
    accounts.clear_accounts_cache()
    import server as server_module
    yield server_module
    accounts.clear_accounts_cache()


def test_logs_go_to_errol_log_dir(server):
    files = [h.baseFilename for h in logging.getLogger("errol-mail").handlers if hasattr(h, "baseFilename")]
    assert files
    assert all(f.startswith(os.path.realpath(os.environ["ERROL_LOG_DIR"])) or f.startswith(os.environ["ERROL_LOG_DIR"])
               for f in files)


def test_list_accounts(server):
    out = server.list_accounts()
    assert out.startswith("# Accounts (7)")
    assert "| Account | Address | Type | Mailboxes | Messages | Source |" in out
    assert "| Work | pat@work.example | Exchange | 3 | 4 | macOS accounts |" in out
    assert "| pat@gmail.example | pat@gmail.example | Gmail | 4 | 5 | macOS accounts |" in out
    assert "| pat@other.example | pat@other.example | IMAP | 2 | 4 | inferred from mail |" in out
    assert "| IMAP account 66666666 |  | IMAP | 1 | 0 | unknown |" in out
    assert "| On My Mac |  | On My Mac | 1 | 0 | macOS accounts |" in out


def test_list_mailboxes_groups_by_account(server):
    out = server.list_mailboxes()
    assert out.startswith("# Mailboxes (14 total, 7 accounts)")
    work = out.split("## Work · pat@work.example")[1].split("##")[0]
    assert "- [2] Archive (1 msgs)" in work
    assert "- [3] Sent Items" in work
    assert "- [1] Inbox (2 msgs) [1 unread]" in work
    assert "[9]" not in work
    assert "## pat@other.example (address inferred from recent mail)" in out
    assert "## Unknown account" in out
    assert "- [14] (root)" in out


def test_list_mailboxes_one_account(server):
    out = server.list_mailboxes(account="icloud")
    assert out.startswith("# Mailboxes (2 total")
    assert "- [9] Archive" in out
    assert "[2]" not in out


def test_find_mailbox_shows_account(server):
    out = server.find_mailbox("Archive")
    assert out.count("- **Account**:") == 3
    assert "- **Account**: iCloud · pat@icloud.example" in out
    one = server.find_mailbox("Archive", account="work")
    assert one.count("- **ID**:") == 1
    assert "- **ID**: 2" in one
    assert server.find_mailbox("Archive", account="gmail").startswith("No mailboxes found matching 'Archive'")


def test_folder_and_search_tools_take_account(server):
    out = server.get_folder_messages("Archive", account="work")
    assert "| 103 |" in out
    assert "| 302 |" not in out
    assert "account Work · pat@work.example" in out
    assert "| 302 |" in server.get_folder_messages("Archive")
    found = server.search_messages(account="pat@other.example")
    assert "| 404 |" in found and "| 401 |" in found
    assert "| 103 |" not in found
    assert "| 104 |" in server.search_messages(folder="Sent Items")


def test_search_still_needs_a_filter(server):
    assert server.search_messages().startswith("Please provide at least one search filter")


def test_flagged_tool_takes_account_and_folder(server):
    icloud = server.get_flagged_messages(account="icloud")
    assert "| 302 |" in icloud
    assert "| 103 |" not in icloud
    assert "| 103 |" in server.get_flagged_messages(folder="Archive", account="exchange")
    assert "| 302 |" not in server.get_flagged_messages(folder="Archive", account="exchange")
    everything = server.get_flagged_messages()
    assert "| 103 |" in everything and "| 201 |" in everything and "| 302 |" in everything


def test_tool_reports_ambiguous_account(server):
    calls = (
        lambda: server.list_mailboxes(account="pat"),
        lambda: server.find_mailbox("Archive", account="pat"),
        lambda: server.get_folder_messages("INBOX", account="imap"),
        lambda: server.search_messages(account="nobody"),
        lambda: server.get_flagged_messages(account="pat"),
    )
    for call in calls:
        out = call()
        assert out.startswith(("Several accounts match", "Unknown account:"))
        assert "- Work · pat@work.example (Exchange)" in out


def test_tools_work_without_accounts_db(mail_db, tmp_path, monkeypatch):
    monkeypatch.setattr(database, "MAIL_DB_PATH", mail_db.db_path)
    monkeypatch.setattr(accounts, "ACCOUNTS_DB_PATH", tmp_path / "missing.sqlite")
    accounts.clear_accounts_cache()
    import server as server_module
    try:
        out = server_module.list_accounts()
        assert "| pat@work.example | pat@work.example | Exchange | 3 | 4 | inferred from mail |" in out
        assert "Traceback" not in out
        assert "- [2] Archive" in server_module.list_mailboxes(account="pat@work.example")
    finally:
        accounts.clear_accounts_cache()
