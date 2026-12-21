"""
Moving and deleting messages.

Mail cannot run in tests, so the function that hands a command to Mail is
replaced by FakeMail, which edits the fake database the way the real Mail
was seen to in trials on 2026-12-21:

- a moved or deleted message gets a new ROWID in the destination;
- a move into a Gmail inbox files the message under All Mail with the INBOX label;
- Mail can answer "ok" and the message is back in its source folder a moment later;
- Mail can answer "ok" and nothing happens at all.

Every result is decided by the database, never by Mail's answer.
"""

import json
import sqlite3

import pytest

import mail_actions
from conftest import EXCH, GMAIL, ICLOUD, LOCAL, add_mailbox, add_message

EX_INBOX, EX_ARCHIVE, EX_SENT = 1, 2, 3
GM_ALL, GM_INBOX, GM_SENT, GM_SPAM = 4, 5, 6, 7
IC_INBOX, IC_ARCHIVE = 8, 9
LOCAL_OUTBOX = 12
EX_TRASH, GM_TRASH, IC_TRASH = 20, 21, 22


class FakeMail:
    """Stands in for mail_actions.act_on_messages and behaves like Mail did."""

    def __init__(self, db_path):
        self.db_path = db_path
        self.calls = []
        self.mode = "normal"          # normal | bounce | nothing | error | timeout | error_on_groups
        self.next_rowid = 9000
        self.trash = {EXCH: EX_TRASH, GMAIL: GM_TRASH, ICLOUD: IC_TRASH}
        self.mailbox_by_name = {}

    def _conn(self):
        return sqlite3.connect(self.db_path)

    def _mailbox_id(self, conn, account, path):
        for rowid, url in conn.execute("SELECT ROWID, url FROM mailboxes"):
            if url and url.split("://", 1)[1].split("/", 1)[0].lower() == account.lower():
                import urllib.parse
                if urllib.parse.unquote(url.split("://", 1)[1].split("/", 1)[1]) == path:
                    return rowid
        raise AssertionError(f"no mailbox {path} in {account}")

    def _relocate(self, conn, rowid, target_mailbox):
        """Give the message a new row in the target, as Mail does."""
        row = conn.execute(f"SELECT {mail_actions_columns()} FROM messages WHERE ROWID = ?", (rowid,)).fetchone()
        conn.execute("DELETE FROM messages WHERE ROWID = ?", (rowid,))
        conn.execute("DELETE FROM labels WHERE message_id = ?", (rowid,))
        self.next_rowid += 1
        home = target_mailbox
        label = None
        if target_mailbox in (GM_INBOX, GM_SENT):    # Gmail folders are labels on a message filed under All Mail
            home, label = GM_ALL, target_mailbox
        conn.execute(f"INSERT INTO messages (ROWID, {mail_actions_columns()}) VALUES (?, ?, ?, ?, ?, ?, ?)",
                     (self.next_rowid, home) + tuple(row[1:]))
        if label:
            conn.execute("INSERT INTO labels VALUES (?, ?)", (self.next_rowid, label))
        return self.next_rowid

    def __call__(self, verb, account_id, mailbox_path, message_ids, destination=None, timeout=60):
        self.calls.append({"verb": verb, "account": account_id, "mailbox": mailbox_path,
                           "ids": list(message_ids), "destination": destination})
        if self.mode == "timeout":
            return {"ok": False, "timed_out": True, "message": "AppleScript execution timed out"}
        if self.mode == "error" or (self.mode == "error_on_groups" and len(message_ids) > 1):
            return {"ok": False, "timed_out": False, "message": "Mail got an error: AppleEvent handler failed."}
        if self.mode == "nothing":
            return {"ok": True, "timed_out": False, "message": "SUCCESS"}
        conn = self._conn()
        try:
            source = self._mailbox_id(conn, account_id, mailbox_path)
            for rowid in message_ids:
                if verb == "delete":
                    target = self.trash[account_id]
                else:
                    target = self._mailbox_id(conn, destination[0], destination[1])
                new_rowid = self._relocate(conn, rowid, target)
                if self.mode == "bounce":
                    self._relocate(conn, new_rowid, source)
            conn.commit()
        finally:
            conn.close()
        return {"ok": True, "timed_out": False, "message": "SUCCESS"}


def mail_actions_columns():
    return "mailbox, sender, subject, date_received, global_message_id, deleted"


@pytest.fixture
def mail(mail_db, accounts_db, monkeypatch, tmp_path):
    import accounts
    monkeypatch.setattr(accounts, "ACCOUNTS_DB_PATH", accounts_db)
    accounts.clear_accounts_cache()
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
    fake.db = mail_db
    fake.log = tmp_path / "logs" / "actions.log"
    return fake


def where(db, rowid):
    conn = sqlite3.connect(db.db_path)
    try:
        row = conn.execute("SELECT mailbox FROM messages WHERE ROWID = ?", (rowid,)).fetchone()
        return row[0] if row else None
    finally:
        conn.close()


def by_old_id(outcomes):
    return {o.old_id: o for o in outcomes}


# --- moving within an account ------------------------------------------------------------------

def test_move_reports_the_new_id_found_in_the_database(mail):
    result = mail_actions.move_messages(mail.db, [101], EX_ARCHIVE)
    outcome = by_old_id(result.outcomes)[101]
    assert outcome.status == "moved"
    assert outcome.new_id == 9001
    assert where(mail.db, 9001) == EX_ARCHIVE and where(mail.db, 101) is None
    assert (outcome.from_folder, outcome.to_folder) == ("Inbox", "Archive")


def test_one_message_is_addressed_directly_and_several_go_as_one_command(mail):
    mail_actions.move_messages(mail.db, [101], EX_ARCHIVE)
    assert mail.calls[-1]["ids"] == [101]
    mail_actions.move_messages(mail.db, [102, 104], EX_ARCHIVE)       # 102 in Inbox, 104 in Sent Items
    assert sorted((c["mailbox"], tuple(c["ids"])) for c in mail.calls[1:]) == [("Inbox", (102,)), ("Sent Items", (104,))]
    add_message(mail.db.db_path, 150, EX_INBOX, "a@x.example")
    add_message(mail.db.db_path, 151, EX_INBOX, "b@x.example")
    mail.calls.clear()
    result = mail_actions.move_messages(mail.db, [150, 151], EX_ARCHIVE)
    assert [c["ids"] for c in mail.calls] == [[150, 151]]             # one command for the group
    assert sorted(o.status for o in result.outcomes) == ["moved", "moved"]
    assert sorted(o.new_id for o in result.outcomes) == sorted(
        r for r in (where(mail.db, i) and i for i in range(9000, 9010)) if r)[-2:]


def test_a_move_that_bounces_back_is_not_reported_as_moved(mail):
    mail.mode = "bounce"
    outcome = mail_actions.move_messages(mail.db, [101], EX_ARCHIVE).outcomes[0]
    assert outcome.status == "not moved"
    assert outcome.new_id is None
    assert "Inbox" in outcome.note


def test_mail_saying_ok_while_nothing_happens_is_not_a_move(mail):
    mail.mode = "nothing"
    outcome = mail_actions.move_messages(mail.db, [101], EX_ARCHIVE).outcomes[0]
    assert (outcome.status, outcome.new_id) == ("not moved", None)
    assert where(mail.db, 101) == EX_INBOX


def test_a_timeout_is_reported_and_not_retried(mail):
    mail.mode = "timeout"
    add_message(mail.db.db_path, 150, EX_INBOX, "a@x.example")
    result = mail_actions.move_messages(mail.db, [101, 150], EX_ARCHIVE)
    assert len(mail.calls) == 1                                        # no second attempt on top of a running command
    assert all(o.status == "not moved" and "timed out" in o.note for o in result.outcomes)


def test_an_error_on_a_group_falls_back_to_one_message_at_a_time(mail):
    mail.mode = "error_on_groups"
    add_message(mail.db.db_path, 150, EX_INBOX, "a@x.example")
    result = mail_actions.move_messages(mail.db, [101, 150], EX_ARCHIVE)
    assert [len(c["ids"]) for c in mail.calls] == [2, 1, 1]
    assert sorted(o.status for o in result.outcomes) == ["moved", "moved"]


def test_an_error_on_a_single_message_is_reported(mail):
    mail.mode = "error"
    outcome = mail_actions.move_messages(mail.db, [101], EX_ARCHIVE).outcomes[0]
    assert outcome.status == "not moved" and "AppleEvent handler failed" in outcome.note
    assert len(mail.calls) == 1


def test_copies_of_one_email_are_counted_not_assumed(mail):
    # three copies of the same email (one key) in the Inbox; Mail moves only two of them
    conn = sqlite3.connect(mail.db.db_path)
    for rowid in (160, 161, 162):
        conn.execute("INSERT INTO messages (ROWID, mailbox, sender, subject, date_received, global_message_id) "
                     "VALUES (?, ?, 1, 101, 5, 777)", (rowid, EX_INBOX))
    conn.commit()
    conn.close()
    real_call = mail.__call__

    def two_of_three(verb, account_id, mailbox_path, message_ids, destination=None, timeout=60):
        return real_call(verb, account_id, mailbox_path, message_ids[:2], destination, timeout)

    import mail_actions as ma
    ma.act_on_messages = two_of_three
    result = mail_actions.move_messages(mail.db, [160, 161, 162], EX_ARCHIVE)
    statuses = sorted(o.status for o in result.outcomes)
    assert statuses == ["moved", "moved", "not moved"]
    assert all("copies of the same email" in o.note for o in result.outcomes if o.status == "moved")


def test_message_already_in_the_destination_is_skipped(mail):
    result = mail_actions.move_messages(mail.db, [103], EX_ARCHIVE)     # 103 is filed in Archive
    assert result.outcomes[0].status == "already there"
    assert mail.calls == []


# --- refusals: nothing is sent to Mail -----------------------------------------------------------

@pytest.mark.parametrize("ids, destination, kwargs, text", [
    ([], EX_ARCHIVE, {}, "at least one message"),
    (list(range(1000, 1026)), EX_ARCHIVE, {}, "at most 25"),
    ([101, 99999], EX_ARCHIVE, {}, "99999"),
    ([101], 4242, {}, "No mailbox with ID 4242"),
    ([101], EX_TRASH, {}, "delete_emails"),
    ([101], GM_SPAM, {}, "junk"),
    ([101], LOCAL_OUTBOX, {}, "On My Mac"),
    ([101], IC_ARCHIVE, {}, "allow_other_account"),
])
def test_refusals(mail, ids, destination, kwargs, text):
    result = mail_actions.move_messages(mail.db, ids, destination, **kwargs)
    assert result.refused and text in result.refused
    assert mail.calls == [] and result.outcomes == []


def test_gmail_messages_cannot_be_moved_out_of_or_within_gmail(mail):
    for destination, extra in ((GM_ALL, {}), (GM_SENT, {}), (EX_ARCHIVE, {"allow_other_account": True})):
        result = mail_actions.move_messages(mail.db, [201], destination, **extra)   # 201: All Mail + INBOX label
        assert result.refused and "Gmail" in result.refused and "delete_emails" in result.refused
    assert mail.calls == []


def test_duplicate_ids_are_dropped(mail):
    result = mail_actions.move_messages(mail.db, [101, 101], EX_ARCHIVE)
    assert len(result.outcomes) == 1 and mail.calls[0]["ids"] == [101]


# --- between accounts ----------------------------------------------------------------------------

def test_move_to_another_account_needs_the_flag_and_then_works(mail):
    refused = mail_actions.move_messages(mail.db, [101], IC_ARCHIVE)
    assert "Work" in refused.refused and "iCloud" in refused.refused
    result = mail_actions.move_messages(mail.db, [101], IC_ARCHIVE, allow_other_account=True)
    outcome = result.outcomes[0]
    assert outcome.status == "moved" and where(mail.db, outcome.new_id) == IC_ARCHIVE
    assert mail.calls[-1]["destination"] == (ICLOUD, "Archive")


def test_move_into_a_gmail_inbox_is_confirmed_through_its_label(mail):
    outcome = mail_actions.move_messages(mail.db, [101], GM_INBOX, allow_other_account=True).outcomes[0]
    assert outcome.status == "moved"
    assert where(mail.db, outcome.new_id) == GM_ALL                    # filed under All Mail, labelled INBOX


def test_moving_into_an_account_that_already_has_the_email_says_so(mail):
    conn = sqlite3.connect(mail.db.db_path)                             # iCloud already holds a copy of message 101's email
    conn.execute("INSERT INTO messages (ROWID, mailbox, sender, subject, date_received, global_message_id) "
                 "VALUES (170, ?, 1, 101, 5, 101)", (IC_INBOX,))
    conn.commit()
    conn.close()
    outcome = mail_actions.move_messages(mail.db, [101], IC_ARCHIVE, allow_other_account=True).outcomes[0]
    assert outcome.status == "moved" and "already" in outcome.note and "iCloud" in outcome.note


# --- delete --------------------------------------------------------------------------------------

def test_delete_goes_to_the_accounts_trash(mail):
    outcome = mail_actions.delete_messages(mail.db, [101]).outcomes[0]
    assert outcome.status == "deleted" and where(mail.db, outcome.new_id) == EX_TRASH
    assert outcome.to_folder == "Deleted Items"


def test_gmail_message_can_be_deleted_and_is_reached_through_its_inbox(mail):
    outcome = mail_actions.delete_messages(mail.db, [201]).outcomes[0]
    assert outcome.status == "deleted" and where(mail.db, outcome.new_id) == GM_TRASH
    assert mail.calls[-1]["mailbox"] == "INBOX"


def test_delete_refuses_what_is_already_in_trash(mail):
    add_message(mail.db.db_path, 180, EX_TRASH, "a@x.example")
    result = mail_actions.delete_messages(mail.db, [180])
    assert result.refused and "permanent" in result.refused
    assert mail.calls == []


def test_delete_several_from_one_folder_is_one_command(mail):
    result = mail_actions.delete_messages(mail.db, [101, 102])
    assert [c["ids"] for c in mail.calls] == [[101, 102]]
    assert sorted(o.status for o in result.outcomes) == ["deleted", "deleted"]


def test_delete_that_does_not_land_in_trash_is_not_reported_deleted(mail):
    mail.mode = "nothing"
    assert mail_actions.delete_messages(mail.db, [101]).outcomes[0].status == "not deleted"


# --- time ----------------------------------------------------------------------------------------

def test_groups_not_started_within_the_budget_are_reported_not_attempted(mail, monkeypatch):
    monkeypatch.setattr(mail_actions, "CALL_BUDGET", 0.0)
    result = mail_actions.move_messages(mail.db, [101, 104], EX_ARCHIVE)   # two groups: Inbox, Sent Items
    assert mail.calls == []
    assert all(o.status == "not attempted" and "time limit" in o.note for o in result.outcomes)


# --- the log and the later re-check ---------------------------------------------------------------

def test_every_outcome_is_logged_without_mail_content(mail):
    mail_actions.move_messages(mail.db, [101], EX_ARCHIVE)
    mail_actions.delete_messages(mail.db, [102])
    lines = [json.loads(line) for line in mail.log.read_text().splitlines()]
    assert [(e["tool"], e["old_id"], e["result"]) for e in lines] == [("move_emails", 101, "moved"), ("delete_emails", 102, "deleted")]
    assert lines[0]["from_folder"] == "Inbox" and lines[0]["to_folder"] == "Archive" and lines[0]["new_id"] == 9001
    assert lines[0]["message_id_header"] == "<101@x.example>"
    assert "subject" not in mail.log.read_text() and "sender" not in mail.log.read_text()


def test_recent_changes_are_rechecked_against_the_database(mail):
    moved = mail_actions.move_messages(mail.db, [101], EX_ARCHIVE).outcomes[0]
    mail_actions.delete_messages(mail.db, [102])
    checks = mail_actions.check_recent_changes(mail.db, hours=24)
    assert [c.still_there for c in checks] == [True, True]

    conn = sqlite3.connect(mail.db.db_path)                              # the server undoes the move behind Mail's back
    conn.execute("UPDATE messages SET mailbox = ? WHERE ROWID = ?", (EX_INBOX, moved.new_id))
    conn.commit()
    conn.close()
    checks = mail_actions.check_recent_changes(mail.db, hours=24)
    assert checks[0].still_there is False and "Inbox" in checks[0].now
    assert checks[1].still_there is True
    assert mail_actions.check_recent_changes(mail.db, hours=0) == []


def test_on_my_mac_mailboxes_are_neither_source_nor_destination(mail):
    add_mailbox(mail.db.db_path, 23, f"local://{LOCAL}/Keep")
    add_message(mail.db.db_path, 190, 23, "a@x.example")
    into = mail_actions.move_messages(mail.db, [101], 23, allow_other_account=True)
    assert into.refused and "local mailboxes is not supported" in into.refused
    out_of = mail_actions.move_messages(mail.db, [190], EX_ARCHIVE, allow_other_account=True)
    assert out_of.refused and "moving them is not supported" in out_of.refused
    assert mail_actions.delete_messages(mail.db, [190]).refused
    assert mail.calls == []
