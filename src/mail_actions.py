#!/usr/bin/env python3
"""
Moving and deleting messages

Mail's database is read-only for Errol, so a move is asked of Mail itself
(applescript_helper.act_on_messages). What Mail answers is not trusted:
in trials (2026-12-21) it answered "ok" to moves that came undone seconds
or minutes later. Every outcome here is decided by looking for the message
in Mail's database afterwards, twice.

Facts this module is built on, all observed in those trials:

- A moved or deleted message gets a new ROWID. Copies of one email share
  messages.global_message_id across folders and accounts, and that value
  survives a move, so results are confirmed by counting rows with that key.
- A Gmail message is filed once under All Mail and its folders are label
  rows. Through Mail, a message cannot be taken out of a Gmail folder: a
  move adds a label at most, and Gmail's server keeps the original where it
  was. Moves whose source is in such an account are refused. Deleting works
  (the message lands in Gmail's Trash), and so does moving into Gmail.
- `delete` sends a message to its account's own trash folder.
"""

import json
import os
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, FrozenSet, List, Optional, Set, Tuple

from accounts import get_accounts
from applescript_helper import act_on_messages
from database import MailDatabase

MAX_MESSAGES_PER_CALL = 25

# Seconds. Tests shorten these.
POLL_INTERVAL = 0.5
CONFIRM_WAIT_ONE = 20.0          # how long to look for one message in its new place
CONFIRM_WAIT_PER_MESSAGE = 2.0   # added per further message in a group
RECHECK_DELAY = 3.0              # a move that does not stick comes back a few seconds later
CALL_BUDGET = 150.0              # groups not started by then are reported "not attempted"
TIMEOUT_ONE = 60
TIMEOUT_GROUP_BASE = 30
TIMEOUT_GROUP_PER_MESSAGE = 10

ACTION_LOG_NAME = "actions.log"


@dataclass(frozen=True)
class Row:
    """One row of Mail's messages table, as far as moving is concerned."""
    rowid: int
    key: int                      # global_message_id: shared by every copy of the same email
    home: int                     # mailbox the row is filed in
    labels: FrozenSet[int]        # mailboxes it is in through a label (Gmail)

    @property
    def membership(self) -> Set[int]:
        return {self.home} | set(self.labels)


@dataclass
class Outcome:
    old_id: int
    status: str                   # moved | deleted | already there | not moved | not deleted | not attempted
    new_id: Optional[int] = None
    from_account: str = ""
    from_folder: str = ""
    to_account: str = ""
    to_folder: str = ""
    note: str = ""


@dataclass
class ActionResult:
    refused: Optional[str] = None
    outcomes: List[Outcome] = field(default_factory=list)


@dataclass
class Check:
    time: str
    tool: str
    old_id: int
    new_id: Optional[int]
    expected_folder: str
    still_there: bool
    now: str


class _Mailboxes:
    """Mailboxes and accounts, looked up once per call."""

    def __init__(self, db: MailDatabase):
        self.by_id: Dict[int, Dict[str, Any]] = {mb["id"]: mb for mb in db.get_mailboxes()}
        with_labels = db.label_mailbox_ids(list(self.by_id))
        self.label_accounts = {self.account(i).lower() for i in with_labels}
        self.account_labels = {a.id.lower(): a.label for a in get_accounts(db)}

    def exists(self, mailbox_id: int) -> bool:
        return mailbox_id in self.by_id

    def path(self, mailbox_id: int) -> str:
        return self.by_id.get(mailbox_id, {}).get("folder_path") or f"mailbox {mailbox_id}"

    def account(self, mailbox_id: int) -> str:
        return self.by_id.get(mailbox_id, {}).get("account_uuid") or ""

    def account_label(self, mailbox_id: int) -> str:
        return self.account_labels.get(self.account(mailbox_id).lower(), "Unknown account")

    def is_local(self, mailbox_id: int) -> bool:
        return (self.by_id.get(mailbox_id, {}).get("protocol") or "") == "local"

    def uses_labels(self, mailbox_id: int) -> bool:
        return self.account(mailbox_id).lower() in self.label_accounts

    def kind(self, mailbox_id: int) -> str:
        """'trash', 'junk', 'outgoing' or '' for an ordinary folder."""
        parts = self.path(mailbox_id).lower().split("/")
        if any("trash" in part or "deleted" in part or part == "bin" for part in parts):
            return "trash"
        if any("junk" in part or "spam" in part for part in parts):
            return "junk"
        if parts[-1] in ("outbox", "drafts"):
            return "outgoing"
        return ""

    def trash_ids(self, account_id: str) -> List[int]:
        """Trash folders a deleted message of this account can land in: its own, or a local one."""
        wanted = account_id.lower()
        return sorted(i for i in self.by_id
                      if self.kind(i) == "trash" and (self.account(i).lower() == wanted or self.is_local(i)))

    def through(self, row: Row) -> int:
        """The mailbox a message is reached through: its INBOX label if it has one, else where it is filed."""
        for label in sorted(row.labels):
            if self.path(label).lower() == "inbox":
                return label
        return row.home


def _read_messages(db: MailDatabase, message_ids: List[int]) -> Dict[int, Row]:
    """The named messages that exist and are not marked deleted."""
    if not message_ids:
        return {}
    marks = ",".join("?" * len(message_ids))
    with db.connection() as conn:
        rows = conn.execute(
            f"SELECT ROWID, global_message_id, mailbox FROM messages "
            f"WHERE ROWID IN ({marks}) AND COALESCE(deleted, 0) = 0", list(message_ids)).fetchall()
        return {r[0]: Row(r[0], r[1], r[2], _labels(conn, r[0])) for r in rows}


def _read_copies(db: MailDatabase, keys: List[int]) -> List[Row]:
    """Every non-deleted row holding one of these emails, wherever it is."""
    keys = [k for k in keys if k is not None]
    if not keys:
        return []
    marks = ",".join("?" * len(keys))
    with db.connection() as conn:
        rows = conn.execute(
            f"SELECT ROWID, global_message_id, mailbox FROM messages "
            f"WHERE global_message_id IN ({marks}) AND COALESCE(deleted, 0) = 0", keys).fetchall()
        return [Row(r[0], r[1], r[2], _labels(conn, r[0])) for r in rows]


def _labels(conn, rowid: int) -> FrozenSet[int]:
    try:
        return frozenset(r[0] for r in conn.execute("SELECT mailbox_id FROM labels WHERE message_id = ?", (rowid,)))
    except Exception:  # no labels table, or one laid out differently: no labels
        return frozenset()


def _arrived(row: Row, source: int, destinations: Set[int]) -> bool:
    """Is this row in one of the destinations, having left the source it was reached through?"""
    return bool(row.membership & destinations) and (source not in row.membership or source == row.home)


def _message_id_headers(db: MailDatabase, keys: List[int]) -> Dict[int, str]:
    keys = [k for k in keys if k is not None]
    if not keys:
        return {}
    marks = ",".join("?" * len(keys))
    try:
        with db.connection() as conn:
            return {r[0]: r[1] or "" for r in conn.execute(
                f"SELECT ROWID, message_id_header FROM message_global_data WHERE ROWID IN ({marks})", keys)}
    except Exception:
        return {}


# ------------------------------------------------------------------------------------------------
# The two actions
# ------------------------------------------------------------------------------------------------

def _common_refusal(message_ids: List[int], found: Dict[int, Row]) -> Optional[str]:
    if not message_ids:
        return "Give at least one message ID."
    if len(message_ids) > MAX_MESSAGES_PER_CALL:
        return (f"{len(message_ids)} messages given; at most {MAX_MESSAGES_PER_CALL} per call. "
                f"Nothing was changed. Send them in smaller batches.")
    missing = [i for i in message_ids if i not in found]
    if missing:
        return f"No such message (or already deleted): {', '.join(str(i) for i in missing)}. Nothing was changed."
    return None


def _dedupe(message_ids: List[int]) -> List[int]:
    seen, unique = set(), []
    for message_id in message_ids:
        if message_id not in seen:
            seen.add(message_id)
            unique.append(int(message_id))
    return unique


def move_messages(db: MailDatabase, message_ids: List[int], destination_mailbox_id: int,
                  allow_other_account: bool = False) -> ActionResult:
    """Move messages to an existing mailbox. See the module docstring for what is refused and why."""
    message_ids = _dedupe(list(message_ids or []))
    boxes = _Mailboxes(db)
    found = _read_messages(db, message_ids[:MAX_MESSAGES_PER_CALL + 1])
    refusal = _common_refusal(message_ids, found)
    if refusal:
        return ActionResult(refused=refusal)

    dest = destination_mailbox_id
    if not boxes.exists(dest):
        return ActionResult(refused=f"No mailbox with ID {dest}. Use list_mailboxes or find_mailbox to get mailbox IDs.")
    dest_name = f"'{boxes.path(dest)}' ({boxes.account_label(dest)})"
    if boxes.is_local(dest):
        return ActionResult(refused=f"{dest_name} is an On My Mac mailbox; moving into local mailboxes is not supported.")
    if boxes.kind(dest) == "trash":
        return ActionResult(refused=f"{dest_name} is a trash folder. Use delete_emails to send messages to Trash.")
    if boxes.kind(dest) in ("junk", "outgoing"):
        return ActionResult(refused=f"{dest_name} is a junk, spam, drafts or outbox folder; messages are not moved there.")

    rows = [found[i] for i in message_ids]
    local = [r.rowid for r in rows if boxes.is_local(r.home)]
    if local:
        return ActionResult(refused=f"Message(s) {_ids(local)} are in an On My Mac mailbox; moving them is not supported.")
    labelled = [r.rowid for r in rows if boxes.uses_labels(r.home)]
    if labelled:
        return ActionResult(refused=(
            f"Message(s) {_ids(labelled)} are in a Gmail account ({boxes.account_label(found[labelled[0]].home)}). "
            f"Mail cannot take a message out of a Gmail folder: a move only adds a label, and Gmail keeps the "
            f"original where it was. Nothing was changed. To remove a message use delete_emails (it goes to "
            f"Gmail's Trash); to file or archive within Gmail use Gmail's own tools."))
    other = sorted({boxes.account_label(r.home) for r in rows if boxes.account(r.home).lower() != boxes.account(dest).lower()})
    if other and not allow_other_account:
        return ActionResult(refused=(
            f"The destination {dest_name} is in a different account from message(s) in {', '.join(other)}. "
            f"Nothing was changed. If moving mail between accounts is really intended, call again with "
            f"allow_other_account=true."))

    return _run(db, boxes, "move_emails", rows, lambda row: {dest}, lambda row: (boxes.account(dest), boxes.path(dest)))


def delete_messages(db: MailDatabase, message_ids: List[int]) -> ActionResult:
    """Send messages to their account's Trash. Never permanent: a message already in Trash is refused."""
    message_ids = _dedupe(list(message_ids or []))
    boxes = _Mailboxes(db)
    found = _read_messages(db, message_ids[:MAX_MESSAGES_PER_CALL + 1])
    refusal = _common_refusal(message_ids, found)
    if refusal:
        return ActionResult(refused=refusal)
    rows = [found[i] for i in message_ids]
    in_trash = [r.rowid for r in rows if boxes.kind(r.home) == "trash"]
    if in_trash:
        return ActionResult(refused=(
            f"Message(s) {_ids(in_trash)} are already in a trash folder. Deleting from Trash is permanent, "
            f"and Errol does not delete permanently. Nothing was changed."))
    local = [r.rowid for r in rows if boxes.is_local(r.home)]
    if local:
        return ActionResult(refused=f"Message(s) {_ids(local)} are in an On My Mac mailbox; deleting them is not supported.")
    no_trash = [r.rowid for r in rows if not boxes.trash_ids(boxes.account(r.home))]
    if no_trash:
        return ActionResult(refused=(
            f"No trash folder is known for the account of message(s) {_ids(no_trash)}, so a delete could not be "
            f"confirmed as recoverable. Nothing was changed."))

    return _run(db, boxes, "delete_emails", rows,
                lambda row: set(boxes.trash_ids(boxes.account(row.home))), lambda row: None)


def _ids(ids: List[int]) -> str:
    return ", ".join(str(i) for i in ids)


def _run(db, boxes, tool, rows, destinations_for, destination_address_for) -> ActionResult:
    """Group the messages, ask Mail, confirm each group in the database, log everything."""
    verb = "move" if tool == "move_emails" else "delete"
    done, failed, undone = ("moved", "not moved", "move") if verb == "move" else ("deleted", "not deleted", "delete")
    outcomes: Dict[int, Outcome] = {}
    groups: Dict[Tuple[int, Tuple[int, ...]], List[Row]] = {}

    for row in rows:
        source, destinations = boxes.through(row), destinations_for(row)
        outcome = Outcome(old_id=row.rowid, status=failed, from_account=boxes.account_label(row.home),
                          from_folder=boxes.path(source))
        if verb == "move":
            dest = next(iter(destinations))
            outcome.to_account, outcome.to_folder = boxes.account_label(dest), boxes.path(dest)
            if _arrived(row, source, destinations):
                outcome.status, outcome.new_id = "already there", row.rowid
                outcomes[row.rowid] = outcome
                continue
        outcomes[row.rowid] = outcome
        groups.setdefault((source, tuple(sorted(destinations))), []).append(row)

    existing_elsewhere = _copies_in_other_accounts(db, boxes, rows, destinations_for) if verb == "move" else {}
    started = time.monotonic()
    log_extra: Dict[int, Dict[str, Any]] = {}

    for (source, dest_ids), members in groups.items():
        destinations = set(dest_ids)
        if time.monotonic() - started >= CALL_BUDGET:
            for row in members:
                outcomes[row.rowid].status = "not attempted"
                outcomes[row.rowid].note = "time limit for one call reached; send these again"
            continue

        keys = sorted({row.key for row in members})
        before = {r.rowid for r in _read_copies(db, keys) if _arrived(r, source, destinations)}
        ids = [row.rowid for row in members]
        address = destination_address_for(members[0])
        timeout = TIMEOUT_ONE if len(ids) == 1 else TIMEOUT_GROUP_BASE + TIMEOUT_GROUP_PER_MESSAGE * len(ids)
        answer = act_on_messages(verb, boxes.account(source), boxes.path(source), ids, address, timeout)
        problem = ""
        if answer.get("timed_out"):
            problem = "Mail timed out; "
        elif not answer.get("ok"):
            problem = f"Mail answered: {str(answer.get('message', ''))[:120]}; "
            if len(ids) > 1:
                # An error (never a timeout): try the ones still in place one at a time
                still = _read_messages(db, ids)
                errors = []
                for message_id in ids:
                    if message_id in still:
                        single = act_on_messages(verb, boxes.account(source), boxes.path(source), [message_id],
                                                 address, TIMEOUT_ONE)
                        if not single.get("ok"):
                            errors.append(str(single.get("message", ""))[:80])
                problem = f"Mail answered: {errors[0]}; " if errors else ""

        wait = CONFIRM_WAIT_ONE + CONFIRM_WAIT_PER_MESSAGE * (len(ids) - 1)
        arrived = _await_arrivals(db, keys, source, destinations, before, members, wait)

        for key in keys:
            same_email = sorted((row for row in members if row.key == key), key=lambda r: r.rowid)
            new_ids = sorted(arrived.get(key, []))
            for position, row in enumerate(same_email):
                outcome = outcomes[row.rowid]
                if position < len(new_ids):
                    outcome.status, outcome.new_id = done, new_ids[position]
                    if verb == "delete":
                        landed = next((r for r in _read_copies(db, [key]) if r.rowid == new_ids[position]), None)
                        if landed is not None:
                            outcome.to_account, outcome.to_folder = boxes.account_label(landed.home), boxes.path(landed.home)
                    notes = []
                    if len(same_email) > 1:
                        notes.append("one of several copies of the same email; which new ID belongs to which copy is arbitrary")
                    if row.rowid in existing_elsewhere:
                        notes.append(existing_elsewhere[row.rowid]["note"])
                        log_extra[row.rowid] = existing_elsewhere[row.rowid]["log"]
                    outcome.note = "; ".join(notes)
                else:
                    outcome.status = failed
                    outcome.note = problem + _where_now(db, boxes, row, source, destinations)

    ordered = [outcomes[row.rowid] for row in rows]
    _write_log(db, boxes, tool, rows, ordered, destinations_for, log_extra)
    return ActionResult(outcomes=ordered)


def _await_arrivals(db, keys, source, destinations, before, members, wait) -> Dict[int, List[int]]:
    """
    Rows that are newly in a destination, per email key. Polls until every
    message of the group is accounted for or `wait` runs out, then looks once
    more after RECHECK_DELAY: only what is still there counts.
    """
    wanted = {key: sum(1 for row in members if row.key == key) for key in keys}

    def gained() -> Dict[int, List[int]]:
        result: Dict[int, List[int]] = {}
        for row in _read_copies(db, keys):
            if row.rowid not in before and _arrived(row, source, destinations):
                result.setdefault(row.key, []).append(row.rowid)
        return result

    deadline = time.monotonic() + wait
    while True:
        now = gained()
        if all(len(now.get(key, [])) >= count for key, count in wanted.items()):
            break
        if time.monotonic() >= deadline:
            break
        time.sleep(POLL_INTERVAL)
    time.sleep(RECHECK_DELAY)
    return gained()


def _where_now(db, boxes, row, source, destinations) -> str:
    current = _read_messages(db, [row.rowid])
    if row.rowid in current:
        return f"still in '{boxes.path(boxes.through(current[row.rowid]))}'"
    elsewhere = sorted({boxes.path(boxes.through(r)) for r in _read_copies(db, [row.key])
                        if not _arrived(r, source, destinations)})
    if elsewhere:
        return "not confirmed in the destination; a copy of this email is now in " + ", ".join(f"'{p}'" for p in elsewhere)
    return "not confirmed in the destination; Mail's database no longer lists this message"


def _copies_in_other_accounts(db, boxes, rows, destinations_for) -> Dict[int, Dict[str, Any]]:
    """For moves between accounts: the destination account already holding the same email (Gmail merges them)."""
    result: Dict[int, Dict[str, Any]] = {}
    copies = _read_copies(db, sorted({row.key for row in rows}))
    for row in rows:
        dest = next(iter(destinations_for(row)))
        dest_account = boxes.account(dest).lower()
        if dest_account == boxes.account(row.home).lower():
            continue
        held = [c for c in copies if c.key == row.key and boxes.account(c.home).lower() == dest_account]
        if held:
            folders = sorted({boxes.path(m) for c in held for m in c.membership})
            result[row.rowid] = {
                "note": (f"{boxes.account_label(dest)} already held a copy of this email "
                         f"(in {', '.join(folders)}); the two may have been merged into one message"),
                "log": {"already_in_destination_account": [
                    {"id": c.rowid, "folders": sorted(boxes.path(m) for m in c.membership)} for c in held]},
            }
    return result


# ------------------------------------------------------------------------------------------------
# The action log, and re-checking it later
# ------------------------------------------------------------------------------------------------

def action_log_path() -> Path:
    if os.environ.get("ERROL_LOG_DIR"):
        return Path(os.environ["ERROL_LOG_DIR"]) / ACTION_LOG_NAME
    return Path.home() / "Library" / "Logs" / "errol-mail" / ACTION_LOG_NAME


def _write_log(db, boxes, tool, rows, outcomes, destinations_for, extra) -> None:
    """One JSON line per message: enough to trace and undo a change by hand. No mail content."""
    headers = _message_id_headers(db, [row.key for row in rows])
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    path = action_log_path()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "a", encoding="utf-8") as log:
            for row, outcome in zip(rows, outcomes):
                entry = {
                    "time": now, "tool": tool, "old_id": outcome.old_id, "new_id": outcome.new_id,
                    "key": row.key, "message_id_header": headers.get(row.key, ""),
                    "from_account": outcome.from_account, "from_folder": outcome.from_folder,
                    "to_account": outcome.to_account, "to_folder": outcome.to_folder,
                    "to_mailbox_ids": sorted(destinations_for(row)), "result": outcome.status, "note": outcome.note,
                }
                entry.update(extra.get(row.rowid, {}))
                log.write(json.dumps(entry, ensure_ascii=False) + "\n")
    except OSError:
        pass  # a log that cannot be written must not undo a move that happened


def check_recent_changes(db: MailDatabase, hours: float = 24) -> List[Check]:
    """
    Re-check logged moves and deletes: is the email still where it was put?

    Mail's database can show a change and lose it again when the server
    disagrees, minutes later. This reads the action log and looks again.
    """
    path = action_log_path()
    if not path.exists():
        return []
    cutoff = datetime.now(timezone.utc) - timedelta(hours=hours)
    boxes = _Mailboxes(db)
    checks: List[Check] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        try:
            entry = json.loads(line)
            when = datetime.fromisoformat(entry["time"])
        except (ValueError, KeyError, TypeError):
            continue
        if when <= cutoff or entry.get("result") not in ("moved", "deleted"):
            continue
        expected = set(entry.get("to_mailbox_ids") or [])
        copies = _read_copies(db, [entry.get("key")])
        still = any(row.membership & expected for row in copies)
        now_in = sorted({f"'{boxes.path(boxes.through(row))}' ({boxes.account_label(row.home)})" for row in copies})
        checks.append(Check(
            time=entry["time"], tool=entry.get("tool", ""), old_id=entry.get("old_id"), new_id=entry.get("new_id"),
            expected_folder=entry.get("to_folder", ""), still_there=still,
            now=", ".join(now_in) if now_in else "no copy left in Mail's database"))
    return checks
