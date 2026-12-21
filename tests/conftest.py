"""
Shared test fixtures: a small fake Mail database and a fake macOS
Internet Accounts database. Every account, address and ID here is made up.
"""

import os
import sqlite3
import sys
import tempfile
from pathlib import Path

import pytest

# Keep test runs out of the real log file (server.py reads this at import).
os.environ.setdefault("ERROL_LOG_DIR", tempfile.mkdtemp(prefix="errol-test-logs-"))

REPO_ROOT = Path(__file__).resolve().parent.parent
for _p in (REPO_ROOT / "src", REPO_ROOT):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

from database import MailDatabase  # noqa: E402

EXCH = "11111111-AAAA-4AAA-8AAA-000000000001"
GMAIL = "22222222-BBBB-4BBB-8BBB-000000000002"
ICLOUD = "33333333-CCCC-4CCC-8CCC-000000000003"
OTHER = "44444444-DDDD-4DDD-8DDD-000000000004"
LOCAL = "55555555-EEEE-4EEE-8EEE-000000000005"
EMPTY = "66666666-FFFF-4FFF-8FFF-000000000006"

OWN_ADDRESS = {
    EXCH: "pat@work.example",
    GMAIL: "pat@gmail.example",
    ICLOUD: "pat@icloud.example",
    OTHER: "pat@other.example",
}

# ROWID -> (url, total_count, unread_count)
MAILBOXES = {
    1: (f"ews://{EXCH}/Inbox", 2, 1),
    2: (f"ews://{EXCH}/Archive", 1, 0),
    3: (f"ews://{EXCH}/Sent%20Items", 1, 0),
    4: (f"imap://{GMAIL}/%5BGmail%5D/All%20Mail", 4, 0),
    5: (f"imap://{GMAIL}/INBOX", 2, 1),
    6: (f"imap://{GMAIL}/%5BGmail%5D/Sent%20Mail", 1, 0),
    7: (f"imap://{GMAIL}/%5BGmail%5D/Spam", 1, 1),
    8: (f"imap://{ICLOUD}/INBOX", 1, 0),
    9: (f"imap://{ICLOUD}/Archive", 1, 0),
    10: (f"imap://{OTHER}/INBOX", 3, 0),
    11: (f"imap://{OTHER}/INBOX/Archive", 1, 0),
    12: (f"local://{LOCAL}/Outbox", 0, 0),
    13: (f"imap://{EMPTY}/INBOX", 0, 0),
    14: (None, 0, 0),
}

# ROWID -> (mailbox, account, sent_by_owner, flag colour index or None)
MESSAGES = {
    101: (1, EXCH, False, None),
    102: (1, EXCH, False, None),
    103: (2, EXCH, False, 0),
    104: (3, EXCH, True, None),
    201: (4, GMAIL, False, 1),
    202: (4, GMAIL, False, None),
    203: (4, GMAIL, True, None),
    204: (4, GMAIL, False, None),
    205: (7, GMAIL, False, None),
    301: (8, ICLOUD, False, None),
    302: (9, ICLOUD, False, 4),
    401: (10, OTHER, False, None),
    402: (10, OTHER, False, None),
    403: (10, OTHER, False, None),
    404: (11, OTHER, True, None),
}

# Gmail keeps each message once under All Mail; folders are labels.
LABELS = [(201, 5), (202, 5), (203, 6)]

MESSAGE_COLUMNS = ("ROWID, mailbox, sender, subject, subject_prefix, date_sent, date_received, read, flagged, "
                   "flags, flag_color, size, conversation_id, global_message_id")

SCHEMA = """
CREATE TABLE mailboxes (ROWID INTEGER PRIMARY KEY, url TEXT, total_count INTEGER, unread_count INTEGER);
CREATE TABLE subjects (ROWID INTEGER PRIMARY KEY, subject TEXT);
CREATE TABLE addresses (ROWID INTEGER PRIMARY KEY, address TEXT, comment TEXT);
CREATE TABLE message_global_data (ROWID INTEGER PRIMARY KEY, message_id_header TEXT);
CREATE TABLE messages (
    ROWID INTEGER PRIMARY KEY, mailbox INTEGER, sender INTEGER, subject INTEGER, subject_prefix TEXT,
    date_sent INTEGER, date_received INTEGER, read INTEGER, flagged INTEGER, flags INTEGER,
    flag_color INTEGER, size INTEGER, conversation_id INTEGER, global_message_id INTEGER,
    deleted INTEGER DEFAULT 0
);
CREATE TABLE recipients (ROWID INTEGER PRIMARY KEY, message INTEGER, address INTEGER, type INTEGER, position INTEGER);
CREATE TABLE labels (message_id INTEGER, mailbox_id INTEGER);
"""


def build_mail_db(path: Path) -> Path:
    conn = sqlite3.connect(path)
    conn.executescript(SCHEMA)
    conn.executemany("INSERT INTO mailboxes VALUES (?, ?, ?, ?)",
                     [(rowid, url, total, unread) for rowid, (url, total, unread) in MAILBOXES.items()])

    address_ids = {}

    def address_id(address: str) -> int:
        if address not in address_ids:
            address_ids[address] = len(address_ids) + 1
            conn.execute("INSERT INTO addresses VALUES (?, ?, ?)", (address_ids[address], address, ""))
        return address_ids[address]

    base_time = 1_700_000_000
    for rowid, (mailbox, account, sent_by_owner, colour) in MESSAGES.items():
        own = OWN_ADDRESS[account]
        other = f"sender{rowid}@x.example"
        sender, recipient = (own, other) if sent_by_owner else (other, own)
        conn.execute("INSERT INTO subjects VALUES (?, ?)", (rowid, f"subject {rowid}"))
        conn.execute("INSERT INTO message_global_data VALUES (?, ?)", (rowid, f"<{rowid}@x.example>"))
        flagged = 0 if colour is None else 1
        flags = 0 if colour is None else colour << 39
        conn.execute(
            f"INSERT INTO messages ({MESSAGE_COLUMNS}) VALUES (?, ?, ?, ?, '', ?, ?, 1, ?, ?, ?, 1000, ?, ?)",
            (rowid, mailbox, address_id(sender), rowid, base_time + rowid, base_time + rowid,
             flagged, flags, colour, rowid, rowid))
        conn.execute("INSERT INTO recipients (message, address, type, position) VALUES (?, ?, 0, 0)",
                     (rowid, address_id(recipient)))
    conn.executemany("INSERT INTO labels VALUES (?, ?)", LABELS)
    conn.commit()
    conn.close()
    return path


def build_accounts_db(path: Path) -> Path:
    conn = sqlite3.connect(path)
    conn.executescript("""
    CREATE TABLE ZACCOUNTTYPE (Z_PK INTEGER PRIMARY KEY, ZIDENTIFIER TEXT);
    CREATE TABLE ZACCOUNT (Z_PK INTEGER PRIMARY KEY, ZACCOUNTTYPE INTEGER, ZPARENTACCOUNT INTEGER,
                           ZIDENTIFIER TEXT, ZACCOUNTDESCRIPTION TEXT, ZUSERNAME TEXT);
    """)
    conn.executemany("INSERT INTO ZACCOUNTTYPE VALUES (?, ?)", [
        (1, "com.apple.account.Exchange"), (2, "com.apple.account.Google"), (3, "com.apple.account.IMAP"),
        (4, "com.apple.account.AppleAccount"), (5, "com.apple.account.OnMyDevice"), (6, "com.apple.account.CalDAV"),
    ])
    conn.executemany("INSERT INTO ZACCOUNT VALUES (?, ?, ?, ?, ?, ?)", [
        (1, 1, None, EXCH, "Work", "pat@work.example"),
        (2, 2, None, "PARENT-GOOGLE", "pat@gmail.example", "pat@gmail.example"),
        (3, 3, 2, GMAIL.lower(), None, None),          # stored lower-case: IDs match ignoring case
        (4, 4, None, "PARENT-APPLE", "iCloud", "pat@icloud.example"),
        (5, 3, 4, ICLOUD, None, None),
        (6, 5, None, LOCAL, "On My Mac", None),
        (7, 6, 2, "CALDAV-CHILD", None, None),         # not a mail account
    ])
    conn.commit()
    conn.close()
    return path


@pytest.fixture
def mail_db(tmp_path) -> MailDatabase:
    return MailDatabase(build_mail_db(tmp_path / "Envelope Index"))


@pytest.fixture
def accounts_db(tmp_path) -> Path:
    return build_accounts_db(tmp_path / "Accounts4.sqlite")


def add_mailbox(db_path, rowid: int, url: str, total_count: int = 0) -> None:
    """Add a mailbox row to a fake Mail database."""
    conn = sqlite3.connect(db_path)
    conn.execute("INSERT INTO mailboxes VALUES (?, ?, ?, 0)", (rowid, url, total_count))
    conn.commit()
    conn.close()


def add_message(db_path, rowid: int, mailbox: int, sender: str, recipients=(), flagged: bool = False) -> None:
    """Add a message, newer than every fixture message, to a fake Mail database."""
    conn = sqlite3.connect(db_path)

    def address_id(address: str) -> int:
        row = conn.execute("SELECT ROWID FROM addresses WHERE address = ?", (address,)).fetchone()
        if row:
            return row[0]
        return conn.execute("INSERT INTO addresses (address, comment) VALUES (?, '')", (address,)).lastrowid

    when = 1_800_000_000 + rowid
    conn.execute("INSERT INTO subjects VALUES (?, ?)", (rowid, f"subject {rowid}"))
    conn.execute("INSERT INTO message_global_data VALUES (?, ?)", (rowid, f"<{rowid}@x.example>"))
    conn.execute(f"INSERT INTO messages ({MESSAGE_COLUMNS}) VALUES (?, ?, ?, ?, '', ?, ?, 1, ?, 0, ?, 1000, ?, ?)",
                 (rowid, mailbox, address_id(sender), rowid, when, when,
                  1 if flagged else 0, 0 if flagged else None, rowid, rowid))
    for position, recipient in enumerate(recipients):
        conn.execute("INSERT INTO recipients (message, address, type, position) VALUES (?, ?, 0, ?)",
                     (rowid, address_id(recipient), position))
    conn.commit()
    conn.close()


@pytest.fixture
def server(mail_db, accounts_db, monkeypatch):
    """server.py's tool functions, pointed at the fake databases."""
    import accounts
    import database
    monkeypatch.setattr(database, "MAIL_DB_PATH", mail_db.db_path)
    monkeypatch.setattr(accounts, "ACCOUNTS_DB_PATH", accounts_db)
    accounts.clear_accounts_cache()
    # do not read the real Mail preferences for flag names
    monkeypatch.setattr(database, "_FLAG_NAMES_CACHE", dict(database.DEFAULT_FLAG_COLORS))
    import server as server_module
    yield server_module
    accounts.clear_accounts_cache()
