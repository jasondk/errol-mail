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
