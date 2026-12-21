"""
Folder filters resolve to mailbox IDs, optionally within one account.

Folder names are matched on the decoded mailbox path, so names with spaces
or brackets work even though Mail stores them percent-encoded.
"""

from conftest import EXCH, GMAIL, ICLOUD, OTHER
from messages import MessageQuery, mailbox_filter_sql


def ids(messages):
    return sorted(m["message_id"] for m in messages)


def test_find_mailbox_by_account(mail_db):
    assert [m["id"] for m in mail_db.find_mailbox("Archive")] == [2, 9, 11]
    assert [m["id"] for m in mail_db.find_mailbox("Archive", account_id=ICLOUD.lower())] == [9]
    assert len(mail_db.find_mailbox("", account_id=GMAIL)) == 4


def test_folder_messages_by_account(mail_db):
    query = MessageQuery(mail_db)
    assert ids(query.get_messages_by_folder("Archive")) == [103, 302, 404]
    assert ids(query.get_messages_by_folder("Archive", account_id=EXCH)) == [103]
    assert query.get_messages_by_folder("Archive", account_id=GMAIL) == []


def test_search_by_account_only(mail_db):
    assert ids(MessageQuery(mail_db).search_messages(account_id=OTHER)) == [401, 402, 403, 404]


def test_search_folder_with_space(mail_db):
    query = MessageQuery(mail_db)
    assert ids(query.search_messages(folder="Sent Items")) == [104]
    assert ids(query.search_messages(folder="[Gmail]/All Mail", account_id=GMAIL)) == [201, 202, 203, 204]


def test_search_unknown_folder_is_empty(mail_db):
    assert MessageQuery(mail_db).search_messages(folder="NoSuchFolder") == []


def test_search_keeps_junk_exclusion(mail_db):
    query = MessageQuery(mail_db)
    assert 205 not in ids(query.search_messages(account_id=GMAIL, exclude_folders=["Spam"]))
    assert 205 in ids(query.search_messages(account_id=GMAIL))


def test_mailbox_ids(mail_db):
    query = MessageQuery(mail_db)
    assert query.mailbox_ids(None, None) is None
    assert query.mailbox_ids("Archive", ICLOUD) == [9]
    assert query.mailbox_ids("NoSuchFolder", None) == []
    assert query.mailbox_ids(None, OTHER) == [10, 11]


def test_mailbox_filter_sql():
    assert mailbox_filter_sql([3, 7]) == ("m.mailbox IN (?,?)", [3, 7])
    assert mailbox_filter_sql([]) == ("0", [])


def test_dense_selections_are_read_newest_first(mail_db):
    query = MessageQuery(mail_db)
    assert query.prefers_date_scan([4, 5, 6, 7], limit=1) is True     # 8 of the 18 messages Mail counts
    assert query.prefers_date_scan([2], limit=1) is False             # 1 of 18
    assert query.prefers_date_scan([4, 5, 6, 7], limit=50) is False   # a long listing needs most of them anyway
    assert query.prefers_date_scan([], limit=1) is False
    assert mailbox_filter_sql([3, 7], use_mailbox_index=False) == ("+m.mailbox IN (?,?)", [3, 7])


def test_results_do_not_depend_on_the_query_form(mail_db):
    query = MessageQuery(mail_db)
    assert ids(query.search_messages(account_id=GMAIL, limit=1)) == [205]            # newest-first form
    assert ids(query.search_messages(account_id=GMAIL, limit=2)) == [204, 205]
    assert ids(query.search_messages(account_id=GMAIL, limit=50)) == [201, 202, 203, 204, 205]


def test_folder_listing_leaves_out_junk_subfolders_unless_named(mail_db):
    from conftest import add_mailbox, add_message
    add_mailbox(mail_db.db_path, 15, f"imap://{OTHER}/INBOX/Junk")
    add_message(mail_db.db_path, 470, 15, "spammer@evil.example", ["pat@other.example"])
    query = MessageQuery(mail_db)
    junk = ["Junk", "Trash", "Spam", "Deleted", "Bin"]
    assert 470 in ids(query.get_messages_by_folder("INBOX", account_id=OTHER))                      # old behaviour
    assert 470 not in ids(query.get_messages_by_folder("INBOX", account_id=OTHER, exclude_folders=junk))
    assert 470 in ids(query.get_messages_by_folder("junk", account_id=OTHER, exclude_folders=junk))  # named: wanted
    assert 205 not in ids(query.get_messages_by_folder("mail", account_id=GMAIL, exclude_folders=junk))
    assert ids(query.get_messages_by_folder("Spam", exclude_folders=junk)) == [205]
