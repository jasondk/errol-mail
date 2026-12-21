"""
Gmail folders.

Mail files each Gmail message once, under All Mail, and records its other
folders (INBOX, Sent Mail, user labels) in a `labels` table. Folder queries
must follow those labels, or every Gmail folder except All Mail looks empty.
"""

import sqlite3

from conftest import GMAIL, ICLOUD, build_mail_db
from database import MailDatabase
from messages import MessageQuery, mailbox_filter_sql


def ids(messages):
    return sorted(m["message_id"] for m in messages)


def test_gmail_inbox_and_sent_come_from_labels(mail_db):
    query = MessageQuery(mail_db)
    assert ids(query.get_messages_by_folder("INBOX", account_id=GMAIL)) == [201, 202]
    assert ids(query.get_messages_by_folder("[Gmail]/Sent Mail")) == [203]
    assert ids(query.search_messages(folder="INBOX", account_id=GMAIL)) == [201, 202]


def test_all_mail_still_lists_everything_once(mail_db):
    assert ids(MessageQuery(mail_db).get_messages_by_folder("[Gmail]/All Mail")) == [201, 202, 203, 204]


def test_message_in_two_matching_folders_listed_once(mail_db):
    conn = sqlite3.connect(mail_db.db_path)
    conn.execute("INSERT INTO labels VALUES (201, 6)")
    conn.commit()
    conn.close()
    # "Gmail" matches All Mail, Sent Mail and Spam; 201 and 203 are reachable through two of them
    assert ids(MessageQuery(mail_db).get_messages_by_folder("Gmail", limit=50)) == [201, 202, 203, 204, 205]


def test_limit_applies_after_duplicates_are_dropped(mail_db):
    # 203 is reachable through All Mail and through its Sent Mail label; counted twice it would push 202 out
    newest_four = MessageQuery(mail_db).get_messages_by_folder("Gmail", limit=4)
    assert ids(newest_four) == [202, 203, 204, 205]


def test_unread_only_respected_for_label_folders(mail_db):
    conn = sqlite3.connect(mail_db.db_path)
    conn.execute("UPDATE messages SET read = 0 WHERE ROWID = 202")
    conn.commit()
    conn.close()
    query = MessageQuery(mail_db)
    assert ids(query.get_messages_by_folder("INBOX", account_id=GMAIL, include_read=False)) == [202]


def test_other_accounts_unchanged(mail_db):
    query = MessageQuery(mail_db)
    assert ids(query.get_messages_by_folder("INBOX", account_id=ICLOUD)) == [301]
    # every account's inbox; "INBOX" also matches the folder INBOX/Archive (404), as before
    assert ids(query.get_messages_by_folder("INBOX")) == [101, 102, 201, 202, 301, 401, 402, 403, 404]


def test_label_mailbox_ids(mail_db):
    assert mail_db.label_mailbox_ids([4, 5, 6, 8]) == [5, 6]
    assert mail_db.label_mailbox_ids([]) == []


def test_filter_sql_with_labels():
    assert mailbox_filter_sql([4, 5], [5]) == (
        "(m.mailbox IN (?,?) OR m.ROWID IN (SELECT message_id FROM labels WHERE mailbox_id IN (?)))", [4, 5, 5])
    assert mailbox_filter_sql([4], []) == ("m.mailbox IN (?)", [4])


def test_works_without_labels_table(tmp_path):
    path = build_mail_db(tmp_path / "no-labels" )
    conn = sqlite3.connect(path)
    conn.execute("DROP TABLE labels")
    conn.commit()
    conn.close()
    db = MailDatabase(path)
    assert db.label_mailbox_ids([5, 6]) == []
    assert MessageQuery(db).get_messages_by_folder("INBOX", account_id=GMAIL) == []
    assert ids(MessageQuery(db).get_messages_by_folder("[Gmail]/All Mail")) == [201, 202, 203, 204]


def test_flagged_in_gmail_inbox(server):
    out = server.get_flagged_messages(folder="INBOX", account="gmail")
    assert "| 201 |" in out
    assert "| 103 |" not in out


# --- junk stays out when it is reached through a label --------------------------------------

JUNK = ["Junk", "Trash", "Spam", "Deleted", "Bin"]


def _label(mail_db, message_id, mailbox_id):
    conn = sqlite3.connect(mail_db.db_path)
    conn.execute("INSERT INTO labels VALUES (?, ?)", (message_id, mailbox_id))
    conn.commit()
    conn.close()


def test_message_labelled_spam_is_excluded_like_spam(mail_db):
    _label(mail_db, 204, 7)  # filed under All Mail, labelled [Gmail]/Spam
    query = MessageQuery(mail_db)
    assert query.search_messages(folder="Spam", exclude_folders=JUNK) == []
    assert ids(query.search_messages(account_id=GMAIL, exclude_folders=JUNK)) == [201, 202, 203]
    assert ids(query.search_messages(folder="All Mail", exclude_folders=JUNK)) == [201, 202, 203]
    assert 204 not in ids(query.get_recent_messages(exclude_folders=JUNK))
    # asked for without the exclusion, it is all still there
    assert ids(query.search_messages(folder="Spam")) == [204, 205]
    assert 204 in ids(query.get_recent_messages())


def test_flagged_tool_excludes_messages_labelled_spam(server, mail_db):
    _label(mail_db, 201, 7)  # 201 is flagged, filed under All Mail, now also labelled Spam
    assert "| 201 |" not in server.get_flagged_messages(account="gmail")
    assert "| 201 |" not in server.get_flagged_messages(folder="Spam")
    assert "| 201 |" not in server.get_flagged_messages(folder="INBOX", account="gmail")
    assert "| 201 |" in server.get_flagged_messages(folder="Spam", include_junk_trash=True)


def test_search_tool_excludes_messages_labelled_spam(server, mail_db):
    _label(mail_db, 204, 7)
    assert "| 204 |" not in server.search_messages(account="gmail")
    assert "| 204 |" not in server.search_messages(folder="Spam")
    assert "| 204 |" in server.search_messages(folder="Spam", include_junk_trash=True)


# --- cost and robustness ----------------------------------------------------------------------

def test_one_label_lookup_per_folder_query(mail_db, monkeypatch):
    calls = []
    original = MailDatabase.label_mailbox_ids

    def counting(self, mailbox_ids):
        calls.append(list(mailbox_ids))
        return original(self, mailbox_ids)

    monkeypatch.setattr(MailDatabase, "label_mailbox_ids", counting)
    found = MessageQuery(mail_db).get_messages_by_folder("INBOX")  # five mailboxes match
    assert ids(found) == [101, 102, 201, 202, 301, 401, 402, 403, 404]
    assert len(calls) == 1


def test_account_only_search_does_not_consult_labels(mail_db, monkeypatch):
    calls = []
    monkeypatch.setattr(MailDatabase, "label_mailbox_ids", lambda self, mailbox_ids: calls.append(1) or [])
    assert ids(MessageQuery(mail_db).search_messages(account_id=GMAIL)) == [201, 202, 203, 204, 205]
    assert calls == []


def test_labels_table_with_another_layout_is_ignored(tmp_path):
    path = build_mail_db(tmp_path / "odd-labels")
    conn = sqlite3.connect(path)
    conn.execute("DROP TABLE labels")
    conn.execute("CREATE TABLE labels (msg INTEGER, box INTEGER)")
    conn.commit()
    conn.close()
    db = MailDatabase(path)
    assert db.label_mailbox_ids([5, 6]) == []
    query = MessageQuery(db)
    assert query.get_messages_by_folder("INBOX", account_id=GMAIL) == []
    assert ids(query.get_messages_by_folder("INBOX", account_id=ICLOUD)) == [301]
    assert ids(query.search_messages(folder="All Mail", exclude_folders=JUNK)) == [201, 202, 203, 204]
