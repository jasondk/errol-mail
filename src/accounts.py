#!/usr/bin/env python3
"""
Mail account identity

Mail's database files every mailbox under an account ID (the part after the
scheme in the mailbox URL, e.g. imap://ACCOUNT-ID/INBOX) but stores no name
for it. This module names each ID.

Source 1: the macOS Internet Accounts database, read-only. It holds the
name shown in Mail's sidebar, the username and the account type.
Source 2, when source 1 cannot be read or has no row for an account: the
address that appears on the most of the account's recent messages. That is
an inference and is labelled as one.

No AppleScript is involved.
"""

import logging
import sqlite3
import urllib.parse
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from database import MailDatabase

_logger = logging.getLogger("errol-mail.accounts")

ACCOUNTS_DB_PATH = Path.home() / "Library/Accounts/Accounts4.sqlite"

# ZACCOUNTTYPE.ZIDENTIFIER -> label shown to the user
TYPE_LABELS = {
    "com.apple.account.Google": "Gmail",
    "com.apple.account.AppleAccount": "iCloud",
    "com.apple.account.Exchange": "Exchange",
    "com.apple.account.IMAP": "IMAP",
    "com.apple.account.OnMyDevice": "On My Mac",
}

# Mailbox URL scheme -> label, used when the accounts database gives no type
SCHEME_LABELS = {"ews": "Exchange", "imap": "IMAP", "local": "On My Mac"}

MAX_PARENT_STEPS = 4
RECENT_MESSAGES = 1000
_SQL_CHUNK = 500

INFERRED_NOTE = " (address inferred from recent mail)"


@dataclass(frozen=True)
class Account:
    """One mail account, as identified by the ID in its mailbox URLs."""
    id: str          # as written in mailbox URLs; "" when the URL has none
    scheme: str      # "ews", "imap", "local", ...; "" when unknown
    name: str        # "" when unknown
    address: str     # "" when unknown
    type_label: str  # "Exchange", "Gmail", "iCloud", "IMAP", "On My Mac", ...
    source: str      # "accounts-db", "derived" or "unknown"

    @property
    def label(self) -> str:
        """Text that tells this account apart from the others."""
        if self.name and self.address and self.name.lower() != self.address.lower():
            text = f"{self.name} · {self.address}"
        elif self.name or self.address:
            text = self.name or self.address
        elif self.id:
            text = f"{self.type_label} account {self.id[:8]}"
        else:
            text = "Unknown account"
        if self.source == "derived":
            text += INFERRED_NOTE
        return text


class AccountLookupError(ValueError):
    """An account filter matched no account, or more than one."""


def _scheme_label(scheme: str) -> str:
    if not scheme:
        return "Unknown"
    return SCHEME_LABELS.get(scheme.lower(), scheme.upper())


def _open_read_only(path: Path) -> sqlite3.Connection:
    """Open a SQLite file without any way of changing it."""
    uri = "file:" + urllib.parse.quote(str(path)) + "?mode=ro"
    last_error: Optional[sqlite3.Error] = None
    for suffix in ("", "&immutable=1"):
        conn = None
        try:
            conn = sqlite3.connect(uri + suffix, uri=True, timeout=5.0)
            conn.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchall()
            conn.row_factory = sqlite3.Row
            return conn
        except sqlite3.Error as exc:
            last_error = exc
            if conn is not None:
                conn.close()
    raise last_error  # type: ignore[misc]


def _read_accounts_db(path: Path, wanted_ids: List[str]) -> Dict[str, Tuple[str, str, str]]:
    """
    Look up account IDs in the macOS Internet Accounts database.

    Returns {lower-cased id: (name, address, type identifier)} for the IDs
    that have a row carrying a name or an address. A mail account with
    neither (Gmail, iCloud) takes them from its parent account.
    """
    conn = _open_read_only(path)
    try:
        rows = conn.execute("""
            SELECT a.Z_PK AS pk, a.ZIDENTIFIER AS ident, a.ZACCOUNTDESCRIPTION AS descr,
                   a.ZUSERNAME AS username, a.ZPARENTACCOUNT AS parent, t.ZIDENTIFIER AS type_ident
            FROM ZACCOUNT a
            LEFT JOIN ZACCOUNTTYPE t ON a.ZACCOUNTTYPE = t.Z_PK
        """).fetchall()
    finally:
        conn.close()

    by_pk = {row["pk"]: row for row in rows}
    by_ident = {(row["ident"] or "").lower(): row for row in rows if row["ident"]}

    found: Dict[str, Tuple[str, str, str]] = {}
    for account_id in wanted_ids:
        row = by_ident.get(account_id.lower())
        steps = 0
        while (row is not None and not row["descr"] and not row["username"]
               and row["parent"] and steps < MAX_PARENT_STEPS):
            row = by_pk.get(row["parent"])
            steps += 1
        if row is not None and (row["descr"] or row["username"]):
            found[account_id.lower()] = (row["descr"] or "", row["username"] or "", row["type_ident"] or "")
    return found


def _derive_address(conn: sqlite3.Connection, mailbox_ids: List[int], has_recipients: bool) -> str:
    """
    The address on the most of the account's latest messages, counted once
    per message whether it is the sender or a recipient. "" if no messages.
    """
    if not mailbox_ids:
        return ""
    marks = ",".join("?" * len(mailbox_ids))
    recent = [row[0] for row in conn.execute(
        f"SELECT ROWID FROM messages WHERE mailbox IN ({marks}) "
        f"ORDER BY date_received DESC LIMIT {RECENT_MESSAGES}", mailbox_ids)]

    seen = set()  # (message, address)
    for start in range(0, len(recent), _SQL_CHUNK):
        chunk = recent[start:start + _SQL_CHUNK]
        chunk_marks = ",".join("?" * len(chunk))
        queries = [f"SELECT m.ROWID, a.address FROM messages m JOIN addresses a ON m.sender = a.ROWID "
                   f"WHERE m.ROWID IN ({chunk_marks})"]
        if has_recipients:
            queries.append(f"SELECT r.message, a.address FROM recipients r JOIN addresses a ON r.address = a.ROWID "
                           f"WHERE r.message IN ({chunk_marks})")
        for query in queries:
            for message, address in conn.execute(query, chunk):
                if address:
                    seen.add((message, address.lower()))

    counts = Counter(address for _, address in seen)
    if not counts:
        return ""
    return sorted(counts.items(), key=lambda item: (-item[1], item[0]))[0][0]


def load_accounts(db: MailDatabase, accounts_db_path: Optional[Path] = None) -> List[Account]:
    """
    Identify every account that has a mailbox in Mail's database.

    Args:
        db: Mail database to read mailboxes (and, for the fallback, messages) from
        accounts_db_path: Internet Accounts database; defaults to ACCOUNTS_DB_PATH

    Returns:
        Accounts sorted by label, local and unidentifiable ones last.
    """
    path = accounts_db_path or ACCOUNTS_DB_PATH

    groups: Dict[str, Dict[str, Any]] = {}  # lower-cased id -> {id, scheme, mailbox_ids}
    for mailbox in db.get_mailboxes():
        account_id = mailbox.get("account_uuid") or ""
        group = groups.setdefault(account_id.lower(), {
            "id": account_id,
            "scheme": (mailbox.get("protocol") or "") if account_id else "",
            "mailbox_ids": [],
        })
        group["mailbox_ids"].append(mailbox["id"])

    known: Dict[str, Tuple[str, str, str]] = {}
    try:
        known = _read_accounts_db(path, [g["id"] for g in groups.values() if g["id"]])
    except (sqlite3.Error, OSError) as exc:
        _logger.debug(f"Accounts database not usable ({path}): {exc}")

    result: List[Account] = []
    needs_inference = [g for key, g in groups.items() if g["id"] and key not in known]
    inferred: Dict[str, str] = {}
    if needs_inference:
        with db.connection() as conn:
            has_recipients = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'recipients'").fetchone() is not None
            for group in needs_inference:
                inferred[group["id"].lower()] = _derive_address(conn, group["mailbox_ids"], has_recipients)

    for key, group in groups.items():
        account_id, scheme = group["id"], group["scheme"]
        if not account_id:
            result.append(Account("", "", "", "", "Unknown", "unknown"))
        elif key in known:
            name, address, type_ident = known[key]
            result.append(Account(account_id, scheme, name, address,
                                  TYPE_LABELS.get(type_ident) or _scheme_label(scheme), "accounts-db"))
        else:
            address = inferred.get(key, "")
            result.append(Account(account_id, scheme, "", address, _scheme_label(scheme),
                                  "derived" if address else "unknown"))

    def sort_key(account: Account):
        rank = 2 if not account.id else 1 if account.scheme == "local" else 0
        return (rank, account.label.lower())

    return sorted(result, key=sort_key)


_ACCOUNTS_CACHE: Dict[Tuple[str, str], List[Account]] = {}


def get_accounts(db: Optional[MailDatabase] = None) -> List[Account]:
    """Accounts for this Mail database, loaded once per process."""
    db = db or MailDatabase()
    key = (str(db.db_path), str(ACCOUNTS_DB_PATH))
    if key not in _ACCOUNTS_CACHE:
        _ACCOUNTS_CACHE[key] = load_accounts(db)
    return _ACCOUNTS_CACHE[key]


def clear_accounts_cache() -> None:
    """Forget cached accounts so the next get_accounts() reads them again."""
    _ACCOUNTS_CACHE.clear()


def resolve_account(query: str, accounts: List[Account]) -> Account:
    """
    Find the one account a filter refers to.

    The filter is compared, ignoring case, with each account's name, address,
    type and ID. A single exact match wins; failing that, a single partial
    match. Anything else raises AccountLookupError, whose text lists the
    accounts, because acting on a guessed account is worse than asking.
    """
    wanted = (query or "").strip().lower()

    def fields(account: Account) -> List[str]:
        return [f.lower() for f in (account.name, account.address, account.type_label, account.id) if f]

    matches: List[Account] = []
    if wanted:
        matches = [a for a in accounts if wanted in fields(a)]
        if not matches:
            matches = [a for a in accounts if any(wanted in f for f in fields(a))]
    if len(matches) == 1:
        return matches[0]

    listing = "\n".join(f"- {a.label} ({a.type_label})" for a in accounts)
    if matches:
        raise AccountLookupError(f'Several accounts match "{query.strip()}".\n\nAccounts:\n{listing}')
    raise AccountLookupError(f"Unknown account: {(query or '').strip()}\n\nAccounts:\n{listing}")


def account_for_mailbox(mailbox: Dict[str, Any], accounts: List[Account]) -> Account:
    """The account a mailbox dictionary (from MailDatabase.get_mailboxes) belongs to."""
    wanted = (mailbox.get("account_uuid") or "").lower()
    for account in accounts:
        if account.id.lower() == wanted:
            return account
    return Account("", "", "", "", "Unknown", "unknown")
