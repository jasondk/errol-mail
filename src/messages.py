#!/usr/bin/env python3
"""
Apple Mail Message Access

Query and retrieve messages from the Mail database.
"""

from typing import Optional, List, Dict, Any, Tuple
from datetime import datetime
import urllib.parse

from database import MailDatabase, MAIL_V10_PATH


def mailbox_filter_sql(
    mailbox_ids: List[int],
    label_mailbox_ids: Optional[List[int]] = None,
    use_mailbox_index: bool = True
) -> Tuple[str, List[int]]:
    """
    SQL condition (for a messages table aliased `m`) that keeps only messages
    in the given mailboxes, with its parameters.

    Args:
        mailbox_ids: Mailboxes to keep
        label_mailbox_ids: Those among them that hold messages through the
            `labels` table (Gmail folders). For these, a message also counts
            as in the mailbox when a label row says so.
        use_mailbox_index: False writes the column as `+m.mailbox`, which stops
            SQLite from driving the query by the mailbox index. The query then
            follows whatever else orders or narrows it (newest first, flagged)
            and only checks each row's mailbox. See MessageQuery.prefers_date_scan.

    An empty mailbox list gives a condition that matches nothing.
    """
    if not mailbox_ids:
        return "0", []
    marks = ",".join("?" * len(mailbox_ids))
    column = "m.mailbox" if use_mailbox_index else "+m.mailbox"
    if not label_mailbox_ids:
        return f"{column} IN ({marks})", list(mailbox_ids)
    label_marks = ",".join("?" * len(label_mailbox_ids))
    return (
        f"({column} IN ({marks}) OR m.ROWID IN "
        f"(SELECT message_id FROM labels WHERE mailbox_id IN ({label_marks})))",
        list(mailbox_ids) + list(label_mailbox_ids),
    )


class MessageQuery:
    """Query messages from Apple Mail database"""

    def __init__(self, db: Optional[MailDatabase] = None):
        """
        Initialize message query handler.

        Args:
            db: Optional MailDatabase instance (creates new one if not provided)
        """
        self.db = db or MailDatabase()

    def mailbox_ids(self, folder: Optional[str], account_id: Optional[str]) -> Optional[List[int]]:
        """
        Mailbox ROWIDs selected by a folder name and/or an account.

        Returns None when neither is given (no restriction), and an empty
        list when they are given but match no mailbox.
        """
        if not folder and account_id is None:
            return None
        return [mb["id"] for mb in self.db.find_mailbox(folder or "", account_id)]

    def prefers_date_scan(self, mailbox_ids: List[int], limit: int) -> bool:
        """
        Should a newest-first listing limited to `limit` rows walk messages by
        date and skip other mailboxes, rather than collect every message of
        the selected mailboxes and sort them?

        Walking by date reaches the limit after about limit * all / selected
        rows; collecting costs about `selected` rows. So walking wins when the
        selected mailboxes hold a large share of all mail (an inbox, a whole
        account), and collecting wins for a small folder. Counts are Mail's
        own per-mailbox totals.
        """
        if not mailbox_ids:
            return False
        counts = {mb["id"]: mb.get("total_count") or 0 for mb in self.db.get_mailboxes()}
        everything = sum(counts.values())
        selected = sum(counts.get(mailbox_id, 0) for mailbox_id in mailbox_ids)
        return everything > 0 and selected * selected > max(limit, 1) * everything

    def mailbox_filter(
        self,
        mailbox_ids: List[int],
        use_mailbox_index: bool = True,
        follow_labels: bool = True,
        label_mailbox_ids: Optional[List[int]] = None
    ) -> Tuple[str, List[int]]:
        """
        mailbox_filter_sql for these mailboxes, following Gmail labels where a
        mailbox has them. Mailboxes without label rows keep the plain condition.

        Args:
            mailbox_ids: Mailboxes to keep
            use_mailbox_index: Passed to mailbox_filter_sql
            follow_labels: False skips labels altogether. Right when the
                mailboxes are a whole account: its labelled messages are
                already filed in one of its own mailboxes.
            label_mailbox_ids: Mailboxes already known to have label rows
                (from MailDatabase.label_mailbox_ids), to save looking again
        """
        if not follow_labels:
            with_labels: List[int] = []
        elif label_mailbox_ids is not None:
            with_labels = [mailbox_id for mailbox_id in mailbox_ids if mailbox_id in label_mailbox_ids]
        else:
            with_labels = self.db.label_mailbox_ids(mailbox_ids)
        return mailbox_filter_sql(mailbox_ids, with_labels, use_mailbox_index)

    def excluded_mailbox_ids(self, exclude_folders: Optional[List[str]]) -> List[int]:
        """Mailboxes whose folder path contains one of the patterns (Junk, Spam, Trash, ...)."""
        if not exclude_folders:
            return []
        patterns = [pattern.lower() for pattern in exclude_folders]
        return [
            mb["id"] for mb in self.db.get_mailboxes()
            if any(pattern in (mb.get("folder_path") or "").lower() for pattern in patterns)
        ]

    def label_exclusion_sql(self, exclude_folders: Optional[List[str]]) -> Tuple[Optional[str], List[int]]:
        """
        SQL condition (messages aliased `m`) that drops messages labelled with
        an excluded folder, with its parameters; (None, []) when no excluded
        folder has label rows.

        A Gmail message filed under All Mail can carry a Spam or Trash label.
        Excluding by the mailbox a message is filed in would let it through.
        """
        excluded = self.excluded_mailbox_ids(exclude_folders)
        label_ids = self.db.label_mailbox_ids(excluded) if excluded else []
        if not label_ids:
            return None, []
        marks = ",".join("?" * len(label_ids))
        return f"m.ROWID NOT IN (SELECT message_id FROM labels WHERE mailbox_id IN ({marks}))", label_ids

    def get_recent_messages(
        self,
        mailbox_id: Optional[int] = None,
        limit: int = 20,
        offset: int = 0,
        include_read: bool = True,
        exclude_folders: Optional[List[str]] = None,
        label_mailbox_ids: Optional[List[int]] = None
    ) -> List[Dict[str, Any]]:
        """
        Get recent messages, optionally filtered by mailbox.

        Args:
            mailbox_id: Filter by specific mailbox ROWID
            limit: Maximum number of messages to return
            offset: Number of messages to skip (for pagination)
            include_read: Whether to include read messages (False = unread only)
            exclude_folders: List of folder name patterns to exclude (e.g., ["Junk", "Spam"])
            label_mailbox_ids: Mailboxes already known to have label rows, when the
                caller has looked them up (saves a lookup per mailbox)

        Returns:
            List of message dictionaries
        """
        # A mailbox holds the messages filed in it and, for Gmail folders, those labelled with it
        mailbox_clause, mailbox_params = (None, [])
        if mailbox_id is not None:
            mailbox_clause, mailbox_params = self.mailbox_filter([mailbox_id], label_mailbox_ids=label_mailbox_ids)
        # Messages labelled Spam or Trash are excluded like messages filed there
        label_exclusion, label_exclusion_params = self.label_exclusion_sql(exclude_folders)

        with self.db.connection() as conn:
            # Build subquery to get message ROWIDs first (fast, no joins)
            subquery = "SELECT m.ROWID FROM messages m WHERE 1=1"
            subquery_params = []

            if mailbox_clause is not None:
                subquery += f" AND {mailbox_clause}"
                subquery_params.extend(mailbox_params)

            if not include_read:
                subquery += " AND read = 0"

            # Handle exclude_folders by getting excluded mailbox IDs
            excluded_mailbox_ids = []
            if exclude_folders:
                like_clauses = " OR ".join(["url LIKE ?" for _ in exclude_folders])
                exclude_query = f"SELECT ROWID FROM mailboxes WHERE {like_clauses}"
                exclude_params = [f"%{pattern}%" for pattern in exclude_folders]
                excluded_mailbox_ids = [row[0] for row in conn.execute(exclude_query, exclude_params).fetchall()]
                if excluded_mailbox_ids:
                    placeholders = ",".join("?" * len(excluded_mailbox_ids))
                    subquery += f" AND mailbox NOT IN ({placeholders})"
                    subquery_params.extend(excluded_mailbox_ids)

            if label_exclusion is not None:
                subquery += f" AND {label_exclusion}"
                subquery_params.extend(label_exclusion_params)

            subquery += " ORDER BY date_received DESC LIMIT ? OFFSET ?"
            subquery_params.extend([limit, offset])

            # Main query joins only the rows we need
            query = f"""
                SELECT
                    m.ROWID as message_id,
                    m.mailbox,
                    m.subject_prefix,
                    subj.subject as subject_text,
                    m.date_sent,
                    m.date_received,
                    m.read,
                    m.flagged,
                    m.flag_color,
                    m.size,
                    m.conversation_id,
                    mgd.message_id_header,
                    mb.url as mailbox_url,
                    sender_addr.address as sender_email,
                    sender_addr.comment as sender_name
                FROM messages m
                LEFT JOIN message_global_data mgd ON m.global_message_id = mgd.ROWID
                LEFT JOIN mailboxes mb ON m.mailbox = mb.ROWID
                LEFT JOIN subjects subj ON m.subject = subj.ROWID
                LEFT JOIN addresses sender_addr ON m.sender = sender_addr.ROWID
                WHERE m.ROWID IN ({subquery})
                ORDER BY m.date_received DESC
            """
            params = subquery_params

            cursor = conn.execute(query, params)

            messages = []
            for row in cursor.fetchall():
                # Build subject with prefix
                subject = row["subject_text"] or ""
                if row["subject_prefix"]:
                    subject = row["subject_prefix"] + subject

                # Build sender display
                sender_email = row["sender_email"]
                sender_name = row["sender_name"]
                if sender_name and sender_email:
                    sender = f"{sender_name} <{sender_email}>"
                elif sender_email:
                    sender = sender_email
                else:
                    sender = None

                msg = {
                    "message_id": row["message_id"],
                    "mailbox_id": row["mailbox"],
                    "subject": subject,
                    "date_sent": self._format_timestamp(row["date_sent"]),
                    "date_received": self._format_timestamp(row["date_received"]),
                    "is_read": bool(row["read"]),
                    "is_flagged": bool(row["flagged"]),
                    "flag_color": row["flag_color"],
                    "size_bytes": row["size"],
                    "conversation_id": row["conversation_id"],
                    "rfc_message_id": row["message_id_header"],
                    "mailbox_url": row["mailbox_url"],
                    "from": sender,
                    # Note: file_path is computed on-demand when reading emails
                    # to avoid expensive file system traversal during listings
                }

                messages.append(msg)

            return messages

    def get_flagged_messages(
        self,
        limit: int = 500,
        exclude_folders: Optional[List[str]] = None
    ) -> List[Dict[str, Any]]:
        """
        Get all flagged messages across all mailboxes.

        Args:
            limit: Maximum number of messages to return
            exclude_folders: List of folder name patterns to exclude (e.g., ["Junk", "Spam", "Trash"])

        Returns:
            List of message dictionaries (same format as get_recent_messages)
        """
        if exclude_folders is None:
            exclude_folders = ["Junk", "Spam", "Trash", "Deleted"]

        with self.db.connection() as conn:
            # Build subquery to get flagged message ROWIDs
            subquery = "SELECT ROWID FROM messages WHERE flagged = 1"
            subquery_params = []

            # Handle exclude_folders by getting excluded mailbox IDs
            excluded_mailbox_ids = []
            if exclude_folders:
                like_clauses = " OR ".join(["url LIKE ?" for _ in exclude_folders])
                exclude_query = f"SELECT ROWID FROM mailboxes WHERE {like_clauses}"
                exclude_params = [f"%{pattern}%" for pattern in exclude_folders]
                excluded_mailbox_ids = [row[0] for row in conn.execute(exclude_query, exclude_params).fetchall()]
                if excluded_mailbox_ids:
                    placeholders = ",".join("?" * len(excluded_mailbox_ids))
                    subquery += f" AND mailbox NOT IN ({placeholders})"
                    subquery_params.extend(excluded_mailbox_ids)

            subquery += " ORDER BY date_received DESC LIMIT ?"
            subquery_params.append(limit)

            # Main query joins only the rows we need
            query = f"""
                SELECT
                    m.ROWID as message_id,
                    m.mailbox,
                    m.subject_prefix,
                    subj.subject as subject_text,
                    m.date_sent,
                    m.date_received,
                    m.read,
                    m.flagged,
                    m.flag_color,
                    m.size,
                    m.conversation_id,
                    mgd.message_id_header,
                    mb.url as mailbox_url,
                    sender_addr.address as sender_email,
                    sender_addr.comment as sender_name
                FROM messages m
                LEFT JOIN message_global_data mgd ON m.global_message_id = mgd.ROWID
                LEFT JOIN mailboxes mb ON m.mailbox = mb.ROWID
                LEFT JOIN subjects subj ON m.subject = subj.ROWID
                LEFT JOIN addresses sender_addr ON m.sender = sender_addr.ROWID
                WHERE m.ROWID IN ({subquery})
                ORDER BY m.date_received DESC
            """
            params = subquery_params

            cursor = conn.execute(query, params)

            messages = []
            for row in cursor.fetchall():
                # Build subject with prefix
                subject = row["subject_text"] or ""
                if row["subject_prefix"]:
                    subject = row["subject_prefix"] + subject

                # Build sender display
                sender_email = row["sender_email"]
                sender_name = row["sender_name"]
                if sender_name and sender_email:
                    sender = f"{sender_name} <{sender_email}>"
                elif sender_email:
                    sender = sender_email
                else:
                    sender = None

                msg = {
                    "message_id": row["message_id"],
                    "mailbox_id": row["mailbox"],
                    "subject": subject,
                    "date_sent": self._format_timestamp(row["date_sent"]),
                    "date_received": self._format_timestamp(row["date_received"]),
                    "is_read": bool(row["read"]),
                    "is_flagged": bool(row["flagged"]),
                    "flag_color": row["flag_color"],
                    "size_bytes": row["size"],
                    "conversation_id": row["conversation_id"],
                    "rfc_message_id": row["message_id_header"],
                    "mailbox_url": row["mailbox_url"],
                    "from": sender,
                }

                messages.append(msg)

            return messages

    def get_messages_by_folder(
        self,
        folder_name: str,
        limit: int = 20,
        include_read: bool = True,
        account_id: Optional[str] = None,
        exclude_folders: Optional[List[str]] = None
    ) -> List[Dict[str, Any]]:
        """
        Get messages from a folder by name.

        Args:
            folder_name: Folder name to search for (e.g., "Projects")
            limit: Maximum number of messages
            include_read: Whether to include read messages
            account_id: Only folders of this account (ID from the mailbox URL)
            exclude_folders: Folder name patterns (e.g. ["Junk", "Spam", "Trash"]) to
                leave out when the folder name only matches them by accident. A folder
                matching a pattern is kept only if folder_name itself contains that
                pattern: "INBOX" does not bring in "INBOX/Junk", but "Junk" does.

        Returns:
            List of message dictionaries
        """
        # Find matching mailboxes
        mailboxes = self.db.find_mailbox(folder_name, account_id)

        if exclude_folders:
            asked = folder_name.lower()
            unasked = [p.lower() for p in exclude_folders if p.lower() not in asked]
            mailboxes = [
                mb for mb in mailboxes
                if not any(pattern in mb.get("folder_path", "").lower() for pattern in unasked)
            ]

        if not mailboxes:
            return []

        # Get messages from all matching mailboxes (one label lookup for all of them)
        with_labels = self.db.label_mailbox_ids([mb["id"] for mb in mailboxes])
        all_messages = []
        for mb in mailboxes:
            messages = self.get_recent_messages(
                mailbox_id=mb["id"],
                limit=limit,
                include_read=include_read,
                label_mailbox_ids=with_labels
            )
            all_messages.extend(messages)

        # A Gmail message can be reached through several matching folders; keep it once
        unique = {}
        for message in all_messages:
            unique.setdefault(message["message_id"], message)
        all_messages = list(unique.values())

        # Sort by date received and limit
        all_messages.sort(key=lambda m: m["date_received"] or "", reverse=True)
        return all_messages[:limit]

    def _get_message_addresses(self, conn, message_id: int) -> Dict[str, Any]:
        """Get sender and recipient addresses for a message"""
        result = {
            "from": None,
            "to": [],
            "cc": [],
        }

        try:
            # Query addresses table
            # Address types: 0=From, 1=To, 2=Cc, 3=Bcc, etc.
            cursor = conn.execute("""
                SELECT
                    a.address,
                    a.comment,
                    a.type
                FROM addresses a
                WHERE a.message = ?
                ORDER BY a.type, a.position
            """, (message_id,))

            for row in cursor.fetchall():
                addr = row["address"]
                comment = row["comment"]  # Display name
                addr_type = row["type"]

                # Format as "Name <email>" if comment exists
                if comment:
                    formatted = f"{comment} <{addr}>"
                else:
                    formatted = addr

                if addr_type == 0:  # From
                    result["from"] = formatted
                elif addr_type == 1:  # To
                    result["to"].append(formatted)
                elif addr_type == 2:  # Cc
                    result["cc"].append(formatted)

        except Exception:
            pass  # Return partial results if address lookup fails

        return result

    def _format_timestamp(self, timestamp: Optional[float]) -> Optional[str]:
        """Convert Mail database timestamp to ISO format"""
        if timestamp is None:
            return None

        try:
            # Mail database uses Unix timestamps (seconds since 1970-01-01)
            dt = datetime.fromtimestamp(timestamp)
            return dt.isoformat()
        except (ValueError, OSError):
            return None

    def _build_file_path(self, message_rowid: int, mailbox_url: str) -> Optional[str]:
        """
        Find the file path for an email message.

        Mail.app stores emails in a nested structure:
        ~/Library/Mail/V10/{account}/{folder}.mbox/{UUID}/Data/{X}/Messages/{rowid}.emlx
        or sometimes {rowid}.partial.emlx for partially downloaded emails.

        Uses pathlib.rglob for fast file lookup (16-125x faster than subprocess find).
        """
        if not mailbox_url:
            return None

        try:
            # Parse mailbox URL: imap://ACCOUNT-UUID/FOLDER/PATH or ews://...
            if "://" not in mailbox_url:
                return None

            _, rest = mailbox_url.split("://", 1)
            parts = rest.split("/", 1)
            account_uuid = parts[0]
            folder_path = urllib.parse.unquote(parts[1]) if len(parts) > 1 else ""

            # Build mbox path
            mbox_path = MAIL_V10_PATH / account_uuid

            for part in folder_path.split("/"):
                if part:
                    mbox_path = mbox_path / f"{part}.mbox"

            # Use pathlib.rglob for fast recursive search
            if mbox_path.exists():
                partial_path = None
                for path in mbox_path.rglob(f'{message_rowid}*.emlx'):
                    if '.partial.' not in path.name:
                        return str(path)
                    partial_path = str(path)
                # Fall back to partial file if no full version found
                if partial_path:
                    return partial_path

            return None

        except Exception:
            return None

    def search_messages(
        self,
        subject_contains: Optional[str] = None,
        sender_contains: Optional[str] = None,
        days_back: Optional[int] = None,
        folder: Optional[str] = None,
        exclude_folders: Optional[List[str]] = None,
        limit: int = 50,
        account_id: Optional[str] = None
    ) -> List[Dict[str, Any]]:
        """
        Search messages with various filters.

        Args:
            subject_contains: Filter by subject (case-insensitive)
            sender_contains: Filter by sender address (case-insensitive)
            days_back: Only include messages from the last N days
            folder: Filter by folder name (partial match, e.g., "Projects" or "INBOX")
            exclude_folders: List of folder name patterns to exclude (e.g., ["Junk", "Spam", "Trash"])
            limit: Maximum results
            account_id: Only messages of this account (ID from the mailbox URL)

        Returns:
            List of matching messages
        """
        # Folder and account both come down to a set of mailboxes
        mailbox_ids = self.mailbox_ids(folder, account_id)
        label_exclusion, label_exclusion_params = (None, [])
        if exclude_folders:
            # Messages labelled Spam or Trash are excluded like messages filed there
            label_exclusion, label_exclusion_params = self.label_exclusion_sql(exclude_folders)
        if mailbox_ids is not None and not mailbox_ids:
            return []

        with self.db.connection() as conn:
            # messages.sender is a direct FK to addresses.ROWID
            query = """
                SELECT DISTINCT
                    m.ROWID as message_id,
                    m.mailbox,
                    m.subject_prefix,
                    subj.subject as subject_text,
                    m.date_sent,
                    m.date_received,
                    m.read,
                    m.flagged,
                    m.flag_color,
                    mgd.message_id_header,
                    mb.url as mailbox_url,
                    sender_addr.address as sender_email,
                    sender_addr.comment as sender_name
                FROM messages m
                LEFT JOIN message_global_data mgd ON m.global_message_id = mgd.ROWID
                LEFT JOIN mailboxes mb ON m.mailbox = mb.ROWID
                LEFT JOIN subjects subj ON m.subject = subj.ROWID
                LEFT JOIN addresses sender_addr ON m.sender = sender_addr.ROWID
            """
            conditions = []
            params = []

            # Handle exclude_folders by filtering out matching mailbox URLs
            if exclude_folders:
                like_clauses = " OR ".join(["mb.url LIKE ?" for _ in exclude_folders])
                conditions.append(f"NOT ({like_clauses})")
                params.extend([f"%{pattern}%" for pattern in exclude_folders])
            if label_exclusion is not None:
                conditions.append(label_exclusion)
                params.extend(label_exclusion_params)

            if sender_contains:
                # Split search term into words for flexible matching
                # "Justin MacDonald" should match "Justin A. MacDonald"
                words = sender_contains.split()
                if len(words) > 1:
                    # Multiple words: require all words present in either field
                    word_conditions = []
                    for word in words:
                        word_conditions.append(
                            "(sender_addr.address LIKE ? OR sender_addr.comment LIKE ?)"
                        )
                        params.extend([f"%{word}%", f"%{word}%"])
                    conditions.append("(" + " AND ".join(word_conditions) + ")")
                else:
                    # Single word: simple LIKE match
                    conditions.append("(sender_addr.address LIKE ? OR sender_addr.comment LIKE ?)")
                    params.extend([f"%{sender_contains}%", f"%{sender_contains}%"])

            if subject_contains:
                conditions.append("subj.subject LIKE ?")
                params.append(f"%{subject_contains}%")

            if days_back:
                # Calculate timestamp for N days ago (Unix timestamp)
                from datetime import timedelta
                cutoff = datetime.now() - timedelta(days=days_back)
                cutoff_timestamp = cutoff.timestamp()
                conditions.append("m.date_received >= ?")
                params.append(cutoff_timestamp)

            if mailbox_ids is not None:
                clause, clause_params = self.mailbox_filter(
                    mailbox_ids,
                    use_mailbox_index=not self.prefers_date_scan(mailbox_ids, limit),
                    follow_labels=bool(folder)
                )
                conditions.append(clause)
                params.extend(clause_params)

            if conditions:
                query += " WHERE " + " AND ".join(conditions)

            query += " ORDER BY m.date_received DESC LIMIT ?"
            params.append(limit)

            cursor = conn.execute(query, params)

            messages = []
            for row in cursor.fetchall():
                # Build subject with prefix
                subject = row["subject_text"] or ""
                if row["subject_prefix"]:
                    subject = row["subject_prefix"] + subject

                # Build sender display
                sender_email = row["sender_email"]
                sender_name = row["sender_name"]
                if sender_name and sender_email:
                    sender = f"{sender_name} <{sender_email}>"
                elif sender_email:
                    sender = sender_email
                else:
                    sender = None

                msg = {
                    "message_id": row["message_id"],
                    "subject": subject,
                    "date_received": self._format_timestamp(row["date_received"]),
                    "is_read": bool(row["read"]),
                    "is_flagged": bool(row["flagged"]),
                    "flag_color": row["flag_color"],
                    "rfc_message_id": row["message_id_header"],
                    "from": sender,
                }
                messages.append(msg)

            return messages


def main():
    """CLI tool to query messages"""
    import argparse

    parser = argparse.ArgumentParser(description="Query Apple Mail messages")
    parser.add_argument("command", choices=["recent", "folder", "search", "unread"],
                        help="Command to run")
    parser.add_argument("--folder", help="Folder name for folder command")
    parser.add_argument("--subject", help="Subject search term")
    parser.add_argument("--sender", help="Sender search term")
    parser.add_argument("--days", type=int, help="Limit to last N days")
    parser.add_argument("--limit", type=int, default=10, help="Max results")

    args = parser.parse_args()

    try:
        query = MessageQuery()

        if args.command == "recent":
            messages = query.get_recent_messages(limit=args.limit)
            print(f"Recent messages ({len(messages)}):\n")
            for msg in messages:
                read_marker = "  " if msg["is_read"] else "* "
                flag_marker = "!" if msg["is_flagged"] else " "
                print(f"{read_marker}{flag_marker} {msg['date_received'][:10] if msg['date_received'] else 'No date'}")
                print(f"    From: {msg['from'] or 'Unknown'}")
                print(f"    Subject: {msg['subject'] or '(No subject)'}")
                print()

        elif args.command == "folder":
            if not args.folder:
                print("Error: --folder required")
                return 1
            messages = query.get_messages_by_folder(args.folder, limit=args.limit)
            print(f"Messages in '{args.folder}' ({len(messages)}):\n")
            for msg in messages:
                print(f"  {msg['date_received'][:10] if msg['date_received'] else 'No date'}")
                print(f"    From: {msg['from'] or 'Unknown'}")
                print(f"    Subject: {msg['subject'] or '(No subject)'}")
                print()

        elif args.command == "unread":
            messages = query.get_recent_messages(limit=args.limit, include_read=False)
            print(f"Unread messages ({len(messages)}):\n")
            for msg in messages:
                print(f"  {msg['date_received'][:10] if msg['date_received'] else 'No date'}")
                print(f"    From: {msg['from'] or 'Unknown'}")
                print(f"    Subject: {msg['subject'] or '(No subject)'}")
                print()

        elif args.command == "search":
            messages = query.search_messages(
                subject_contains=args.subject,
                sender_contains=args.sender,
                days_back=args.days,
                limit=args.limit
            )
            print(f"Search results ({len(messages)}):\n")
            for msg in messages:
                print(f"  {msg['date_received'][:10] if msg['date_received'] else 'No date'}")
                print(f"    From: {msg['from'] or 'Unknown'}")
                print(f"    Subject: {msg['subject'] or '(No subject)'}")
                print()

        return 0

    except Exception as e:
        print(f"Error: {e}")
        return 1


if __name__ == "__main__":
    import sys
    sys.exit(main())
