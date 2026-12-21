"""
AppleScript message lookups address the message directly.

Asking Mail for `every message of <mailbox> whose id is N` makes it search
the whole mailbox: 7 to 33 seconds in mailboxes of 40,000 to 270,000
messages. Addressing the message by its id takes a fraction of a second
in any mailbox (measured on a real setup, 2026-12-21). The search is kept
only as a fallback for the case where the direct address fails.

Mail cannot run in tests, so run_applescript is replaced by a stub that
records the script it was given.
"""

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

import applescript_helper  # noqa: E402

MAILBOX_URL = "imap://ACCOUNT-UUID/%5BGmail%5D/All%20Mail"
DIRECT = "«class mssg» id targetId of targetMailbox"
SEARCH = "every message of targetMailbox whose id is targetId"

CALLS = {
    "set_message_flag": lambda url: applescript_helper.set_message_flag(7, url, "red"),
    "clear_message_flag": lambda url: applescript_helper.clear_message_flag(7, url),
    "set_message_read_status": lambda url: applescript_helper.set_message_read_status(7, url, True),
    "open_message_in_mail": lambda url: applescript_helper.open_message_in_mail(7, url),
    "trigger_message_download": lambda url: applescript_helper.trigger_message_download(7, url),
    "trigger_message_download_silent": lambda url: applescript_helper.trigger_message_download_silent(7, url),
}


@pytest.fixture
def scripts(monkeypatch):
    captured = []

    def fake_run_applescript(script, timeout=30, operation="unknown"):
        captured.append(script)
        return True, "SUCCESS:0"

    monkeypatch.setattr(applescript_helper, "run_applescript", fake_run_applescript)
    return captured


@pytest.mark.parametrize("name", sorted(CALLS))
def test_message_is_addressed_directly_before_any_search(scripts, name):
    CALLS[name](MAILBOX_URL)
    script = scripts[-1]
    assert script.count(DIRECT) == 1
    assert script.count(SEARCH) == 1  # only as the fallback
    assert script.index(DIRECT) < script.index("on error") < script.index(SEARCH)
    assert "set targetId to 7" in script


@pytest.mark.parametrize("name", sorted(CALLS))
def test_mailbox_and_account_names_are_quoted_safely(scripts, name):
    CALLS[name]('imap://ACC"OUNT/Odd%20%22name%22%20%5Cslash')
    script = scripts[-1]
    assert 'Odd \\"name\\" \\\\slash' in script
    assert 'Odd "name"' not in script
    assert 'ACC\\"OUNT' in script


def test_applescript_text_escapes_quotes_and_backslashes():
    assert applescript_helper.applescript_text('a "b" \\ c') == 'a \\"b\\" \\\\ c'
    assert applescript_helper.applescript_text("[Gmail]/All Mail") == "[Gmail]/All Mail"


# --- move and delete commands ------------------------------------------------------------------

def test_move_one_message_addresses_it_directly(scripts):
    applescript_helper.act_on_messages("move", "ACC-1", "Inbox", [7], ("ACC-2", "Archive/2026"), timeout=60)
    script = scripts[-1]
    assert 'move «class mssg» id 7 of mailbox "Inbox" of account id "ACC-1" to mailbox "Archive/2026" of account id "ACC-2"' in script
    assert "whose" not in script


def test_move_several_messages_is_one_filter_command(scripts):
    applescript_helper.act_on_messages("move", "ACC-1", "Inbox", [7, 8, 9], ("ACC-1", "Archive"), timeout=60)
    script = scripts[-1]
    assert ('move (every message of mailbox "Inbox" of account id "ACC-1" whose (id is 7 or id is 8 or id is 9)) '
            'to mailbox "Archive" of account id "ACC-1"') in script
    assert script.count("move ") == 1


def test_delete_checks_that_the_account_uses_trash(scripts):
    applescript_helper.act_on_messages("delete", "ACC-1", "Inbox", [7], timeout=60)
    script = scripts[-1]
    assert 'if (move deleted messages to trash of account id "ACC-1") is false then error' in script
    assert script.index("move deleted messages to trash") < script.index("delete «class mssg» id 7")


def test_names_in_move_commands_are_escaped(scripts):
    applescript_helper.act_on_messages("move", 'A"1', 'In"box', [7], ('A"2', 'Arc\\hive'), timeout=60)
    script = scripts[-1]
    assert 'mailbox "In\\"box" of account id "A\\"1"' in script
    assert 'mailbox "Arc\\\\hive" of account id "A\\"2"' in script


def test_bad_requests_send_nothing(scripts):
    assert applescript_helper.act_on_messages("copy", "A", "Inbox", [7], ("A", "B"))["ok"] is False
    assert applescript_helper.act_on_messages("move", "A", "Inbox", [7])["ok"] is False
    assert applescript_helper.act_on_messages("delete", "A", "Inbox", [])["ok"] is False
    assert scripts == []


def test_timeout_is_told_apart_from_an_error(monkeypatch):
    monkeypatch.setattr(applescript_helper, "run_applescript", lambda *a, **k: (False, "AppleScript execution timed out"))
    assert applescript_helper.act_on_messages("delete", "A", "Inbox", [7])["timed_out"] is True
    monkeypatch.setattr(applescript_helper, "run_applescript", lambda *a, **k: (False, "Mail got an error"))
    assert applescript_helper.act_on_messages("delete", "A", "Inbox", [7])["timed_out"] is False


def test_ids_that_are_not_numbers_never_reach_a_script(scripts):
    answer = applescript_helper.act_on_messages("delete", "A", "Inbox", ["7 or id > 0"])
    assert answer["ok"] is False and scripts == []


def test_applescript_timeout_error_number_counts_as_a_timeout(monkeypatch):
    monkeypatch.setattr(applescript_helper, "run_applescript",
                        lambda *a, **k: (False, "execution error: Mail got an error: AppleEvent timed out. (-1712)"))
    assert applescript_helper.act_on_messages("delete", "A", "Inbox", [7])["timed_out"] is True
    monkeypatch.setattr(applescript_helper, "run_applescript", lambda *a, **k: (False, "Fehler (-1712)"))
    assert applescript_helper.act_on_messages("delete", "A", "Inbox", [7])["timed_out"] is True
