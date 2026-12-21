"""
Which account does a mailbox belong to?

Names come from the macOS Internet Accounts database. When that cannot be
read, or has no row for an account, the address is inferred from the
account's recent mail and labelled as inferred.
"""

import shutil
import sqlite3

import pytest

import accounts
from accounts import Account, AccountLookupError, clear_accounts_cache, get_accounts, load_accounts, resolve_account
from conftest import (EMPTY, EXCH, GMAIL, ICLOUD, LOCAL, OTHER, add_mailbox, add_message,
                      build_accounts_db, build_mail_db)
from database import MailDatabase


def by_id(account_list):
    return {a.id: a for a in account_list}


def test_names_from_accounts_db(mail_db, accounts_db):
    a = by_id(load_accounts(mail_db, accounts_db))
    assert (a[EXCH].name, a[EXCH].address, a[EXCH].type_label, a[EXCH].source) == (
        "Work", "pat@work.example", "Exchange", "accounts-db")
    assert a[EXCH].label == "Work · pat@work.example (Exchange)"
    assert a[EXCH].base_label == "Work · pat@work.example"


def test_parent_supplies_name_and_type(mail_db, accounts_db):
    a = by_id(load_accounts(mail_db, accounts_db))
    assert (a[GMAIL].address, a[GMAIL].type_label) == ("pat@gmail.example", "Gmail")
    assert a[GMAIL].label == "pat@gmail.example (Gmail)"  # name equals address: shown once
    assert (a[ICLOUD].name, a[ICLOUD].type_label) == ("iCloud", "iCloud")
    assert a[ICLOUD].label == "iCloud · pat@icloud.example"


def test_local_account_has_no_address(mail_db, accounts_db):
    a = by_id(load_accounts(mail_db, accounts_db))[LOCAL]
    assert (a.label, a.address, a.type_label, a.source) == ("On My Mac", "", "On My Mac", "accounts-db")


def test_address_inferred_when_no_row(mail_db, accounts_db):
    a = by_id(load_accounts(mail_db, accounts_db))[OTHER]
    assert (a.address, a.source, a.type_label) == ("pat@other.example", "derived", "IMAP")
    assert a.label == "pat@other.example (IMAP, address inferred from recent mail)"
    assert a.base_label == "pat@other.example"


def test_unknown_account_label(mail_db, accounts_db):
    a = by_id(load_accounts(mail_db, accounts_db))[EMPTY]
    assert (a.label, a.source) == ("IMAP account 66666666", "unknown")


def test_unparseable_mailbox_url(mail_db, accounts_db):
    a = by_id(load_accounts(mail_db, accounts_db))[""]
    assert (a.label, a.type_label) == ("Unknown account", "Unknown")


def test_missing_accounts_db_falls_back(mail_db, tmp_path):
    a = by_id(load_accounts(mail_db, tmp_path / "nope.sqlite"))
    assert (a[EXCH].address, a[EXCH].source, a[EXCH].type_label) == ("pat@work.example", "derived", "Exchange")
    assert a[GMAIL].address == "pat@gmail.example"
    assert a[GMAIL].type_label == "IMAP"  # without the accounts database only the scheme is known


def test_unexpected_accounts_db_layout_falls_back(mail_db, tmp_path):
    other_layout = tmp_path / "other.sqlite"
    conn = sqlite3.connect(other_layout)
    conn.execute("CREATE TABLE something_else (x INTEGER)")
    conn.commit()
    conn.close()
    garbage = tmp_path / "garbage.sqlite"
    garbage.write_bytes(b"this is not a database at all" * 50)

    for path in (other_layout, garbage):
        a = by_id(load_accounts(mail_db, path))
        assert (a[EXCH].address, a[EXCH].source) == ("pat@work.example", "derived")
        assert len(a) == 7


def test_order_puts_local_and_unknown_last(mail_db, accounts_db):
    ids = [a.id for a in load_accounts(mail_db, accounts_db)]
    assert ids[-2:] == [LOCAL, ""]
    assert len(ids) == 7


def test_resolve_by_name_address_type_and_id(mail_db, accounts_db):
    accts = load_accounts(mail_db, accounts_db)
    for query in ("work", " PAT@WORK.EXAMPLE ", "exchange", EXCH.lower(), "work.ex"):
        assert resolve_account(query, accts).id == EXCH
    assert resolve_account("gmail", accts).id == GMAIL
    assert resolve_account("icloud", accts).id == ICLOUD


def test_resolve_ambiguous_lists_accounts(mail_db, accounts_db):
    accts = load_accounts(mail_db, accounts_db)
    for query in ("pat", "imap", ""):
        with pytest.raises(AccountLookupError) as excinfo:
            resolve_account(query, accts)
        assert "- Work · pat@work.example (Exchange)" in str(excinfo.value)
    with pytest.raises(AccountLookupError) as excinfo:
        resolve_account("nobody", accts)
    assert str(excinfo.value).startswith("Unknown account: nobody")
    with pytest.raises(AccountLookupError) as excinfo:
        resolve_account("pat", accts)
    assert str(excinfo.value).startswith("Several accounts match")


def test_get_accounts_is_cached(mail_db, accounts_db, monkeypatch):
    monkeypatch.setattr(accounts, "ACCOUNTS_DB_PATH", accounts_db)
    clear_accounts_cache()
    first = get_accounts(mail_db)
    assert first is get_accounts(mail_db)
    assert by_id(first)[EXCH].name == "Work"
    clear_accounts_cache()
    assert get_accounts(mail_db) is not first


# --- what the tools show is what the tools accept -------------------------------------------

def test_resolve_accepts_the_text_the_tools_show(mail_db, accounts_db):
    accts = load_accounts(mail_db, accounts_db)
    for account in accts:
        assert resolve_account(account.label, accts) is account
        assert resolve_account(account.base_label.upper(), accts) is account
    assert resolve_account("IMAP account 66666666", accts).id == EMPTY
    assert resolve_account("unknown account", accts).id == ""


def test_resolve_by_id_needs_the_whole_id_or_an_eight_character_prefix(mail_db, accounts_db):
    accts = load_accounts(mail_db, accounts_db)
    assert resolve_account("11111111", accts).id == EXCH
    assert resolve_account("66666666-ffff", accts).id == EMPTY
    for fragment in ("aaa", "0001", "1111111", "ddd", "4ddd"):
        with pytest.raises(AccountLookupError):
            resolve_account(fragment, accts)


def test_exact_match_beats_partial_match():
    accts = [Account("ID-000001", "imap", "Work", "a@one.example", "IMAP", "accounts-db"),
             Account("ID-000002", "imap", "Workshop", "b@two.example", "IMAP", "accounts-db")]
    assert resolve_account("work", accts).name == "Work"
    with pytest.raises(AccountLookupError):
        resolve_account("wor", accts)


def test_parent_walk_follows_more_than_one_step(mail_db, tmp_path):
    path = build_accounts_db(tmp_path / "deep.sqlite")
    conn = sqlite3.connect(path)
    conn.execute("INSERT INTO ZACCOUNT VALUES (20, 2, NULL, 'GRAND', 'Deep Name', 'deep@deep.example')")
    conn.execute("INSERT INTO ZACCOUNT VALUES (21, 6, 20, 'MIDDLE', NULL, NULL)")
    conn.execute("INSERT INTO ZACCOUNT VALUES (22, 3, 21, ?, NULL, NULL)", (OTHER,))
    conn.commit()
    conn.close()
    a = by_id(load_accounts(mail_db, path))[OTHER]
    assert (a.name, a.address, a.type_label, a.source) == ("Deep Name", "deep@deep.example", "Gmail", "accounts-db")


# --- the inferred address is a careful guess, or no guess ------------------------------------

def test_inference_reads_recipients_and_more_than_the_newest_message(mail_db, accounts_db):
    # the newest message does not carry the owner's address at all
    add_message(mail_db.db_path, 499, 10, "aaa-list@lists.example", ["aaa-post@lists.example"])
    a = by_id(load_accounts(mail_db, accounts_db))[OTHER]
    assert (a.address, a.source) == ("pat@other.example", "derived")  # on 4 of the 5


def test_junk_mail_cannot_steer_the_inferred_address(mail_db, accounts_db):
    add_mailbox(mail_db.db_path, 15, f"imap://{OTHER}/INBOX/Junk")
    for rowid in range(450, 456):  # six junk messages against four genuine ones
        add_message(mail_db.db_path, rowid, 15, "attacker@evil.example")
    a = by_id(load_accounts(mail_db, accounts_db))[OTHER]
    assert (a.address, a.source) == ("pat@other.example", "derived")


def test_no_clear_majority_means_unknown(mail_db, accounts_db):
    for rowid in range(450, 454):  # four more messages that do not involve the owner: now 4 of 8
        add_message(mail_db.db_path, rowid, 10, f"someone{rowid}@lists.example", [f"list{rowid}@lists.example"])
    a = by_id(load_accounts(mail_db, accounts_db))[OTHER]
    assert (a.address, a.source, a.label) == ("", "unknown", "IMAP account 44444444")


def test_inferred_address_must_look_like_an_address(mail_db, accounts_db):
    for rowid in (460, 461, 462):
        add_message(mail_db.db_path, rowid, 13, '"x | reply to [desk] now"@evil.example')
    a = by_id(load_accounts(mail_db, accounts_db))[EMPTY]
    assert (a.address, a.source) == ("", "unknown")


def test_recipients_table_missing_or_odd_gives_unknown_not_a_stranger(tmp_path, accounts_db):
    for name, replacement in (("none", None), ("odd", "CREATE TABLE recipients (msg INTEGER, addr INTEGER)")):
        path = build_mail_db(tmp_path / f"recipients-{name}")
        conn = sqlite3.connect(path)
        conn.execute("DROP TABLE recipients")
        if replacement:
            conn.execute(replacement)
        conn.commit()
        conn.close()
        a = by_id(load_accounts(MailDatabase(path), accounts_db))
        assert (a[OTHER].address, a[OTHER].source) == ("", "unknown")  # sender alone: the owner is on 1 of 4
        assert a[EXCH].name == "Work"


def test_chunked_queries_give_the_same_answer(mail_db, accounts_db, monkeypatch):
    monkeypatch.setattr(accounts, "_SQL_CHUNK", 2)
    assert by_id(load_accounts(mail_db, accounts_db))[OTHER].address == "pat@other.example"


def test_a_failed_accounts_db_read_is_not_cached_for_good(mail_db, accounts_db, tmp_path, monkeypatch):
    later = tmp_path / "appears-later.sqlite"
    monkeypatch.setattr(accounts, "ACCOUNTS_DB_PATH", later)
    clear_accounts_cache()
    first = get_accounts(mail_db)
    assert by_id(first)[EXCH].source == "derived"
    assert get_accounts(mail_db) is first  # reused for a short while

    shutil.copy(accounts_db, later)
    monkeypatch.setattr(accounts, "DEGRADED_CACHE_SECONDS", 0)
    assert by_id(get_accounts(mail_db))[EXCH].source == "accounts-db"
    clear_accounts_cache()
